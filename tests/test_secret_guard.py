"""The pasted-secret guard: what it masks, what it leaves alone, and what the owner is offered in their DM."""

import json
import re
import urllib.parse
from datetime import datetime, timezone

import pytest
from aiogram.exceptions import TelegramBadRequest

from dom.config import WebConfig
from dom.models import IncomingMessage
from dom.secret_guard import mask, screen
from dom.secret_patterns import API_KEY
from dom.telegram import handlers
from dom.tracer import Secrets
from tghelpers import FRIEND, GROUP, OWNER

# All made up, and built in pieces so the public-data scan does not read them as real.
SK_KEY = "sk-or-v1-" + "9f8e7d6c" * 4
TAVILY = "tvly-" + "AbCdEfGh" * 3
HF = "hf_" + "AbCdEfGh" * 3
BOT = "1234567" + "89:" + "AAEhBP0a" * 5
BEARER = "Bearer " + "eyJhbGciOiJIUzI1NiJ9" + ".e30.abc_def-123"
GEMINI = "AIza" + "SyAbCdEf" * 4 + "xyz"
JWT = "eyJhbGciOiJIUzI1NiJ9" + ".eyJzdWIiOiIxMjM0NTY3ODkwIn0" + ".dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
PEM = "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAABG5vbmU\n-----END OPENSSH PRIVATE KEY-----"
SHAPES = [
    SK_KEY, TAVILY, HF, BOT, BEARER, "Basic dXNlcjpwYXNzd29yZDEyMw==", GEMINI, JWT, PEM,
    "Authorization: Token abc123def456ghi789", "Cookie: session=abcdef123456ghij", "ghp_" + "AbCdEfGh" * 4,
    "github_pat_" + "AbCdEfGh" * 4, "AKIA" + "ABCDEFGH" * 2, "xoxb-" + "12345" + "67890-abcdefghij", "sk_live_" + "AbCdEfGh" * 3,
    "OPENAI_API_KEY=" + "abcd1234" * 4, "MY_SERVICE_PASSWORD=correcthorse9",
]
# Words a loose pattern would take for a credential: they must pass untouched, and never get a message deleted.
LOOKALIKES = [
    "I need the basic overview of the plan.", "Bearer" + " of bad news here.", "The Authorization: header is missing.",
    "basic idea is fine", "Cookie: chocolate chip batch 2 for the party tomorrow",
    "set SESSION_TTL=3600 and PASSWORD=changeme in the sample file",
]
ORDINARY = [
    "Meet me at https://example.org/a/very/long/path/to/the/page-with-a-long-name?x=1&y=2",
    "The internationalization of telecommunications infrastructure is extraordinarily complicated.",
    "order " + "1234567" + "890123 shipped, tracking 1Z999AA10123456784",
    "commit 82ffb0792a9531a9217aa7cc9ec319bdb296418b is the one",
    "id 123e4567-e89b-12d3-a456-" + "4266" + "1417" + "4000 and 2026-12-08T10:00:00+00:00",
    "user_name_with_many_underscores_in_it and CONSTANT_NAME_THAT_IS_LONG_ENOUGH",
    "https://t.me/c/" + "12345" + "67890/12 and +65 9123 4567",
    "I rotated my keys, the token expired, and the password is in the vault.",
]


def incoming(chat_id=OWNER, text="hello", *, chat_type=None, is_bot=False, msg_id=41):
    return IncomingMessage(
        chat_id=chat_id, chat_type=chat_type or ("private" if chat_id > 0 else "group"), chat_title="Chat",
        msg_id=msg_id, sender_id=OWNER if chat_id == OWNER else FRIEND, sender_handle=None, sender_name="Fran",
        is_bot=is_bot, text=text, reply_to=None, media=None, date=datetime(2026, 1, 1, 12, tzinfo=timezone.utc),
    )


def online(app):
    app.config = app.config.model_copy(update={"web": WebConfig(public_url="https://dom.example.org")})
    return app


@pytest.mark.parametrize("shape", SHAPES)
def test_every_credential_shape_is_masked(shape):
    masked, count = mask(f"here you go: {shape} thanks", Secrets())
    assert count >= 1 and "[redacted]" in masked and masked.startswith("here you go: ")
    assert re.split(r"[ =:\n]", shape.rstrip("="))[-1] not in masked and "b3BlbnNz" not in masked
    # A header line and a private key's block take what follows them on the line, or to the end of the text.
    assert masked.endswith(" thanks") or shape.startswith(("Authorization", "Cookie")) or "PRIVATE KEY" in shape


@pytest.mark.parametrize("text", [*ORDINARY, *LOOKALIKES])
def test_ordinary_text_passes_untouched(text):
    assert mask(text, Secrets()) == (text, 0)


@pytest.mark.parametrize("text", [
    "密钥" + SK_KEY, SK_KEY + "这个是我的", "token是" + BOT + "，谢谢", "clé:" + SK_KEY + "é", "Authorization: Bearer " + "é" + SK_KEY,
])
def test_a_key_beside_other_scripts_is_still_masked(text):
    masked, count = mask(text, Secrets())
    assert count >= 1 and SK_KEY not in masked and BOT not in masked


