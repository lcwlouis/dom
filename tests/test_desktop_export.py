"""Local file API and worker fixtures. No real browser, submission or delivery."""

import pytest

from dom.desktop import files, navigation
from test_desktop_worker import call, task_row, wait_task, worker_for
from tghelpers import OWNER


class Download:
    def __init__(self, data):
        self.data = data
        self.reads = []

    async def download_file(self, path, *, max_bytes):
        self.reads.append(path)
        return self.data


async def requested(data, name="sample.csv", *, populated=True):
    nav = navigation.Navigation(download_expected=True, populated_export=populated, download_name=name)
    path = "/tmp/" + name
    assert nav.finish_problem("", [path]) is None
    [result] = await files.download_results(Download(data), [path], requires_content=nav.requires_content)
    assert result.data == data


@pytest.mark.parametrize("data", [
    b"<html>Please sign in</html>", b"\xef\xbb\xbf \n<!DOCTYPE html>\n<html><title>Error</title>",
    b"item,price\n\"tea,3", b"item,price\ntea,3\ncoffee", b"item,price\nnull,2,extra",
    b"item,price\ntea,\xc3", b"item,price\ntea,\x00", b"item,price\n \n,\n", b"item,price",
    b"Please sign in\nSession expired", b'{"error":"access denied"}', b"item\tprice\ntea\t3",
])
async def test_not_a_populated_csv(data):
    with pytest.raises(files.InvalidExport):
        await requested(data)


async def test_valid_downloads_retain_exact_bytes():
    await requested(b"item,price\ntea,3\n")
    await requested(b'\xef\xbb\xbfitem,price\r\n"tea,\r\ngreen",3', "sample.CSV")
    await requested("item\tprice\r\n茶\t3".encode("utf-16"), "sample.tsv")
    await requested(b"item\ncoffee\ntea\n")
    await requested(b"item,price\n", populated=False)
    await requested(b"", "placeholder.txt", populated=False)
    nav = navigation.Navigation(download_expected=True, populated_export=True, download_name="other.csv")
    client = Download(b"<html>Original source</html>")
    for check in (None, nav.requires_content):
        [result] = await files.download_results(client, ["/tmp/page.csv"], requires_content=check)
        assert result.data == client.data


@pytest.mark.parametrize(("data", "effect", "ok", "wrap"), [
    (b"<html>Private sign in page</html>", {}, False, False),
    (b"item,qty\n", {"effect": "export"}, False, False),
    (b"item,qty\n", {}, True, False),
    (b"item,qty\ntea,2", {"effect": "export"}, True, False),
    (b"item,qty\ntea", {"effect": "export"}, False, True),
])
async def test_worker_verifies_one_read_and_never_resubmits(make_app, data, effect, ok, wrap):
    app = make_app()
    await app.desktop_permissions.set_policy("download", "allow")
    path = "/home/gem/outbox/sample.csv"
    worker = await worker_for(
        app, call("click", selector_or_index="#get", **effect), *([call("read_page")] if wrap else []),
        call("finish", result="Retrieved", files=[path]), {"content": '{"bubbles":[{"text":"Report"}]}'},
        **({"max_steps": 1, "handoff_seconds": 0.01} if wrap else {}),
    )
    worker.sandbox.url = "https://example.org/warehouse"
    clicks = []
    client = Download(data)

    async def probe(*args, **kwargs):
        return {"target": {"tag": "a", "download": "sample.csv"}}

    async def click(selector_or_index):
        clicks.append(selector_or_index)
        return {"success": True}

    worker.sandbox.navigation_probe = probe
    worker.sandbox.click = click
    worker.sandbox.download_file = client.download_file
    task = await worker.enqueue(OWNER, "Download sample.csv")
    await wait_task(worker)
    row = await task_row(app, task)
    if wrap:
        assert [schema["function"]["name"] for schema in app.client.requests[2][1]] == ["finish"]
    assert clicks == ["#get"] and client.reads == [path]
    assert row["outcome"] == ("done" if ok else "blocked")
    assert [item[2] for item in app.bot.of("document", OWNER)] == ([("sample.csv", data.decode())] if ok else [])
    if not ok:
        assert "download_invalid" in row["result"]
        assert "Private sign in" not in row["result"]
        assert any("verify the export" in sent[2] for sent in app.bot.of("send", OWNER))


@pytest.mark.parametrize("data", [
    b"name;amount\nA;1,50\n",
    b'"name";"amount"\n"A";"1,50"\n',
    "place,qty\nZürich,1\n".encode("cp1252"),
    b"Account: Example\nname,amount\nA,2\n",
    b"item,count,price\nA,1,2\nTotal,2\n",
    b"Error code\n123\n",
    b"[id],amount\n1,2\n",
])
async def test_regional_and_report_csv_exports_keep_original_bytes(data):
    await requested(data)


@pytest.mark.parametrize("data", [
    b"Error: access denied\nlogin required", b"[1,2]\n[3,4]",
    b"item;qty\n", b"item;qty\ntea;3\ncoffee", b"Account: X\nitem,qty\n",
    b"item,count,price\nTotal,2\n", b"item,count,price\nA,1,2\nTotal,2\nB,1,3",
])
async def test_variants_do_not_weaken_export_checks(data):
    with pytest.raises(files.InvalidExport):
        await requested(data)
