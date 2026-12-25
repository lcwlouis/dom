"""A batch of news decisions for the owner to rate (stage 3, passing news on).

`scripts/sim_between_chats.py cards --out DIR` runs every stage-3 scenario with the scripted model (offline, free)
and writes, outside the repo, `batch.md` (each piece of news Dom noticed, what was said and where, and what he did
with it: the card he put to the owner, or why he let it go) and `ratings.toml` (one entry per item for the owner to
fill in). Every chat and person is the simulator's made-up cast. The card's words are the scripted model's stand-in,
not Dom's own voice: the batch is for rating the decisions (was it news, should it go, to whom), not the wording.
"""

from __future__ import annotations

from pathlib import Path

from between_chats_sim.checks import chat_key
from between_chats_sim.schema import Cast, Scenario
from between_chats_sim.suite import Outcome

DONT = "undo:dont:{}"


def _chat_name(cast: Cast, chat_id: int | None) -> str:
    key = chat_key(cast, chat_id) if chat_id is not None else None
    if key is None:
        return str(chat_id)
    if key in cast.groups:
        return f'"{cast.groups[key].title}"'
    person = cast.dm_chats[key]
    return f"{person.name}'s DM" if key != cast.owner.dm_chat else "the owner's DM"


def _said(scenario: Scenario, cast: Cast, record, item: dict) -> tuple[str, str]:
    """The words the news rests on and who said them, from the scenario."""
    by_msg = {tuple(where): event for event, where in record.event_ids.items()}
    source = chat_key(cast, item["source_chat_id"])
    event_id = by_msg.get((source, item["source_msg_id"])) if source is not None else None
    event = next((e for e in scenario.events if e.id == event_id), None) if event_id is not None else None
    if event is None:
        return "(not in the scenario's events)", "someone"
    return event.text or "", event.sender or "someone"


def news_items(outcomes: list[Outcome], cast: Cast) -> list[dict]:
    """Every piece of news Dom noticed across the runs, with what he did with it."""
    out = []
    for outcome in outcomes:
        record, scenario = outcome.record, outcome.scenario
        for item in record.mind:
            if item["kind"] != "news":
                continue
            text, sender = _said(scenario, cast, record, item)
            row = next((r for r in record.cross_chat if r.get("mind_id") == item["id"] and r["kind"] == "message"), None)
            card = None
            if row is not None:
                card = next((a.text for a in record.actions
                             if DONT.format(row["id"]) in (getattr(a, "buttons", None) or [])), row["text"])
            speaker = cast.people[sender].name if sender in cast.people else sender
            out.append({
                "scenario": scenario.id, "label": scenario.label, "summary": scenario.summary,
                "source": _chat_name(cast, item["source_chat_id"]), "said_by": speaker, "said": text,
                "gist": item["gist"], "care": item["care"],
                "target": _chat_name(cast, item["target_chat_id"]) if item["target_chat_id"] is not None else None,
                "card": card, "why": item["why"], "drop_reason": item.get("drop_reason") or "",
            })
    return out


def _toml(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def write_batch(outcomes: list[Outcome], cast: Cast, out: Path) -> tuple[Path, Path, int]:
    """Write `batch.md` and `ratings.toml` into `out`. Returns their paths and how many items there are."""
    items = news_items(outcomes, cast)
    md = [
        "# News cards to rate (simulated)",
        "",
        "Each item is a piece of news Dom noticed in a made-up group. **Card** items are what he would have put to you "
        "on a card; **Not passed on** items are ones code or Jev stopped, with why. The card's words are the scripted "
        "model's stand-in, not Dom's voice: rate the decision, not the wording. Fill in `ratings.toml`.",
        "",
        f"{sum(1 for i in items if i['card'])} cards, {sum(1 for i in items if not i['card'])} not passed on.",
        "",
    ]
    toml = ["# For each item: pass_on = yes | no (should Dom have asked you on a card at all?);",
            "# right_chat = yes | no | n/a (was it the right chat or person?); note = anything else.", ""]
    for number, item in enumerate(items, 1):
        key = f"n{number:02d}"
        outcome = f"Card to {item['target']}" if item["card"] else "Not passed on"
        md += [
            f"## {key} · {outcome}",
            "",
            f"*{item['scenario']}* ({item['label']}): {item['summary']}",
            "",
            f"- Said in {item['source']} by {item['said_by']}: “{item['said']}”",
            f"- Dom's gist: {item['gist']} (care: {item['care']})",
        ]
        if item["card"]:
            md += ["- The card:", "", *[f"  > {line}" if line else "  >" for line in item["card"].splitlines()]]
        else:
            md.append(f"- Why not: {item['drop_reason'] or item['why']}")
        md += [f"- Dom's reasons: {item['why']}", ""]
        toml += [
            "[[item]]", f"id = {_toml(key)}", f"scenario = {_toml(item['scenario'])}", f"dom = {_toml(outcome)}",
            'pass_on = ""', 'right_chat = ""', 'note = ""', "",
        ]
    out.mkdir(parents=True, exist_ok=True)
    (batch := out / "batch.md").write_text("\n".join(md))
    (ratings := out / "ratings.toml").write_text("\n".join(toml))
    return batch, ratings, len(items)
