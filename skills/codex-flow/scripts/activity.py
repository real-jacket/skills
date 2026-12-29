#!/usr/bin/env python3
"""Observe direct follow-ups without sending prompts or storing conversation text."""

from pathlib import Path
import re
import time

import codex_projects
import flow
import operations


# A positive work request is required. A busy thread, a retry or a question alone
# must never invalidate a handoff. No prompt is executed or copied into the registry.
WORK = re.compile(
    r"继续|再做|重做|修改|改成|改为|改下|改一下|改掉|调整|补上|补充|补齐|补回|新增|添加|"
    r"优化|完善|修复|修一下|解决|实现|重新设计|开始开发|开始实施|按.+?做|换成|移除|增加|改回|补全|重构|返修|"
    r"\b(?:continue|resume|implement|fix|update|add|redesign|change|refactor|revise|improve)\b", re.I)
QUESTION = re.compile(
    r"暂不|不要|先别|不用|只读|只问|仅询问|只看|只需解释|不改|无需|为什么|进度如何|怎么样了|"
    r"是否|怎么改|如何|了吗|了没|进展|到哪[一里步]|什么情况|先暂停|停止|[吗呢？?]\s*$|"
    r"\b(?:status|why|how|did you|have you|do not|don't|read.only|explain)\b", re.I)
DESIGN = re.compile(r"建议稿|设计稿|方案|原型|审定|审稿|\b(?:proposal|mockup|prototype)\b", re.I)


def requested(turn):
    items = turn.get("items") or []
    if not items or items[0]["type"] != "userMessage":
        return False
    message = " ".join(c["text"] for c in items[0]["content"] if c["type"] == "text")
    message = message.split("## My request:")[-1].strip()
    message = re.sub(r"\[[$@][^]]+\]\([^)]+\)", "", message).strip()
    return bool(not message.startswith(("$codex-flow", "<codex_delegation", "<send_user_message_"))
                and WORK.search(message) and not QUESTION.search(message))


def eligible(data, task):
    if (task["closed"] or task.get("merged") or not task["events"]
            or not operations.dedicated(data, task)):
        return False
    e = task["events"][-1]
    if e.get("waiting"):
        return False
    if e["kind"] == "blocked":
        return e["sender"] == task["coder"] and e["recipient"] == data["lead"]
    return e["delivery"] == "received" and (e["kind"] == "resume" or
            (e["kind"] == "approved" and e["recipient"] == data["lead"]
             and e["sender"] in flow.reviewers(data, history=True)))


def latest(app, key):
    # Summary view includes the initial item even after hundreds of tool calls.
    page = app.call("thread/turns/list", threadId=key, limit=1, sortDirection="desc")
    return (page["data"] or [None])[0], page.get("itemsRevision")


class Observer:
    def __init__(self, scheduler):
        self.worker = scheduler
        self.samples = {}
        self.problem = False

    def scan(self):
        with self.worker.registry() as data:
            tasks = {k: t for k, t in data["tasks"].items() if eligible(data, t)}
        self.samples = {k: v for k, v in self.samples.items() if k in tasks}
        failed = False
        if tasks:
            with codex_projects.local_projects(timeout=10) as app:
                project = operations.project_id(app, data, self.worker.main)
                for name, task in tasks.items():
                    try:
                        self.observe(app, project, name, task)
                    except codex_projects.UNAVAILABLE:
                        failed = True
        self.problem = failed

    def observe(self, app, project, name, task):
        key = flow.thread(task["coder"])
        row = operations.listed_thread(app, key, False)
        allowed = {self.worker.main, Path(task["tree"])}
        flow.require(row and row["projectId"] == project and not row.get("ephemeral")
                     and Path(row["cwd"]).resolve() in allowed, "实施对话项目不符")
        turn, revision = latest(app, key)
        if not turn:
            return
        last = task["events"][-1]
        event = last.get("activity", last)
        promote = event is not last and last["delivery"] == "received"
        previous = event.get("observedTurn")
        running = event["kind"] == "resume" and not event.get("stopped")
        turn_id = flow.thread(turn["id"])
        started = turn["startedAt"]
        if type(started) is not int or started > time.time() + 2:
            return
        anchor = task["events"][-2] if running and not previous else event
        after = anchor.get("stopped", anchor["at"])
        tracking = running and previous == turn_id
        attach = running and not previous and after < started <= event["at"]
        # Distinct user turns can start in the same second as a recorded pause.
        newer = started > after or (started == after and anchor.get("stopped") and previous != turn_id)
        direct = bool(newer and requested(turn))
        finished = turn.get("completedAt") is not None or turn["status"] in ("completed", "failed")
        if running and not previous and not (attach and direct):
            return
        if not running and (finished or not direct or previous == turn_id):
            return
        if running and previous and not tracking and started <= after:
            return
        if not finished:
            # A separate App Server reports desktop-owned live turns as interrupted.
            # Require a live desktop check or independent progress in the same turn.
            before = self.samples.get(name)
            self.samples[name] = (turn_id, revision)
            progress = bool(revision and before and before[0] == turn_id and before[1]
                            and revision != before[1] and time.time() - row.get("updatedAt", 0) < 60)
            if turn["status"] != "inProgress":
                if turn["status"] != "interrupted":
                    return
                if tracking and progress and not promote:
                    return
                status = "offline"
                if self.worker.desktop.connected():
                    status = self.worker.desktop.availability(key, row["cwd"])
                    fresh, _ = latest(app, key)
                    if not fresh or fresh["id"] != turn_id or fresh.get("completedAt") is not None:
                        return
                if status == "idle" and running and previous:
                    finished = True
                elif status != "active" and not (status == "offline" and progress):
                    return
        if tracking and not finished and not promote:
            return
        if not running and event["kind"] == "approved":
            tree = task["tree"]
            if (flow.git(tree, "rev-parse", "HEAD") == task["candidate"]["head"]
                    and not flow.git(tree, "status", "--porcelain", "-uall")):
                return
        ended = finished or (running and not tracking and not direct)
        stopped = (turn.get("completedAt") or int(time.time())) if ended else None
        self.record(name, task, turn_id, running, stopped)

    def record(self, name, task, turn_id, running, stopped):
        # Compare again under the team lock. A real handoff or another board wins.
        with self.worker.registry(True) as data:
            current = data["tasks"][name]
            if current != task or not eligible(data, current):
                return
            event = current["events"][-1]
            if running:
                if "activity" in event:
                    if event["delivery"] == "received":
                        event = event.pop("activity")
                        current["events"].append(event)
                        current["candidate"] = None
                    elif stopped:
                        del event["activity"]
                        return
                    else:
                        event = event["activity"]
                if stopped:
                    event["stopped"] = max(event["at"], stopped)
                else:
                    event["observedTurn"] = turn_id
                return
            slots = flow.capacity(data)
            if len(slots["running"]) + len(slots["repairs"]) >= slots["limit"]:
                return
            design = event["kind"] == "blocked" and (
                DESIGN.search(event["note"]) or current["events"][-2].get("phase") == "design")
            phase = event.get("phase") or ("design" if design else "implementation")
            result = self.worker.handle(data, "resume", event=event["id"], phase=phase, observed=True,
                                        note="看板识别到原实施对话正在处理用户追加的修改要求。")
            result["event"]["observedTurn"] = turn_id

    def run(self, stop):
        while not stop.is_set():
            try:
                self.scan()
            except codex_projects.UNAVAILABLE:
                self.problem = True
            stop.wait(10 if self.problem else 5)
