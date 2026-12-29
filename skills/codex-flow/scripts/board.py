#!/usr/bin/env python3
"""Serve a single local Codex Flow board. Read-only by default, with optional Lead controls."""

import argparse
from contextlib import nullcontext
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
import os
from pathlib import Path
import secrets
import threading
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import flow
import operations
import scheduler


def snapshot(root, actor, project_name, team):
    with flow.registry(root, False) as data:
        flow.require(data and actor == data["lead"] and data["team"] == team,
                     "团队身份已变化，请从 Lead 对话重新打开")
        roles = {key: bool(data[key]) for key in ("lead", "deputy", "reviewer")}
        # Project thread identities to role names. Never expose routing IDs to the tab.
        names = {data[key]: key for key in roles if roles[key]}
        numbers = {data["reviewer"]: 1} if roles["reviewer"] else {}
        numbers.update({s["id"]: s["number"] for s in data.get("temporary", []) if s.get("id")})
        names.update({key: "reviewer" for key in numbers})
        _, waiting = flow.review_queue(data)
        positions = {name: i for i, name in enumerate(waiting, 1)}
        tasks = []
        developers = {}
        for name, task in data["tasks"].items():
            events = []
            if "created" in task:
                events.append(dict(at=task["created"], kind="created", delivery="received", candidate=None))
            coder = task["coder"]
            deputy = bool(coder and coder == data["deputy"])
            developer = 0 if deputy else task.get("developer")
            if coder and developer is None:  # Legacy tasks were numbered in insertion order.
                developer = developers.setdefault(coder, len(developers) + 1)
            for item in task["events"]:
                event = {k: item[k] for k in ("at", "kind", "delivery", "candidate")}
                event.update(source=names.get(item["sender"], "coder"),
                             destination=names.get(item["recipient"], "coder"),
                             updated=item.get("updated", item["at"]))
                if item["kind"] == "resume":
                    event.pop("source")
                    event["phase"] = item["phase"]
                    if item.get("observedTurn"):
                        event["observed"] = True
                elif "reviewer" in (event["source"], event["destination"]) and not (
                        item["kind"] == "review" and item["delivery"] == "pending"):
                    event["reviewer"] = numbers[flow.review_owner(item)]
                if item["delivery"] == "pending" and item.get("wakeAfter", 0) > time.time():
                    event["retrying"] = True
                if item.get("waiting"):
                    event["waiting"] = True
                if item["kind"] != "assign":
                    event["note"] = excerpt(item["note"])
                events.append(event)
                if item.get("activity"):
                    active = item["activity"]
                    events.append(dict(at=active["at"], kind="resume", delivery="received",
                                       observed=True, destination="coder", candidate=None,
                                       phase=active["phase"], note=active["note"]))
                if item.get("stopped"):
                    events.append(dict(at=item["stopped"], kind="pause", delivery="received",
                                       phase=item["phase"], candidate=None, destination="coder",
                                       note="本轮对话已结束，尚未提交新的交接结果。"))
                if item.get("verification"):
                    proof = item["verification"]
                    events.append(dict(at=proof["at"], kind="verified", delivery="received",
                                       candidate=item["candidate"], note=excerpt(proof["summary"])))
            if task["closed"]:
                events.append(dict(at=task["closed"], kind="closed", delivery="received",
                                   candidate=task["candidate"]))
            proof = task["events"][-1].get("verification", {}) if task["events"] else {}
            tasks.append(dict(id=name, schedule=task.get("auto", {}).get("state")
                              or ("assigned" if task.get("scheduled") else None), localMerge=bool(proof.get("localMerge")),
                              merged=task.get("merged"), cleaned=task.get("cleaned"), title=task["title"], target=task["target"],
                              dedicated=bool(task["closed"] and operations.dedicated(data, task)),
                              archived=task.get("archived"), deleted=task.get("deleted"),
                              reviewPosition=positions.get(name),
                              ref=task["ref"].removeprefix("refs/heads/"),
                              developer=developer, deputy=deputy, events=events))
        return dict(project=project_name, roles=roles, tasks=tasks, limits=flow.capacity(data),
                    pool=operations.pool(data), revision=operations.revision(data))


