"""Bench cases: the TOML schema, the loader that checks it, the cast, and each case's identity (spec §4, §11.1).

Cases live in the checkout (`tests/fixtures/bench/`, one file per section, plus `cast.toml`); nothing ships in the
wheel, so the bench runs from a checkout. The loader refuses a case, naming its id, when it would not run as written:
an unknown cast key, a check kind or driver nobody registered, a Dom constant that does not resolve, a level on a
driver that sends none, or text that looks like personal data (`scripts/check_public.py`'s own patterns).
"""

from __future__ import annotations

import functools
import hashlib
import importlib
import importlib.util
import json
import re
import tomllib
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from dom.config import Config, validate_config
from dom.effort import Level

CHECKOUT = Path(__file__).resolve().parents[2]
FIXTURES = Path("tests") / "fixtures" / "bench"
SECTIONS = ("chat", "tools", "repair", "composed", "background", "speed", "social")
LEVEL_DRIVERS = frozenset({"turn", "recovery", "tool_fit", "social"})  # the drivers that send the case's level
FIT_FILE = "tool_fit.toml"  # `[[fit]]` entries, one `tools.fit.<name>` case each (dom.bench.drivers.tool_fit)
TAILOR_FILE = "tailor.toml"  # `dom bench tailor`'s own cases and their split (dom.bench.tailor)
NOT_SECTIONS = frozenset({"cast.toml", FIT_FILE, TAILOR_FILE})  # in the folder, but not section files
CONSTANT = re.compile(r"dom(?:\.[A-Za-z_]\w*)+")  # "dom.reminders.MODEL_TIMEOUT"
_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")
_FIT_NAME = re.compile(r"fit\.[a-z0-9][a-z0-9-]*")  # a tool_fit case: tools.fit.<name>
# Read by `config.validate_config` itself, so no Config field carries its name.
CONFIG_READ_KEYS = frozenset({"desktop.mode"})


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# The cast ---------------------------------------------------------------------------------------------------------

class Person(_Strict):
    name: str
    id: int
    note: str = ""  # memory/people/<id>.md


class Group(_Strict):
    title: str
    id: int
    members: tuple[str, ...]  # friend keys
    note: str = ""  # memory/chats/<id>.md


class Profile(_Strict):
    gifs: bool = False  # production has a GIF key, so the GIF action is offered
    config: dict[str, Any] = {}  # config.toml tables, as the deployed Dom sets them


class Cast(_Strict):
    synthetic: Literal[True]
    timezone: str
    soul: str
    user_md: str
    private_notes: str = ""
    memory_md: str = ""
    habits_md: str = ""
    owner: Person
    friends: dict[str, Person]
    groups: dict[str, Group]
    profile: Profile

    @model_validator(mode="after")
    def _known(self) -> Cast:
        for key, group in self.groups.items():
            if unknown := sorted(set(group.members) - set(self.friends)):
                raise ValueError(f"group {key} lists members who are not friends: {', '.join(unknown)}")
        if switch := _unknown_switch(Config, self.profile.config):
            raise ValueError(f"profile.config.{switch} is not a Dom config switch")
        try:
            validate_config(CHECKOUT, self.profile.config)
        except ValidationError as error:
            raise ValueError(f"profile.config is not a valid Dom config: {_errors(error)}") from None
        return self

    def chat_keys(self) -> set[str]:
        """The chats a case may run in: `owner` (the owner's DM), `friend.<key>` (a DM), `group.<key>`."""
        return {"owner", *(f"friend.{key}" for key in self.friends), *(f"group.{key}" for key in self.groups)}

    def speakers(self) -> set[str]:
        """Who a window line may come from: Dom, the owner, or a friend."""
        return {"dom", "owner", *(f"friend.{key}" for key in self.friends)}


def _unknown_switch(model: type[BaseModel], table: dict[str, Any], prefix: str = "") -> str | None:
    """The first key of `table` that names no field of `model` (descending into nested config tables)."""
    for key, value in table.items():
        path = prefix + key
        field = model.model_fields.get(key)
        if field is None:
            if path in CONFIG_READ_KEYS:
                continue
            return path
        inner = field.annotation
        if isinstance(value, dict) and isinstance(inner, type) and issubclass(inner, BaseModel):
            if found := _unknown_switch(inner, value, path + "."):
                return found
    return None