def test_a_key_shape_the_tracer_finds_is_one_this_finds():
    assert API_KEY.search(SK_KEY) and mask(SK_KEY, Secrets())[1] == 1


def test_a_short_value_in_the_instances_env_is_left_in_the_text():
    assert mask("the port is 8080 and abc", Secrets(short=("8080", "abc")))[1] == 0


def test_the_instances_own_keys_are_masked_in_every_encoding_it_may_arrive_in():
    key = "plain value with spaces & symbols/1"
    secrets = Secrets(long=(key,))
    masked, count = mask(f"key={key} json={json.dumps(key)[1:-1]} url={urllib.parse.quote(key, safe='')}", secrets)
    assert count == 3 and key not in masked and "&" not in masked.replace("[redacted]", "")


async def test_a_key_in_the_owners_dm_is_masked_deleted_and_the_secure_card_offered(make_app):
    app = online(make_app())

    shown = await screen(app, incoming(text=f"my key is {SK_KEY}"))

    assert shown.text == "my key is [redacted]"
    assert app.bot.of("delete", OWNER) == [("delete", OWNER, 41)]
    card = app.bot.of("send", OWNER)[-1]
    assert "Not read or kept, and your message is removed" in card[2]
    assert card[3]["reply_markup"].inline_keyboard[0][0].url.startswith("https://dom.example.org/app/secret#t=")
    assert SK_KEY not in json.dumps(app.bot.calls, default=str)
    assert await app.store.pending_secret_requests("2026-01-01T12:00:00+00:00") != []


@pytest.mark.parametrize("text", LOOKALIKES)
async def test_a_message_that_only_looks_like_a_credential_is_left_alone_and_nothing_is_deleted(make_app, text):
    app = online(make_app())
    message = incoming(text=text)

    assert await screen(app, message) is message
    assert app.bot.calls == []


async def test_a_loose_match_with_a_real_looking_value_in_the_dm_is_still_deleted(make_app):
    app = online(make_app())

    shown = await screen(app, incoming(text="curl -H 'Authorization: Bearer " + "eyJhbGciOiJIUzI1NiJ9abcd1234efgh'"))

    assert "eyJhbGci" not in shown.text and app.bot.of("delete", OWNER)


async def test_a_masked_message_stores_without_the_key_anywhere(make_app):
    app = online(make_app())
    shown = await screen(app, incoming(text=f"key: {SK_KEY}"))

    await handlers.record_incoming(app, shown)

    dump = "\n".join(app.store._conn.iterdump())
    assert SK_KEY not in dump and "key: [redacted]" in dump
    assert not any(SK_KEY in path.read_text(errors="ignore") for path in app.home.root.rglob("*.jsonl"))


async def test_a_message_that_cannot_be_deleted_is_still_masked_and_the_owner_is_asked_to_delete_it(make_app):
    app = online(make_app())
    app.bot.delete_error = TelegramBadRequest(method=None, message="message can't be deleted")

    shown = await screen(app, incoming(text=SK_KEY))

    assert shown.text == "[redacted]"
    assert "Please delete your message" in app.bot.of("send", OWNER)[-1][2]


async def test_a_refused_card_falls_back_to_a_plain_notice(make_app):
    app = online(make_app())

    async def refuse(**kw):
        raise ValueError("The owner recently dismissed a secret request; wait before asking again.")

    app.secret_requests.create = refuse

    shown = await screen(app, incoming(text=SK_KEY))

    assert shown.text == "[redacted]"
    notice = app.bot.of("send", OWNER)[-1]
    assert "didn't read or keep it" in notice[2] and SK_KEY not in notice[2]


async def test_an_offer_that_fails_never_unmasks_the_message(make_app, monkeypatch, caplog):
    app = online(make_app())

    async def explode(*a, **kw):
        raise RuntimeError(f"telegram is down, said {SK_KEY}")

    monkeypatch.setattr("dom.secret_guard.send_notice", explode)
    app.secret_requests.create = explode
    app.bot.delete_message = explode

    shown = await screen(app, incoming(text=SK_KEY))

    assert shown.text == "[redacted]"
    assert SK_KEY not in caplog.text


@pytest.mark.parametrize("chat_id", [FRIEND, GROUP])
async def test_other_chats_are_masked_silently(make_app, chat_id):
    app = online(make_app())

    shown = await screen(app, incoming(chat_id, f"token {SK_KEY}"))

    assert shown.text == "token [redacted]"
    assert app.bot.calls == []


async def test_dom_own_messages_are_masked_without_a_notice(make_app):
    app = online(make_app())

    shown = await screen(app, incoming(text=f"you sent {SK_KEY}", is_bot=True))

    assert shown.text == "you sent [redacted]" and app.bot.calls == []


async def test_nothing_is_changed_or_sent_when_nothing_matches(make_app):
    app = online(make_app())
    message = incoming(text="Just the Saturday train, thanks.")

    assert await screen(app, message) is message
    assert app.bot.calls == []


async def test_an_env_value_of_the_instance_is_masked_even_when_it_has_no_key_shape(make_app):
    app = online(make_app())
    (app.home.root / ".env").write_text("STUDIO_SERVICE_TOKEN=plain words 12345\n")

    shown = await screen(app, incoming(FRIEND, "it is plain words 12345 ok"))

    assert shown.text == "it is [redacted] ok"
