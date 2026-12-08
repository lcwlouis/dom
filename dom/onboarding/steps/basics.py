"""Time, habits, persona and spend settings."""

from __future__ import annotations

import math
import re
from datetime import time
from pathlib import Path
from zoneinfo import TZPATH, ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException

from dom import doctor
from dom.config import WorldConfig
from dom.home import MAX_SOUL, Home, parse_front_matter
from dom.onboarding.engine import (
    Changes, Context, Field, SetupError, SetupStep, StepState, Values, edit_config,
)
from dom.presence import parse_habits
from dom.web.spend_settings import SPEND_AREAS, SpendCapsSave


def country_for(timezone: str) -> str:
    for folder in TZPATH:
        try:
            text = (Path(folder) / "zone.tab").read_text()
        except OSError:
            continue
        for line in text.splitlines():
            if line and not line.startswith("#"):
                code, _, zone, *_ = line.split("\t")
                if zone == timezone:
                    return code
    return ""


def _basics_fields(ctx: Context, values: Values) -> list[Field]:
    world = ctx.config.world
    fields = [
        Field("timezone", "IANA timezone", default=ctx.config.timezone, required=True),
        Field("country", "Two-letter country code (optional)", default=world.country or country_for(values.get("timezone", ctx.config.timezone))),
        Field("place", "Place for the weather line (optional)", default=world.place),
    ]
    if values.get("place", world.place).strip():
        fields.extend([
            Field("latitude", "Latitude, like 1.29 (optional; blank keeps the weather line off)", "number",
                  str(world.latitude) if world.latitude is not None else ""),
            Field("longitude", "Longitude, like 103.85 (optional)", "number",
                  str(world.longitude) if world.longitude is not None else ""),
        ])
    return fields


def _coordinate(values: Values, name: str, limit: int, example: str) -> float | None:
    text = values.get(name, "").strip()
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        number = math.nan
    if not -limit <= number <= limit:  # also false for nan
        raise SetupError(f"{name.capitalize()} is a number from -{limit} to {limit}, like {example}.", name)
    return number


def _world(values: Values) -> WorldConfig:
    try:
        ZoneInfo(values["timezone"])
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise SetupError("Enter an IANA timezone like Asia/Singapore, Europe/London or UTC.", "timezone") from exc
    country = values.get("country", "").upper()
    if country and not re.fullmatch(r"[A-Z]{2}", country):
        raise SetupError("Enter a two-letter country code, like SG.", "country")
    place = values.get("place", "").strip()
    if not place:
        return WorldConfig(country=country)
    latitude = _coordinate(values, "latitude", 90, "1.29")
    longitude = _coordinate(values, "longitude", 180, "103.85")
    if (latitude is None) != (longitude is None):
        missing = "longitude" if longitude is None else "latitude"
        raise SetupError(f"Enter the {missing} too, or leave both empty to keep the weather line off.", missing)
    try:
        return WorldConfig(country=country, place=place, latitude=latitude, longitude=longitude)
    except ValueError as exc:
        raise SetupError("Enter a place of up to 60 characters.", "place") from exc


def _save_basics(ctx: Context, values: Values) -> Changes:
    world = _world(values)

    def mutate(document) -> None:
        if values["timezone"] != ctx.config.timezone:
            document["timezone"] = values["timezone"]
        for field in ("country", "place", "latitude", "longitude"):
            setting = getattr(world, field)
            if getattr(ctx.config.world, field) == setting:
                continue
            table = document.setdefault("world", {})
            if setting is None:
                table.pop(field, None)
            else:
                table[field] = setting

    changed = edit_config(ctx.home, mutate, expected=ctx.config)
    return Changes(changed, "The Singapore local pack will be seeded when Dom starts." if world.country == "SG" else "")


def _sleep_range(text: str) -> str:
    habits = parse_habits(text)
    return f"{habits.sleep_start:%H:%M}-{habits.sleep_end:%H:%M}"


def _sleep_text(value: str) -> str:
    times = re.fullmatch(r"(\d{2}:\d{2})\s*-\s*(\d{2}:\d{2})", value)
    try:
        if not times:
            raise ValueError
        start, end = map(time.fromisoformat, times.groups())
    except ValueError as exc:
        raise SetupError("Enter sleep hours in HH:MM-HH:MM format, like 23:30-07:30.", "sleep") from exc
    line = f'sleep: "{start:%H:%M}-{end:%H:%M}"'
    if _sleep_range(line) != f"{start:%H:%M}-{end:%H:%M}":
        raise SetupError("Set sleep hours between four and eleven hours apart.", "sleep")
    return line


def _sleep_current(ctx: Context) -> str:
    return _sleep_range(Home(ctx.home).read("memory/HABITS.md"))


