"""Provider onboarding uses the same role validation and key pairing as Settings."""

from __future__ import annotations

import sqlite3

from dom import doctor
from dom.adapters import adapter_for
from dom.config import ProviderEndpoint, starter_config
from dom.onboarding.engine import (
    Changes, Context, Field, Choice, SetupError, SetupStep, StepState, TestResult, Values,
    edit_config, save_secrets, validate_secret,
)
from dom.onboarding.notices import ZDR_NOTICE
from dom.onboarding.steps.credentials import configured_secret
from dom.store import Store
from dom.store.store import OutdatedDatabase
from dom.usage import Usage, area_of, is_local_url
from dom.web.model_settings import (
    PROVIDER_PRESETS, ProviderInput, _check_keys, _validate_slot_for_role, set_role,
)

OPENROUTER_KEY = "OPENROUTER_API_KEY"
CHAT_PRESETS = {preset.name: preset for preset in PROVIDER_PRESETS if preset.type == "chat" and preset.api_key_env}
SEARCH_PRESETS = {preset.kind: preset for preset in PROVIDER_PRESETS if preset.type == "search"}


def _key(ctx: Context, values: Values, name: str | None) -> str | None:
    if not name:
        return None
    key = values.get("key") or ctx.config.secret(name)
    if not key:
        raise SetupError("Set the provider's key before continuing.")
    validate_secret(name, key)
    return key


async def _openrouter_probe(ctx: Context, values: Values) -> TestResult:
    assert ctx.http is not None
    check = await doctor._spend(ctx.http, OPENROUTER_KEY, _key(ctx, values, OPENROUTER_KEY), required=True)
    detail = check.detail if check.status == "fail" else f"{check.detail} Tip: set a credit limit on this key."
    return TestResult(check.status, detail)


OPENROUTER = SetupStep(
    "openrouter.key", "models", "OpenRouter key for Jev and the starter model routes",
    lambda _ctx, _values: [Field("key", "OpenRouter key", "secret", secret_env=OPENROUTER_KEY, required=True)],
    lambda ctx: configured_secret(ctx, OPENROUTER_KEY),
    lambda ctx, values: Changes(save_secrets(ctx.home, {OPENROUTER_KEY: values["key"]}) if values.get("key") else False),
    lambda ctx, values: _key(ctx, values, OPENROUTER_KEY), _openrouter_probe,
)


def _starter(role: str) -> ProviderEndpoint:
    return ProviderEndpoint.model_validate(starter_config()["models"][role])


def _chat_fields(ctx: Context, values: Values) -> list[Field]:
    current = ctx.config.models.get("chat")
    choices = [Choice("OpenRouter", "OpenRouter (zero data retention)"), Choice("local", "Server on your network")]
    choices.extend(Choice(name, name) for name in CHAT_PRESETS if name != "OpenRouter")
    if current:
        choices.insert(0, Choice("keep", "Keep current chat provider"))
    default = "OpenRouter" if current is None else "keep"
    # A ModelEndpoint also has fallbacks, so compare its actual route when deciding whether to offer the starter.
    if ctx.first_run and current and current.model_dump(exclude={"fallbacks"}) == _starter("chat").model_dump():
        default = "OpenRouter"
    fields = [Field("provider", "Chat provider", "choice", default, tuple(choices))]
    provider = values.get("provider", default)
    if provider == "keep":
        if current and current.api_key_env and current.api_key_env != OPENROUTER_KEY:
            fields.append(Field("key", "Chat provider key", "secret", secret_env=current.api_key_env, required=True))
        return fields
    if provider == "local":
        fields.extend([
            Field("url", "Local server API URL", default=current.base_url if current and is_local_url(current.base_url) else "http://localhost:11434/v1"),
            Field("model", "Chat model ID", default=current.model if current and is_local_url(current.base_url) else None, required=True),
            Field("auth", "Use an API key", "bool", "yes" if current and is_local_url(current.base_url) and current.api_key_env else "no",
                  (Choice("yes", "Yes"), Choice("no", "No"))),
        ])
        if values.get("auth", fields[-1].default) == "yes":
            name = current.api_key_env if current and is_local_url(current.base_url) and current.api_key_env else "MODEL_API_KEY"
            fields.append(Field("key", "Local server key", "secret", secret_env=name, required=True))
    elif preset := CHAT_PRESETS.get(provider):
        default_model = _starter("chat").model if provider == "OpenRouter" else preset.model
        if current and current.base_url == preset.base_url:
            default_model = current.model
        fields.append(Field("model", "Chat model ID", default=default_model, required=True))
        if provider != "OpenRouter":
            fields.append(Field("key", "Chat provider key", "secret", secret_env=preset.api_key_env, required=True))
    return fields


def _search_fields(ctx: Context, values: Values) -> list[Field]:
    current = ctx.config.models.get("search")
    default = current.provider if current and current.provider else "openrouter"
    choices = (Choice("openrouter", "OpenRouter"), *(Choice(preset.kind, preset.name) for preset in SEARCH_PRESETS.values()))
    fields = [Field("provider", "Search provider", "choice", default, choices)]
    provider = values.get("provider", default)
    if preset := SEARCH_PRESETS.get(provider):
        if provider == "searxng":
            fields.append(Field("url", "SearXNG API URL", default=current.base_url if current and current.provider == provider else None, required=True))
        elif provider != "openrouter":
            name = current.api_key_env if current and current.provider == provider and current.api_key_env else preset.api_key_env
            fields.append(Field("key", "Search provider key", "secret", secret_env=name, required=True))
    return fields


