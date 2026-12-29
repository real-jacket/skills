#!/usr/bin/env python3
"""Local handoffs for Codex App threads. Private dispatch briefs authorize isolated task worktrees."""

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
from uuid import UUID, uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))
import codex_projects
import operations
from capacity import (available_reviewers, capacity, next_review,
                      review_owner, review_queue, reviewers)


# Only the recipient of the current event can advance a conversation.
NEXT = {
    "assign": ("review", "blocked"),
    "revise": ("review", "blocked"),
    "resume": ("review", "blocked"),
    "ready": ("review", "revise"),
    "review": ("approved", "changes", "blocked"),
    "changes": ("review", "blocked"),
    "blocked": ("revise",),
    "approved": ("revise",),
}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def thread(value):
    require(value, "宿主未提供 CODEX_THREAD_ID，请改为手动交接")
    parsed = UUID(value)
    require(str(parsed) == value and parsed.int, "需要完整的 Codex 对话 UUID")
    return value


def git(directory, *args):
    env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR") if k in os.environ}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1",
               GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    result = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=" + os.devnull, *args],
        cwd=directory, env=env, capture_output=True, timeout=30,
    )
    require(not result.returncode, "Git 校验失败，请核对工作树、目标分支和候选提交")
    return os.fsdecode(result.stdout).removesuffix("\n")


