#!/usr/bin/env python3
"""Shared scheduling rules. All decisions are made under the team registry lock."""

DEFAULT_LIMIT = 2


def reviewers(data, *, history=False, available=False):
    ids = [data["reviewer"]] if data.get("reviewer") else []
    for slot in data.get("temporary", []):
        if slot.get("id") and (history or slot["state"] == "active" or
                               (not available and slot["state"] == "draining")):
            ids.append(slot["id"])
    return ids


def implementation(task):
    if task["closed"] or not task["events"]:
        return False
    e = task["events"][-1]
    e = e.get("activity", e)
    return not e.get("stopped") and not e.get("waiting") and (e["kind"] in ("assign", "resume") or
            (e["kind"] in ("changes", "revise") and e["recipient"] == task["coder"]
             and e["delivery"] == "received"))


def capacity(data):
    tasks = data.get("tasks", {})
    running = [name for name, task in tasks.items() if implementation(task)]
    pending = [name for name, task in tasks.items() if not task["closed"] and not task["events"]]
    repairs = [name for name, task in tasks.items()
               if not task["closed"] and task["events"] and task["events"][-1].get("waiting")]
    repairs.sort(key=lambda key: tasks[key]["events"][-1]["waiting"])
    limit = data.get("limit", DEFAULT_LIMIT)
    return dict(limit=limit, running=running, repairs=repairs, pending=pending,
                dispatch=pending[:max(0, limit-len(running)-len(repairs))],
                reviewers=len(reviewers(data, available=True)))


def review_owner(event):
    return event["recipient"] if event["kind"] == "review" else event["sender"]


def review_queue(data):
    occupied, waiting = [], []
    pool = reviewers(data)
    for name, task in data.get("tasks", {}).items():
        if task["closed"] or not task["events"]:
            continue
        event = task["events"][-1]
        if event["kind"] == "review":
            (waiting if event["delivery"] == "pending" else occupied).append(name)
        elif event["sender"] in pool and event["delivery"] in ("pending", "inflight"):
            occupied.append(name)

    def order(name):
        event = data["tasks"][name]["events"][-1]
        return ("sequence" in event, event.get("sequence", event["at"]))
    return sorted(occupied, key=order), sorted(waiting, key=order)


def available_reviewers(data):
    occupied, _ = review_queue(data)
    busy = {review_owner(data["tasks"][name]["events"][-1]) for name in occupied}
    return [i for i in reviewers(data, available=True) if i not in busy]


def next_review(data, actor):
    _, waiting = review_queue(data)
    free = available_reviewers(data)
    if not free or not waiting:
        return None
    name = waiting[0]
    event = data["tasks"][name]["events"][-1]
    if actor not in free and actor != event["sender"]:
        return None
    return {"task": name, "event": event["id"]}