def _save_sleep(ctx: Context, values: Values) -> Changes:
    line = _sleep_text(values["sleep"])
    home = Home(ctx.home)
    with home.writes_held():
        old = home.read_memory_file("memory/HABITS.md") if (ctx.home / "memory/HABITS.md").exists() else ""
        if _sleep_range(old) == _sleep_range(line):
            return Changes()
        habits = parse_habits(line)
        home.write_habits_line(habits.sleep_start, habits.sleep_end)
    return Changes(True, "Dom adjusts these hours over time based on chat rhythm.")


def _name(ctx: Context) -> str:
    text = Home(ctx.home).read_memory_file("SOUL.md")
    meta, _ = parse_front_matter(text)
    return str(meta.get("name") or "Dom")


def _persona_text(ctx: Context, values: Values) -> str:
    name = values["name"]
    if not 0 < len(name) <= 60 or not name.isprintable() or name in ("---",):
        raise SetupError("Enter a name of up to 60 characters on one line.", "name")
    home = Home(ctx.home)
    if doctor._soul(home).status != "ok":
        raise SetupError("Make SOUL.md readable and within its character limit.")
    text = home.read_memory_file("SOUL.md")
    if name == _name(ctx):
        return text
    if text.startswith("---\n") and "\n---" in text[4:]:
        end = text.index("\n---", 4)
        head = text[4:end]
        updated, count = re.subn(r"(?m)^name:.*$", lambda _: f"name: {name}", head)
        if not count:
            updated = f"name: {name}\n{head}"
        text = f"---\n{updated}{text[end:]}"
    else:
        text = f"---\nname: {name}\n---\n{text}"
    if len(text) > MAX_SOUL or str(parse_front_matter(text)[0].get("name")) != name:
        raise SetupError("Choose a name that fits the SOUL.md front matter.", "name")
    return text


def _save_persona(ctx: Context, values: Values) -> Changes:
    home = Home(ctx.home)
    with home.writes_held():
        old = home.read_memory_file("SOUL.md")
        new = _persona_text(ctx, values)
        if new != old:
            home.write_file("SOUL.md", new)
    return Changes(new != old)


def _caps(ctx: Context, values: Values) -> SpendCapsSave:
    amounts = {}
    for name in ("daily", "monthly"):
        try:
            amounts[name] = float(values[name])
        except (ValueError, OverflowError):
            raise SetupError("Enter a USD amount of 0 or more, like 1.50.", name) from None
    try:
        caps = SpendCapsSave(
            revision="0" * 64,
            daily_spend_cap_usd=amounts["daily"],
            monthly_spend_cap_usd=amounts["monthly"],
            cap_owner_dm=ctx.config.cap_owner_dm,
            area_caps={area: ctx.config.area_spend_caps_usd.get(area) for area in SPEND_AREAS},
        )
        caps.check()
    except HTTPException as exc:
        raise SetupError(str(exc.detail)) from exc
    except (ValueError, OverflowError) as exc:
        raise SetupError("Enter valid non-negative USD caps.") from exc
    return caps


def _save_caps(ctx: Context, values: Values) -> Changes:
    caps = _caps(ctx, values)

    def mutate(document) -> None:
        for name in ("daily_spend_cap_usd", "monthly_spend_cap_usd"):
            amount = getattr(caps, name)
            if getattr(ctx.config, name) != amount:
                document[name] = amount

    return Changes(edit_config(ctx.home, mutate, expected=ctx.config))


BASICS = SetupStep(
    "timezone", "basics", "Time and place", _basics_fields,
    lambda ctx: StepState(True, f"{ctx.config.timezone} {ctx.config.world.country}".strip()),
    _save_basics, lambda _ctx, values: _world(values), defaulted=True,
)
SLEEP = SetupStep(
    "basics.sleep", "basics", "Sleep hours",
    lambda ctx, _values: [Field("sleep", "Dom sleeps", "time_range", _sleep_current(ctx))],
    lambda ctx: StepState(True, _sleep_current(ctx)), _save_sleep,
    lambda _ctx, values: _sleep_text(values["sleep"]), tier="optional", defaulted=True,
)
PERSONA = SetupStep(
    "soul", "persona", "Persona",
    lambda ctx, _values: [Field("name", "Name", default=_name(ctx))],
    lambda ctx: StepState(True, _name(ctx)), _save_persona, lambda ctx, values: _persona_text(ctx, values),
    tier="optional", defaulted=True,
)
SPEND = SetupStep(
    "spend", "spend", "Spend limits",
    lambda ctx, _values: [
        Field("daily", "Daily cap in USD", "number", str(ctx.config.daily_spend_cap_usd)),
        Field("monthly", "Monthly cap in USD (0 means no cap)", "number", str(ctx.config.monthly_spend_cap_usd)),
    ],
    lambda ctx: StepState(True, f"${ctx.config.daily_spend_cap_usd:.2f} per day"), _save_caps, _caps, tier="recommended", defaulted=True,
)