def _endpoint(ctx: Context, role: str, values: Values) -> ProviderEndpoint:
    current = ctx.config.models.get(role)
    choice = values.get("provider")
    if role == "triage" or choice == "keep":
        if not current:
            raise SetupError("Configure this model route before continuing.")
        candidate = ProviderInput(**current.model_dump(exclude={"fallbacks"}))
    else:
        fields = _chat_fields(ctx, values) if role == "chat" else _search_fields(ctx, values)
        answers = {item.name: values.get(item.name, item.default or "") for item in fields}
        choice = answers["provider"]
        key_env = next((item.secret_env for item in fields if item.kind == "secret"), None)
        if role == "chat":
            address = answers["url"] if choice == "local" else CHAT_PRESETS[choice].base_url
            if choice == "local" and not is_local_url(address):
                raise SetupError("Use a local, private or tailnet address for a server on your network.", "url")
            model = answers["model"]
            if choice == "OpenRouter":
                key_env = OPENROUTER_KEY
            candidate = ProviderInput(base_url=address, model=model, api_key_env=key_env)
        else:
            if choice == "openrouter":
                candidate = ProviderInput(**(
                    current.model_dump(exclude={"fallbacks"}) if current and current.provider in (None, "openrouter")
                    else _starter("search").model_dump()
                ))
            else:
                preset = SEARCH_PRESETS[choice]
                candidate = ProviderInput(
                    base_url=answers.get("url") or (current.base_url if current and current.provider == choice else preset.base_url),
                    provider=choice, api_key_env=key_env,
                )
        if current and (candidate.base_url, candidate.model, candidate.api_key_env, candidate.provider) == (
            current.base_url, current.model, current.api_key_env, current.provider,
        ):
            candidate = ProviderInput(**current.model_dump(exclude={"fallbacks"}))
    candidate = _validate_slot_for_role(role, candidate)
    _check_keys(ctx.config, [candidate])
    _key(ctx, values, candidate.api_key_env)
    return candidate


def _validate(ctx: Context, role: str, values: Values) -> None:
    try:
        _endpoint(ctx, role, values)
    except (ValueError, KeyError) as exc:
        if isinstance(exc, SetupError):
            raise
        raise SetupError("Check the provider URL, model ID and the existing key's host pairing.") from exc


def _save(ctx: Context, role: str, values: Values) -> Changes:
    endpoint = _endpoint(ctx, role, values)
    current = ctx.config.models.get(role)
    keys = {endpoint.api_key_env: values["key"]} if endpoint.api_key_env and values.get("key") else {}

    def mutate(document) -> None:
        if current is None or endpoint.model_dump() != current.model_dump(exclude={"fallbacks"}):
            if "models" not in document:
                document["models"] = {}
            set_role(document, role, [endpoint, *(current.fallbacks if current else ())])

    return Changes(edit_config(ctx.home, mutate, secrets=keys, expected=ctx.config))


async def _probe(ctx: Context, role: str, values: Values) -> TestResult:
    assert ctx.http is not None
    endpoint = _endpoint(ctx, role, values)
    key = _key(ctx, values, endpoint.api_key_env)
    try:
        store = Store(ctx.home, ctx.config.owner_id)
    except (OSError, sqlite3.Error, OutdatedDatabase) as exc:
        raise SetupError("Could not open the usage ledger. Check the instance database before testing.") from exc
    try:
        usage = Usage(store)
        if not is_local_url(endpoint.base_url) and await usage.over_cap(
            ctx.config, None, area=area_of(role), notify_owner=False,
        ):
            raise SetupError("The spend cap has been reached. Run the test when there is room again.")
        check = await doctor._model(ctx.http, role, endpoint, key, usage=usage)
    finally:
        store.close()
    notice = role == "chat" and adapter_for(endpoint.base_url).name != "openrouter" and not is_local_url(endpoint.base_url)
    return TestResult(check.status, check.detail, (ZDR_NOTICE,) if notice else ())


def _state(ctx: Context, role: str) -> StepState:
    route = ctx.config.models.get(role)
    if not route:
        return StepState(False, "No route configured.")
    key_set = not route.api_key_env or bool(ctx.config.secret(route.api_key_env))
    detail = route.model if role != "search" else (route.provider or "openrouter")
    return StepState(key_set, detail or "Configured.")


CHAT = SetupStep(
    "models.chat", "models", "Chat model", _chat_fields, lambda ctx: _state(ctx, "chat"),
    lambda ctx, values: _save(ctx, "chat", values), lambda ctx, values: _validate(ctx, "chat", values),
    lambda ctx, values: _probe(ctx, "chat", values), notices_once=(ZDR_NOTICE,), defaulted=True,  # the starter route
)
JEV = SetupStep(
    "models.triage", "models", "Jev decisions", lambda _ctx, _values: [], lambda ctx: _state(ctx, "triage"),
    lambda _ctx, _values: Changes(), lambda ctx, values: _validate(ctx, "triage", values),
    lambda ctx, values: _probe(ctx, "triage", values), defaulted=True,
)
SEARCH = SetupStep(
    "models.search", "search", "Web search", _search_fields, lambda ctx: _state(ctx, "search"),
    lambda ctx, values: _save(ctx, "search", values), lambda ctx, values: _validate(ctx, "search", values),
    lambda ctx, values: _probe(ctx, "search", values), tier="optional",
)
