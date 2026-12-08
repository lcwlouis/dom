"""Check Jev's `for_owner` answer (is someone trying to reach the owner?) against made-up group messages.

Run with `uv run python scripts/eval_for_owner.py` and OPENROUTER_API_KEY set. It sends only the fictional cases below
to OpenRouter (about $0.00002 each) and prints each answer and how the FOR_OWNER_MIN bar would act on it. A case
passes when Jev's confident answer pings exactly when it should: an ask or an urgent need pings, talk about the owner
and replies in his own conversation do not.
"""

from __future__ import annotations

import argparse
import asyncio
import os
from xml.sax.saxutils import escape, quoteattr

import httpx

from dom.jev import JevClient
from dom.triage import FOR_OWNER_MIN, triage_for_owner

OWNER = "Sam, @sam"
PERSONA = "Dom is a laid-back friend who hangs out in his owner's group chats."
# (should ping, messages oldest first as (sender, text, owner's own message))
CASES: list[tuple[bool, list[tuple[str, str, bool]]]] = [
    (True, [("Mei", "anyone know if Sam's coming tonight?", False)]),
    (True, [("Mei", "is he still coming to trivia?", False), ("Jo", "no idea", False)]),
    (True, [("Jo", "@sam can you send me the slides when you get a sec", False)]),
    (True, [("Mei", "Sam?? we're all waiting at the gate, where are you", False)]),
    (True, [("Jo", "can someone ask Sam whether the deposit went through", False)]),
    (True, [("Mei", "Sam call me asap, the car broke down on the highway", False)]),
    (True, [("Jo", "does anyone have Sam's spare key? need it tonight", False)]),
    (True, [("Sam", "I'll book the table", True), ("Mei", "for how many? need to know by 5", False)]),
    (False, [("Mei", "Sam said the funniest thing yesterday", False)]),
    (False, [("Jo", "remember when Sam fell into the pool lol", False), ("Mei", "classic", False)]),
    (False, [("Sam", "the movie was great", True), ("Mei", "haha yes it was", False)]),
    (False, [("Sam", "see you all at 8", True), ("Jo", "see you!", False)]),
    (False, [("Mei", "anyone up for dinner friday?", False), ("Jo", "I'm in", False)]),
    (False, [("Jo", "Sam would love this meme", False)]),
    (False, [("Sam", "who's bringing snacks?", True), ("Mei", "me!", False)]),
    (False, [("Mei", "happy birthday to Sam's sister btw", False)]),
]


def window(messages: list[tuple[str, str, bool]]) -> str:
    lines = []
    for index, (name, text, owner) in enumerate(messages, start=1):
        mark = ' owner="true"' if owner else ""
        lines.append(f"<msg id=\"{index}\" name={quoteattr(name)}{mark}>{escape(text)}</msg>")
    return "\n".join(lines)


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="~typesafe/jev-latest")
    parser.add_argument("--base-url", default="https://openrouter.ai/api/alpha")
    args = parser.parse_args()
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key:
        print("Set OPENROUTER_API_KEY first.")
        return 2
    failures = 0
    async with httpx.AsyncClient(timeout=20) as http:
        jev = JevClient(http, key, args.model, args.base_url)
        for should, messages in CASES:
            verdict = await triage_for_owner(jev, PERSONA, window(messages), OWNER)
            pings = verdict.owner_call in ("asking", "urgent")
            ok = pings == should
            failures += not ok
            last = messages[-1][1]
            print(f"{'ok  ' if ok else 'FAIL'} {verdict.for_owner!s:7} {verdict.for_owner_confidence!s:5} {last[:60]}")
    print(f"{len(CASES) - failures}/{len(CASES)} right at FOR_OWNER_MIN={FOR_OWNER_MIN}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
