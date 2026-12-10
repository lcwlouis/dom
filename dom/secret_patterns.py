"""Credential shapes shared by public-data checks and configuration diagnostics."""

import re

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
