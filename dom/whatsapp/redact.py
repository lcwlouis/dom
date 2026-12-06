"""Blank out credentials, one-time codes and card numbers. It catches common shapes only."""

from __future__ import annotations

import re

from dom.secret_patterns import API_KEY, BASIC_AUTH, BEARER_TOKEN, CREDENTIAL_FIELD, TELEGRAM_BOT_TOKEN

MARK = "[redacted]"
PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.DOTALL)
PASSWORD = re.compile(
    r"((?:(?<![A-Za-z])(?:password|passcode|passwd|pwd|pin)(?![A-Za-z])\s*(?:is\b|[:=：])|(?:密码|密碼)\s*(?:是|[:=：])?)\s*)"
    r"(?!\[redacted\])\S+",
    re.IGNORECASE,
)
CARD = re.compile(r"(?<![0-9])[0-9](?:[ -]?[0-9]){12,18}(?![0-9])")
CODE_WORDS = re.compile(
    r"(?<![A-Za-z])(?:code|otp|2fa|passcode|pin|verification|verify|one[- ]time)(?![A-Za-z])|验证码|驗證碼|认证码|動態密碼",
    re.IGNORECASE,
)
CODE = re.compile(r"(?<![A-Za-z0-9])(?:[A-Z]-)?(?:[0-9]{3}[ -][0-9]{3}|[0-9]{4,8})(?![A-Za-z0-9])")


def _luhn(digits: str) -> bool:
    total = 0
    for index, character in enumerate(reversed(digits)):
        value = int(character) * (2 if index % 2 else 1)
        total += value - 9 if value > 9 else value
    return total % 10 == 0


def redact(text: str) -> tuple[str, int]:
    """The text with likely secrets replaced, and how many were replaced."""
    count = 0

    def blank(match: re.Match) -> str:
        nonlocal count
        count += 1
        return MARK

    def card(match: re.Match) -> str:
        return blank(match) if _luhn(re.sub(r"[ -]", "", match.group())) else match.group()

    for pattern in (PRIVATE_KEY, CREDENTIAL_FIELD, BEARER_TOKEN, BASIC_AUTH, TELEGRAM_BOT_TOKEN, API_KEY):
        text = pattern.sub(blank, text)

    def password(match: re.Match) -> str:
        return match[1] + blank(match)

    text = PASSWORD.sub(password, text)
    text = CARD.sub(card, text)
    if CODE_WORDS.search(text):
        text = CODE.sub(blank, text)
    return text, count
