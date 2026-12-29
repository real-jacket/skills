#!/usr/bin/env python3
"""Dispatch explicitly queued work from the managed local board, even with Lead idle."""

from argparse import Namespace
from contextlib import contextmanager
from pathlib import Path
import threading
import time
from uuid import uuid4

import activity
import codex_projects
import flow
import operations


def next_job(data):
    slots = flow.capacity(data)
    # Delivery can resume after a disconnect without allocating a second slot.
    for name, task in data["tasks"].items():
        if task["closed"] or not task.get("scheduled") or not task["events"]:
            continue
        event = task["events"][-1]
        if event["kind"] == "assign" and event["delivery"] == "pending":
            return name, "deliver"
    if data.get("reviewer"):
        for name in slots["dispatch"]:
            state = data["tasks"][name].get("auto", {}).get("state")
            if state in ("queued", "ready"):
                return name, state
    return None


def next_result(data):
    """Only wake the original sender. The normal claim is still the only send lock."""
    pending = []
    for name, task in data["tasks"].items():
        if task["closed"] or not task["events"]:
            continue
        event = task["events"][-1]
        if (event["recipient"] != data["lead"] or event["delivery"] != "pending"
                or event["kind"] not in ("approved", "blocked")):
            continue
        sender = event["sender"]
        if sender not in flow.reviewers(data) and not (
                event["kind"] == "blocked" and sender == task["coder"]):
            continue
        pending.append((event["at"], name, event["id"], sender))
    if not pending:
        return None
    _, name, key, sender = min(pending)
    event = data["tasks"][name]["events"][-1]
    if event.get("wakeAfter", 0) > time.time():
        return None
    return name, key, sender


