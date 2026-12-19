"""Keep the approved version consistent across the dashboard and the Mini App."""

import pytest

from test_plugin_pages_serve import FILES, MANIFEST, ORIGIN, approved, call, client
from test_plugin_pages_share import FRIEND, init_data, opened_share, shared, sharing, state_for


@pytest.mark.parametrize("decision", ["approve", "reject"])
async def test_shared_page_update_and_retirement_across_both_surfaces(make_app, monkeypatch, decision):
    app = make_app()
    sharing(app)
    original, calls = await approved(app, monkeypatch)
    pages, _ = state_for(app)
    share = await shared(app, pages)
    async with client(pages) as http:
        _, first = await opened_share(http, init_data(share, FRIEND))
        ticket = await pages.owner_link("tally", share_id=share)
        assert (await call(http, first, {"tool": "count"})).status_code == 200
        assert calls[-1][-1] == original["hash"]

        await app.proposals.create("plugin", "", {
            "name": "tally", "description": "Keep a tally",
            "manifest_toml": MANIFEST.replace('version = "1"', 'version = "2"'),
            "files": FILES,
        }, "test", notify=False)
        updated, = await app.store.list_plugins()
        assert updated["status"] == "pending" and updated["hash"] != original["hash"]
        assert (await http.get(ticket.removeprefix(ORIGIN))).status_code == 404
        assert (await call(http, first, {"tool": "count"})).status_code == 404
        with pytest.raises(ValueError):
            await pages.owner_link("tally", share_id=share)
        assert await app.plugins.decide("tally", original["hash"], "approve") != "Approved"
        assert await app.plugins.decide("tally", updated["hash"], "approve") != "Approved"
        assert len(calls) == 1

        await app.plugins.mark_reviewed("tally", updated["hash"])
        await app.plugins.decide("tally", updated["hash"], decision)
        live = updated if decision == "approve" else original
        _, reopened = await opened_share(http, init_data(share, FRIEND))
        assert (await call(http, reopened, {"tool": "count"})).status_code == 200
        assert calls[-1][-1] == live["hash"]
        ticket = await pages.owner_link("tally", share_id=share)
        assert await pages.stop_share(share)
        assert (await http.get(ticket.removeprefix(ORIGIN))).status_code == 404
        assert (await call(http, reopened, {"tool": "count"})).status_code == 404
        assert len(calls) == 2
