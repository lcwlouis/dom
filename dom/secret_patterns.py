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
# `api_key=…` in a query string (to its `&` or `#`, only there: elsewhere they can be part of a password),
# `api_token: …` in YAML, `"refreshToken": "…"` or `{'api_key': '…'}` in code, an `X-Api-Key: …` header. The name is
# key, token, secret, password, passwd or passphrase: alone, after a prefix ending in `_` or `-`, or after an
# upper-case prefix (`APIKEY`), so `monkey=…` is not one. A camelCase name ends in Token, Secret, Password or
# Passphrase (`clientSecret`), or in Key after a credential's word (`apiKey`, `secretAccessKey`, Azure's `primaryKey`): a `dataKey`,
# `rowKey` or `cacheKey` in code is not one. The short `pass` counts only after `_` or `-` (`DB_PASS`) or as `PASS`
# itself before `=` (or as a whole JSON name), so a boarding pass or `BYPASS:` is not one. A bare `key:` is left: "the
# key: …" is ordinary talk. Every part is a single character class, so matching stays linear.
_KEY_NAME = (
    r"(?:(?:[a-z0-9_-]*[_-]|(?-i:[A-Z0-9]+))?(?:key|token|secret|passw(?:or)?d|passphrase)"
    r"|[a-z0-9_-]*[_-]pass|(?-i:PASS)(?=[ \t]*=|\Z)"
    r"|(?-i:(?:api|secret|private|access|client|signing|encryption|master|account|auth|primary|secondary|subscription)Key"
    r"|[a-z][a-zA-Z0-9]*(?:Token|Secret|Passw(?:or)?d|Passphrase"
    r"|(?:Api|Secret|Private|Access|Client|Signing|Encryption|Master|Account|Auth|Primary|Secondary|Subscription)Key)))"
)
KEY_NAME = re.compile(_KEY_NAME, re.ASCII | re.IGNORECASE)
ENV_ASSIGNMENT = re.compile(
    r"(?<![A-Za-z0-9_-])(?:(?<=[?&])(?P<query>))?(?!key[\"']?[ \t]*:)"
    r"(?P<head>" + _KEY_NAME + r"[\"']?[ \t]*[=:][ \t]*)"
    r"(?P<value>\"[^\"\r\n]+\"|'[^'\r\n]+'|(?(query)[^\s\"'&#]+|[^\s\"']+))", re.ASCII | re.IGNORECASE,
)
# Names that hold no secret: a public, database, sort or idempotency key, a key into the browser's storage, a page of
# results or a sync position, a reference to a secret kept elsewhere (Helm's `existingSecret`). Only as the whole name
# or its last words (after `_`, `-` or a camelCase hump), so `MY_SYNC_TOKEN_SECRET` and `async_token` are not exempt.
_NOT_SECRET_NAME = re.compile(
    r"(?:(?<![A-Za-z0-9])|(?-i:(?<=[a-z0-9])(?=[A-Z])))"
    r"(?:(?:public|foreign|sort|partition|idempotency|(?:local|session)[_-]?storage)[_-]?key"
    r"|(?:page|sync|next|continuation|resume)[_-]?token|existing[_-]?secret)(?![A-Za-z0-9_-])",
    re.ASCII | re.IGNORECASE,
)
_SNAKE = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+", re.ASCII)
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[T ][0-9:.]+(?:Z|[+-][0-9:]+)?)?", re.ASCII)
# Code, not a value, as a whole: a call or an index on a name (`hashlib.sha256(data).hexdigest()`, `get_key()`,
# `tokens[0]`), or a lower-case-led dotted path of names (`process.env.OPENAI_API_KEY`; a token such as Discord's or
# SendGrid's starts upper case), with the closing brackets of the code around it (`get_key()),`). Only when no run of
# letters and digits in it looks like a credential (_code): `hvs.CAESIJlU8dGx…` or `fn(abc123456789xyz)` is a value.
# Each step starts with a character the one before cannot take, so it stays linear.
_CODE = re.compile(
    r"(?:[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*(?:\([^()\s]*\)|\[[^\[\]\s]*\])(?:\.[A-Za-z_]\w*|\([^()\s]*\)|\[[^\[\]\s]*\])*"
    r"|[a-z_]\w*(?:\.[A-Za-z_]\w*)+)[)\]}]*",
    re.ASCII,
)
# A call or an index cut short by a quote, the value ending where its string argument starts: `os.environ["`,
# `token_response["`, `crypto.randomBytes(32).toString('`.
_CODE_CUT = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*|\([^()\s]*\)|\[[^\[\]\s]*\])*[(\[]", re.ASCII)
# A shell or template reference, as a whole: `$DB_PASSWORD`, `${DB_PASSWORD}`, `$(gh auth token)`; quoted, `{{ … }}`.
_VARIABLE = re.compile(r"\$(?:[A-Z_][A-Z0-9_]*|\{[^{}\s]+\}|\([^()]*\))", re.ASCII)
_TEMPLATE = re.compile(r"\{\{[^{}]*\}\}", re.ASCII)
_CLOSERS = ")]},;."
# The password in a URL's user part: `postgres://user:…@host`, up to the last `@` before the host. Always a credential.
URL_PASSWORD = re.compile(r"(?<=://)([^\s:/?#@]*:)([^\s/?#]+)(?=@[^\s@/?#]+)", re.ASCII)
_WORDS = re.compile(r"[^\s;,\"']+")
_RUNS = re.compile(r"[A-Za-z0-9]+")
# A camelCase or lower-case name with short version digits (`oauth2Client`, `sha256Digest`, `tokens2024Response`): code,
# not a credential, however long. A random token almost never has this shape.
_IDENTIFIER = re.compile(r"[a-z]+[0-9]{0,4}(?:[A-Z][a-z]+[0-9]{0,4})*", re.ASCII)


def credential_like(value: str) -> bool:
    """Whether `value` holds a word that could be a credential: 12 or more characters with a digit in them."""
    return any(len(word) >= 12 and any(char.isdigit() for char in word) for word in _WORDS.findall(value))


def _code(value: str, *, cut: bool) -> bool:
    """Whether an unquoted value is code (_CODE; _CODE_CUT when a quote ended it) with no run of letters and digits
    that could be a credential in it. Trailing `,`, `;` or `.` is punctuation after it."""
    trimmed = value.rstrip(",;.")
    return bool(_CODE.fullmatch(trimmed) or (cut and _CODE_CUT.fullmatch(value))) and not any(
        credential_like(run) and not _IDENTIFIER.fullmatch(run) for run in _RUNS.findall(value)
    )


def _plain_name(value: str) -> bool:
    """A snake_case name (`user_id_12345678`, `created_at_2024_12_10`): no part of it mixes letters and digits or
    runs to 12 digits, as the parts of a token do (`dop_v1_…`, `prod_live_9f8a…`, `live_8273648273648273`)."""
    return bool(_SNAKE.fullmatch(value)) and not any(
        (any(char.isdigit() for char in part) and any(char.isalpha() for char in part)) or len(part) >= 12
        for part in value.split("_")
    )


def guarded_name(name: str) -> bool:
    """Whether a key name says its value is secret whatever it looks like: a password or a secret (not a reference to
    one kept elsewhere). Such a value is never taken for code, a variable's name or a date."""
    lowered = name.lower()
    return ("pass" in lowered or "secret" in lowered) and not _NOT_SECRET_NAME.search(name)


def _password_name(name: str) -> bool:
    return "pass" in name.lower()


def secret_value(name: str, value: str, *, quoted: bool, cut: bool = False) -> bool:
    """Whether `value`, written under a key name `name` (one KEY_NAME matches), is a credential to mask. An unquoted
    value is given as written, closing punctuation (`),`) included; `cut` when a quote ended it. Not: a name that
    holds none (a public or sort key, a page token); a whole shell or template reference (`$DB_PASSWORD`, `${…}`,
    `$(…)`, a quoted `{{ … }}`); unquoted code, except under a password name; a date, except under a password or
    secret name; a snake_case name, except under a password, secret or token name. Otherwise it must look like a
    credential (under a password name, closing punctuation counts as part of it)."""
    if _NOT_SECRET_NAME.search(name):
        return False
    lowered, password = name.lower(), _password_name(name)
    core = value if quoted or password else value.rstrip(_CLOSERS)
    stripped = value.rstrip(_CLOSERS)
    if _VARIABLE.fullmatch(value) or _VARIABLE.fullmatch(stripped) or (quoted and _TEMPLATE.fullmatch(value.strip())):
        return False
    if not quoted and not password and _code(value, cut=cut):
        return False
    if not password and "secret" not in lowered and (
        _DATE.fullmatch(core) or ("token" not in lowered and _plain_name(core))
    ):
        return False
    return credential_like(core)


def _key_line(match: re.Match) -> tuple[str, bool]:
    """A key line rebuilt with its value masked, and whether it was (secret_value). Closing punctuation after an
    unquoted value (`),`) stays, except under a password name, where it may be the password's own."""
    head, value = match.group("head"), match.group("value")
    if value[0] in "\"'":
        if not secret_value(head, value[1:-1], quoted=True):
            return match.group(0), False
        return head + value[0] + REDACTED + value[0], True
    core = value if _password_name(head) else value.rstrip(_CLOSERS)
    cut = match.string[match.end():match.end() + 1] in ("\"", "'")
    if not core or not secret_value(head, value, quoted=False, cut=cut):
        return match.group(0), False
    return head + REDACTED + value[len(core):], True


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