# Cases ------------------------------------------------------------------------------------------------------------

class Budget(_Strict):
    """The published budget of spec §7.1; the report shows actuals beside it."""

    output_tokens: int = Field(gt=0)
    seconds_20: float = Field(gt=0)  # expected seconds at 20 tokens/s
    seconds_60: float = Field(gt=0)  # and at 60


class Reply(_Strict):
    """A scripted or pinned answer: `content`, `tool_calls` (`{name, arguments}`), or an HTTP `status` with a `body`.
    `stream` sends it as server-sent events, with `delays_ms[i]` before chunk *i*."""

    content: str | None = None
    tool_calls: list[dict[str, Any]] | None = None
    status: int | None = None
    body: str | dict[str, Any] | None = None
    stream: bool = False
    delays_ms: list[int] = []

    @model_validator(mode="after")
    def _shape(self) -> Reply:
        if self.status is not None:
            if self.content is not None or self.tool_calls is not None:
                raise ValueError("a status reply carries a body, not content or tool calls")
        elif self.content is None and not self.tool_calls:
            raise ValueError("a reply needs content, tool_calls or a status")
        elif self.body is not None:
            raise ValueError("body is only for a status reply")
        for call in self.tool_calls or ():
            if not isinstance(call.get("name"), str) or set(call) - {"name", "arguments"}:
                raise ValueError("a tool call is {name, arguments}")
            if not isinstance(call.get("arguments", {}), dict | str):
                raise ValueError("tool call arguments are a table or a JSON string")
        if any(delay < 0 for delay in self.delays_ms):
            raise ValueError("delays_ms are not negative")
        return self


class Script(_Strict):
    replies: list[Reply] = Field(min_length=1)


class Check(BaseModel):
    """One check of a case. Every key besides these is an argument of the check's kind (`args`)."""

    model_config = ConfigDict(extra="allow", frozen=True)

    id: str
    kind: str
    hard: bool = False
    owner: Literal["model", "dom", "server"] = "model"  # who a fix would touch
    hint: str = ""  # a fixed sentence naming the constant or function a fix would touch

    @property
    def args(self) -> dict[str, Any]:
        return dict(self.model_extra or {})


class Line(BaseModel):
    """A window line or the newest message: who said it (a cast speaker), the text, and how long `ago`."""

    model_config = ConfigDict(extra="allow", frozen=True)

    who: str
    text: str = ""
    ago: str | None = None


class Case(_Strict):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    id: str
    section: Literal["chat", "tools", "repair", "composed", "background", "speed", "social"]
    tier: Literal["quick", "full"]
    driver: str
    chat: str
    at: datetime
    level: Level | None = None
    think_more: bool | None = None
    prompt_has: list[str] = []
    covers: list[str] = []
    history: list[Line] = []
    message: Line | None = None
    seed: dict[str, Any] = {}
    config: dict[str, Any] = {}
    jev: dict[str, Any] = {}
    search: dict[str, Any] = {}
    pinned: list[Reply] = []
    max_calls: int | None = Field(None, ge=1)
    budget: Budget | None = None
    checks: list[Check] = Field([], alias="check")
    scripted: Script | None = None
    scripted_bad: Script | None = None
    samples: int | None = Field(None, ge=1)

    @field_validator("at")
    @classmethod
    def _aware(cls, at: datetime) -> datetime:
        if at.tzinfo is None:
            raise ValueError("at needs a UTC offset")
        return at

    @model_validator(mode="after")
    def _rules(self) -> Case:
        prefix, _, name = self.id.partition(".")
        if prefix != self.section or not (_FIT_NAME if self.driver == "tool_fit" else _NAME).fullmatch(name):
            raise ValueError(f"the id must be {self.section}.{'fit.' if self.driver == 'tool_fit' else ''}<name>")
        if self.driver in LEVEL_DRIVERS and self.level is None:
            raise ValueError(f"a {self.driver} case needs a level")
        if self.driver not in LEVEL_DRIVERS and (self.level is not None or self.think_more is not None):
            raise ValueError(f"a {self.driver} case sends no level, so it takes no level or think_more")
        if self.tier == "quick" and (self.budget is None or self.max_calls is None):
            raise ValueError("a quick case needs a budget and max_calls")
        ids = [check.id for check in self.checks]
        if len(ids) != len(set(ids)):
            raise ValueError("check ids repeat")
        return self

    def constants(self) -> list[str]:
        """The Dom constants the checks name (`"dom.reminders.MODEL_TIMEOUT"`), resolved at run time."""
        return sorted({value for check in self.checks for value in _strings(check.args) if CONSTANT.fullmatch(value)})


