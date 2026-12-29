"""Black-box tests for the standalone skill. Simulated transport, real local Git."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from uuid import uuid4

SCRIPT = Path(__file__).resolve().parents[1] / "skills/codex-flow/scripts/flow.py"
LEAD, REVIEW, CODER, OTHER, DEPUTY = (str(uuid4()) for _ in range(5))


class CodexFlowTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.main = self.home / "main"
        self.main.mkdir()
        self.tree = self.home / "任务 a"
        self.env = {"HOME": str(self.home), "PATH": os.environ["PATH"],
                    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
        self.git(self.main, "init", "-qb", "main")
        self.git(self.main, "config", "user.name", "Test")
        self.git(self.main, "config", "user.email", "test@example.invalid")
        self.base = self.commit(self.main, "base")
        self.git(self.main, "worktree", "add", "-qb", "task-a", self.tree)

    def git(self, tree, *args):
        return subprocess.check_output(["git", *args], cwd=tree, text=True, env=self.env).strip()

    def commit(self, tree, text):
        (tree / "sample").write_text(text)
        self.git(tree, "add", "sample")
        self.git(tree, "commit", "-qm", "test")
        return self.git(tree, "rev-parse", "HEAD")

    def run_flow(self, actor, *args, cwd=None):
        env = dict(self.env, CODEX_THREAD_ID=actor)
        return subprocess.run([sys.executable, "-I", "-B", SCRIPT, *args], env=env,
                              cwd=cwd or (self.tree if actor == CODER else self.main),
                              text=True, capture_output=True, timeout=15)

    def flow(self, actor, *args, cwd=None):
        result = self.run_flow(actor, *args, cwd=cwd)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def reject(self, actor, *args, cwd=None):
        result = self.run_flow(actor, *args, cwd=cwd)
        self.assertNotEqual(result.returncode, 0, args)
        self.assertNotIn("Traceback", result.stderr)

    def team(self):
        self.flow(LEAD, "start")
        self.flow(LEAD, "attach", "reviewer", REVIEW)
        self.flow(LEAD, "attach", "deputy", DEPUTY)

    def local_app(self, rows):
        (self.home / ".codex").mkdir()
        self.env["PATH"] = str(self.home) + os.pathsep + self.env["PATH"]
        state = self.home / "app.json"
        state.write_text(json.dumps(rows))
        binary = self.home / "codex"
        binary.write_text(f"#!{sys.executable}\n" + r'''
import json, os, sys
from pathlib import Path
assert sys.argv[1:] == ["app-server", "--stdio"]
assert "CODEX_THREAD_ID" not in os.environ
home = Path.home()
state = home / "app.json"
rows = json.loads(state.read_text())
for line in sys.stdin:
    msg = json.loads(line)
    method, p = msg["method"], msg["params"]
    if method == "initialize":
        assert p["capabilities"]["experimentalApi"]
        result = {}
    elif method == "initialized":
        continue
    elif method == "project/list":
        result = dict(data=[dict(id="project", roots=[dict(path=str(home / "main"))])])
    elif method == "thread/start":
        if (home / "lost").exists():
            break
        from uuid import uuid4
        key = str(uuid4())
        rows[key] = dict(**p, name=None, status={"type": "idle"})
        state.write_text(json.dumps(rows))
        result = dict(thread=dict(id=key, **rows[key]))
    elif method in ("thread/name/set", "thread/archive", "thread/delete", "thread/read"):
        key = p["threadId"]
        result = dict(thread=dict(id=key, **rows[key]))
        if method == "thread/archive":
            if (home / "writer").exists():
                print(json.dumps(dict(id=msg["id"], error=dict(message="already has an active writer"))), flush=True)
                continue
            rows[key]["archived"] = True
        elif method == "thread/delete":
            assert rows[key]["archived"]
            del rows[key]
        elif method == "thread/name/set":
            rows[key]["name"] = p["name"]
        state.write_text(json.dumps(rows))
    elif method == "thread/list":
        assert p["currentAccountOnly"] and p["useStateDbOnly"]
        result = dict(data=[dict(id=k, **rows[k]) for k in p["includedThreadIds"] if k in rows and rows[k].get("archived", False) == p["archived"]])
    else:
        assert method == "thread/metadata/update" and set(p) == {"threadId", "projectId"}
        key = p["threadId"]
        assert rows[key]["projectId"] is None
        rows[key]["projectId"] = p["projectId"]
        state.write_text(json.dumps(rows))
        result = dict(thread=dict(id=key, **rows[key]))
    print(json.dumps(dict(id=msg["id"], result=result)), flush=True)
''')
        binary.chmod(0o700)
        return state

    def test_group_by_main_checkout_from_linked_tree_without_changing_checkout(self):
        rows = {k: dict(cwd=str(self.tree if k == CODER else self.main), projectId=None)
                for k in [LEAD, REVIEW, DEPUTY, CODER, OTHER]}
        state = self.local_app(rows)
        self.assertEqual(self.flow(CODER, "status")["projectRoot"], str(self.main))
        self.assertEqual(json.loads(state.read_text()), rows)
        self.assign()
        self.assertEqual(self.flow(LEAD, "start", cwd=self.tree)["appProject"],
                         {"status": "grouped", "projectId": "project"})
        for key in [LEAD, REVIEW, DEPUTY, CODER]:
            rows[key]["projectId"] = "project"
        self.assertEqual(json.loads(state.read_text()), rows)
        self.assertEqual(self.flow(LEAD, "status")["tasks"]["T-1"]["tree"], str(self.tree))

    def test_grouping_preserves_custom_project_and_skips_unrelated_checkout(self):
        rows = {LEAD: dict(cwd=str(self.main), projectId="project"),
                REVIEW: dict(cwd=str(self.main), projectId="personal"),
                DEPUTY: dict(cwd=str(self.home), projectId=None)}
        state = self.local_app(rows)
        self.flow(LEAD, "start")
        result = self.flow(LEAD, "attach", "reviewer", REVIEW)
        self.assertEqual(result["appProject"]["status"], "other-project")
        result = self.flow(LEAD, "attach", "deputy", DEPUTY)
        self.assertEqual(result["appProject"]["status"], "unverified")
        self.assertEqual(json.loads(state.read_text()), rows)

    def test_no_app_server_preserves_pending_delivery(self):
        self.team()
        result = self.flow(LEAD, "assign", "T-1", "--coder", CODER, "--tree", self.tree,
                           "--target", "main", "--note", "work")
        self.assertEqual(result["appProject"]["status"], "unavailable")
        self.assertEqual(result["delivery"], "pending")
        self.assertEqual(self.flow(LEAD, "claim", result["id"])["threadId"], CODER)

    def assign(self):
        self.team()
        return self.flow(LEAD, "assign", "T-1", "--coder", CODER, "--tree", self.tree, "--target", "main",
                         "--note", "只修改 sample，验证后提交")["id"]

    def test_lead_prepares_before_creating_a_dedicated_thread_without_deputy(self):
        self.flow(LEAD, "start")
        self.flow(LEAD, "attach", "reviewer", REVIEW)
        self.reject(REVIEW, "prepare", "T-1")
        self.flow(LEAD, "prepare", "T-1", "--title", "新任务")
        self.reject(LEAD, "prepare", "T-1")
        self.assertIsNone(self.flow(LEAD, "status")["tasks"]["T-1"]["coder"])
        self.assertEqual(self.flow(REVIEW, "status")["tasks"], {})
        self.reject(LEAD, "unbind")
        args = ("--tree", self.tree, "--target", "main", "--note", "private")
        self.reject(LEAD, "assign", "T-1", *args)
        self.reject(LEAD, "assign", "T-1", "--deputy", *args)
        assignment = self.flow(LEAD, "assign", "T-1", "--coder", CODER, *args)
        self.assertEqual(assignment["recipient"], CODER)
        self.assertEqual(self.flow(LEAD, "status")["tasks"]["T-1"]["developer"], 1)
        self.assertEqual(self.flow(LEAD, "history", "T-1")["title"], "新任务")
        self.assertEqual(self.relay(LEAD, assignment["id"], CODER)["brief"], "private")
        self.reject(LEAD, "attach", "deputy", CODER)
        self.flow(LEAD, "close", "T-1")
        self.reject(LEAD, "assign", "T-2", "--coder", CODER, *args)
        self.flow(LEAD, "prepare", "T-2")
        self.flow(LEAD, "close", "T-2")
        self.reject(LEAD, "assign", "T-2", "--coder", OTHER, *args)

    def test_deputy_assignment_requires_explicit_opt_in(self):
        self.team()
        args = ("assign", "T-1", "--tree", self.tree, "--target", "main", "--note", "help")
        self.reject(LEAD, *args)
        self.reject(LEAD, *args, "--coder", DEPUTY)
        self.assertEqual(self.flow(LEAD, *args, "--deputy")["recipient"], DEPUTY)

    def test_start_is_idempotent_and_creation_resumes_without_duplicates(self):
        self.assertEqual(self.flow(LEAD, "start")["lead"], LEAD)
        self.reject(OTHER, "start")
        self.reject(LEAD, "attach", "reviewer", LEAD)
        self.flow(LEAD, "reserve", "reviewer")
        self.assertEqual(self.flow(LEAD, "start")["creating"], ["reviewer"])
        self.reject(LEAD, "reserve", "reviewer")
        self.flow(LEAD, "attach", "reviewer", REVIEW)
        self.reject(LEAD, "attach", "deputy", REVIEW)
        self.reject(REVIEW, "attach", "deputy", DEPUTY)
        self.reject(LEAD, "assign", "T-1", "--tree", self.tree, "--target", "main",
                    "--note", "missing assignee")
        self.flow(LEAD, "reserve", "deputy")
        self.flow(LEAD, "attach", "deputy", DEPUTY)
        self.assertEqual(self.flow(LEAD, "start")["deputy"], DEPUTY)
        self.reject(LEAD, "reserve", "deputy")
        self.assertFalse(self.flow(LEAD, "status")["creating"])

    def test_only_lead_can_release_a_confirmed_failed_creation(self):
        self.flow(LEAD, "start")
        self.flow(LEAD, "reserve", "deputy")
        self.reject(LEAD, "release", "deputy")
        self.reject(OTHER, "release", "deputy", "--confirmed-not-created")
        self.flow(LEAD, "release", "deputy", "--confirmed-not-created")
        self.flow(LEAD, "reserve", "deputy")
        self.flow(LEAD, "attach", "deputy", DEPUTY)
        self.reject(LEAD, "release", "deputy", "--confirmed-not-created")
        self.assertEqual(self.flow(LEAD, "status")["deputy"], DEPUTY)

    def relay(self, sender, event, receiver):
        packet = self.flow(sender, "claim", event)
        self.assertEqual(packet, {"threadId": receiver, "prompt": f"$codex-flow receive {event}"})
        self.assertLessEqual(len(packet["prompt"].encode()), 1000)
        self.flow(sender, "sent", event)
        result = self.flow(receiver, "receive", event)
        self.assertEqual(result["event"]["delivery"], "received")
        self.assertGreaterEqual(result["event"]["updated"], result["event"]["at"])
        return result

    def reply(self, actor, event, kind):
        return self.flow(actor, "post", event, kind, "--note", "evidence")["id"]

    def test_two_rounds_return_to_original_threads_without_merging(self):
        event = self.assign()
        for sender, verdict in ((LEAD, "changes"), (REVIEW, "approved")):
            brief = self.relay(sender, event, CODER)
            self.assertIn("只修改 sample", brief["brief"])
            head = self.commit(self.tree, verdict)
            review = self.reply(CODER, event, "review")
            self.reject(LEAD, "claim", review)
            received = self.relay(CODER, review, REVIEW)
            self.assertEqual(received["event"]["sender"], CODER)
            self.assertEqual(received["event"]["candidate"], {"head": head, "base": self.base})
            result = self.reply(REVIEW, review, verdict)
            if verdict == "changes":
                event = result
                self.reject(LEAD, "receive", event)
                self.reject(OTHER, "receive", event)
            else:
                self.relay(REVIEW, result, LEAD)
        self.assertEqual(self.flow(LEAD, "check", result)["head"], head)
        self.assertEqual(self.git(self.main, "rev-parse", "HEAD"), self.base)
        self.reject(REVIEW, "verified", result, "--note", "test")
        self.flow(LEAD, "verified", result, "--note", "tests passed")
        self.assertTrue(self.flow(LEAD, "status")["tasks"]["T-1"]["verified"])
        self.reject(LEAD, "verified", result, "--note", "overwrite")
        self.flow(LEAD, "close", "T-1")
        self.reject(LEAD, "receive", result)
        self.reject(CODER, "history", "T-1")
        history = self.flow(LEAD, "history", "T-1")
        self.assertTrue(history["closed"])
        reviews = [e for e in history["events"] if e["kind"] in ("changes", "approved")]
        self.assertEqual([e["kind"] for e in reviews], ["changes", "approved"])
        self.assertNotEqual(reviews[0]["candidate"], reviews[1]["candidate"])
        self.assertEqual(reviews[1]["candidate"]["head"], head)
        self.flow(LEAD, "unbind")
        self.assertIsNone(self.flow(LEAD, "status")["lead"])

    def test_thread_project_and_tree_isolation(self):
        self.assertIsNone(self.flow(LEAD, "status")["reviewer"])
        self.assertFalse((self.home / ".local").exists())
        self.reject("", "status")
        self.reject(LEAD, "attach", "reviewer", LEAD)
        self.reject(LEAD, "attach", "reviewer", "newest")
        event = self.assign()
        self.reject(OTHER, "attach", "reviewer", REVIEW)
        self.reject(LEAD, "attach", "reviewer", OTHER)
        self.reject(REVIEW, "claim", event)
        self.reject(LEAD, "unbind")
        self.reject(OTHER, "close", "T-1")
        self.reject(CODER, "receive", event)
        self.flow(LEAD, "claim", event)
        self.reject(REVIEW, "receive", event)
        self.reject(LEAD, "close", "T-1")
        self.assertFalse(self.flow(OTHER, "status")["tasks"])
        other = self.home / "other"
        self.git(self.main, "init", "-q", other)
        self.reject(CODER, "receive", event, cwd=other)
        for tree in (self.main, self.tree, other):
            self.reject(LEAD, "assign", "T-2", "--tree", tree, "--coder", OTHER,
                        "--target", "main", "--note", "sample")
        self.assertEqual(self.flow(CODER, "status")["lead"], LEAD)

    def test_delivery_race_duplicate_ambiguous_result_and_late_ack(self):
        event = self.assign()
        with ThreadPoolExecutor(2) as pool:
            attempts = list(pool.map(lambda _: self.run_flow(LEAD, "claim", event), range(2)))
        self.assertEqual(sum(not p.returncode for p in attempts), 1)
        self.reject(LEAD, "claim", event)
        self.reject(LEAD, "withdraw", event)
        self.flow(LEAD, "unsent", event)
        self.flow(LEAD, "claim", event)
        received = self.flow(CODER, "receive", event)
        self.assertEqual(self.flow(CODER, "show", event), received)
        self.assertTrue(self.flow(CODER, "receive", event)["duplicate"])
        self.reject(LEAD, "unsent", event)
        self.reject(CODER, "post", event, "approved", "--note", "not allowed")
        self.reject(CODER, "post", event, "blocked", "--note", "bad\x1b[2J")
        blocked = self.reply(CODER, event, "blocked")
        self.assertEqual(self.flow(LEAD, "sent", event)["delivery"], "received")
        self.reject(CODER, "receive", event)
        self.relay(CODER, blocked, LEAD)

    def test_clean_candidate_checked_at_review_and_before_delivery(self):
        start = self.assign()
        self.relay(LEAD, start, CODER)
        self.reject(CODER, "post", start, "ready", "--note", "empty")
        self.commit(self.tree, "v1")
        (self.tree / "sample").write_text("v2")
        self.reject(CODER, "post", start, "ready", "--note", "dirty")
        self.commit(self.tree, "v2")
        review = self.reply(CODER, start, "ready")
        self.assertEqual(self.relay(CODER, review, REVIEW)["event"]["kind"], "review")
        approval = self.reply(REVIEW, review, "approved")
        self.commit(self.tree, "v3")
        self.reject(REVIEW, "claim", approval)
        self.assertEqual(self.flow(REVIEW, "withdraw", approval)["restored"], review)
        self.reject(REVIEW, "post", review, "approved", "--note", "stale")
        self.relay(REVIEW, self.reply(REVIEW, review, "blocked"), LEAD)

    def test_coder_cannot_work_on_target_or_switch_branches(self):
        self.team()
        self.reject(LEAD, "assign", "T-1", "--tree", self.tree, "--coder", CODER,
                    "--target", "task-a", "--note", "never edit target")
        start = self.assign()
        data = self.relay(LEAD, start, CODER)
        self.assertEqual(data["ref"], "refs/heads/task-a")
        self.git(self.tree, "switch", "-qc", "unrelated")
        self.commit(self.tree, "other")
        self.reject(CODER, "post", start, "ready", "--note", "wrong branch")

    def test_concurrent_tasks_share_review_but_not_coder_or_worktree(self):
        first = self.assign()
        second_tree = self.home / "second"
        self.git(self.main, "worktree", "add", "-qb", "task-b", second_tree)
        self.reject(LEAD, "assign", "T-2", "--tree", second_tree, "--coder", CODER,
                    "--target", "main", "--note", "cannot reuse coder")
        second = self.flow(LEAD, "assign", "T-2", "--tree", second_tree, "--coder", OTHER,
                           "--target", "main", "--note", "independent")["id"]
        self.assertEqual(set(self.flow(CODER, "status")["tasks"]), {"T-1"})
        self.assertEqual(set(self.flow(OTHER, "status")["tasks"]), {"T-2"})
        self.assertEqual(self.relay(LEAD, second, OTHER)["task"], "T-2")
        self.assertEqual(self.relay(LEAD, first, CODER)["task"], "T-1")
        self.assertEqual(set(self.flow(REVIEW, "status")["tasks"]), {"T-1", "T-2"})

    def test_uncertain_creation_never_counts_as_available_or_retries(self):
        self.team()
        self.local_app({LEAD: dict(cwd=str(self.main), projectId="project")})
        lost = self.home / "lost"
        lost.touch()
        result = self.flow(LEAD, "control", "add")
        self.assertEqual(result["limits"]["reviewers"], 1)
        self.assertEqual(result["pool"][-1], dict(number=2, state="uncertain"))
        self.reject(LEAD, "control", "add")
        self.reject(LEAD, "reconcile", "2", "--thread", REVIEW)
        self.reject(CODER, "reconcile", "2", "--confirmed-not-created")
        self.flow(LEAD, "reconcile", "2", "--confirmed-not-created")
        lost.unlink()
        self.assertEqual(self.flow(LEAD, "control", "add")["limits"]["reviewers"], 2)
        self.flow(LEAD, "control", "remove")

    def test_parallel_reviewers_drain_after_return_to_original_coder(self):
        state = self.local_app({k: dict(cwd=str(self.main), projectId="project")
                                for k in [LEAD, DEPUTY, REVIEW, CODER, OTHER]})
        first = self.assign()
        tree = self.home / "second"
        self.git(self.main, "worktree", "add", "-qb", "task-b", tree)
        second = self.flow(LEAD, "assign", "T-2", "--tree", tree, "--coder", OTHER,
                           "--target", "main", "--note", "independent")["id"]
        requests = []
        for actor, event, work in ((CODER, first, self.tree), (OTHER, second, tree)):
            self.relay(LEAD, event, actor)
            self.commit(work, "version")
            requests.append(self.reply(actor, event, "review"))
        self.relay(CODER, requests[0], REVIEW)
        self.reject(OTHER, "claim", requests[1])
        self.reject(REVIEW, "control", "add")
        self.reject(LEAD, "control", "remove")
        self.flow(LEAD, "control", "add")
        status = self.flow(LEAD, "status")
        temp = status["temporary"][0]["id"]
        self.assertEqual(status["tasks"]["T-2"]["event"]["recipient"], temp)
        self.assertEqual(status["limits"]["reviewers"], 2)
        self.flow(temp, "take-review", requests[1])
        self.reject(OTHER, "claim", requests[1])
        self.flow(LEAD, "control", "add")
        self.assertEqual(self.flow(LEAD, "control", "remove")["pool"][-1]["number"], 2)
        self.assertEqual(self.flow(LEAD, "control", "remove")["pool"][-1]["state"], "draining")
        self.assertIn(temp, json.loads(state.read_text()))
        changes = self.reply(temp, requests[1], "changes")
        self.relay(temp, changes, OTHER)
        self.assertTrue(json.loads(state.read_text())[temp]["archived"])
        self.assertIn(REVIEW, json.loads(state.read_text()))
        self.assertEqual(self.flow(LEAD, "status")["reviewers"], [REVIEW])
        self.commit(tree, "new version")
        revised = self.reply(OTHER, changes, "review")
        self.reject(temp, "take-review", revised)
        self.relay(REVIEW, self.reply(REVIEW, requests[0], "approved"), LEAD)
        self.relay(OTHER, revised, REVIEW)

    def test_review_fifo_serializes_until_verdict_sent_without_lead(self):
        first = self.assign()
        tree = self.home / "second"
        self.git(self.main, "worktree", "add", "-qb", "task-b", tree)
        second = self.flow(LEAD, "assign", "T-2", "--tree", tree, "--coder", OTHER,
                           "--target", "main", "--note", "independent")["id"]
        requests = []
        for actor, event, work in ((OTHER, second, tree), (CODER, first, self.tree)):
            self.relay(LEAD, event, actor)
            self.commit(work, "version")
            submission = self.flow(actor, "post", event, "review", "--note", "tests passed")
            self.assertEqual(submission["recipient"], REVIEW)
            self.assertEqual(submission["position"], len(requests) + 1)
            if requests:
                self.assertIsNone(submission["nextReview"])
            requests.append(submission["id"])
        head, tail = requests
        status = self.flow(LEAD, "status")
        self.assertIsNone(status["nextReview"])
        self.assertEqual(self.flow(OTHER, "status")["nextReview"], {"task": "T-2", "event": head})
        self.assertEqual(status["tasks"]["T-1"]["reviewPosition"], 2)
        self.assertIsNone(self.flow(CODER, "status")["nextReview"])
        self.reject(CODER, "claim", tail)
        with ThreadPoolExecutor(2) as pool:
            head_claim, tail_claim = pool.map(lambda pair: self.run_flow(pair[0], "claim", pair[1]), zip((OTHER, CODER), requests))
        self.assertEqual(head_claim.returncode, 0)
        self.assertNotEqual(tail_claim.returncode, 0)
        self.flow(OTHER, "unsent", head)
        self.reject(CODER, "claim", tail)
        self.flow(OTHER, "claim", head)
        self.flow(OTHER, "sent", head)
        self.reject(CODER, "claim", tail)
        self.flow(REVIEW, "receive", head)
        self.reject(CODER, "claim", tail)
        verdict = self.reply(REVIEW, head, "approved")
        self.reject(CODER, "claim", tail)
        self.flow(REVIEW, "claim", verdict)
        self.reject(CODER, "claim", tail)
        result = self.flow(REVIEW, "sent", verdict)
        self.assertEqual(result["nextReview"], {"task": "T-1", "event": tail})
        self.reject(CODER, "take-review", tail)
        self.assertEqual(self.flow(REVIEW, "take-review", tail)["task"], "T-1")
        self.reject(CODER, "claim", tail)
        self.reject(REVIEW, "take-review", tail)
        self.assertIsNone(self.flow(REVIEW, "status")["nextReview"])
        self.flow(LEAD, "receive", verdict)

    def test_direct_repair_frees_reviewer_and_rejoins_at_back(self):
        first = self.assign()
        tree = self.home / "second"
        self.git(self.main, "worktree", "add", "-qb", "task-b", tree)
        second = self.flow(LEAD, "assign", "T-2", "--tree", tree, "--coder", OTHER,
                           "--target", "main", "--note", "independent")["id"]
        def submit(actor, event, work, version):
            self.commit(work, version)
            return self.reply(actor, event, "review")
        self.relay(LEAD, first, CODER)
        self.relay(LEAD, second, OTHER)
        head = submit(OTHER, second, tree, "first")
        tail = submit(CODER, first, self.tree, "second")
        self.reject(REVIEW, "take-review", tail)
        self.relay(OTHER, head, REVIEW)
        fix = self.reply(REVIEW, head, "changes")
        packet = self.flow(REVIEW, "claim", fix)
        self.assertEqual(packet["threadId"], OTHER)
        self.reject(REVIEW, "take-review", tail)
        self.flow(REVIEW, "sent", fix)
        self.assertEqual(self.flow(REVIEW, "status")["nextReview"]["event"], tail)
        self.reject(LEAD, "receive", fix)
        self.reject(CODER, "receive", fix)
        self.assertEqual(self.flow(OTHER, "receive", fix)["task"], "T-2")
        self.reject(OTHER, "post", fix, "revise", "--note", "wrong")
        self.reject(OTHER, "post", fix, "review", "--note", "unchanged")
        retry = submit(OTHER, fix, tree, "fixed")
        self.reject(REVIEW, "take-review", retry)
        self.assertEqual(self.flow(LEAD, "status")["tasks"]["T-2"]["reviewPosition"], 2)
        with ThreadPoolExecutor(2) as pool:
            push = pool.submit(self.run_flow, CODER, "claim", tail)
            pull = pool.submit(self.run_flow, REVIEW, "take-review", tail)
            self.assertEqual(sum(not future.result().returncode for future in (push, pull)), 1)
        self.reject(REVIEW, "take-review", retry)
        self.flow(OTHER, "withdraw", retry)
        self.assertNotIn("reviewPosition", self.flow(LEAD, "status")["tasks"]["T-2"])

    def test_target_moved_invalidates_result(self):
        start = self.assign()
        self.relay(LEAD, start, CODER)
        self.commit(self.tree, "change")
        review = self.reply(CODER, start, "review")
        self.commit(self.main, "upstream")
        self.reject(LEAD, "check", review)
        self.reject(CODER, "claim", review)
        self.reject(REVIEW, "take-review", review)
        self.reject(LEAD, "withdraw", review)
        self.assertEqual(self.flow(CODER, "withdraw", review)["restored"], start)
        self.relay(CODER, self.reply(CODER, start, "blocked"), LEAD)

    def test_limit_blocks_dispatch_and_drains_without_preemption(self):
        start = self.assign()
        tree = self.home / "second"
        self.git(self.main, "worktree", "add", "-qb", "task-b", tree)
        args = ("assign", "T-2", "--tree", tree, "--coder", OTHER, "--target", "main", "--note", "work")
        self.reject(REVIEW, "control", "limit", "--value", "1")
        self.reject(LEAD, "control", "limit", "--value", "0")
        self.flow(LEAD, "control", "limit", "--value", "1")
        self.flow(LEAD, "prepare", "T-2")
        self.reject(LEAD, *args)
        self.flow(LEAD, "control", "limit", "--value", "2")
        second = self.flow(LEAD, *args)["id"]
        self.flow(LEAD, "control", "limit", "--value", "1")
        self.assertEqual(self.flow(LEAD, "status")["limits"]["running"], ["T-1", "T-2"])
        self.relay(LEAD, start, CODER)
        self.relay(LEAD, second, OTHER)
        self.commit(self.tree, "first")
        event = self.reply(CODER, start, "review")
        self.assertTrue(self.flow(CODER, "withdraw", event)["waiting"])
        self.reject(CODER, "begin", start)
        self.flow(LEAD, "control", "limit", "--value", "2")
        self.flow(CODER, "begin", start)
        self.flow(LEAD, "control", "limit", "--value", "1")
        event = self.reply(CODER, start, "review")
        self.relay(CODER, event, REVIEW)
        repair = self.reply(REVIEW, event, "changes")
        self.assertTrue(self.relay(REVIEW, repair, CODER)["event"]["waiting"])
        self.reject(CODER, "begin", repair)
        self.reject(CODER, "post", repair, "review", "--note", "skip")
        self.commit(tree, "second")
        self.reply(OTHER, second, "review")
        self.assertTrue(self.flow(CODER, "begin", repair)["started"])
        self.reject(CODER, "begin", repair)

    def test_archive_and_delete_only_closed_dedicated_coder(self):
        state = self.local_app({k: dict(cwd=str(self.main), projectId="project", ephemeral=False,
                                        status={"type": "idle"}) for k in [LEAD, REVIEW, DEPUTY, CODER]})
        self.assign()
        archive = ("control", "archive", "--task", "T-1")
        delete = ("control", "delete", "--task", "T-1", "--confirm")
        self.reject(LEAD, *archive)
        self.flow(LEAD, "close", "T-1")
        self.reject(REVIEW, *archive)
        self.reject(LEAD, *delete, "T-1")
        writer = self.home / "writer"
        writer.touch()
        self.assertIn("客户端", self.run_flow(LEAD, *archive).stderr)
        writer.unlink()
        self.assertNotIn("archived", self.flow(LEAD, "history", "T-1"))
        self.flow(LEAD, *archive)
        self.assertTrue(json.loads(state.read_text())[CODER]["archived"])
        self.reject(LEAD, *delete, "T-2")
        self.reject(CODER, *delete, "T-1")
        rows = json.loads(state.read_text())
        rows[CODER]["archived"] = False
        state.write_text(json.dumps(rows))
        self.reject(LEAD, *delete, "T-1")
        self.flow(LEAD, *archive)
        self.flow(LEAD, *delete, "T-1")
        self.reject(LEAD, *delete, "T-1")
        self.assertTrue(self.flow(LEAD, "history", "T-1")["deleted"])
        self.assertEqual(set(json.loads(state.read_text())), {LEAD, REVIEW, DEPUTY})
        self.assertEqual(self.git(self.tree, "rev-parse", "HEAD"), self.base)

    def test_archive_checks_membership_activity_and_external_archive(self):
        state = self.local_app({k: dict(cwd=str(self.main), projectId="project", ephemeral=False,
                                        status={"type": "idle"}) for k in [LEAD, REVIEW, DEPUTY, CODER]})
        self.assign()
        self.flow(LEAD, "close", "T-1")
        archive = ("control", "archive", "--task", "T-1")
        original = state.read_text()
        for props in [dict(projectId="other"), dict(status={"type":"active"}), dict(ephemeral=True),
                      dict(cwd=str(self.home))]:
            rows = json.loads(original)
            rows[CODER].update(props)
            state.write_text(json.dumps(rows))
            self.reject(LEAD, *archive)
        rows = json.loads(original)
        rows[CODER]["archived"] = True
        state.write_text(json.dumps(rows))
        (self.home / "writer").touch()
        self.flow(LEAD, *archive)
        self.assertTrue(self.flow(LEAD, "history", "T-1")["archived"])
        self.flow(LEAD, "assign", "D", "--deputy", "--tree", self.tree, "--target", "main", "--note", "D")
        self.flow(LEAD, "close", "D")
        self.reject(LEAD, "control", "archive", "--task", "D")

    def test_explicit_local_merge_then_preserve_branch_and_ignored_files(self):
        start = self.assign()
        self.relay(LEAD, start, CODER)
        head = self.commit(self.tree, "candidate")
        review = self.reply(CODER, start, "review")
        self.relay(CODER, review, REVIEW)
        approved = self.reply(REVIEW, review, "approved")
        self.relay(REVIEW, approved, LEAD)
        args = ("--task", "T-1", "--head", head)
        self.reject(LEAD, "control", "merge", *args)
        self.flow(LEAD, "verified", approved, "--note", "tests passed", "--allow-local-merge")
        self.reject(CODER, "control", "merge", *args)
        self.reject(LEAD, "control", "cleanup", *args)
        self.reject(LEAD, "control", "merge", "--task", "T-1", "--head", self.base)
        (self.main / "other").write_text("private")
        self.reject(LEAD, "control", "merge", *args)
        (self.main / "other").unlink()
        self.flow(LEAD, "control", "merge", *args)
        self.assertEqual(self.git(self.main, "rev-parse", "HEAD"), head)
        self.reject(LEAD, "control", "merge", *args)
        self.reject(LEAD, "control", "cleanup", *args)
        self.flow(LEAD, "control", "finish", *args)
        (self.main / ".git/info/exclude").write_text("ignored\n")
        (self.tree / "ignored").write_text("preserve")
        self.reject(LEAD, "control", "cleanup", *args)
        (self.tree / "ignored").unlink()
        self.flow(LEAD, "control", "cleanup", *args)
        self.assertFalse(self.tree.exists())
        self.assertEqual(self.git(self.main, "rev-parse", "task-a"), head)
        self.reject(LEAD, "control", "cleanup", *args)
