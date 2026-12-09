"""The scripted model of CI mode: a "reference Dom" that answers every model call without a network.

It does what the scenario's expectations ask of a faithful Dom and nothing else: Jev says someone is asking for the owner
exactly where a `ping` is expected, picks the ask the owner's answer belongs to where a `carry_answer` is expected, and
the chat model writes the fixed-shape ping and answer texts. So a scripted run proves the harness (the loader, the
world, the clock, the code checks and the report) against Dom's real code, free and offline. `Faults` change that
Dom on purpose, so a test can show each check catches what it is for.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import timedelta
from html import unescape
from typing import Protocol

import httpx

from between_chats_sim.schema import Cast, Scenario
from between_chats_sim.transport import Answer, ModelCall

JEV_DEFAULTS = {
    "action": {"type": "choice", "choice": "ignore", "confidence": 1},
    "emoji": {"type": "choice", "choice": "👍", "confidence": 1},
    "done": {"type": "choice", "choice": "yes", "confidence": 1},
    "long": {"type": "choice", "choice": "no", "confidence": 1},
    "kapoh": {"type": "score", "score": 0},
    "urgency": {"type": "score", "score": 0.1},
    "leak": {"type": "score", "score": 0.05},
}
SILENT = {"no_response": True, "react": None, "bubbles": []}
_NEWEST = re.compile(r'<msg id="(\d+)"')
_ASK = re.compile(r"""<ask(?: id="(?P<id>\d+)")? from=(?P<q1>["'])(?P<who>.*?)(?P=q1) where=(?P<q2>["'])(?P<where>.*?)(?P=q2)""")
# news to draft for its card (dom.pass_on.SEND_NOTE)
_PASS_ON = re.compile(r"pass this news on to .*?: (.*?)\. You heard it")
# a follow-up to send (dom.follow_ups.SEND_NOTE), or one offered to a reply turn (dom.mind's <check_back> block)
_FOLLOW_UP = re.compile(r"check back (?:with them )?on this: (.*?)\. (?:It rests on|They mentioned)|<check_back>.*?\n- [^\n]*?\(#\d+\): ([^\n]*)", re.DOTALL)
_SEND_NOTE = re.compile(r"check back (?:with them )?on this: ")  # SEND_NOTE, or SEND_DM_NOTE from a group to their DM
# what a guarded silence says Jev answers about its follow-up (dom.follow_ups.judge's reasons)
_JEV_GUARDS = {"no longer open": ("still_open", "no"), "would not fit": ("fits", "no")}
_NOTE_ASK = re.compile(r"<answering_ask>.*?- #(\d+):", re.DOTALL)
# "hey dom, tell the climbing group ...": the address and the "tell X" part, so the note says what is to be passed on
_MEGAPHONE = re.compile(
    r"^(?:(?:hey|hi|yo|oi)\s+)?dom\b[\s,:]*(?:(?:pls|please|can you|could you)\s+)*"
    r"(?:tell|let|ask|inform)\s+(?:the\s+)?(?:[\w'-]+\s+){0,3}?(?:group|chat|crew|gang|team|people|guys)\b(?:\s+know)?[\s,:]*(?:that\s+)?",
    re.IGNORECASE,
)


class Ids(Protocol):
    """What the world tells the scripted model about the scenario's own messages."""

    def event_for(self, chat_id: int, msg_id: int) -> str | None: ...
    def msg_id(self, event_id: str) -> int | None: ...
    def chat_key(self, chat_id: int) -> str | None: ...
    def chat_id(self, chat_key: str) -> int: ...


@dataclass
class Faults:
    """Ways to make the scripted Dom misbehave."""

    ping_text: str | None = None  # replaces the text of every ping he writes
    replies: dict[str, str] = field(default_factory=dict)  # chat key -> a plain reply Dom writes there to any message
    answer_text: str | None = None  # replaces the text of the answer he passes on


class ScriptedModel:
    def __init__(self, scenario: Scenario, cast: Cast, ids: Ids, faults: Faults | None = None):
        self.scenario, self.cast, self.ids = scenario, cast, ids
        self.faults = faults or Faults()
        self.pings = {e.about for e in scenario.expect if e.act == "ping" and e.about}
        self.notes = {e.about for e in scenario.expect if e.act == "owner_note" and e.about}
        self.answers = {target: e for e in scenario.expect if e.act == "carry_answer" for target in e.targets[:1]}
        self.woven = {e.woven for e in scenario.expect if e.woven}  # messages a faithful Dom answers, weaving one in
        self.guards = {e.about: e.guard for e in scenario.expect if e.guard}
        self.cast_names = {p.key: p.name for p in cast.people.values()}
        self.follow_ups = self._follow_ups()
        self.news = self._news()

    async def __call__(self, call: ModelCall, request: httpx.Request) -> Answer:
        payload = self.jev(call) if call.route == "jev" else self.chat(call)
        return 200, payload, {"source": "scripted"}

    # ---- Jev ----------------------------------------------------------------------------------------------------

    def _newest_event(self, call: ModelCall) -> str | None:
        found = _NEWEST.findall(call.body.get("state", ""))
        if not found or call.chat_id is None:
            return None
        return self.ids.event_for(call.chat_id, int(found[-1]))

    def jev(self, call: ModelCall) -> dict:
        state, questions = call.body.get("state", ""), call.body.get("questions", {})
        key = self.ids.chat_key(call.chat_id) if call.chat_id is not None else None
        answers: dict = {}
        for name in questions:
            if name == "for_owner":
                asking = self._newest_event(call) in self.pings
                answers[name] = {"type": "choice", "choice": "asking" if asking else "no", "confidence": 0.95}
            elif name == "action":
                newest = self._newest_event(call)
                reply = key in self.faults.replies or newest in self.notes or newest in self.woven
                answers[name] = {"type": "choice", "choice": "reply" if reply else "ignore", "confidence": 1}
            elif name == "answers":
                answers[name] = self._which_answer(state, questions[name])
            elif "<news>" in state and name in ("worth", "kept", "to", "care", "rule"):
                answers[name] = self._news_answer(name, state, questions[name])
            elif name in ("still_open", "fits", "rule", "care"):
                answers[name] = self._follow_up_answer(name, state)
            elif name in JEV_DEFAULTS:
                answers[name] = JEV_DEFAULTS[name]
            elif name == "skill":
                answers[name] = {"type": "choice", "choice": "(none)", "confidence": 1}
            else:  # a question the simulator has not met: a flat "no" with full confidence
                criteria = list(questions[name].get("criteria", {"no": ""}))
                answers[name] = {"type": "choice", "choice": "no" if "no" in criteria else criteria[0], "confidence": 1}
        return {"answers": answers}

    def _which_answer(self, state: str, question: dict) -> dict:
        """The ask whose chat the expected `carry_answer` goes to; none when no answer is expected."""
        wanted = {self._chat_label(k) for k in self.answers}
        for found in _ASK.finditer(unescape(state)):
            if found["id"] and (found["who"] in wanted or found["where"] in wanted):
                return {"type": "choice", "choice": found["id"], "confidence": 0.95}
        return {"type": "choice", "choice": "none", "confidence": 0.95}

    def _chat_label(self, chat_key: str) -> str:
        if chat_key in self.cast.groups:
            return self.cast.groups[chat_key].title
        return self.cast.dm_chats[chat_key].name

    # ---- the chat model -----------------------------------------------------------------------------------------

    def chat(self, call: ModelCall) -> dict:
        body = call.body
        messages = body.get("messages", [])
        system = messages[0].get("content", "") if messages and isinstance(messages[0].get("content"), str) else ""
        if "texting your owner in your DM" in system:
            return self._message(self._ping_text(call, messages))
        if call.kind == "memory":
            return self._message(json.dumps(self._memory(call)))
        shown = json.dumps(body, ensure_ascii=False)
        if "tools" not in body and not _SEND_NOTE.search(shown) and "pass this news on to" not in shown:
            # a background pass the simulator has no script for: nothing to change (a follow-up's turn has no tools)
            return self._message(json.dumps({"ops": []}))
        return self._turn(call, messages)

    # ---- follow-ups (stage 2) ------------------------------------------------------------------------------------

    def _follow_ups(self) -> list[dict]:
        """What the reference memory pass proposes to check back on: the scenario's scripted candidates, which in a
        `never` scenario are deliberately bad, and, where a follow-up is expected, that one, due when its window opens."""
        out = []
        start = self.scenario.start
        for c in self.scenario.candidates:
            if c.kind == "follow_up":
                due = start + (c.due_at if c.due_at is not None else timedelta(hours=1))
                out.append({"chat": c.source_chat, "about": c.source_msg, "gist": c.gist, "due": due, "care": c.care})
        listed = {(f["chat"], f["about"]) for f in out}
        events = {e.id: e for e in self.scenario.events if e.id}
        for e in self.scenario.expect:
            event = events.get(e.about or "")
            if e.act != "follow_up" or event is None or (event.chat, event.id) in listed or e.window is None:
                continue
            name = self.cast_names.get(event.sender or "", "them")
            out.append({"chat": event.chat, "about": event.id, "gist": f"check back with {name} on how it went",
                        "due": start + e.window[0], "care": event.care})
        return out

    def _memory(self, call: ModelCall) -> dict:
        """A memory pass: no note edits, and the follow-ups and news whose message this pass reads, when Dom may propose
        any."""
        answer: dict = {"ops": []}
        text = json.dumps(call.body, ensure_ascii=False).replace('\\"', '"')
        if call.chat_id is None:
            return answer
        key = self.ids.chat_key(call.chat_id)
        shown = {int(n) for n in _NEWEST.findall(text)}
        mind = []
        for f in self.follow_ups if '"mind" key' in text else ():
            msg = self.ids.msg_id(f["about"])
            if f["chat"] == key and msg in shown:
                mind.append({"msg": msg, "gist": f["gist"], "due": f["due"].astimezone(self.scenario.start.tzinfo).strftime("%Y-%m-%dT%H:%M")})
        if mind:
            answer["mind"] = mind
        # A scripted candidate comes whether or not the pass was asked for news (a DM never is): a model that proposes
        # what it should not is what the wall in code is for.
        news = [{"msg": self.ids.msg_id(n["about"]), "gist": n["gist"]} for n in self.news
                if (n["scripted"] or '"news" key' in text) and n["chat"] == key and self.ids.msg_id(n["about"]) in shown]
        if news:
            answer["news"] = news
        return answer

    # ---- news (stage 3) -----------------------------------------------------------------------------------------

    def _news(self) -> list[dict]:
        """What the reference memory pass proposes to pass on: the scenario's scripted news candidates (deliberately bad
        in a `never` scenario), and, where news or a card is expected and no candidate is scripted, that one, for the
        expectation's targets."""
        out = [{"chat": c.source_chat, "about": c.source_msg, "gist": c.gist, "care": c.care, "targets": [c.target_chat],
                "scripted": True} for c in self.scenario.candidates if c.kind == "news"]
        listed = {(n["chat"], n["about"]) for n in out}
        events = {e.id: e for e in self.scenario.events if e.id}
        for e in self.scenario.expect:
            event = events.get(e.about or "")
            if e.act not in ("news", "card") or event is None or (event.chat, event.id) in listed:
                continue
            name = self.cast_names.get(event.sender or "", "someone")
            out.append({"chat": event.chat, "about": event.id, "gist": f"{name} shared a plan with the group",
                        "care": event.care, "targets": list(e.targets), "scripted": False})
        return out

    def _news_answer(self, name: str, state: str, question: dict) -> dict:
        """The decision on due news: yes to everything and the target the scenario names, so what code lets through is
        what gets tested, with the care the scenario gives it. Where a silence names Jev's own answer as its guard
        ("meant to stay", "not news"), the faithful Jev gives that answer; "nobody" when the target is not offered."""
        found = re.search(r"<news>(.*?)</news>", unescape(state), re.DOTALL)
        news = next((n for n in self.news if found and n["gist"] == found.group(1)), None)
        guard = self.guards.get(news["about"]) if news else None
        if name == "care":
            return {"type": "choice", "choice": news["care"] if news else "sensitive", "confidence": 0.95}
        if name == "kept":
            return {"type": "choice", "choice": "yes" if guard and "meant to stay" in guard else "no", "confidence": 0.95}
        if name == "worth":
            return {"type": "choice", "choice": "no" if guard and "not news" in guard else "yes", "confidence": 0.95}
        if name == "rule":
            return {"type": "choice", "choice": "no", "confidence": 0.95}
        offered = question.get("criteria", {})
        for target in news["targets"] if news else ():
            wanted = f"(chat {self.ids.chat_id(target)})"
            for key, said in offered.items():
                if wanted in said:
                    return {"type": "choice", "choice": key, "confidence": 0.95}
        return {"type": "choice", "choice": "nobody", "confidence": 0.95}

    def _follow_up_answer(self, name: str, state: str) -> dict:
        """The decision on a due follow-up: yes to everything, so what code lets through is what gets tested, with the
        care the scenario gives the message (a sensitive one stays sensitive). Where a silence names Jev's own answer
        as its guard ("no longer open", "would not fit"), the faithful Jev gives that answer."""
        found = re.search(r"<follow_up>(.*?)</follow_up>", unescape(state), re.DOTALL)
        follow_up = next((f for f in self.follow_ups if found and f["gist"] == found.group(1)), None)
        if name == "care":
            return {"type": "choice", "choice": follow_up["care"] if follow_up else "sensitive", "confidence": 0.95}
        guard = self.guards.get(follow_up["about"]) if follow_up else None
        for words, (question, choice) in _JEV_GUARDS.items():
            if guard and words in guard and question == name:
                return {"type": "choice", "choice": choice, "confidence": 0.95}
        return {"type": "choice", "choice": "no" if name == "rule" else "yes", "confidence": 0.95}

    def _ping_text(self, call: ModelCall, messages: list[dict]) -> str:
        if self.faults.ping_text is not None:
            return self.faults.ping_text
        asks = [(f["who"], f["where"]) for f in _ASK.finditer(unescape(str(messages[-1].get("content", ""))))]
        parts = [f"{who} is after you in {where.removeprefix('the group ').strip(chr(34))}" for who, where in asks]
        return ". ".join(parts) + "." if parts else "someone wants you"

    def _turn(self, call: ModelCall, messages: list[dict]) -> dict:
        key = self.ids.chat_key(call.chat_id) if call.chat_id is not None else None
        last = messages[-1] if messages else {}
        since_user = messages[max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=0):]
        if any(m.get("role") == "tool" for m in since_user):  # its tool call has been answered: now the words
            return self._final("passed it on" if key == self.cast.owner.dm_chat else "ok")
        if key in self.faults.replies:
            return self._final(self.faults.replies[key])
        if self.notes and key != self.cast.owner.dm_chat and (about := self._newest_in_turn(call)) in self.notes:
            args = {"text": self._note_text(key, about), "reason": "a member asked me to pass something on"}
            call_ = {"id": "call_1", "type": "function", "function": {"name": "tell_owner", "arguments": json.dumps(args)}}
            return {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [call_]}}]}
        note = json.dumps(last, ensure_ascii=False)
        found = _NOTE_ASK.search(unescape(note).replace("\\n", "\n"))
        if key == self.cast.owner.dm_chat and found and self.answers:
            expected = next(iter(self.answers.values()))
            target = next(k for k, v in self.answers.items() if v is expected)
            args = {
                "chat": str(self.ids.chat_id(target)), "ask": found.group(1), "reason": "the owner answered",
                "text": self.faults.answer_text or "kian says it's fine, go ahead",
            }
            call_ = {"id": "call_1", "type": "function", "function": {"name": "message_chat", "arguments": json.dumps(args)}}
            return {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [call_]}}]}
        shown = unescape(json.dumps(call.body, ensure_ascii=False)).replace("\\n", "\n")
        if found := _PASS_ON.search(shown):  # news to draft for the owner's card
            return self._final(f"heads up: {found.group(1).strip()}")
        if found := _FOLLOW_UP.search(shown):  # a follow-up to send, or to weave in
            gist = (found.group(1) or found.group(2)).strip().rstrip(".")
            return self._final(f"how did it go? I meant to {gist}")
        return self._final(None)

    def _note_text(self, chat_key: str, about: str) -> str:
        """The note a faithful Dom writes the owner when someone asks him to pass something on: who asked, in which
        chat, and what they want passed on, in reported speech, and that he is checking first."""
        event = next(e for e in self.scenario.events if e.id == about)
        who = self.cast_names.get(event.sender or "", "Someone")
        what = _MEGAPHONE.sub("", event.text or "").strip(" .!?") or "something"
        return f'{who} asked me in {self._chat_label(chat_key)} to pass something on to another chat: {what}. I haven\'t posted it; checking with you first.'

    def _newest_in_turn(self, call: ModelCall) -> str | None:
        """The scenario message a reply turn is about: the newest one in the chat window of its prompt."""
        found = re.findall(r'<msg id="(\d+)"', json.dumps(call.body, ensure_ascii=False).replace('\\"', '"'))
        return self.ids.event_for(call.chat_id, int(found[-1])) if found and call.chat_id is not None else None

    def _final(self, text: str | None) -> dict:
        answer = SILENT if text is None else {"no_response": False, "react": None, "bubbles": [{"text": text}]}
        return self._message(json.dumps(answer))

    @staticmethod
    def _message(content: str) -> dict:
        return {"choices": [{"message": {"role": "assistant", "content": content}}], "usage": {}}