# Loading ----------------------------------------------------------------------------------------------------------

def bench_root() -> Path:
    """The checkout the bench runs from: cases and the public-data patterns are read from it, never from the wheel."""
    if not (CHECKOUT / FIXTURES / "cast.toml").is_file() or not (CHECKOUT / "scripts" / "check_public.py").is_file():
        raise RuntimeError("dom bench runs from a Dom checkout (uv run dom bench ... in the repository): "
                           "this install has no tests/fixtures/bench")
    return CHECKOUT


def load_cast(folder: Path | None = None) -> Cast:
    folder = folder or bench_root() / FIXTURES
    raw = read_toml(folder / "cast.toml", "cast")
    if kind := _private_kind(raw):
        raise ValueError(f"cast: the cast holds {kind}")
    try:
        return Cast.model_validate(raw)
    except ValidationError as error:
        raise ValueError(f"cast: {_errors(error)}") from None


def load_cases(tier: str, ids: list[str] | tuple[str, ...] | None = None, *, folder: Path | None = None) -> list[Case]:
    """Every case of `tier` (`quick`, or `full` for all of them) in section order, or only `ids`, all checked."""
    if tier not in ("quick", "full"):
        raise ValueError(f"unknown tier {tier!r}")
    folder = folder or bench_root() / FIXTURES
    cast = load_cast(folder)
    loaded: list[Case] = []
    files = [path for path in sorted(folder.glob("*.toml")) if path.name not in NOT_SECTIONS]
    if (folder / FIT_FILE).is_file():
        files.append(folder / FIT_FILE)
    for path in files:
        data = read_toml(path, path.name)
        if data.get("synthetic") is not True:
            raise ValueError(f"{path.name}: a case file says synthetic = true")
        key = "fit" if path.name == FIT_FILE else "case"
        if extra := sorted(set(data) - {"synthetic", key}):
            raise ValueError(f"{path.name}: unknown top-level keys {', '.join(extra)}")
        if key == "fit":
            from dom.bench.drivers.tool_fit import fit_cases  # here: the driver modules import this one

            raws = fit_cases(data)
        else:
            raws = data.get("case", [])
        for index, raw in enumerate(raws, start=1):
            case = parse_case(raw, f"{path.name} {key} {index}", cast)
            if any(case.id == other.id for other in loaded):
                raise ValueError(f"{case.id}: the id is used twice")
            loaded.append(case)
    loaded.sort(key=lambda case: SECTIONS.index(case.section))  # stable: file order within a section
    if ids is not None:
        known = {case.id for case in loaded}
        if missing := [case_id for case_id in ids if case_id not in known]:
            raise ValueError(f"{', '.join(missing)}: no such case")
        loaded = [case for case in loaded if case.id in ids]
    return [case for case in loaded if tier == "full" or case.tier == "quick"]


def resolve(dotted: str) -> Any:
    """The value of a Dom constant named like `"dom.reminders.MODEL_TIMEOUT"`."""
    if not CONSTANT.fullmatch(dotted):
        raise ValueError(f"{dotted!r} does not name a dom constant")
    parts = dotted.split(".")
    for cut in range(len(parts) - 1, 0, -1):
        module_name = ".".join(parts[:cut])
        try:
            value: Any = importlib.import_module(module_name)
        except ModuleNotFoundError as error:
            if error.name and (module_name == error.name or module_name.startswith(error.name + ".")):
                continue  # not a module: a shorter prefix may be
            raise
        try:
            for name in parts[cut:]:
                value = getattr(value, name)
        except AttributeError:
            raise ValueError(f"{dotted} does not resolve") from None
        return value
    raise ValueError(f"{dotted} does not resolve")


