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


# Credential lines the guard once let through (BS1): (text, the value that must be gone, what must be kept).
VALUE = "abcdefghij12345" + "67890"
PASSWORD = "Hunter2" + "Hunter2xx"
CREDENTIAL_LINES = [
    ("subscriptionKey: " + VALUE, VALUE, "subscriptionKey: "),
    ("PASSWORD=" + PASSWORD, PASSWORD, "PASSWORD="),
    ("TOKEN=" + VALUE, VALUE, "TOKEN="),
    ("SECRET='" + VALUE + "'", VALUE, "SECRET="),
    ("KEY=" + VALUE, VALUE, "KEY="),
    ("APIKEY=" + VALUE, VALUE, "APIKEY="),
    ("export DB_PASSWORD=" + PASSWORD, PASSWORD, "export DB_PASSWORD="),
    ("api_key=" + VALUE, VALUE, "api_key="),
    ("token=" + VALUE, VALUE, "token="),
    ("api_token: " + VALUE, VALUE, "api_token: "),
    ('{"refresh_token": "' + VALUE + '"}', VALUE, '{"refresh_token": "'),
    ("curl -H 'X-Api-Key: " + VALUE + "' https://api.example.org", VALUE, "curl -H 'X-Api-Key: "),
    ("https://api.example.org/v1/items?api_key=" + VALUE + "&page=2", VALUE, "&page=2"),
    ("ya29." + "a0AfH6SMBx" + "Qd8E2kLm9pRt", "a0AfH6SMBx", "here"),
    ("postgres://app:" + "Sup3rSecret" + "Pass@db.example.org:5432/app", "Sup3rSecret", "postgres://app:"),
    ("https://bob:" + "hunter2@example.org/admin", "hunter", "example.org/admin"),
    ("redis://:" + "longpassword@cache.example.org", "longpassword", "redis://:"),
    ("ghp_" + "AbCdEfGh" * 4, "AbCdEfGh", "here"),
    ('{"refreshToken": "' + VALUE + '"}', VALUE, '{"refreshToken": "'),
    ("accessToken=" + VALUE, VALUE, "accessToken="),
    ('apiKey: "' + VALUE + '"', VALUE, 'apiKey: "'),
    ("clientSecret=" + VALUE, VALUE, "clientSecret="),
    ("{'api_key': '" + VALUE + "'}", VALUE, "{'api_key': '"),
    ("PASS=" + PASSWORD, PASSWORD, "PASS="),
    ("DB_PASS=" + PASSWORD, PASSWORD, "DB_PASS="),
    ("connect(token=" + VALUE + "),", VALUE, "connect(token=[redacted]),"),  # the closing `),` stays
    ("https://api.example.org/v1?token=" + VALUE + "#top", VALUE, "#top"),  # a fragment is not part of the value
    ("postgres://app:" + "pa@ss" + "Word1@db.example.org/app", "Word1", "@db.example.org/app"),  # to the last @
    # Tokens made of snake_case-looking parts: a part mixing letters and digits is a token's, not a name's.
    ("DIGITALOCEAN_TOKEN=dop_v1_" + "0f1e2d3c4b5a6978" * 4, "0f1e2d3c", "DIGITALOCEAN_TOKEN="),
    ("SHOPIFY_TOKEN=shpat_" + "0f1e2d3c4b5a6978" * 2, "0f1e2d3c", "SHOPIFY_TOKEN="),
    ("api_key=prod_live_" + "9f8a7b6c" + "5d4e3f2a", "9f8a7b6c", "api_key="),
    ("password=hunter2_" + "hunter2_2024", "hunter2_2024", "password="),  # a password is never a name
    # `#` and `&` belong to a password outside a query string.
    ("DB_PASSWORD=x7Kp2Lm9" + "#qR4zW8vN", "qR4zW8vN", "DB_PASSWORD="),
    ("DB_PASSWORD=Xy7Kp2Lm9Qr4" + "#zW8", "zW8", "DB_PASSWORD="),
    ("POSTGRES_PASSWORD=Tr0ub4dor" + "&3xK9mQ2pL", "3xK9mQ2pL", "POSTGRES_PASSWORD="),
    # Brackets inside a password are not code.
    ("PASSWORD=Pa$$w0rd" + "[2024]secret", "w0rd", "PASSWORD="),
    ("DB_PASSWORD=x7#K(p2" + "!Lm9{qR4zz", "qR4zz", "DB_PASSWORD="),
    # Under a password name nothing is code: a bracket or a call shape is part of the password.
    ("DB_PASSWORD=(x7Fk2" + "!pQ9zLm#4", "pQ9zLm", "DB_PASSWORD="),
    ("DB_PASSWORD=[9fK2m" + "Q7vL4zR8pN", "Q7vL4zR8pN", "DB_PASSWORD="),
    ("DB_PASSWORD={9fK2m" + "Q7vL4zR8pN}", "Q7vL4zR8pN", "DB_PASSWORD="),
    ("ADMIN_PASSWORD=(Adm1n" + "!2024)", "Adm1n", "ADMIN_PASSWORD="),
    ("DB_PASSWORD=Kp9x2Lm7" + "(Qz4!vR", "Kp9x2Lm7", "DB_PASSWORD="),
    ("DB_PASSWORD=Pa55word" + "[2024]x", "Pa55word", "DB_PASSWORD="),
    ("password = hash_password" + "_v2(pw)", "hash_password", "password = "),
    # Elsewhere only a whole name with balanced brackets is code.
    ("token=abc(9fK2m" + "Q7vL4zR8pN", "Q7vL4zR8pN", "token="),
    # Only a whole `$NAME`, `${...}` or `$(...)` is a variable.
    ("PASSWORD=$uperS3" + "cret2024!", "S3cret", "PASSWORD="),
    ("DB_PASSWORD=$3cr3t" + "P@ssw0rd99", "P@ssw0rd99", "DB_PASSWORD="),
    ('password: "$ecure' + '2024Pass!x"', "2024Pass", "password: "),
    # Under a secret or token name a snake_case value or a date is still a value.
    ("JWT_SECRET=my_jwt_" + "secret_2024", "secret_2024", "JWT_SECRET="),
    ("SESSION_SECRET=super_secret_" + "session_key_123", "session_key_123", "SESSION_SECRET="),
    ("SECRET_KEY=change_me_in_" + "production_2024", "production_2024", "SECRET_KEY="),
    ("NEXTAUTH_SECRET=nextauth_secret_2024" + "1210", "secret_2024", "NEXTAUTH_SECRET="),
    ("API_TOKEN=team_alpha_" + "token_2024_12", "token_2024_12", "API_TOKEN="),
    ("API_KEY=live_8273" + "6482" + "7364" + "8273", "6482", "API_KEY="),
    ("secret: 2024-12-10" + "T10:00:00Z", "T10:00:00Z", "secret: "),
    # A dotted or called value is code only when no run in it looks like a credential.
    ("VAULT_TOKEN=hvs.CAESIJlU8dGx2b2" + "xwZ3R3d3h5ejEyMzQ1", "CAESIJlU8dGx2b2", "VAULT_TOKEN="),
    ("VAULT_TOKEN: s.Kx8Hd92kLm3Q" + "p7Zr1Ws5Yt0b", "Kx8Hd92kLm3Q", "VAULT_TOKEN: "),
    ("DOPPLER_TOKEN=dp.st.prd.Xk82kdj3" + "K2kd9Lq01abcd", "Xk82kdj3", "DOPPLER_TOKEN="),
    ("TFE_TOKEN=abcdef1234" + "5678.atlasv1.Xk82kdj3K2kd9Lq01", "atlasv1", "TFE_TOKEN="),
    ("MAPBOX_SECRET_TOKEN=sk.eyJ1IjoiYWJj" + "In0.Xk82kdj3K2kd9Lq01", "Xk82kdj3", "MAPBOX_SECRET_TOKEN="),
    ("SESSION_SECRET=a1b2c3d4e5f6" + ".g7h8", "a1b2c3d4e5f6", "SESSION_SECRET="),
    ("client_secret: abc123def456" + "ghi789.jkl", "ghi789", "client_secret: "),
    ("token=fn(abc123456" + "789xyz)", "789xyz", "token="),
    ("API_KEY=Foo(Xk82kdj3" + "K2kd9Lq01)", "K2kd9Lq01", "API_KEY="),
    # A primary key or a storage account's key is a credential; a sync token inside a longer name is not exempt.
    ("AZURE_STORAGE_KEY=Xk82kdj3K2kd9" + "Lq01abcdEFGH==", "Lq01abcd", "AZURE_STORAGE_KEY="),
    ("COSMOS_PRIMARY_KEY=Xk82kdj3K2kd9" + "Lq01abcdEFGH==", "Lq01abcd", "COSMOS_PRIMARY_KEY="),
    ('"primaryKey": "Xk82kdj3K2kd9' + 'Lq01abcdEFGH="', "Lq01abcd", '"primaryKey": "'),
    ("MY_SYNC_TOKEN_SECRET=Xk82kdj3" + "K2kd9Lq01abcd", "K2kd9Lq01", "MY_SYNC_TOKEN_SECRET="),
    ("async_token=Xk82kdj3" + "K2kd9Lq01abcd", "K2kd9Lq01", "async_token="),
]
# Ordinary text that a loose key shape or name would take for a credential (BS2): left untouched.
NOT_CREDENTIALS = [
    "accessToken: oauth2Client.credentials.access_token,",
    "const accessToken = oauth2Client.credentials.access_token;",
    "clientSecret: oauth2Config.clientSecret,",
    "apiKey: web3Provider.apiKey,",
    "authToken: s3Credentials.sessionToken,",
    "sessionToken: http2Session.token,",
    "secretKey: sha256Digest.hex,",
    "{'api_key': oauth2Client.key}",
    '"apiKey": oauth2Client.key,',
    "accessToken: tokens2024Response.access_token,",
    "see app_abcdefghijklmnopqrstuvwx for the details",
    "write to john_abcdefghijklmnopqrstu@example.org",
    "or to mail_abc123def456ghi789jkl@example.org",
    "the key: 1Z999AA10123456784 is on the label",
    "the monkey=banana1234567890 trick",
    "set PASSWORD=changeme in the sample file",
    "the token expired, the key is lost, and the password is in the vault",
    "https://example.org:8080/path and ssh://git@example.org/repo",
    # Code and data whose name says key or token but whose value is no secret.
    "key = hashlib.sha256(data).hexdigest()",
    "token = tokenizer.encode(text)[0:512]",
    "foreign_key=user_id_12345678",
    "https://example.org/list?sort_key=created_at_2024_12_10",
    "public_key: ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExampleOnlyNotARealKey123",
    "the deadline token: 2024-12-10T10:00:00Z",
    # Code: a call or an index right after a name.
    "api_key = get_key()",
    "token = tokens[0]",
    'secret = os.environ["APP_SECRET_2024"]',
    # A page of results, a variable, a template.
    "pageToken=CAoQ1hHq2Yz8Ab",
    '{"nextPageToken": "CAoQ1hHq2Yz8Ab"}',
    "page_token=CAoQ1hHq2Yz8Ab",
    "PASSWORD=$DB_PASSWORD_2024",
    "api_key=${API_KEY_2024}",
    'password: "{{ secrets.db_password_v2 }}"',
    # A dotted path read from somewhere else.
    "secretAccessKey: process.env.R2_SECRET_ACCESS_KEY,",
    "const apiKey = process.env.OPENAI_API_KEY_V2;",
    "jwtSecret: process.env.JWT_SECRET_2024,",
    # Paging, sync and request ids.
    '{"nextSyncToken": "CPDAlvWDx70CEPDAlvWDx70CGAU="}',
    '{"continuationToken": "eyJ0b2tlbiI6IjEyMzQ1Njc4OTAifQ"}',
    '{"resumeToken": "8263F1A2B3C4D5E6F70001"}',
    '{"idempotencyKey": "order-2024-12-10-0001"}',
    '{"meta": {"next_token": "7140dibdnow9c7btw3w29grvxfcgvpb9n9coehpk7xz5i"}}',
    # A pass that is not a password.
    "Boarding pass: SQ321-2024" + "1210-12A",
    "Season pass: 2024-12-10T09:00",
    "BYPASS: 2024-12-10T10:00:00Z",
    # A name for where a secret is kept, not the secret.
    "localStorageKey: 'dom-dashboard-theme-v2',",
    "existingSecret: my-release-postgresql-2",
    # A snake_case name under a key name.
    "user_id_key=user_id_12345678",
    "cursor_key=created_at_2024_12_10",
    # A camelCase name ending in Key is a credential's only after a credential's word.
    "dataKey: user_profile_settings_v2",
    'i18nKey="menu.items.settings_v2_beta"',
    'rowKey="order-2024-12-10-000123"',
    "tokenizerKey=bert-base-uncased-v2",
    'hotKey: "ctrl+shift+k2024"',
    "cacheKey = `user:${id}:profile1234567890`",
    "sessionStorageKey=dom_theme_v2_2024ab",
    # The code's own closing brackets and punctuation after it.
    "key = hashlib.sha256(data_v2).hexdigest(),",
    "connect(token=get_token_v2()),",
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


@pytest.mark.parametrize(("text", "value", "kept"), CREDENTIAL_LINES)
def test_a_credential_line_is_masked_and_what_is_around_it_kept(text, value, kept):
    masked, count = mask(f"here {text}", Secrets())
    assert count >= 1 and value not in masked and "[redacted]" in masked and kept in masked


@pytest.mark.parametrize("text", NOT_CREDENTIALS)
def test_ordinary_text_with_a_key_like_word_is_not_masked(text):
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


# ---- wired in: the Telegram handlers and the dashboard's Talk box --------------------------------------------------


def dump(app) -> str:
    return "\n".join(app.store._conn.iterdump())


async def test_a_key_pasted_in_the_owners_dm_never_reaches_the_store(make_app):
    from tghelpers import tg

    app = online(make_app())
    await handlers.handle_message(app, tg(chat_id=OWNER, sender=OWNER, msg_id=41, text=f"my key is {SK_KEY}"))
    assert SK_KEY not in dump(app) and "my key is [redacted]" in dump(app)
    assert app.bot.of("delete", OWNER) == [("delete", OWNER, 41)]
    assert "Not read or kept" in app.bot.of("send", OWNER)[-1][2]


async def test_a_key_in_a_group_is_masked_and_nothing_is_deleted(make_app):
    from aiogram.types import MessageEntity

    from test_cross_chat import approve_chat
    from tghelpers import tg

    app = online(make_app())
    await approve_chat(app, GROUP, "The Group")
    text = f"@captain please use {SK_KEY}"
    message = tg(chat_id=GROUP, sender=FRIEND, msg_id=7, text=text, chat_type="supergroup", entities=[
        MessageEntity(type="mention", offset=0, length=8),
    ])
    await handlers.handle_message(app, message)  # a mention rebuilds the incoming message: it keeps the masked text
    assert SK_KEY not in dump(app) and "please use [redacted]" in dump(app)
    assert app.bot.of("delete") == []


async def test_a_key_in_a_message_from_an_unapproved_chat_is_masked_before_the_owner_sees_it(make_app):
    from tghelpers import tg

    app = online(make_app())
    await handlers.handle_message(app, tg(chat_id=GROUP, sender=FRIEND, msg_id=7, text=f"hi {SK_KEY}", chat_type="supergroup"))
    assert SK_KEY not in json.dumps(app.bot.calls, default=str) and SK_KEY not in dump(app)
    assert "hi [redacted]" in json.dumps(app.bot.of("send", OWNER), default=str)  # the approval request shows it masked


async def test_a_key_added_by_editing_a_message_is_masked_too(make_app):
    from tghelpers import tg

    app = online(make_app())
    await handlers.handle_message(app, tg(chat_id=OWNER, sender=OWNER, msg_id=41, text="my key is coming"))
    edited = tg(chat_id=OWNER, sender=OWNER, msg_id=41, text=f"my key is {SK_KEY}")
    await handlers.handle_edited_message(app, edited)
    assert SK_KEY not in dump(app) and "my key is [redacted]" in dump(app)
    assert app.bot.of("delete", OWNER) == [("delete", OWNER, 41)]


async def test_a_key_typed_in_the_talk_box_is_masked_before_telegram_and_the_store(make_app):
    from dom import talk

    app = online(make_app())
    await talk.send_from_dashboard(app, f"remember {SK_KEY}")
    assert SK_KEY not in json.dumps(app.bot.calls, default=str) and SK_KEY not in dump(app)
    assert any(f"{talk.MIRROR} remember [redacted]" in call[2] for call in app.bot.of("send", OWNER))


async def test_a_card_that_fails_after_the_delete_still_tells_the_owner(make_app, monkeypatch):
    """Telegram took the message away; if the secure card then cannot be sent, a plain notice says what happened."""
    from dom import secrets as secrets_module

    app = online(make_app())
    real = secrets_module.send_notice

    async def card_fails(app, chat_id, lead, *args, **kw):
        if lead.startswith("Secret requested"):
            raise RuntimeError("telegram refused the card")
        return await real(app, chat_id, lead, *args, **kw)

    monkeypatch.setattr(secrets_module, "send_notice", card_fails)

    shown = await screen(app, incoming(text=SK_KEY))

    assert shown.text == "[redacted]" and app.bot.of("delete", OWNER)
    notice = app.bot.of("send", OWNER)[-1]
    assert "didn't read or keep it" in notice[2] and "Your message is removed" in notice[2]
    assert "secure card" in notice[2] and SK_KEY not in notice[2]


async def test_an_unreadable_env_file_still_masks_the_shapes_and_keeps_the_message(make_app, monkeypatch):
    app = online(make_app())

    def broken(config):
        raise PermissionError("no access")

    monkeypatch.setattr("dom.secret_guard.instance_secrets", broken)
    shown = await screen(app, incoming(text=f"key {SK_KEY}"))
    assert shown.text == "key [redacted]"


async def test_a_card_that_cannot_be_made_still_tells_the_owner(make_app):
    app = online(make_app())

    async def explode(**kw):
        raise RuntimeError(f"store is down, said {SK_KEY}")

    app.secret_requests.create = explode
    shown = await screen(app, incoming(text=SK_KEY))
    assert shown.text == "[redacted]"
    assert "Your message is removed" in app.bot.of("send", OWNER)[-1][2]