class Scheduler:
    def __init__(self, root, actor, team, desktop):
        self.root, self.actor, self.team, self.desktop = root, actor, team, desktop
        self.main = Path(flow.worktrees()[0]).resolve()
        self.problem = None
        self.observer = activity.Observer(self)

    @contextmanager
    def registry(self, write=False):
        with flow.registry(self.root, write) as data:
            flow.require(data and data["team"] == self.team and data["lead"] == self.actor,
                         "看板团队已变化")
            yield data

    def handle(self, data, command, **kwargs):
        return flow.handle(data, self.root, self.actor, Namespace(command=command, **kwargs))

    def create(self, name):
        # Preflight outside the registry lock. Persist the reservation before Git or App writes.
        with self.registry() as data:
            snapshot = data
        with codex_projects.local_projects(timeout=20) as app:
            project = operations.project_id(app, snapshot, self.main)
            with self.registry(True) as data:
                if next_job(data) != (name, "queued") or not self.desktop.connected():
                    return
                task = data["tasks"][name]
                spec = task["auto"]
                base = flow.base_commit(spec["target"])
                token = uuid4().hex[:12]
                tree = Path.home() / ".codex" / "worktrees" / token / self.main.name
                branch = f"codex/{name.lower()}-{token}"
                title = f'{self.main.name} · {name} · {task["title"]}'
                spec.update(state="creating", tree=str(tree), branch=branch, base=base)
            # An interrupted or ambiguous creation stays reserved for explicit reconciliation.
            tree.parent.mkdir(parents=True, exist_ok=False, mode=0o700)
            flow.git(self.main, "worktree", "add", "-qb", branch, str(tree), base)
            with self.registry() as data:
                if data["tasks"][name]["closed"]:
                    return
            row = app.call("thread/start", cwd=str(tree), projectId=project, ephemeral=False)["thread"]
            key = flow.thread(row["id"])
            with self.registry(True) as data:
                data["tasks"][name]["auto"]["thread"] = key
            flow.require(row["projectId"] == project and Path(row["cwd"]).resolve() == tree
                         and not row["ephemeral"], "实施对话项目不符")
            app.call("thread/name/set", threadId=key, name=title)
            operations.validate_thread(app, dict(id=key, name=title), project, tree)
        with self.registry(True) as data:
            task = data["tasks"][name]
            if not task["closed"]:
                task["auto"].update(state="ready")

    def assign(self, name):
        with self.registry(True) as data:
            if next_job(data) != (name, "ready") or not self.desktop.connected():
                return
            spec = data["tasks"][name]["auto"]
            tree = spec["tree"]
            flow.require(flow.git(tree, "rev-parse", "HEAD") == spec["base"] == flow.base_commit(spec["target"])
                         and flow.git(tree, "symbolic-ref", "HEAD") == "refs/heads/" + spec["branch"],
                         "派发前分支或基线已变化")
            self.handle(data, "assign", task=name, coder=spec["thread"], tree=tree, scheduled=True,
                        target=spec["target"], title=None, deputy=False, note=spec["brief"])
            data["tasks"][name]["scheduled"] = True

    def deliver(self, name):
        with self.registry() as data:
            if next_job(data) != (name, "deliver"):
                return
            task = data["tasks"][name]
            key, tree, event = task["coder"], task["tree"], task["events"][0]["id"]
        with codex_projects.local_projects(timeout=10) as app:
            project = operations.project_id(app, data, self.main)
            # The account listing omits new, empty threads until their first turn.
            row = app.call("thread/read", threadId=key, includeTurns=False)["thread"]
            flow.require(row["id"] == key and not operations.listed_thread(app, key, True)
                         and row["projectId"] == project and Path(row["cwd"]).resolve() == Path(tree)
                         and not row["ephemeral"], "无法核实实施对话")
        with self.registry(True) as data:
            if next_job(data) != (name, "deliver") or not self.desktop.connected():
                return
            task = data["tasks"][name]
            flow.require(flow.check_tree(self.root, tree, task["target"]) == task["ref"]
                         and flow.git(tree, "rev-parse", "HEAD") == flow.base_commit(task["target"]),
                         "实施工作树已变化")
            claim = self.handle(data, "claim", event=event)
            flow.require(claim["threadId"] == key, "实施对话已变更")
        # Never keep the registry locked across a message. A fast recipient may already reply.
        operations.open_tab(key)
        reply = self.desktop.dispatch(key, tree, event)
        if reply in ("ok", "busy", "expired", "offline"):
            with self.registry(True) as data:
                self.handle(data, "sent" if reply == "ok" else "unsent", event=event)
        self.problem = None if reply == "ok" else "delivery"

    def retry_result(self):
        # A probe is read-only. Never sit in a Lead turn waiting for that turn to finish.
        with self.registry() as data:
            head = next_result(data)
        if not head:
            return
        name, event, sender = head
        latest = data["tasks"][name]["events"][-1]
        availability = self.desktop.availability(self.actor, str(self.main))
        # A host job may pause with its owning turn. Arm one bounded sender-side
        # wait for an older result while the Lead channel is still responsive.
        watch = (availability == "active" and not latest.get("watchRequested")
                 and time.time() - latest["at"] >= 60)
        if availability != "idle" and not watch:
            if availability not in ("active", "busy"):
                self.problem = "probe"
            return
        with codex_projects.local_projects(timeout=10) as app:
            project = operations.project_id(app, data, self.main)
            row = operations.listed_thread(app, sender, False)
            allowed = {self.main, Path(data["tasks"][name]["tree"]).resolve()}
            flow.require(row and row["projectId"] == project and not row.get("ephemeral")
                         and Path(row["cwd"]).resolve() in allowed and flow.project(row["cwd"]) == self.root,
                         "结果发送方项目不符")
        with self.registry(True) as data:
            if next_result(data) != head or not self.desktop.connected():
                return
            # Throttle wake notifications across boards and restarts. This is never a delivery receipt.
            until = int(time.time()) + 90
            latest = data["tasks"][name]["events"][-1]
            if watch and latest.get("watchRequested"):
                return
            latest["wakeAfter"] = until
            if watch:
                latest["watchRequested"] = True
        reply = self.desktop.retry(sender, row["cwd"], self.actor, str(self.main), event, watch=watch)
        if reply in ("busy", "expired", "offline"):
            with self.registry(True) as data:
                latest = data["tasks"][name]["events"][-1]
                if latest["id"] == event and latest.get("wakeAfter") == until:
                    latest.pop("wakeAfter", None)
                    if watch:
                        latest.pop("watchRequested", None)
        elif reply != "ok":
            self.problem = "delivery"

    def tick(self):
        if not self.desktop.connected():
            return
        with self.registry() as data:
            job = next_job(data)
        self.problem = None
        try:
            if job:
                name, state = job
                if state == "queued":
                    self.create(name)
                if state != "deliver":
                    self.assign(name)
                self.deliver(name)
        finally:
            # A busy assignment or a failed preflight must not starve unrelated results.
            if self.desktop.connected():
                self.retry_result()

    def run(self, stop):
        while not stop.is_set():
            try:
                self.tick()
            except codex_projects.UNAVAILABLE:
                self.problem = "check"
            stop.wait(6 if self.problem else 2)

    @contextmanager
    def active(self):
        stop = threading.Event()
        worker = threading.Thread(target=self.run, args=(stop,), daemon=True)
        observer = threading.Thread(target=self.observer.run, args=(stop,), daemon=True)
        worker.start()
        observer.start()
        try:
            yield
        finally:
            stop.set()
            worker.join(timeout=30)
            observer.join(timeout=12)
