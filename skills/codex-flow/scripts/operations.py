#!/usr/bin/env python3
"""Narrow operations shared by the private control board and the Lead CLI."""

import hashlib
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
import time

import codex_projects
from capacity import reviewers, review_queue, review_owner


def revision(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def require(ok, message):
    if not ok:
        raise ValueError(message)


def pool(data):
    result = []
    if data.get("reviewer"):
        result.append(dict(number=1, state="active"))
    return result + [dict(number=s["number"], state=s["state"]) for s in data.get("temporary", [])
                     if s["state"] != "archived"]


def busy_reviewers(data):
    occupied, _ = review_queue(data)
    return {review_owner(data["tasks"][name]["events"][-1]) for name in occupied}


def project_id(app, data, main):
    project = app.project(main)
    require(project, "请从 Lead 核对 Codex 项目归属")
    rows = list(app.threads(includedThreadIds=[data["lead"]]))
    require(len(rows) == 1 and rows[0]["id"] == data["lead"] and rows[0]["projectId"] == project,
            "Lead 不属于此 Codex 项目")
    return project


def validate_thread(app, slot, project, main):
    row = app.call("thread/read", threadId=slot["id"], includeTurns=False)["thread"]
    require(row["id"] == slot["id"] and row["projectId"] == project and Path(row["cwd"]).resolve() == main
            and not row["ephemeral"] and row["name"] == slot["name"], "临时对话身份有变，请从 Lead 核对")
    return row


def open_tab(key):
    # Never open tabs in the desktop account from an isolated HOME.
    if sys.platform != "darwin" or Path.home().resolve() != Path(pwd.getpwuid(os.getuid()).pw_dir).resolve():
        return False
    try:
        subprocess.run(["/usr/bin/open", "codex://threads/" + key], check=True, timeout=5)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def reconcile(data, main, actor, args, flow):
    require(data and actor == data["lead"], "仅限当前 Lead")
    slot = next((s for s in data.get("temporary", []) if s["state"] == "uncertain"), None)
    require(slot and slot["number"] == args.number, "没有此待核对的临时对话")
    if args.confirmed_not_created:
        require(not slot.get("id"), "已返回对话 ID，请核实该对话")
        slot["state"] = "archived"
        return {"released": args.number}
    key = flow.thread(args.thread)
    require(key == slot.get("id", key) and key not in (data["lead"], data["deputy"], data["reviewer"])
            and all(s is slot or s.get("id") != key for s in data["temporary"])
            and all(t["coder"] != key for t in data["tasks"].values()), "请核对独立对话 ID")
    with codex_projects.local_projects(timeout=10) as app:
        project = project_id(app, data, main)
        if slot.get("id"):
            row = app.call("thread/read", threadId=key, includeTurns=False)["thread"]
            if (row["id"] == key and row["projectId"] == project and Path(row["cwd"]).resolve() == main
                    and not row["ephemeral"] and not row["name"]):
                app.call("thread/name/set", threadId=key, name=slot["name"])
        validate_thread(app, dict(slot, id=key), project, main)
    slot.update(id=key, state="active")
    return {"activated": args.number}


def add_reviewer(data, main, flow):
    slots = data.setdefault("temporary", [])
    require(data.get("reviewer"), "请先绑定常驻 Reviewer")
    require(not any(s["state"] == "uncertain" for s in slots), "请先在 Lead 核实上一次创建结果")
    number = len(slots) + 2
    name = f"{main.name} · Reviewer {number:02d} · 临时"
    try:
        with codex_projects.local_projects(timeout=10) as app:
            project = project_id(app, data, main)
            # Preserve an ambiguous creation for reconciliation, never blindly retry.
            slot = dict(number=number, state="uncertain", name=name)
            slots.append(slot)
            row = app.call("thread/start", cwd=str(main), projectId=project, ephemeral=False)["thread"]
            key = flow.thread(row["id"])
            require(key not in [data["lead"], data["deputy"], *reviewers(data, history=True)]
                    and all(t["coder"] != key for t in data["tasks"].values()), "对话已被占用")
            require(row["projectId"] == project and Path(row["cwd"]).resolve() == main and not row["ephemeral"],
                    "临时对话项目不符")
            slot["id"] = key
            app.call("thread/name/set", threadId=key, name=name)
            validate_thread(app, slot, project, main)
            slot["state"] = "active"
    except codex_projects.UNAVAILABLE:
        if slots and slots[-1]["state"] == "uncertain":
            return "创建结果待核对，请在 Lead 检查，未计入并发"
        raise ValueError("无法核实 Codex 项目或 Lead，请在 Lead 检查项目绑定")
    opened = open_tab(key)
    return f"已创建 Reviewer {number:02d} 的独立对话" + ("，已请求打开" if opened else "，可在项目中打开")


def listed_thread(app, key, archived):
    rows = list(app.threads(archived=archived, includedThreadIds=[key]))
    require(not rows or (len(rows) == 1 and rows[0]["id"] == key), "无法确认对话身份")
    return rows[0] if rows else None


def dedicated(data, task):
    key = task.get("coder")
    return bool(key and key not in (data["lead"], data["deputy"], *reviewers(data, history=True))
                and not any(t is not task and t["coder"] == key for t in data["tasks"].values()))


def archive_thread(app, row, name, project, desktop):
    key = row["id"]
    if desktop is not None and desktop.available():
        # Never retry an ambiguous write, even if the acknowledgment went missing.
        status = desktop(name, row)
        require(status != "busy", "对话仍有活动，请在本轮结束后再归档")
        require(status != "mismatch", "客户端对话身份有变，请核对对话")
        require(status != "expired", "本次归档确认已超时，请重新确认")
    else:
        app.call("thread/archive", threadId=key)
    # Use a fresh client and deadline after the desktop round trip.
    with codex_projects.local_projects(timeout=5) as check:
        saved = listed_thread(check, key, True)
        require(saved and saved["projectId"] == project and not listed_thread(check, key, False),
                "尚未确认归档，请在 Codex 中核对客户端状态")


def manage_thread(flow, data, request, desktop=None):
    name = request.get("task")
    task = data["tasks"].get(name)
    require(task and task["closed"] and dedicated(data, task), "仅限已结束任务的独立实施对话")
    key = flow.thread(task["coder"])
    deleting = request["action"] == "delete"
    require(not task.get("deleted"), "该对话已删除")
    if deleting:
        require(task.get("archived") and request.get("confirm") == name, "请先归档，再输入完整任务编号确认删除")
    main = Path(flow.worktrees()[0]).resolve()
    try:
        with codex_projects.local_projects(timeout=8) as app:
            project = project_id(app, data, main)
            archived = listed_thread(app, key, True)
            current = listed_thread(app, key, False)
            require(bool(archived) != bool(current), "无法核对实施对话，请在 Codex 中检查")
            row = archived or current
            require(row["projectId"] == project and not row["ephemeral"]
                    and Path(row["cwd"]).resolve() in (main, Path(task["tree"])),
                    "实施对话的项目或目录已变化")
            require(row["status"]["type"] in ("idle", "notLoaded"), "实施对话忙碌中，请稍后再试")
            if deleting:
                require(archived, "对话已恢复，无法删除。请先在 Codex 中重新归档")
                app.call("thread/delete", threadId=key)
                require(not listed_thread(app, key, True) and not listed_thread(app, key, False),
                        "删除结果待核对，请在 Codex 中检查")
                task["deleted"] = int(time.time())
                return "实施对话已删除，保留任务记录和代码"
            if not archived:
                archive_thread(app, row, name, project, desktop)
        task.setdefault("archived", int(time.time()))
        return "实施对话已归档，保留任务记录和代码"
    except codex_projects.ActiveWriter:
        raise ValueError("当前客户端持有对话，归档通道暂不可用，请稍后重试或在 Codex 中归档" if not deleting
                         else "客户端正在使用该对话，暂时无法删除")
    except (OSError, KeyError, TypeError, subprocess.SubprocessError):
        raise ValueError("操作结果待核对，请在 Codex 中检查实施对话")


def retire(data, main, desktop=None):
    busy = busy_reviewers(data)
    for slot in data.get("temporary", []):
        if slot["state"] != "draining" or slot["id"] in busy:
            continue
        try:
            with codex_projects.local_projects(timeout=6) as app:
                project = project_id(app, data, main)
                row = validate_thread(app, slot, project, main)
                if row["status"]["type"] not in ("idle", "notLoaded"):
                    continue
                if not listed_thread(app, slot["id"], True):
                    archive_thread(app, row, slot["name"], project, desktop)
                slot["state"] = "archived"
        except codex_projects.UNAVAILABLE:
            return "已停止接单，归档待核对"
    return "忙碌的 Reviewer 完成本轮后归档" if any(
        s["state"] == "draining" for s in data.get("temporary", [])) else "临时对话已归档"


def validate_checkout(flow, root, task):
    tree = Path(task["tree"])
    require(tree.resolve(strict=True) == tree and flow.check_tree(root, tree, task["target"]) == task["ref"],
            "工作树或分支已变化")
    require(flow.git(tree, "rev-parse", "HEAD") == task["candidate"]["head"], "候选版本已变化")
    return tree


def finish_task(flow, root, data, action, name, head):
    task = data["tasks"].get(name)
    require(task and task["events"] and task["candidate"] and task["candidate"]["head"] == head,
            "候选版本已变化，请刷新")
    event = task["events"][-1]
    require(event["kind"] == "approved" and event["delivery"] == "received" and event.get("verification")
            and event["candidate"] == task["candidate"], "只允许操作经过审查和验证的候选")
    if action == "finish":
        require(not task["closed"], "任务已结束")
        task["closed"] = int(time.time())
        return "已结束跟进，保留工作树与分支"
    if action == "merge":
        require(not task["closed"] and not task.get("merged") and event["verification"].get("localMerge"),
                "需要 Lead 核对项目门禁并允许本地合并")
        main = flow.worktrees()[0]
        require(flow.project(main) == root and flow.git(main, "symbolic-ref", "HEAD") == "refs/heads/"+task["target"],
                "请先在主工作树核对目标分支")
        require(not flow.git(main, "status", "--porcelain", "-uall"), "主工作树有未提交改动")
        flow.verify(root, task)
        # Use the project's normal Git configuration and hooks. No checkout, stash or push.
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        result = subprocess.run(["git", "merge", "--ff-only", "--no-overwrite-ignore", "--no-autostash", head],
                                cwd=main, env=dict(env, GIT_TERMINAL_PROMPT="0"), capture_output=True, timeout=60)
        require(not result.returncode and flow.base_commit(task["target"]) == head, "快进合并未确认，请在 Lead 核对 Git 状态")
        task["merged"] = int(time.time())
        return "已快进合并到本地目标分支，未推送"
    require(action == "cleanup" and task["closed"] and task.get("merged") and not task.get("cleaned"),
            "仅能清理已合并并结束的任务")
    tree = validate_checkout(flow, root, task)
    require(not any(other is not task and other["tree"] == str(tree) and not other.get("cleaned")
                    for other in data["tasks"].values()), "工作树有其他任务记录，请在 Lead 核对")
    require(task.get("treeIdentity") == [tree.stat().st_dev, tree.stat().st_ino], "工作树身份已变化")
    require(not flow.git(tree, "status", "--porcelain", "--ignored", "-uall"), "工作树包含改动或忽略文件，已保留")
    flow.git(".", "merge-base", "--is-ancestor", head, flow.base_commit(task["target"]))
    flow.git(".", "worktree", "remove", "--", str(tree))
    task["cleaned"] = int(time.time())
    return "已移除独立工作树，保留分支和任务记录"


def apply(flow, root, data, actor, request, *, desktop=None):
    require(data and actor == data["lead"], "仅限当前 Lead")
    action = request.get("action")
    if action in ("archive", "delete"):
        return manage_thread(flow, data, request, desktop)
    if action == "limit":
        value = request.get("value")
        require(type(value) is int and 1 <= value <= 64, "实施上限须在 1 至 64 之间")
        data["limit"] = value
        return f"实施上限已调整为 {value}"
    if action in ("add", "remove", "retire", "open"):
        main = Path(flow.worktrees()[0]).resolve()
        if action == "add":
            return add_reviewer(data, main, flow)
        if action == "open":
            number = request.get("value")
            key = data["reviewer"] if number == 1 else next((s["id"] for s in data.get("temporary", [])
                   if s["number"] == number and s["state"] in ("active", "draining")), None)
            require(key and open_tab(flow.thread(key)), "请在 Codex 项目侧栏打开此对话")
            return "已请求打开 Reviewer 对话"
        if action == "remove":
            options = [s for s in data.get("temporary", []) if s["state"] == "active"]
            require(options, "必须保留常驻 Reviewer")
            busy = busy_reviewers(data)
            chosen = min(reversed(options), key=lambda s: s["id"] in busy)
            chosen["state"] = "draining"
        return retire(data, main, desktop)
    require(action in ("merge", "finish", "cleanup"), "不支持的操作")
    return finish_task(flow, root, data, action, request.get("task"), request.get("head"))
