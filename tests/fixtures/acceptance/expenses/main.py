import json

from _dom import load_storage, run, save_storage, self_test, tool


def state():
    return load_storage() or {"records": [], "ops": []}


def response(data, **extra):
    return json.dumps({"records": list(reversed(data["records"])), **extra})


@tool
def expenses():
    return response(state())


@tool
def save(op, key, revision, values):
    data = state()
    if op in data["ops"]:
        return response(data)
    rows = data["records"]
    if key:
        row = next((item for item in rows if item["id"] == key), None)
        if row is None or row["revision"] != revision:
            return response(data, message="revision conflict")
    else:
        row = {"id": str(len(rows) + 1)}
        rows.append(row)
    row.update(revision=revision + 1, values=values)
    data["ops"].append(op)
    save_storage(data)
    return response(data)


@self_test
def check():
    assert json.loads(expenses()) == {"records": []}
    return "ok"


run()
