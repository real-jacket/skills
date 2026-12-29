#!/usr/bin/env python3
"""Small standalone client for local Codex App project membership (experimental)."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import time

UNAVAILABLE = (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError,
               subprocess.SubprocessError)


class ActiveWriter(ValueError):
    """The desktop app still owns this thread."""


@contextmanager
def local_projects(*, timeout=4, env=None):
    source = os.environ if env is None else env
    # No agent tokens, role flags, project configuration or inherited Git overrides.
    clean = {k: source[k] for k in ("HOME", "USER", "LANG", "LC_CTYPE", "CODEX_HOME") if k in source}
    clean["PATH"] = os.pathsep.join(p for p in os.get_exec_path(source) if os.path.isabs(p))
    binary = shutil.which("codex", path=clean["PATH"])
    home = Path(clean.get("CODEX_HOME", Path(clean["HOME"]) / ".codex"))
    if not binary or not os.path.isabs(binary) or not home.is_absolute() or not home.is_dir():
        raise ValueError("No local Codex installation")
    with subprocess.Popen([binary, "app-server", "--stdio"], cwd="/", env=clean,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          start_new_session=True) as proc:
        try:
            yield Projects(proc, timeout)
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=0.4)
            except subprocess.TimeoutExpired:
                proc.kill()


class Projects:
    def __init__(self, proc, timeout):
        self.proc = proc
        self.deadline = time.monotonic() + timeout
        self.buffer = bytearray()
        self.serial = 0
        self.call("initialize", clientInfo={"name": "local_projects", "version": "1"},
                  capabilities={"experimentalApi": True})
        self.send({"method": "initialized", "params": {}})

    def send(self, obj):
        self.proc.stdin.write(json.dumps(obj).encode() + b"\n")
        self.proc.stdin.flush()

    def call(self, method, **params):
        self.serial += 1
        self.send({"method": method, "id": self.serial, "params": params})
        while True:
            # Drain complete lines before polling the pipe again. Ignore notifications.
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            if b"\n" not in self.buffer:
                if not select.select([self.proc.stdout], [], [], remaining)[0]:
                    raise TimeoutError
                chunk = os.read(self.proc.stdout.fileno(), 65536)
                if not chunk or len(self.buffer) > 4 * 1024 * 1024:
                    raise ValueError("Invalid Codex reply")
                self.buffer.extend(chunk)
                continue
            line, _, self.buffer = self.buffer.partition(b"\n")
            obj = json.loads(line)
            if obj.get("id") == self.serial:
                if "error" in obj:
                    if "already has an active writer" in str(obj["error"]):
                        raise ActiveWriter("Codex 正在使用此对话")
                    raise ValueError("Codex request failed")
                return obj["result"]

    def rows(self, method, **params):
        cursor = None
        for _ in range(10):
            page = self.call(method, limit=100, cursor=cursor, **params)
            yield from page["data"]
            cursor = page.get("nextCursor")
            if not cursor:
                return
        raise ValueError("Incomplete Codex listing")

    def project(self, root):
        matches = [p["id"] for p in self.rows("project/list")
                   if any(Path(r["path"]).is_absolute() and Path(r["path"]).resolve() == root
                          for r in p["roots"])]
        return matches[0] if len(matches) == 1 and matches[0] else None

    def threads(self, *, archived=False, **filters):
        return self.rows("thread/list", currentAccountOnly=True, archived=archived,
                         useStateDbOnly=True, **filters)

    def place(self, project_id, thread_id, matches):
        # Recheck identity and membership immediately before changing only projectId.
        if not project_id or not thread_id:
            return "unverified"
        rows = list(self.threads(includedThreadIds=[thread_id]))
        if len(rows) != 1 or rows[0]["id"] != thread_id or not matches(rows[0]):
            return "unverified"
        row = rows[0]
        if row["projectId"] == project_id:
            return "member"
        if row["projectId"] is not None:
            return "other-project"
        updated = self.call("thread/metadata/update", threadId=thread_id, projectId=project_id)["thread"]
        if updated["id"] != thread_id or updated["projectId"] != project_id or updated["cwd"] != row["cwd"]:
            raise ValueError("Cannot verify project membership")
        return "added"
