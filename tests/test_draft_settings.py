"""Settings saves preserve `stream_draft_page` overrides on matching endpoints and models."""

from __future__ import annotations

import tomllib

from dom.config import ProviderEndpoint, validate_config
from dom.web.model_settings import ModelUpdate, Snapshot, _provider_view, _save

LOCAL_PRIMARY = {"base_url": "http://localhost:8000/v1", "model": "default"}
LOCAL_FALLBACK = {"base_url": "http://home:8000/v1", "model": "alias-b"}
LEGACY_FALLBACK = {"base_url": "http://backup:8000/v1", "model": "legacy-alias"}


def _snapshot(tmp_path, text: str) -> Snapshot:
    return Snapshot(validate_config(tmp_path, tomllib.loads(text)), text)


def test_stream_draft_page_survives_omitted_save_and_reorder(tmp_path):
    text = """
[models.chat]
base_url = "http://localhost:8000/v1"
model = "default"
input = ["text", "image"]
stream_draft_page = true

[[models.chat.fallbacks]]
base_url = "http://home:8000/v1"
model = "alias-b"
stream_draft_page = false

[models.media]
base_url = "http://localhost:8001/v1"
model = "media-model"
"""
    current = _snapshot(tmp_path, text)
    assert _provider_view(current.config, current.config.providers("chat")[0], role="chat").stream_draft_page is True
    assert _provider_view(current.config, current.config.providers("chat")[1], role="chat").stream_draft_page is False
    assert _provider_view(current.config, current.config.providers("media")[0], role="media").stream_draft_page is None

    # Save omits stream_draft_page and input on both slots, and reorders them.
    update = ModelUpdate(revision=current.revision, role="chat", primary=LOCAL_FALLBACK, fallbacks=[LOCAL_PRIMARY])
    saved = _save(current, update)
    models = tomllib.loads(saved.text)["models"]
    assert models["chat"]["stream_draft_page"] is False
    assert models["chat"]["fallbacks"][0]["stream_draft_page"] is True
    assert models["chat"]["fallbacks"][0]["input"] == ["text", "image"]


def test_stream_draft_page_does_not_drift_to_other_model_or_endpoint(tmp_path):
    text = """
[models.chat]
base_url = "http://localhost:8000/v1"
model = "default"
stream_draft_page = true
"""
    current = _snapshot(tmp_path, text)
    other_model = {"base_url": "http://localhost:8000/v1", "model": "other-model"}
    other_endpoint = {"base_url": "http://localhost:8002/v1", "model": "default"}
    saved = _save(current, ModelUpdate(revision=current.revision, role="chat", primary=other_model, fallbacks=[other_endpoint]))
    chat = tomllib.loads(saved.text)["models"]["chat"]
    assert "stream_draft_page" not in chat
    assert "stream_draft_page" not in chat["fallbacks"][0]


def test_explicit_stream_draft_page_false_and_true_win_over_saved(tmp_path):
    text = """
[models.chat]
base_url = "http://localhost:8000/v1"
model = "default"
stream_draft_page = true
"""
    current = _snapshot(tmp_path, text)
    turned_off = _save(
        current,
        ModelUpdate(revision=current.revision, role="chat", primary={**LOCAL_PRIMARY, "stream_draft_page": False}, fallbacks=[]),
    )
    assert tomllib.loads(turned_off.text)["models"]["chat"]["stream_draft_page"] is False

    turned_on = _save(
        turned_off,
        ModelUpdate(revision=turned_off.revision, role="chat", primary={**LOCAL_PRIMARY, "stream_draft_page": True}, fallbacks=[]),
    )
    assert tomllib.loads(turned_on.text)["models"]["chat"]["stream_draft_page"] is True


def test_legacy_fallback_fold_preserves_stream_draft_page(tmp_path):
    text = """
[models.chat]
base_url = "http://localhost:8000/v1"
model = "default"

[models.fallback]
base_url = "http://backup:8000/v1"
model = "legacy-alias"
stream_draft_page = true

[models.media]
base_url = "http://localhost:8001/v1"
model = "media-model"
"""
    current = _snapshot(tmp_path, text)

    # Chat save drops [models.fallback] and preserves its override when omitted on the same slot.
    chat_saved = _save(
        current,
        ModelUpdate(revision=current.revision, role="chat", primary=LOCAL_PRIMARY, fallbacks=[LEGACY_FALLBACK]),
    )
    chat_models = tomllib.loads(chat_saved.text)["models"]
    assert "fallback" not in chat_models
    assert chat_models["chat"]["fallbacks"][0]["stream_draft_page"] is True

    # Non-chat save folds [models.fallback] into chat.fallbacks preserving stream_draft_page.
    media_saved = _save(
        current,
        ModelUpdate(
            revision=current.revision,
            role="media",
            primary=ProviderEndpoint(base_url="http://localhost:8001/v1", model="media-model-2").model_dump(exclude_none=True),
            fallbacks=[],
        ),
    )
    media_models = tomllib.loads(media_saved.text)["models"]
    assert "fallback" not in media_models
    assert media_models["chat"]["fallbacks"][0]["stream_draft_page"] is True