def excerpt(text):
    return text if len(text) <= 400 else text[:399] + "…"


def reader(root, actor, project_name):
    with flow.registry(root, False) as data:
        flow.require(data and actor == data["lead"], "仅当前项目的 Lead 可打开看板")
        team = data["team"]
    # Never reuse a previously shared URL for a new team, even with the same Lead.
    return lambda: snapshot(root, actor, project_name, team)


class DesktopArchive:
    """Private Lead PTY channel. A page can only select a task, never supply a thread ID."""

    def __init__(self, source, sink):
        self.sink = sink
        self.channel = threading.Lock()
        self.seen = None
        self.pending = self.reply = None
        self.condition = threading.Condition()
        threading.Thread(target=self._receive, args=(source,), daemon=True).start()

    def _receive(self, source):
        for line in source:
            with self.condition:
                if line.strip() == "ping":
                    self.seen = time.monotonic()
                    self.condition.notify_all()
                    continue
                try:
                    response = json.loads(line)
                except ValueError:
                    continue
                if self.pending and isinstance(response, dict) and response.get("id") == self.pending:
                    self.reply = response.get("status")
                    self.condition.notify()

    def connected(self):
        return self.seen is not None and time.monotonic() - self.seen < 10

    def available(self):
        # A sleeping Mac or a brief host interruption can leave a stale heartbeat.
        with self.condition:
            return self.condition.wait_for(self.connected, timeout=6)

    def __call__(self, name, row):
        return self._request("FLOW_ARCHIVE", task=name, threadId=row["id"], cwd=row["cwd"])

    def dispatch(self, key, tree, event):
        return self._request("FLOW_DISPATCH", threadId=key, cwd=tree, event=event)

    def availability(self, key, cwd):
        return self._request("FLOW_IDLE", threadId=key, cwd=cwd)

    def retry(self, key, cwd, lead, root, event, *, watch=False):
        return self._request("FLOW_RETRY", threadId=key, cwd=cwd, lead=lead, root=root,
                             event=event, watch=watch)

    def _request(self, kind, **fields):
        # Condition.wait releases the condition lock. Serialize archive and assignment requests.
        with self.channel, self.condition:
            if not self.connected():
                return "offline"
            self.pending = secrets.token_hex(16)
            self.reply = None
            try:
                request = dict(id=self.pending, **fields,
                               expires=int(time.time() * 1000) + 10000)
                print(kind + " " + json.dumps(request), file=self.sink, flush=True)
                self.condition.wait_for(lambda: self.reply is not None, timeout=12)
                return self.reply
            finally:
                self.pending = None


def controller(root, actor, desktop=None):
    with flow.registry(root, False) as data:
        flow.require(data and actor == data["lead"], "需要当前 Lead")
        team = data["team"]

    def execute(request):
        with flow.registry(root, True) as data:
            flow.require(data and data["lead"] == actor and data["team"] == team, "团队已变化")
            flow.require(request.get("revision") == operations.revision(data), "进度已变化，请刷新后重新确认")
            return operations.apply(flow, root, data, actor, request,
                                    desktop=desktop)
    return execute


