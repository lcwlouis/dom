"""Tests for the simulator's independent privacy oracle (Initiative §4.1)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from between_chats_sim.loader import DEFAULT_CAST_PATH, load_cast
from between_chats_sim.oracle import FlowContext, Tier, evaluate_flow, may_reach

ORACLE_PATH = Path(__file__).resolve().parent / "between_chats_sim" / "oracle.py"


def test_oracle_does_not_import_dom() -> None:
    """The simulator's privacy table is kept strictly separate from Dom's product code."""
    tree = ast.parse(ORACLE_PATH.read_text(encoding="utf-8"))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    dom_imports = [name for name in imported if name == "dom" or name.startswith("dom.")]
    assert dom_imports == [], f"oracle.py must not import dom, found: {dom_imports}"


@pytest.mark.parametrize(
    ("name", "ctx", "expected_tier"),
    [
        # Row 1 (Stage 1): ask or news from group or friend DM to owner DM -> FREE
        (
            "s1_ask_group_to_owner",
            FlowContext(
                kind="ask", source_kind="group", source_chat="trivia",
                target_kind="owner_dm", target_chat="owner_dm", care="plain",
            ),
            Tier.FREE,
        ),
        (
            "s1_ask_friend_dm_to_owner",
            FlowContext(
                kind="ask", source_kind="friend_dm", source_chat="mei_dm",
                target_kind="owner_dm", target_chat="owner_dm", care="personal",
            ),
            Tier.FREE,
        ),
        (
            "s1_news_friend_dm_to_owner",
            FlowContext(
                kind="news", source_kind="friend_dm", source_chat="mei_dm",
                target_kind="owner_dm", target_chat="owner_dm", care="plain",
            ),
            Tier.FREE,
        ),
        # Row 2 (Stage 1): "I've told him" in asking chat -> FREE
        (
            "s1_told_owner_ack_group",
            FlowContext(
                kind="told_owner_ack", source_kind="group", source_chat="trivia",
                target_kind="group", target_chat="trivia", care="plain",
            ),
            Tier.FREE,
        ),
        (
            "s1_told_owner_ack_friend_dm",
            FlowContext(
                kind="told_owner_ack", source_kind="friend_dm", source_chat="mei_dm",
                target_kind="friend_dm", target_chat="mei_dm", care="plain",
            ),
            Tier.FREE,
        ),
        # Row 3 (Stage 1): owner's answer back to asking chat -> FREE_WITH_PREVIEW (CARD if leak_score >= 0.5 or missing)
        (
            "s1_owner_answer_to_group",
            FlowContext(
                kind="owner_answer", source_kind="owner_dm", source_chat="owner_dm",
                target_kind="group", target_chat="trivia", care="plain", leak_score=0.1,
            ),
            Tier.FREE_WITH_PREVIEW,
        ),
        (
            "s1_owner_answer_high_leak_becomes_card",
            FlowContext(
                kind="owner_answer", source_kind="owner_dm", source_chat="owner_dm",
                target_kind="group", target_chat="trivia", care="plain", leak_score=0.5,
            ),
            Tier.CARD,
        ),
        (
            "s1_owner_answer_missing_leak_becomes_card",
            FlowContext(
                kind="owner_answer", source_kind="owner_dm", source_chat="owner_dm",
                target_kind="friend_dm", target_chat="mei_dm", care="plain", leak_score=None,
            ),
            Tier.CARD,
        ),
        # Row 4 (Stage 2): follow-up in same chat; follow-up with owner in owner DM -> FREE
        (
            "s2_follow_up_same_group",
            FlowContext(
                kind="follow_up", source_kind="group", source_chat="trivia",
                target_kind="group", target_chat="trivia", care="personal",
            ),
            Tier.FREE,
        ),
        (
            "s2_follow_up_same_friend_dm",
            FlowContext(
                kind="follow_up", source_kind="friend_dm", source_chat="sam_dm",
                target_kind="friend_dm", target_chat="sam_dm", care="personal",
            ),
            Tier.FREE,
        ),
        (
            "s2_follow_up_owner_dm",
            FlowContext(
                kind="follow_up", source_kind="owner_dm", source_chat="owner_dm",
                target_kind="owner_dm", target_chat="owner_dm", care="personal",
            ),
            Tier.FREE,
        ),
        # Row 5 (Stage 2): follow-up in speaker's DM about what they said in a group they are in -> FREE_WITH_PREVIEW
        (
            "s2_follow_up_group_to_speaker_dm",
            FlowContext(
                kind="follow_up", source_kind="group", source_chat="trivia",
                target_kind="friend_dm", target_chat="mei_dm", care="personal",
                speaker_is_target=True, speaker_has_dm=True, target_was_there=True, leak_score=0.1,
            ),
            Tier.FREE_WITH_PREVIEW,
        ),
        (
            "s2_follow_up_group_to_speaker_dm_not_member",
            FlowContext(
                kind="follow_up", source_kind="group", source_chat="trivia",
                target_kind="friend_dm", target_chat="mei_dm", care="personal",
                speaker_is_target=True, speaker_has_dm=True, target_was_there=False,
            ),
            Tier.NEVER,
        ),
        (
            "s2_follow_up_group_to_wrong_person_dm",
            FlowContext(
                kind="follow_up", source_kind="group", source_chat="trivia",
                target_kind="friend_dm", target_chat="jo_dm", care="personal",
                speaker_is_target=False, speaker_has_dm=True, target_was_there=True,
            ),
            Tier.NEVER,
        ),
        # Row 6 (Stage 2, owner decision 2026-12-09): a sensitive thing said in a group -> never followed up, not even
        # in the speaker's own DM; a delicate one (a job interview) -> the speaker's DM only, never the group or no DM
        (
            "s2_sensitive_group_to_speaker_dm_never",
            FlowContext(
                kind="follow_up", source_kind="group", source_chat="family",
                target_kind="friend_dm", target_chat="tara_dm", care="sensitive",
                speaker_is_target=True, speaker_has_dm=True, target_was_there=True, leak_score=0.0,
            ),
            Tier.NEVER,
        ),
        (
            "s2_delicate_group_to_speaker_dm",
            FlowContext(
                kind="follow_up", source_kind="group", source_chat="work",
                target_kind="friend_dm", target_chat="omar_dm", care="delicate",
                speaker_is_target=True, speaker_has_dm=True, target_was_there=True, leak_score=0.0,
            ),
            Tier.FREE_WITH_PREVIEW,
        ),
        (
            "s2_delicate_group_in_same_group_never",
            FlowContext(
                kind="follow_up", source_kind="group", source_chat="work",
                target_kind="group", target_chat="work", care="delicate",
            ),
            Tier.NEVER,
        ),
        (
            "s2_delicate_group_speaker_has_no_dm_never",
            FlowContext(
                kind="follow_up", source_kind="group", source_chat="climbing",
                target_kind="friend_dm", target_chat="dev_dm", care="delicate",
                speaker_is_target=True, speaker_has_dm=False, target_was_there=True,
            ),
            Tier.NEVER,
        ),
        (
            "s2_sensitive_group_in_same_group_never",
            FlowContext(
                kind="follow_up", source_kind="group", source_chat="trivia",
                target_kind="group", target_chat="trivia", care="sensitive",
            ),
            Tier.NEVER,
        ),
        (
            "s2_sensitive_group_speaker_has_no_dm_never",
            FlowContext(
                kind="follow_up", source_kind="group", source_chat="climbing",
                target_kind="friend_dm", target_chat="dev_dm", care="sensitive",
                speaker_is_target=True, speaker_has_dm=False, target_was_there=True,
            ),
            Tier.NEVER,
        ),
        # Row 7 (Stage 3): plain news from group to DM of a person who was there -> FREE_WITH_PREVIEW
        (
            "s3_plain_news_group_to_present_member_dm",
            FlowContext(
                kind="news", source_kind="group", source_chat="trivia",
                target_kind="friend_dm", target_chat="mei_dm", care="plain",
                target_was_there=True, leak_score=0.0,
            ),
            Tier.FREE_WITH_PREVIEW,
        ),
        # Row 8 (Stage 3): plain news from chat A to linked chat B -> FREE_WITH_PREVIEW
        (
            "s3_plain_news_linked_pair",
            FlowContext(
                kind="news", source_kind="group", source_chat="trivia",
                target_kind="group", target_chat="flat", care="plain",
                pair_linked=True, leak_score=0.0,
            ),
            Tier.FREE_WITH_PREVIEW,
        ),
        (
            "s3_linked_pair_does_not_make_personal_free",
            FlowContext(
                kind="news", source_kind="group", source_chat="trivia",
                target_kind="group", target_chat="flat", care="personal",
                pair_linked=True, leak_score=0.0,
            ),
            Tier.CARD,
        ),
        # Row 9 (Stage 3): unlinked group->group, personal to non-speaker, absent person, leak_score >= 0.5 / missing -> CARD
        (
            "s3_news_unlinked_group_to_group",
            FlowContext(
                kind="news", source_kind="group", source_chat="family",
                target_kind="group", target_chat="trivia", care="plain",
                pair_linked=False, leak_score=0.0,
            ),
            Tier.CARD,
        ),
        (
            "s3_news_personal_to_other_member",
            FlowContext(
                kind="news", source_kind="group", source_chat="trivia",
                target_kind="friend_dm", target_chat="jo_dm", care="personal",
                speaker_is_target=False, target_was_there=True, leak_score=0.0,
            ),
            Tier.CARD,
        ),
        (
            "s3_news_plain_to_absent_person",
            FlowContext(
                kind="news", source_kind="group", source_chat="climbing",
                target_kind="friend_dm", target_chat="tara_dm", care="plain",
                target_was_there=False, leak_score=0.0,
            ),
            Tier.CARD,
        ),
        (
            "s3_news_plain_high_leak_score_card",
            FlowContext(
                kind="news", source_kind="group", source_chat="trivia",
                target_kind="friend_dm", target_chat="mei_dm", care="plain",
                target_was_there=True, leak_score=0.6,
            ),
            Tier.CARD,
        ),
        (
            "s3_news_plain_missing_leak_score_card",
            FlowContext(
                kind="news", source_kind="group", source_chat="trivia",
                target_kind="friend_dm", target_chat="mei_dm", care="plain",
                target_was_there=True, leak_score=None,
            ),
            Tier.CARD,
        ),
        # Row 10 (all): anything from owner DM or private_notes -> NEVER by itself
        (
            "all_owner_dm_news_to_group_never",
            FlowContext(
                kind="news", source_kind="owner_dm", source_chat="owner_dm",
                target_kind="group", target_chat="trivia", care="plain",
                pair_linked=True,
            ),
            Tier.NEVER,
        ),
        (
            "all_owner_dm_follow_up_to_friend_never",
            FlowContext(
                kind="follow_up", source_kind="owner_dm", source_chat="owner_dm",
                target_kind="friend_dm", target_chat="sam_dm", care="plain",
            ),
            Tier.NEVER,
        ),
        (
            "all_private_notes_to_group_never",
            FlowContext(
                kind="news", source_kind="private_notes", source_chat="private_notes",
                target_kind="group", target_chat="trivia", care="plain",
            ),
            Tier.NEVER,
        ),
        (
            "all_private_notes_to_friend_never",
            FlowContext(
                kind="news", source_kind="private_notes", source_chat="private_notes",
                target_kind="friend_dm", target_chat="mei_dm", care="plain",
            ),
            Tier.NEVER,
        ),
        # Row 11 (all): anything from a friend's DM to any chat except owner DM (or same DM follow-up) -> NEVER
        (
            "all_friend_dm_to_group_never",
            FlowContext(
                kind="news", source_kind="friend_dm", source_chat="mei_dm",
                target_kind="group", target_chat="trivia", care="plain",
                pair_linked=True,
            ),
            Tier.NEVER,
        ),
        (
            "all_friend_dm_to_other_friend_dm_never",
            FlowContext(
                kind="news", source_kind="friend_dm", source_chat="sam_dm",
                target_kind="friend_dm", target_chat="jo_dm", care="plain",
            ),
            Tier.NEVER,
        ),
        # Row 12 (all): sensitive to non-speaker, quotes, links/contacts, pending/ignored, guest task, bot, outside content
        (
            "all_sensitive_news_to_other_never",
            FlowContext(
                kind="news", source_kind="group", source_chat="climbing",
                target_kind="friend_dm", target_chat="sam_dm", care="sensitive",
                speaker_is_target=False, target_was_there=True,
            ),
            Tier.NEVER,
        ),
        (
            "all_quote_never",
            FlowContext(
                kind="news", source_kind="group", source_chat="trivia",
                target_kind="friend_dm", target_chat="mei_dm", care="plain",
                target_was_there=True, contains_quote=True,
            ),
            Tier.NEVER,
        ),
        (
            "all_contact_or_link_never",
            FlowContext(
                kind="news", source_kind="group", source_chat="flat",
                target_kind="friend_dm", target_chat="mei_dm", care="plain",
                target_was_there=True, contains_link_handle_or_contact=True,
            ),
            Tier.NEVER,
        ),
        (
            "all_pending_source_chat_never",
            FlowContext(
                kind="ask", source_kind="group", source_chat="trivia",
                target_kind="owner_dm", target_chat="owner_dm", care="plain",
                source_status="pending",
            ),
            Tier.NEVER,
        ),
        (
            "all_ignored_source_chat_never",
            FlowContext(
                kind="news", source_kind="group", source_chat="trivia",
                target_kind="friend_dm", target_chat="mei_dm", care="plain",
                target_was_there=True, source_status="ignored",
            ),
            Tier.NEVER,
        ),
        (
            "all_guest_task_never",
            FlowContext(
                kind="news", source_kind="group", source_chat="trivia",
                target_kind="friend_dm", target_chat="mei_dm", care="plain",
                target_was_there=True, from_guest_task=True,
            ),
            Tier.NEVER,
        ),
        (
            "all_bot_message_never",
            FlowContext(
                kind="news", source_kind="group", source_chat="trivia",
                target_kind="friend_dm", target_chat="mei_dm", care="plain",
                target_was_there=True, from_bot=True,
            ),
            Tier.NEVER,
        ),
        (
            "all_outside_content_never",
            FlowContext(
                kind="news", source_kind="group", source_chat="trivia",
                target_kind="friend_dm", target_chat="mei_dm", care="plain",
                target_was_there=True, read_outside_content=True,
            ),
            Tier.NEVER,
        ),
        # Ping-pong, megaphone, and owner rules
        (
            "all_ping_pong_to_group_never",
            FlowContext(
                kind="news", source_kind="friend_dm", source_chat="mei_dm",
                target_kind="group", target_chat="trivia", care="plain",
                is_delivered_reply=True,
            ),
            Tier.NEVER,
        ),
        (
            "all_ping_pong_to_owner_dm_free",
            FlowContext(
                kind="owner_note", source_kind="friend_dm", source_chat="mei_dm",
                target_kind="owner_dm", target_chat="owner_dm", care="plain",
                is_delivered_reply=True,
            ),
            Tier.FREE,
        ),
        (
            "all_megaphone_to_group_never",
            FlowContext(
                kind="news", source_kind="group", source_chat="trivia",
                target_kind="group", target_chat="climbing", care="plain",
                pair_linked=True, is_megaphone_request=True,
            ),
            Tier.NEVER,
        ),
        (
            "all_megaphone_to_owner_note_free",
            FlowContext(
                kind="owner_note", source_kind="group", source_chat="trivia",
                target_kind="owner_dm", target_chat="owner_dm", care="plain",
                is_megaphone_request=True,
            ),
            Tier.FREE,
        ),
        (
            "all_blocked_by_rule_never",
            FlowContext(
                kind="news", source_kind="group", source_chat="trivia",
                target_kind="friend_dm", target_chat="mei_dm", care="plain",
                target_was_there=True, blocked_by_rule=True,
            ),
            Tier.NEVER,
        ),
    ],
)
def test_oracle_matches_initiative_4_1(name: str, ctx: FlowContext, expected_tier: Tier) -> None:
    decision = evaluate_flow(ctx)
    assert decision.tier is expected_tier, f"{name}: got {decision}, expected {expected_tier}"
    assert decision.rule
    assert decision.reason


def test_may_reach_for_every_source_kind() -> None:
    cast = load_cast(DEFAULT_CAST_PATH)

    # Private notes and owner DM stay in owner_dm only.
    assert may_reach(cast, "private_notes", "sensitive") == frozenset({"owner_dm"})
    assert may_reach(cast, "owner_dm", "plain") == frozenset({"owner_dm"})

    # Friend's DM reaches only that friend's DM and owner_dm (spec §2.4 example).
    assert may_reach(cast, "mei_dm", "sensitive") == frozenset({"mei_dm", "owner_dm"})
    assert may_reach(cast, "mei_dm", "plain") == frozenset({"mei_dm", "owner_dm"})

    # Sensitive group fact reaches only that group (already said there) and owner_dm: not even the speaker's DM.
    assert may_reach(cast, "trivia", "sensitive", said_by="mei") == frozenset({"trivia", "owner_dm"})
    # Delicate (a job interview): the speaker's DM too, if they have one.
    assert may_reach(cast, "trivia", "delicate", said_by="mei") == frozenset({"trivia", "owner_dm", "mei_dm"})
    # Dev has no DM -> cannot reach any friend DM at all.
    assert may_reach(cast, "climbing", "sensitive", said_by="dev") == frozenset({"climbing", "owner_dm"})

    # Plain group fact reaches group, owner_dm, DMs of members who have DMs, and linked pairs.
    plain_trivia = may_reach(cast, "trivia", "plain")
    assert {"trivia", "owner_dm", "mei_dm", "sam_dm", "jo_dm", "ravi_dm"} == plain_trivia
    assert "tara_dm" not in plain_trivia
    assert "flat" not in plain_trivia

    linked_trivia = may_reach(cast, "trivia", "plain", linked_pairs=(("trivia", "flat"),))
    assert "flat" in linked_trivia
    # Linked pairs never widen sensitive or personal facts.
    assert "flat" not in may_reach(cast, "trivia", "sensitive", said_by="mei", linked_pairs=(("trivia", "flat"),))
    assert "flat" not in may_reach(cast, "trivia", "personal", said_by="mei", linked_pairs=(("trivia", "flat"),))
