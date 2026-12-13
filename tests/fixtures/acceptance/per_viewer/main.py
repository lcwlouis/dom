import json

from _dom import load_storage, run, save_storage, self_test, tool

KEPT = 50  # the press ids kept, to count a retried press once


def _all():
    return load_storage() or {}


def _state(who):
    return _all().get(who) or {"count": 0, "ops": []}


@tool
def tally(who=""):
    return json.dumps({"count": _state(who)["count"]})


@tool
def change(op="", by=1, who=""):
    state = _state(who)
    if op and op in state["ops"]:
        return json.dumps({"count": state["count"]})
    state["count"] += 1 if by > 0 else -1
    if op:
        state["ops"] = (state["ops"] + [op])[-KEPT:]
    save_storage({**_all(), who: state})
    return json.dumps({"count": state["count"]})


@self_test
def check():
    assert json.loads(change(op="x", by=1))["count"] == 1
    return "ok"


run()