def project(directory):
    require(git(directory, "rev-parse", "--is-inside-work-tree") == "true", "需要 Git 工作树")
    common = Path(git(directory, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    return str(common.resolve(strict=True))


@contextmanager
def registry(root, write):
    # Worktrees of one repository share bindings. Never read routing data from a checkout.
    key = hashlib.sha256(os.fsencode(root)).hexdigest()
    folder = Path.home() / ".local/state/codex-flow" / key
    if not write and not folder.exists():
        yield {}
        return
    if write:
        folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    info = folder.lstat()
    require(not folder.is_symlink() and info.st_uid == os.getuid() and not info.st_mode & 0o077,
            "交接目录须为本用户私有目录")
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        path = folder / "threads.json"
        require(not path.is_symlink(), "拒绝重定向的交接记录")
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        require(not data or data["project"] == root, "项目身份不符")
        yield data
        if write:
            with tempfile.NamedTemporaryFile("w", dir=folder, delete=False, encoding="utf-8") as tmp:
                json.dump(data, tmp, ensure_ascii=False)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
    finally:
        os.close(fd)


def base_commit(ref):
    require(not ref.startswith(("-", "refs/")) and ref != "HEAD", "请指定本地目标分支短名")
    git(".", "check-ref-format", "refs/heads/" + ref)
    return git(".", "rev-parse", "--verify", "refs/heads/" + ref + "^{commit}")


def worktrees():
    return [p.split("\0", 1)[0][len("worktree "):]
            for p in git(".", "worktree", "list", "--porcelain", "-z").split("\0\0")
            if p.startswith("worktree ")]


def group_conversations(root, data, args, output):
    """Best effort, after committing the handoff. Never create a project or move a member."""
    try:
        trees = [Path(p).resolve() for p in worktrees()]

        def matches(row):
            cwd = Path(row["cwd"])
            return (cwd.is_absolute() and any(cwd.resolve().is_relative_to(tree) for tree in trees)
                    and project(cwd) == root)

        with codex_projects.local_projects() as app:
            target = app.project(trees[0])
            if not target:
                return {"status": "no-unique-project"}
            lead = app.place(target, data["lead"], matches)
            if lead not in ("added", "member"):
                return {"status": lead, "role": "lead"}
            if args.command == "start":
                ids = [*reviewers(data), data["deputy"]]
                ids.extend(t["coder"] for t in data["tasks"].values() if not t["closed"])
            elif args.command == "attach":
                ids = [data[args.role]]
            else:
                ids = [output["recipient"]]
            results = [app.place(target, i, matches) for i in dict.fromkeys(ids) if i]
            return {"status": next((r for r in results if r not in ("added", "member")), "grouped"),
                    "projectId": target}
    except codex_projects.UNAVAILABLE:
        return {"status": "unavailable"}


def check_tree(root, tree, target):
    paths = worktrees()
    require(str(tree) in paths[1:] and project(tree) == root, "任务需要同一项目的独立 Git 工作树")
    ref = git(tree, "rev-parse", "--symbolic-full-name", "HEAD")
    require(ref != "refs/heads/" + target, "开发工作树不能直接检出目标分支")
    require(not git(tree, "status", "--porcelain", "-uall"), "任务工作树有未提交改动")
    return ref


def candidate(root, task):
    tree = task["tree"]
    require(check_tree(root, tree, task["target"]) == task["ref"], "任务工作树已切换分支")
    base, head = base_commit(task["target"]), git(tree, "rev-parse", "--verify", "HEAD^{commit}")
    require(head != base, "没有新的候选提交")
    git(tree, "merge-base", "--is-ancestor", base, head)
    return {"base": base, "head": head}


def verify(root, task):
    require(task["candidate"] and task["candidate"] == candidate(root, task),
            "候选已变化或尚未交付，请重新提交并审查")
    return task["candidate"]


def note(value):
    require(0 < len(value.strip()) <= 2000, "请提供 1 至 2000 字的任务摘要或证据引用")
    require(not any(unicodedata.category(ch).startswith("C") and ch != "\n" for ch in value),
            "摘要中含有控制字符")
    return value.strip()


def append(data, task, actor, kind, text):
    target = {"assign": task["coder"], "revise": task["coder"], "changes": task["coder"],
              "review": data["reviewer"]}.get(kind, data["lead"])
    event = {"id": uuid4().hex, "kind": kind, "sender": actor, "recipient": target,
             "delivery": "pending", "at": int(time.time()), "note": note(text), "candidate": task["candidate"]}
    if kind == "review":
        event["recipient"] = (available_reviewers(data) or [data["reviewer"]])[0]
        data["reviewSequence"] = data.get("reviewSequence", 0) + 1
        event["sequence"] = data["reviewSequence"]
    task["events"].append(event)
    result = {k: event[k] for k in ("id", "kind", "recipient", "delivery", "candidate")}
    if kind == "review":
        result["position"] = len(review_queue(data)[1])
        result["nextReview"] = next_review(data, actor)
    return result


def handle(data, root, actor, args):
    cmd = args.command
    if cmd == "start" and not data:
        data.update(project=root, team=uuid4().hex, lead=actor, reviewer=None, deputy=None,
                    creating=[], tasks={})
    if cmd in ("start", "reserve", "release", "attach"):
        require(data and actor == data["lead"], "已有其他 Lead 或尚未由主对话启动")
        if cmd == "reserve":
            require(not data[args.role] and args.role not in data["creating"],
                    "已有对话或创建结果未核实，禁止重复创建")
            data["creating"].append(args.role)
        elif cmd == "release":
            require(args.role in data["creating"] and not data[args.role], "没有待核实的创建请求")
            data["creating"].remove(args.role)
        elif cmd == "attach":
            target = thread(args.thread)
            require(data[args.role] in (None, target), "角色已绑定，禁止覆盖")
            other = "deputy" if args.role == "reviewer" else "reviewer"
            require(target not in (actor, data[other]) and not any(t.get("id") == target for t in data.get("temporary", [])), "常驻角色须使用不同对话")
            require(not any(t["coder"] == target for t in data["tasks"].values())
                    or data[args.role] == target, "任务实施对话不能改绑为常驻角色")
            data[args.role] = target
            if args.role in data["creating"]:
                data["creating"].remove(args.role)
    if cmd in ("status", "start", "reserve", "release", "attach"):
        tasks = {}
        for name, task in data.get("tasks", {}).items():
            if actor in (task["coder"], data["lead"], *reviewers(data)):
                if not task["events"]:
                    if actor == data["lead"]:
                        tasks[name] = {**{k: v for k, v in task.items() if k != "auto"},
                                       "event": None, "verified": False}
                        if task.get("auto"):
                            tasks[name]["schedule"] = task["auto"]["state"]
                    continue
                last = task["events"][-1]
                tasks[name] = {**{k: v for k, v in task.items() if k != "events"},
                               "event": {k: v for k, v in last.items() if k not in ("note", "verification")},
                               "verified": "verification" in last}
        _, waiting = review_queue(data)
        free = available_reviewers(data)
        for position, name in enumerate(waiting, 1):
            if name in tasks:
                tasks[name]["reviewPosition"] = position
                # Pending destinations are provisional until the sender claims the event.
                tasks[name]["event"]["recipient"] = free[0] if position == 1 and free else None
        pool = reviewers(data)
        extra = data.get("temporary", []) if actor == data.get("lead") else []
        stats = capacity(data)
        if actor != data.get("lead"):
            for key in ("running", "pending", "repairs", "dispatch"):
                stats[key] = [name for name in stats[key] if name in tasks]
        return dict(limits=stats, reviewers=pool, temporary=extra, project=root, projectRoot=worktrees()[0], current=actor, lead=data.get("lead"),
                    nextReview=next_review(data, actor),
                    reviewer=data.get("reviewer"), deputy=data.get("deputy"),
                    creating=data.get("creating", []), tasks=tasks)
    require(data, "当前项目尚未绑定")
    lead, reviewer = data["lead"], data["reviewer"]
    tasks = data["tasks"]
    if cmd in ("prepare", "queue", "assign", "history", "close", "unbind"):
        require(actor == lead, "仅当前 Lead 可执行此操作")
        if cmd == "unbind":
            require(all(t["closed"] for t in tasks.values()), "仍有未关闭的任务")
            require(all(s["state"] == "archived" for s in data.get("temporary", [])), "请先归档临时 Reviewer")
            data.clear()
            return {"unbound": True}
        name = args.task
        if cmd == "history":
            require(name in tasks, "任务未登记")
            return {"task": name, **tasks[name]}
        if cmd == "close":
            require(name in tasks and not tasks[name]["closed"], "任务未登记或已关闭")
            require(not tasks[name]["events"] or tasks[name]["events"][-1]["delivery"] != "inflight",
                    "须先核清发送结果")
            tasks[name]["closed"] = int(time.time())
            return {"closed": name, "nextReview": next_review(data, actor)}
        existing = tasks.get(name)
        if cmd == "queue":
            require(existing and not existing["closed"] and not existing["events"]
                    and not existing.get("auto"), "仅可启用尚未安排的待实施任务")
            base_commit(args.target)
            existing["auto"] = dict(target=args.target, brief=note(args.note), state="queued")
            return {"task": name, "scheduled": True}
        require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", name)
                and (not existing or (cmd == "assign" and not existing["closed"] and not existing["events"])),
                "任务号无效或已存在，请先核对原任务和对话")
        if cmd == "prepare":
            tasks[name] = dict(title=note(args.title or name)[:120], created=int(time.time()),
                               coder=None, tree=None, ref="", target="", candidate=None, closed=False, events=[])
            if getattr(args, "target", None) or getattr(args, "note", None) is not None:
                require(getattr(args, "target", None) and getattr(args, "note", None), "自动派发须同时指定 --target 和 --note")
                base_commit(args.target)
                tasks[name]["auto"] = dict(target=args.target, brief=note(args.note), state="queued")
            return {"task": name, "title": tasks[name]["title"], "awaitingCoder": True}
        require(not existing or not existing.get("auto") or getattr(args, "scheduled", False),
                "此任务由看板自动派发，请勿重复指派")
        require(reviewer, "请先绑定独立 Reviewer")
        slots = capacity(data)
        require(len(slots["running"])+len(slots["repairs"]) < slots["limit"], "实施已满，请保留任务在栈中")
        require(not slots["pending"] or name in slots["dispatch"], "请先派发栈中等待的任务")
        if args.deputy:
            require(data["deputy"], "尚未绑定副手")
            coder = data["deputy"]
        else:
            coder = thread(args.coder)
            require(coder != data["deputy"], "副手仅按需参与，请明确指定 --deputy")
            require(not any(t["coder"] == coder for t in tasks.values()), "请为新任务创建独立实施对话")
        tree = str(Path(args.tree).resolve(strict=True))
        require(coder not in (lead, *reviewers(data, history=True)), "开发、审查和 Lead 需要独立对话")
        require(not any(not t["closed"] and (t["coder"] == coder or t["tree"] == tree)
                        for t in tasks.values()), "开发对话或工作树正被占用")
        base_commit(args.target)
        ref = check_tree(root, tree, args.target)
        # A private task brief must never become a title on the browser board.
        title = note(args.title or (existing or {}).get("title") or name)[:120]
        tasks[name] = dict(title=title, coder=coder, tree=tree, ref=ref, target=args.target, closed=False,
                           candidate=None, events=[])
        identity = Path(tree).stat()
        tasks[name]["treeIdentity"] = [identity.st_dev, identity.st_ino]
        if not args.deputy:
            # A prepared task may be assigned after a later one. Keep existing board numbers stable.
            tasks[name]["developer"] = len({t["coder"] for t in tasks.values()
                                            if t["coder"] and t["coder"] != data["deputy"]})
        if existing:
            tasks[name]["created"] = existing["created"]
        return append(data, tasks[name], actor, "assign", args.note)

    for name, task in tasks.items():
        if any(e["id"] == args.event for e in task["events"]):
            break
    else:
        raise ValueError("本项目没有该事件")
    require(not task["closed"], "任务已关闭")
    event = task["events"][-1]
    if cmd == "sent" and event["id"] != args.event:
        # A fast recipient can answer before the sender records transport success.
        require(any(e["id"] == args.event and e["sender"] == actor and e["delivery"] == "received"
                    for e in task["events"]), "无法确认历史事件")
        return {"delivery": "received"}
    require(event["id"] == args.event, "过期事件，拒绝重放")
    state = event["delivery"]
    if cmd == "resume":
        # Record work requested directly in the dedicated implementation thread.
        # No outbound prompt or synthetic Lead-to-coder delivery is involved.
        coder = task["coder"]
        blocked = (event["kind"] == "blocked" and event["sender"] == coder and event["recipient"] == lead)
        stopped = event["kind"] == "resume" and event.get("stopped")
        changed = event["kind"] == "approved" and actor == lead and getattr(args, "observed", False)
        observing = actor == lead and blocked and getattr(args, "observed", False)
        require(actor in (lead, coder) and operations.dedicated(data, task)
                and (state == "received" or observing) and not task.get("merged")
                and (blocked or stopped or changed) and not event.get("activity"),
                "需要已送达的阻塞或已暂停的原实施任务")
        slots = capacity(data)
        require(len(slots["running"]) + len(slots["repairs"]) < slots["limit"],
                "没有空闲实施名额，保留原阻塞记录")
        tree = Path(task["tree"])
        require(tree.resolve(strict=True) == tree and str(tree) in worktrees()[1:]
                and project(tree) == root and git(tree, "symbolic-ref", "HEAD") == task["ref"]
                and task.get("treeIdentity") == [tree.stat().st_dev, tree.stat().st_ino],
                "原实施工作树或分支已变化")
        if changed:
            require(git(tree, "rev-parse", "HEAD") != task["candidate"]["head"]
                    or git(tree, "status", "--porcelain", "-uall"), "已审版本未变化")
        resumed = dict(id=uuid4().hex, kind="resume", sender=actor, recipient=coder,
                       delivery="received", at=int(time.time()), candidate=None,
                       note=note(args.note), phase=args.phase)
        if state != "received":
            # Preserve the outstanding result and its claim until Lead receives it.
            event["activity"] = resumed
        else:
            task["candidate"] = None
            task["events"].append(resumed)
        return {"task": name, "event": resumed, "limits": capacity(data)}
    if cmd == "check":
        require(actor in (lead, *reviewers(data), task["coder"]), "当前对话未参与该任务")
        return verify(root, task)
    if cmd == "begin":
        require(actor == task["coder"] and event.get("waiting"), "没有等待实施的返修")
        slots = capacity(data)
        require(slots["repairs"][0] == name and len(slots["running"]) < slots["limit"], "返修仍在等待实施名额")
        del event["waiting"]
        event["updated"] = int(time.time())
        return {"task": name, "started": True}
    if cmd == "verified":
        require(actor == lead and state == "received" and event["kind"] == "approved",
                "仅 Lead 可记录已收件且通过审查的验证结果")
        verify(root, task)
        require("verification" not in event, "已记录验证结果")
        event["verification"] = {"at": int(time.time()), "summary": note(args.note)}
        if args.allow_local_merge:
            event["verification"]["localMerge"] = True
        return event["verification"]
    if cmd in ("claim", "sent", "unsent", "withdraw"):
        require(actor == event["sender"], "仅发送方可操作投递")
        if cmd == "withdraw":
            require(state == "pending" and len(task["events"]) > 1,
                    "只能撤回尚未发送的回复")
            slots = capacity(data)
            task["events"].pop()
            previous = task["events"][-1]
            task["candidate"] = previous["candidate"]
            result = {"restored": previous["id"]}
            if actor == task["coder"] and (slots["repairs"] or len(slots["running"]) >= slots["limit"]):
                previous["waiting"] = time.time_ns()
                result["waiting"] = True
            result["nextReview"] = next_review(data, actor)
            return result
        if cmd == "claim":
            require(state == "pending", "已领取或已发送，请核对目标对话")
            if event["kind"] == "review":
                next_item = next_review(data, actor)
                require(next_item and next_item["event"] == event["id"],
                        "Reviewer 正忙或尚未轮到此任务，请按 status 的 nextReview 送审")
                event["recipient"] = available_reviewers(data)[0]
            if event["kind"] in ("ready", "review", "approved", "changes"):
                verify(root, task)
            event["delivery"] = "inflight"
            event["updated"] = int(time.time())
            return {"threadId": event["recipient"],
                    "prompt": f"$codex-flow receive {event['id']}"}
        if cmd == "sent" and state in ("received", "sent"):
            return {"delivery": state}
        require(state == "inflight", "没有待核对的发送")
        event["delivery"] = "sent" if cmd == "sent" else "pending"
        event["updated"] = int(time.time())
        result = {"delivery": event["delivery"]}
        if cmd == "sent" and actor in reviewers(data):
            result["nextReview"] = next_review(data, actor)
        return result

    restart = (cmd == "post" and actor == lead and event["kind"] == "resume" and event.get("stopped"))
    if cmd != "take-review" and not restart:
        require(actor == event["recipient"], "当前对话不是指定收件人")
    if cmd in ("receive", "show", "take-review"):
        if cmd == "take-review":
            # A Reviewer can pick up the exact pinned request at the head of the queue.
            # The same registry lock serializes this with a developer sending the same request.
            require(actor in available_reviewers(data) and event["kind"] == "review" and state == "pending",
                    "只有 Reviewer 可领取尚未发送的送审请求")
            require(next_review(data, actor) == {"task": name, "event": event["id"]},
                    "尚未轮到此任务或 Reviewer 正忙")
            verify(root, task)
            event.update(recipient=actor, delivery="received", updated=int(time.time()), pulled=True)
        elif cmd == "receive":
            if state == "received":
                return {"duplicate": True, "event": event["id"]}
            require(state in ("inflight", "sent"), "事件尚未投递")
            if event["kind"] == "review":
                # Older teams may already have multiple requests in transit.
                occupied, _ = review_queue(data)
                occupied = [i for i in occupied if review_owner(tasks[i]["events"][-1]) == actor]
                require(all(other == name or
                            (tasks[other]["events"][-1]["kind"] == "review" and
                             tasks[other]["events"][-1]["delivery"] in ("inflight", "sent"))
                            for other in occupied), "Reviewer 尚有审查未完成")
                require(occupied[0] == name, "请先接收更早送达的审查请求")
            if actor == task["coder"] and event["kind"] in ("changes", "revise"):
                slots = capacity(data)
                if slots["repairs"] or len(slots["running"]) >= slots["limit"]:
                    event["waiting"] = time.time_ns()
            event["delivery"] = "received"
            event["updated"] = int(time.time())
        else:
            require(state == "received", "请先接收事件")
        result = {"task": name, "tree": task["tree"], "ref": task["ref"], "target": task["target"],
                  "brief": task["events"][0]["note"], "event": event}
        if actor == lead:
            result["nextReview"] = next_review(data, actor)
        return result
    require(cmd == "post" and state == "received", "请先接收事件")
    require(not event.get("waiting"), "请先领取返修实施名额")
    require(not event.get("activity"), "原实施对话已在处理补充意见，请等待看板同步")
    require(not task.get("merged"), "已合并的任务不能再次返修")
    # Old clients still post ready. Normalize it before creating any new event.
    kind = "review" if args.kind == "ready" and actor == task["coder"] else args.kind
    legacy_return = event["kind"] == "changes" and actor == lead
    allowed = ("revise",) if legacy_return or restart else NEXT[event["kind"]]
    require(kind in allowed, "不允许的交接顺序")
    if not restart and event["kind"] == "resume" and event["phase"] == "design":
        require(kind == "blocked", "方案修改完成后须先提交用户审定")
    if kind == "review" and actor == task["coder"]:
        pinned = candidate(root, task)
        if event["kind"] == "changes":
            require(pinned["head"] != event["candidate"]["head"], "返修后须提交新的候选版本")
        task["candidate"] = pinned
    elif kind in ("review", "approved", "changes"):
        # The review case here is a legacy ready event already addressed to Lead.
        verify(root, task)
    elif kind == "revise":
        task["candidate"] = None
    return append(data, task, actor, kind, args.note)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status")
    commands.add_parser("start")
    recovery = commands.add_parser("reconcile")
    recovery.add_argument("number", type=int)
    resolution = recovery.add_mutually_exclusive_group(required=True)
    resolution.add_argument("--thread")
    resolution.add_argument("--confirmed-not-created", action="store_true")
    control = commands.add_parser("control")
    control.add_argument("action", choices=("limit", "add", "remove", "retire", "open", "merge", "finish", "cleanup", "archive", "delete"))
    control.add_argument("--value", type=int)
    control.add_argument("--task")
    control.add_argument("--head")
    control.add_argument("--confirm", help="永久删除对话时再次输入任务编号")
    for name in ("reserve", "release", "attach"):
        action = commands.add_parser(name)
        action.add_argument("role", choices=("deputy", "reviewer"))
        if name == "release":
            action.add_argument("--confirmed-not-created", action="store_true", required=True)
        if name == "attach":
            action.add_argument("thread")
    commands.add_parser("unbind")
    commands.add_parser("close").add_argument("task")
    commands.add_parser("history").add_argument("task")
    prepare = commands.add_parser("prepare")
    prepare.add_argument("task")
    prepare.add_argument("--title")
    prepare.add_argument("--target")
    prepare.add_argument("--note")
    queue = commands.add_parser("queue", help="授权看板自动派发已登记的任务")
    queue.add_argument("task")
    queue.add_argument("--target", required=True)
    queue.add_argument("--note", required=True)
    assign = commands.add_parser("assign")
    assign.add_argument("task")
    assignee = assign.add_mutually_exclusive_group(required=True)
    assignee.add_argument("--coder")
    assignee.add_argument("--deputy", action="store_true")
    assign.add_argument("--title")
    for flag in ("tree", "target", "note"):
        assign.add_argument("--" + flag, required=True)
    resume = commands.add_parser("resume", help="登记用户在原实施对话中直接要求的续办")
    resume.add_argument("event")
    resume.add_argument("--note", required=True)
    resume.add_argument("--phase", choices=("implementation", "design"), required=True)
    for name in ("begin", "claim", "sent", "unsent", "withdraw", "receive", "take-review", "check", "show", "post", "verified"):
        action = commands.add_parser(name)
        action.add_argument("event")
        if name == "post":
            action.add_argument("kind", choices=sorted({"ready"}.union(*NEXT.values())))
        if name == "verified":
            action.add_argument("--allow-local-merge", action="store_true")
        if name in ("post", "verified"):
            action.add_argument("--note", required=True)
    args = parser.parse_args()
    actor = thread(os.environ.get("CODEX_THREAD_ID"))
    root = project(".")
    with registry(root, args.command not in ("status", "check", "show", "history")) as data:
        if args.command == "reconcile":
            output = operations.reconcile(data, Path(worktrees()[0]).resolve(), actor, args, sys.modules[__name__])
        elif args.command == "control":
            output = {"message": operations.apply(sys.modules[__name__], root, data, actor, vars(args)),
                      "limits": capacity(data), "pool": operations.pool(data)}
        else:
            output = handle(data, root, actor, args)
            if args.command in ("sent", "receive", "close", "unsent") and any(
                    s["state"] == "draining" for s in data.get("temporary", [])):
                operations.retire(data, Path(worktrees()[0]).resolve())
    if args.command in ("start", "attach", "assign"):
        output["appProject"] = group_conversations(root, data, args, output)
    print(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except codex_projects.UNAVAILABLE as exc:
        sys.exit(str(exc))
