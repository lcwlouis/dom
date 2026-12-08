"""The secret screen every fact passes before it is filed from outside a chat (an import) or widened (spec §8): a
password, key, token, card number or recovery phrase is never written as a fact."""

from __future__ import annotations

import re
from typing import Any

from dom.secrets import redact_secrets

_SHAPES = re.compile(
    r"sk-[A-Za-z0-9_-]{16,}"  # model provider keys
    r"|gh[pousr]_[A-Za-z0-9]{20,}"  # GitHub tokens
    r"|xox[abprs]-[A-Za-z0-9-]{10,}"  # Slack tokens
    r"|AKIA[0-9A-Z]{16}"  # AWS access keys
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|\b(?:\d[ -]?){13,19}\b"  # card numbers
    r"|\b[A-Fa-f0-9]{32,}\b"  # long hex
    r"|\b[A-Za-z0-9+/_-]{40,}={0,2}"  # long base64-like runs
)
_LABELLED = re.compile(
    r"\b(?:password|passcode|passwd|pin(?: code)?|api[ _-]?key|secret key|access token|token|otp|cvv|"
    r"seed phrase|recovery phrase)\b\s*(?:is|:|=)\s*\S+",
    re.IGNORECASE,
)
HELD_BACK = "(held back: it looks like a password or key)"


def looks_secret(text: str, config: Any = None) -> bool:
    """Whether `text` holds something that looks like a credential, or one of Dom's own configured secrets."""
    if _SHAPES.search(text) or _LABELLED.search(text):
        return True
    return config is not None and redact_secrets(text, config) != text