class Board(BaseHTTPRequestHandler):
    timeout = 5

    def log_message(self, *args):
        pass  # URLs are private.

    def do_POST(self):
        app = self.server
        if (not app.execute or self.path != app.prefix + "control" or
                self.headers.get("Host") != app.address or
                self.headers.get("Origin") != "http://" + app.address or
                self.headers.get("Content-Type") != "application/json" or
                self.headers.get("X-Flow-Control") != app.token or
                self.headers.get("Transfer-Encoding")):
            self.send_error(403)
            return
        try:
            length = int(self.headers["Content-Length"] or "0")
            flow.require(0 < length <= 2048, "请求长度不正确")
            request = json.loads(self.rfile.read(length))
            flow.require(type(request) is dict, "无效操作")
            message, status = app.execute(request), 200
        except ValueError as exc:
            message, status = str(exc), 409
        except (OSError, KeyError, TypeError, subprocess.SubprocessError):
            message, status = "操作结果待核对，请在 Lead 检查后再试", 409
        self.reply(json.dumps({"message": message}, ensure_ascii=False).encode(), "application/json", status)

    def do_GET(self):
        app = self.server
        if self.headers.get("Host") != app.address or self.path not in (app.prefix, app.prefix + "data"):
            self.send_error(404)
            return
        if self.path == app.prefix:
            content, mime = app.page, "text/html"
        else:
            try:
                snapshot = app.get_snapshot()
                if app.execute:
                    snapshot["control"] = app.token
                content = json.dumps(snapshot, ensure_ascii=False).encode()
            except (OSError, KeyError, TypeError, ValueError):
                self.send_error(503)
                return
            mime = "application/json"
        self.reply(content, mime, 200)

    def reply(self, content, mime, status):
        app = self.server
        self.send_response(status)
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; connect-src 'self'; style-src 'unsafe-inline'; "
                         "script-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)
        app.last_visit = time.monotonic()


def server(get_snapshot, execute=None):
    app = HTTPServer(("127.0.0.1", 0), Board)
    app.address = f"127.0.0.1:{app.server_port}"
    app.prefix = "/" + secrets.token_urlsafe(24) + "/"
    app.page = (HERE.parent / "assets/board.html").read_bytes()
    app.get_snapshot = get_snapshot
    app.execute = execute
    app.token = secrets.token_urlsafe(24)
    app.timeout = 5
    app.last_visit = time.monotonic()
    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--control", action="store_true", help="打开可调整并发和确认任务的 Lead 私有看板")
    mode.add_argument("--demo", action="store_true", help="只展示内置示例，不读项目")
    parser.add_argument("--desktop", action="store_true", help="随控制看板启动 Codex 客户端归档通道")
    parser.add_argument("--dispatch", action="store_true", help="自动派发已授权的待实施任务")
    args = parser.parse_args()
    if args.dispatch and not args.desktop:
        parser.error("--dispatch 需要托管桌面看板")
    if args.desktop and (not args.control or not sys.stdin.isatty()):
        parser.error("--desktop 需要 Lead 控制模式和独立终端")
    if args.demo:
        def read():
            return {"demo": True}
    else:
        actor = flow.thread(os.getenv("CODEX_THREAD_ID"))
        root = flow.project(".")
        name = Path(flow.git(".", "worktree", "list", "--porcelain", "-z").split("\0")[0][9:]).name

        read = reader(root, actor, name)
    desktop = dispatcher = None
    if args.desktop:
        # Use a separate descriptor so the listener cannot hold the interpreter's stdin lock at shutdown.
        desktop = DesktopArchive(os.fdopen(os.dup(sys.stdin.fileno())), sys.stdout)
        if args.dispatch:
            with flow.registry(root, False) as data:
                flow.require(data and actor == data["lead"], "需要当前 Lead")
                dispatcher = scheduler.Scheduler(root, actor, data["team"], desktop)
        snapshot_reader = read
        def read():
            result = dict(snapshot_reader(), desktopArchive=desktop.connected())
            if dispatcher:
                result["activitySync"] = not dispatcher.observer.problem
                result["scheduler"] = (dispatcher.problem or "online") if desktop.connected() else "offline"
            return result
    job = dispatcher.active() if dispatcher else nullcontext()
    with server(read, controller(root, actor, desktop) if args.control else None) as app, job:
        print(f"http://{app.address}{app.prefix}", flush=True)
        while time.monotonic() - app.last_visit < 1800:
            app.handle_request()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        sys.exit(str(exc))
