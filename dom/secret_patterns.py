"""Credential shapes shared by public-data checks and configuration diagnostics, and `mask_shapes`, the masking of
pasted text that the pasted-secret guard (dom.secret_guard) and the trace cleaner (dom.tracer) both apply."""

import re

REDACTED = "[redacted]"

# ASCII word boundaries throughout: a key typed beside CJK or accented text (`密钥sk-…`) is still a key.
API_KEY = re.compile(
    r"(?<![\w-])(?:sk-(?:or-v1-)?[A-Za-z0-9_-]{16,}|"
    r"tvly-[A-Za-z0-9_-]{16,}|"
    r"(?:gsk|hf)_[A-Za-z0-9_-]{16,}|(?:gh[pousr]|npm)_[A-Za-z0-9]{20,}|ya29\.[A-Za-z0-9_-]{20,}|"
    # Any other `abc_` prefix only with a digit in its run and not as an address's local part: a long word after an
    # underscore (`app_abcdefghijklmnopqrstuv`, or `john_…` before an email's at sign) is not a key.
    r"[a-z]{2,4}_(?=[A-Za-z]*[0-9])[A-Za-z0-9]{20,}(?!@)|"
    r"(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"AIza[A-Za-z0-9_-]{35}|AKIA[0-9A-Z]{16}|xox[abposr]-[A-Za-z0-9-]{10,})(?![\w-])",
    re.ASCII,
)
BEARER_TOKEN = re.compile(r"\bbearer[ \t]+([A-Za-z0-9._~+/-]+=*)(?![\w._~+/=-])", re.IGNORECASE | re.ASCII)
TELEGRAM_BOT_TOKEN = re.compile(r"(?<!\w)[0-9]{6,12}:[A-Za-z0-9_-]{30,}(?![\w-])", re.ASCII)
BASIC_AUTH = re.compile(r"\bbasic[ \t]+([A-Za-z0-9+/]{4,}=*)(?![\w+/=])", re.IGNORECASE | re.ASCII)
# The fields whose whole value is a credential, whatever it looks like: HTTP headers, and JSON keys of the same name.
CREDENTIAL_FIELDS = frozenset({"authorization", "proxy-authorization", "cookie", "set-cookie", "x-api-key"})
# Such a field written in text: `Authorization: …` to the end of the line, or `"cookie": "…"` inside JSON-like text.
CREDENTIAL_FIELD = re.compile(
    r'(?<![\w-])(proxy-authorization|authorization|set-cookie|cookie|x-api-key)("?[ \t]*[:=][ \t]*)("(?:[^"\\]|\\.)*"|[^\r\n]+)',
    re.IGNORECASE | re.ASCII,
)
# An environment variable whose name says it holds a credential.
SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|PASS|AUTH|CREDENTIAL|COOKIE|SESSION", re.IGNORECASE)

JWT = re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}", re.ASCII)
PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.DOTALL)
# A value under a name that says it is a credential, quoted or not: `OPENAI_API_KEY=…`, `PASSWORD=…`, `DB_PASS=…`,
# `api_key=…` in a query string (to its `&` or `#`), `api_token: …` in YAML, `"refreshToken": "…"` or
# `{'api_key': '…'}` in code, an `X-Api-Key: …` header. The name is key, token, secret, pass or password: alone, after
# a prefix ending in `_` or `-`, after an upper-case prefix (`APIKEY`) or as the end of a camelCase name
# (`clientSecret`), so `monkey=…` is not one. A bare `key:` is left: "the key: …" is ordinary talk.
_KEY_NAME = (
    r"(?:(?:[a-z0-9_-]*[_-]|(?-i:[A-Z0-9]+))?(?:key|token|secret|pass(?:w(?:or)?d)?)"
    r"|(?-i:[a-z][a-zA-Z0-9]*(?:Key|Token|Secret|Pass(?:w(?:or)?d)?)))"
)
ENV_ASSIGNMENT = re.compile(
    r"(?<![A-Za-z0-9_-])(?!key[\"']?[ \t]*:)"
    r"(" + _KEY_NAME + r"[\"']?[ \t]*[=:][ \t]*)"
    r"(\"[^\"\r\n]+\"|'[^'\r\n]+'|[^\s\"'&#]+)", re.ASCII | re.IGNORECASE,
)
# Names that hold no secret, however they end: a public key, or a database or sort key.
_NOT_SECRET_NAME = re.compile(r"(?:public|foreign|primary|sort|partition)[_-]?key", re.ASCII | re.IGNORECASE)
# Unquoted values that are not secrets: a lower-case snake_case name (`user_id_12345678`), a date or time.
_NOT_SECRET_VALUE = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+|[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[T ][0-9:.]+(?:Z|[+-][0-9:]+)?)?",
                               re.ASCII)
