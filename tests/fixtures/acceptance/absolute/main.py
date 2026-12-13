import json

from _dom import load_storage, run, save_storage, self_test, tool

KEPT = 50  # the press ids kept, to count a retried press once


def _state():
    return load_storage() or {"count": 0, "ops": []}


@tool
def tally():
    return json.dumps({"count": _state()["count"]})


@tool
def change(op="", by=1):
    state = _state()
    if op and op in state["ops"]:
        return json.dumps({"count": state["count"]})
    state["count"] += 1 if by > 0 else -1
    if op:
        state["ops"] = (state["ops"] + [op])[-KEPT:]
    save_storage(state)
    return json.dumps({"count": state["count"]})


@tool
def set(count=0):
    state = _state()
    state["count"] = int(count)
    save_storage(state)
    return json.dumps({"count": state["count"]})


@self_test
def check():
    assert json.loads(change(op="x", by=1))["count"] == 1
    return "ok"


run()
