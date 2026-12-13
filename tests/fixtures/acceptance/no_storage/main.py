import json

from _dom import run, self_test, tool


@tool
def tally():
    return json.dumps({"count": 0})


@tool
def change(op="", by=1):
    return json.dumps({"count": 0})


@self_test
def check():
    assert json.loads(change())["count"] == 0
    return "ok"


run()