_CLOSERS = ")]},;."
# The password in a URL's user part: `postgres://user:…@host`, up to the last `@` before the host. Always a credential.
URL_PASSWORD = re.compile(r"(?<=://)([^\s:/?#@]*:)([^\s/?#]+)(?=@[^\s@/?#]+)", re.ASCII)
_WORDS = re.compile(r"[^\s;,\"']+")


def credential_like(value: str) -> bool:
    """Whether `value` holds a word that could be a credential: 12 or more characters with a digit in them."""
    return any(len(word) >= 12 and any(char.isdigit() for char in word) for word in _WORDS.findall(value))


def _key_line(match: re.Match) -> tuple[str, bool]:
    """A key line rebuilt with its value masked, and whether it was: a quoted value when it looks like a credential;
    an unquoted one only when it is not code (a call, an index or a literal), a snake_case name or a date. Closing
    punctuation after it (`),`) stays."""
    head, value = match.group(1), match.group(2)
    if _NOT_SECRET_NAME.search(head):
        return match.group(0), False
    if value[0] in "\"'":
        return (head + value[0] + REDACTED + value[0], True) if credential_like(value) else (match.group(0), False)
    core = value.rstrip(_CLOSERS)
    tail = value[len(core):]
    if not core or any(char in core for char in "()[]{}") or _NOT_SECRET_VALUE.fullmatch(core) or not credential_like(core):
        return match.group(0), False
    return head + REDACTED + tail, True


def mask_shapes(text: str) -> tuple[str, int]:
    """`text` with every credential shape in it replaced by `[redacted]`, and how many there were. Only what is surely
    a credential: a bearer-style, basic-auth, header or key-line value counts only when it has a word of 12 or more
    characters with a digit in it; a known key format, a URL's password, a JWT or a private key always does."""
    count = 0

    def sub(pattern: re.Pattern, replace, text: str) -> str:
        nonlocal count
        text, found = pattern.subn(replace, text)
        count += found
        return text

    def gated(group: int, rebuild):
        def replace(match: re.Match) -> str:
            nonlocal count
            if not credential_like(match.group(group)):
                return match.group(0)
            count += 1
            return rebuild(match)
        return replace

    def key_line(match: re.Match) -> str:
        nonlocal count
        line, masked = _key_line(match)
        count += masked
        return line

    for pattern in (PRIVATE_KEY, JWT, API_KEY, TELEGRAM_BOT_TOKEN):
        text = sub(pattern, REDACTED, text)
    for pattern in (BEARER_TOKEN, BASIC_AUTH):
        text = pattern.sub(gated(1, lambda match: match.group(0).replace(match.group(1), REDACTED)), text)
    text = sub(URL_PASSWORD, lambda match: match.group(1) + REDACTED, text)
    text = ENV_ASSIGNMENT.sub(key_line, text)
    text = CREDENTIAL_FIELD.sub(gated(3, lambda match: match.group(1) + match.group(2) + (
        f'"{REDACTED}"' if match.group(3).startswith('"') else REDACTED
    )), text)
    return text, count
