"""Setup looks up a typed place on Open-Meteo, asks the owner to confirm it, and falls back to typing coordinates."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from dom.config import load_config
from dom.onboarding import web as web_onboarding
from dom.onboarding.steps.basics import BASICS
from dom.world import GEOCODE_URL, Found, geocode
from test_onboarding import ctx_for, fresh, setup_run  # noqa: F401

SINGAPORE = Found("Singapore", 1.29, 103.85)
CITY = {"results": [{
    "id": 1880252, "name": "Singapore", "latitude": 1.28967, "longitude": 103.85007, "country": "Singapore",
    "admin1": "Central Singapore", "timezone": "Asia/Singapore",
}]}


class Lookups:
    """Stands in for `dom.world.geocode`: answers as told and remembers each name it was asked."""

    def __init__(self, monkeypatch, answer=SINGAPORE):
        self.asked, self.answer = [], answer
        monkeypatch.setattr("dom.world.geocode", self)

    def __call__(self, place):
        self.asked.append(place)
        return self.answer


def answers(*, place="Singapore", then=(), sleep=""):
    return ["UTC", "", place, *then, sleep]


def world_of(home: Path):
    return load_config(home).world


# ---- the Open-Meteo call ---------------------------------------------------------------------------------------------


def reply(monkeypatch, response=None, *, error=None):
    sent = []

    def get(url, **kwargs):
        sent.append((url, kwargs))
        if error is not None:
            raise error
        return response

    monkeypatch.setattr(httpx, "get", get)
    return sent


def ok(body, status=200):
    return httpx.Response(status, json=body, request=httpx.Request("GET", GEOCODE_URL))


def test_a_place_is_looked_up_with_nothing_but_its_name(monkeypatch):
    sent = reply(monkeypatch, ok(CITY))
    found = geocode("Singapore")
    assert found == Found("Singapore, Central Singapore", 1.29, 103.85)
    [(url, kwargs)] = sent
    assert url == GEOCODE_URL == "https://geocoding-api.open-meteo.com/v1/search"
    assert kwargs["params"]["name"] == "Singapore" and kwargs["params"]["count"] == 1
    assert set(kwargs["params"]) <= {"name", "count", "language", "format"}  # nothing else about the owner goes out
    assert not kwargs.get("headers") and not kwargs.get("cookies") and kwargs["timeout"] <= 10


def test_a_name_that_is_also_its_region_and_country_is_not_repeated(monkeypatch):
    reply(monkeypatch, ok({"results": [{"name": "Berlin", "latitude": 52.52437, "longitude": 13.41053, "admin1": "Berlin", "country": "Germany"}]}))
    assert geocode("Berlin").label == "Berlin, Germany"


@pytest.mark.parametrize("body", [
    {}, {"results": []}, {"results": [{"name": "X"}]}, {"results": [{"name": "X", "latitude": "north", "longitude": 1}]},
    {"results": [{"name": "X", "latitude": 91, "longitude": 1}]}, {"results": [{"name": "X", "latitude": 1, "longitude": 181}]},
    {"results": "none"}, [],
])
def test_an_answer_without_a_usable_place_finds_nothing(monkeypatch, body):
    reply(monkeypatch, ok(body))
    assert geocode("Nowhere") is None


@pytest.mark.parametrize("error", [httpx.ConnectError("offline"), httpx.ReadTimeout("slow")])
def test_a_failed_lookup_finds_nothing(monkeypatch, error, caplog):
    reply(monkeypatch, error=error)
    assert geocode("Singapore") is None
    assert "Singapore" not in caplog.text  # the place is the owner's: logs say what failed, not for what


def test_an_error_status_or_a_page_that_is_not_json_finds_nothing(monkeypatch):
    reply(monkeypatch, ok({"error": True, "reason": "x"}, 400))
    assert geocode("Singapore") is None
    reply(monkeypatch, httpx.Response(200, text="<html>", request=httpx.Request("GET", GEOCODE_URL)))
    assert geocode("Singapore") is None


# ---- the terminal ---------------------------------------------------------------------------------------------------


def test_the_terminal_asks_to_confirm_the_place_and_saves_its_coordinates(fresh, monkeypatch):
    lookups = Lookups(monkeypatch)
    code, out, prompts = setup_run(fresh, module="basics", offline=False, answers=answers(then=["yes"]))
    assert code == 0, out
    [question] = [p for p in prompts if "→" in p]
    assert question.startswith("Singapore → 1.29, 103.85. OK?")
    assert not any(p.startswith(("Latitude", "Longitude")) for p in prompts)
    world = world_of(fresh)
    assert (world.place, world.latitude, world.longitude) == ("Singapore", 1.29, 103.85) and world.configured
    assert lookups.asked == ["Singapore"]  # one request for the whole step, not one per question


def test_declining_the_place_leaves_the_coordinates_to_the_owner(fresh, monkeypatch):
    Lookups(monkeypatch)
    code, out, prompts = setup_run(fresh, module="basics", offline=False, answers=answers(then=["no", "", ""]))
    assert code == 0, out
    assert [p.split(",")[0] for p in prompts if p.startswith(("Latitude", "Longitude"))] == ["Latitude", "Longitude"]
    world = world_of(fresh)
    assert world.place == "Singapore" and world.latitude is None and not world.configured
    code, out, _ = setup_run(fresh, module="basics", offline=False, answers=answers(place="Singapore Zoo", then=["no", "1.4", "103.79"]))
    assert code == 0, out
    assert (world_of(fresh).latitude, world_of(fresh).longitude) == (1.4, 103.79)


def test_a_place_that_is_not_found_asks_for_optional_coordinates_as_before(fresh, monkeypatch):
    lookups = Lookups(monkeypatch, answer=None)
    code, out, prompts = setup_run(fresh, module="basics", offline=False, answers=answers(then=["", ""]))
    assert code == 0, out
    assert not any("→" in p for p in prompts) and sum(p.startswith("Latitude") for p in prompts) == 1
    assert lookups.asked == ["Singapore"] and world_of(fresh).latitude is None


def test_offline_setup_sends_nothing(fresh, monkeypatch):
    lookups = Lookups(monkeypatch)
    code, out, prompts = setup_run(fresh, module="basics", offline=True, answers=answers(then=["", ""]))
    assert code == 0, out
    assert lookups.asked == [] and not any("→" in p for p in prompts)


def test_a_place_that_is_already_saved_is_not_looked_up_again(fresh, monkeypatch):
    Lookups(monkeypatch, answer=None)
    assert setup_run(fresh, module="basics", offline=False, answers=answers(then=["1.3", "103.8"]))[0] == 0
    lookups = Lookups(monkeypatch)
    code, out, prompts = setup_run(fresh, module="basics", offline=False, answers=[""] * 6)  # timezone, country, place, latitude, longitude, sleep
    assert code == 0, out
    assert lookups.asked == [] and world_of(fresh).latitude == 1.3


def test_no_place_means_no_lookup(fresh, monkeypatch):
    lookups = Lookups(monkeypatch)
    assert setup_run(fresh, module="basics", offline=False, answers=answers(place=""))[0] == 0
    assert lookups.asked == []


# ---- the browser ----------------------------------------------------------------------------------------------------


def web_values(**extra):
    return {"timezone": "UTC", "country": "", "place": "Singapore", **extra}


def field_names(fresh, values):
    return [item["name"] for item in web_onboarding.fields_json(ctx_for(fresh, surface="web"), "timezone", values)["fields"]]


def test_the_browser_offers_the_found_place_once_a_new_place_is_typed(fresh, monkeypatch):
    lookups = Lookups(monkeypatch)
    ctx = ctx_for(fresh, surface="web")
    assert field_names(fresh, {"timezone": "UTC", "country": ""}) == ["timezone", "country", "place"]
    fields = web_onboarding.fields_json(ctx, "timezone", web_values())["fields"]
    assert [item["name"] for item in fields] == ["timezone", "country", "place", "place_ok"]
    place, ok = fields[2], fields[3]
    assert place["refreshes"] is True  # the page asks again as soon as the owner has typed a place
    assert ok["label"] == "Singapore → 1.29, 103.85. OK?" and ok["default"] == "yes"
    assert [choice["value"] for choice in ok["choices"]] == ["yes", "no"]
    assert field_names(fresh, web_values(place_ok="no")) == ["timezone", "country", "place", "place_ok", "latitude", "longitude"]
    assert lookups.asked == ["Singapore"]  # the same name is asked once, however often the page asks again


def test_the_browser_saves_the_confirmed_coordinates(fresh, monkeypatch):
    lookups = Lookups(monkeypatch)
    result = asyncio.run(web_onboarding.run_apply(
        ctx_for(fresh, surface="web"), "timezone", web_values(place_ok="yes"), confirmed=False, offline=False,
    ))
    assert result["ok"] is True, result
    world = world_of(fresh)
    assert (world.place, world.latitude, world.longitude) == ("Singapore", 1.29, 103.85)
    assert lookups.asked == ["Singapore"]


def test_the_browser_keeps_typed_coordinates_when_the_place_is_declined(fresh, monkeypatch):
    Lookups(monkeypatch)
    result = asyncio.run(web_onboarding.run_apply(
        ctx_for(fresh, surface="web"), "timezone", web_values(place_ok="no", latitude="1.4", longitude="103.79"),
        confirmed=False, offline=False,
    ))
    assert result["ok"] is True, result
    assert (world_of(fresh).latitude, world_of(fresh).longitude) == (1.4, 103.79)


def test_the_browser_without_a_match_shows_the_optional_coordinates(fresh, monkeypatch):
    Lookups(monkeypatch, answer=None)
    assert field_names(fresh, web_values()) == ["timezone", "country", "place", "latitude", "longitude"]


def test_a_failed_lookup_is_tried_again_later_but_not_on_every_question(fresh, monkeypatch):
    from dom.onboarding.steps import basics

    lookups = Lookups(monkeypatch, answer=None)
    for _ in range(3):
        field_names(fresh, web_values())
    assert lookups.asked == ["Singapore"]
    for key, (stamp, found) in list(basics.LOOKUPS.items()):
        basics.LOOKUPS[key] = (stamp - basics.RETRY_AFTER - 1, found)
    lookups.answer = SINGAPORE
    assert "place_ok" in field_names(fresh, web_values())
    assert lookups.asked == ["Singapore", "Singapore"]


def test_the_setup_check_still_passes_without_a_probe(fresh, monkeypatch):
    Lookups(monkeypatch)
    assert BASICS.probe is None
    assert asyncio.run(BASICS.test(ctx_for(fresh), web_values(place_ok="yes"))).status == "ok"
