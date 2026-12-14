import json

from _dom import load_storage, run, save_storage, self_test, tool


def allocate(total, weights):
    base, remainders = zip(*(divmod(total * w, sum(weights)) for w in weights))
    order = sorted(range(len(weights)), key=lambda index: -remainders[index])
    extra = order[:total - sum(base)]
    return [value + (index in extra) for index, value in enumerate(base)]


def amounts(values):
    first, second, shared, assignment, discount, service, tax, breakdown, total, confirmed = values
    if confirmed != "yes":
        return "confirm line"
    a, b, item, off, fee, gst, included, printed = map(
        int, (first, second, shared, discount, service, tax, breakdown, total))
    if a + b + item - off + fee + gst != printed:
        return "resolve discrepancy"
    split = allocate(item, {"both": [1, 1], "first": [1, 0], "second": [0, 1]}[assignment])
    return allocate(printed, [a + split[0], b + split[1]])


def state():
    return load_storage() or {"records": [], "ops": []}


@tool
def records():
    return json.dumps(state())


@tool
def save(op, key, revision, values):
    data = state()
    if op in data["ops"]:
        return json.dumps(data)
    result = amounts(values)
    if isinstance(result, str):
        return json.dumps({**data, "message": result})
    rows = data["records"]
    if key:
        row = next((item for item in rows if item["id"] == key), None)
        if row is None or row["revision"] != revision:
            return json.dumps({**data, "message": "revision conflict"})
    else:
        row = {"id": str(len(rows) + 1)}
        rows.append(row)
    row.update(revision=revision + 1, values=values, amounts=result)
    data["ops"].append(op)
    save_storage(data)
    return json.dumps(data)


@self_test
def check():
    assert allocate(3, [1, 1]) == [2, 1]
    return "ok"


run()