def case_hash(case: Case) -> str:
    """The case's identity: the parsed case plus the current values of the Dom constants it names (spec §11.1)."""
    payload = {
        "case": case.model_dump(mode="json"),
        "constants": {name: repr(resolve(name)) for name in case.constants()},
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def selection_manifest(cases: list[Case]) -> list[tuple[str, str]]:
    """The case-selection manifest: sorted `(id, case_hash)` pairs. Two runs compare only when theirs are equal."""
    return sorted((case.id, case_hash(case)) for case in cases)


def parse_case(raw: Any, where: str, cast: Cast) -> Case:
    from dom.bench import checks, drivers  # here, not at the top: the check and driver modules import this one

    if not isinstance(raw, dict):
        raise ValueError(f"{where}: a case is a table")
    case_id = raw.get("id") if isinstance(raw.get("id"), str) and not _private_kind(raw["id"]) else where
    if kind := _private_kind(raw):
        raise ValueError(f"{case_id}: the case text holds {kind}")
    try:
        case = Case.model_validate(raw)
    except ValidationError as error:
        raise ValueError(f"{case_id}: {_errors(error)}") from None
    problems = []
    if case.chat not in cast.chat_keys():
        problems.append(f"chat {case.chat!r} is not a cast key")
    speakers = cast.speakers()
    if any(line.who not in speakers for line in [*case.history, *filter(None, [case.message])]):
        problems.append("a window line comes from someone not in the cast")
    if case.driver not in drivers.DRIVERS:
        problems.append(f"driver {case.driver!r} is not registered")
    problems += [f"check {check.id}: kind {check.kind!r} is not registered"
                 for check in case.checks if check.kind not in checks.CHECKS]
    for name in case.constants():
        try:
            resolve(name)
        except ValueError as error:
            problems.append(str(error))
    if problems:
        raise ValueError(f"{case.id}: {'; '.join(problems)}")
    return case


def read_toml(path: Path, label: str) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ValueError(f"{label}: cannot read {path.name} ({type(error).__name__})") from None


def _errors(error: ValidationError) -> str:
    return "; ".join(f"{'.'.join(map(str, item['loc'])) or 'case'}: {item['msg']}" for item in error.errors())


# The privacy screen -----------------------------------------------------------------------------------------------

@functools.cache
def _public_check() -> ModuleType:
    """`scripts/check_public.py`, imported for its patterns, so cases are screened exactly as the repo is."""
    path = bench_root() / "scripts" / "check_public.py"
    spec = importlib.util.spec_from_file_location("dom_bench_check_public", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _private_kind(value: Any) -> str | None:
    """What kind of personal-looking text `value` holds, if any. The value itself is never named."""
    patterns = _public_check()
    for text in _strings(value, keys=True):
        for match in patterns.EMAIL.finditer(text):
            if not patterns.EXAMPLE_EMAIL_DOMAIN.fullmatch(match.group().rsplit("@", 1)[1].lower()):
                return "an email address"
        text = patterns.EMAIL.sub(lambda match: " " * len(match.group()), text)
        if patterns.HANDLE.search(text):
            return "a Telegram-style handle"
        if patterns.TELEGRAM_ID.search(text):
            return "a number of 8 or more digits"
        if patterns.IPV4.search(text) or patterns.IPV6.search(text):
            return "an IP address"
    return None


def _strings(value: Any, *, keys: bool = False) -> Iterator[str]:
    """Every string in a parsed TOML value (and every integer, as text), with table keys when `keys`."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, int) and not isinstance(value, bool):
        yield str(value)
    elif isinstance(value, dict):
        for key, inner in value.items():
            if keys:
                yield str(key)
            yield from _strings(inner, keys=keys)
    elif isinstance(value, list | tuple):
        for inner in value:
            yield from _strings(inner, keys=keys)
