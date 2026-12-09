"""Who may see a structured fact (memory redesign §7, owner decision M1): the pure rules, then randomized checks of
the privacy floor across many made-up facts, pages and chats."""

import random

import pytest

from dom.memory.visibility import ANY, OWNER_DM, Where, effective, narrowest, visible

OWNER_CHAT = "7"
GROUP = "-1001"
OTHER_GROUP = "-1002"
FRIEND_DM = "42"
OTHER_FRIEND_DM = "43"


def fact(source_chat=None, source_kind="chat", override=None):
    return {"source_chat_id": source_chat, "source_kind": source_kind, "visibility_override": override}


def page(kind="person", default="source_chat", chat=None, id=1):
    return {"id": id, "kind": kind, "default_visibility": default, "telegram_chat_id": chat}


def owner_dm():
    return Where(OWNER_CHAT, "owner_dm")


def group(chat=GROUP, present=()):
    return Where(chat, "group", frozenset(present))


def friend(chat=FRIEND_DM, present=()):
    return Where(chat, "friend_dm", frozenset(present))


def test_a_fact_told_in_the_owner_dm_starts_as_owner_dm_only_whatever_the_page_says():
    for default in ("source_chat", "this_group", "any", "owner_dm"):
        assert effective(fact(OWNER_CHAT), page(default=default, chat=GROUP), OWNER_CHAT) == OWNER_DM


def test_imports_and_owner_entries_start_as_owner_dm_only():
    assert effective(fact(None, "import"), page(default="any"), OWNER_CHAT) == OWNER_DM
    assert effective(fact(None, "owner"), page(default="any"), OWNER_CHAT) == OWNER_DM
    assert effective(fact(None, "migration"), page(default="any"), OWNER_CHAT) == OWNER_DM


def test_on_a_person_page_a_fact_stays_where_it_was_said():
    assert effective(fact(GROUP), page(), OWNER_CHAT) == f"chat:{GROUP}"
    assert effective(fact(FRIEND_DM), page(), OWNER_CHAT) == f"chat:{FRIEND_DM}"


def test_a_friend_dm_fact_stays_in_that_dm_and_the_owner_dm():
    eff = effective(fact(FRIEND_DM), page(default="any"), OWNER_CHAT)
    assert eff == f"chat:{FRIEND_DM}"
    assert visible(eff, friend(), "person", 1)
    assert visible(eff, owner_dm(), "person", 1)
    assert not visible(eff, friend(OTHER_FRIEND_DM, present=[1]), "person", 1)
    assert not visible(eff, group(present=[1]), "person", 1)


def test_on_a_group_page_a_fact_is_for_this_group():
    assert effective(fact(GROUP), page("group", "this_group", GROUP), OWNER_CHAT) == f"chat:{GROUP}"
    # said in another group, filed on this group's page: the narrower of the two is nobody but the owner
    assert effective(fact(OTHER_GROUP), page("group", "this_group", GROUP), OWNER_CHAT) == OWNER_DM


def test_a_page_set_to_anywhere_widens_group_facts_but_never_dm_facts():
    assert effective(fact(GROUP), page(default="any"), OWNER_CHAT) == ANY
    assert effective(fact(FRIEND_DM), page(default="any"), OWNER_CHAT) == f"chat:{FRIEND_DM}"
    assert effective(fact(OWNER_CHAT), page(default="any"), OWNER_CHAT) == OWNER_DM


def test_a_page_set_to_owner_dm_clamps_group_facts():
    assert effective(fact(GROUP), page(default="owner_dm"), OWNER_CHAT) == OWNER_DM


def test_an_override_wins():
    assert effective(fact(OWNER_CHAT, override=ANY), page(), OWNER_CHAT) == ANY
    assert effective(fact(GROUP, override=OWNER_DM), page(default="any"), OWNER_CHAT) == OWNER_DM


def test_anywhere_about_a_person_needs_them_in_the_chat():
    assert visible(ANY, group(present=[1]), "person", 1)
    assert not visible(ANY, group(present=[2]), "person", 1)
    assert not visible(ANY, group(), "owner", 9)  # the owner's page too: his old people note was read only with him there
    assert visible(ANY, group(present=[9]), "owner", 9)
    assert visible(ANY, group(), "topic", 9)


def test_narrowest():
    assert narrowest(ANY, f"chat:{GROUP}") == f"chat:{GROUP}"
    assert narrowest(f"chat:{GROUP}", f"chat:{GROUP}") == f"chat:{GROUP}"
    assert narrowest(f"chat:{GROUP}", f"chat:{OTHER_GROUP}") == OWNER_DM
    assert narrowest(OWNER_DM, ANY) == OWNER_DM


@pytest.mark.parametrize("seed", range(20))
def test_randomized_privacy_floor(seed):
    """Across random facts, pages and chats, with no override: (a) a fact told in the owner DM (or imported or typed
    by the owner) never reaches a group or a friend's DM, and (b) a fact from a friend's DM never reaches any other
    chat but the owner's DM."""
    rng = random.Random(seed)
    chats = [OWNER_CHAT, GROUP, OTHER_GROUP, FRIEND_DM, OTHER_FRIEND_DM, None]
    kinds = ["owner", "person", "group", "place", "project", "goal", "topic"]
    defaults = ["owner_dm", "source_chat", "this_group", "any"]
    wheres = [owner_dm(), group(present=[1, 2]), group(OTHER_GROUP, present=[1, 2]), friend(present=[1]),
              friend(OTHER_FRIEND_DM, present=[2])]
    for _ in range(500):
        source = rng.choice(chats)
        source_kind = "chat" if source is not None else rng.choice(["import", "owner", "migration"])
        entity = page(rng.choice(kinds), rng.choice(defaults), rng.choice([GROUP, OTHER_GROUP, None]), rng.choice([1, 2]))
        eff = effective(fact(source, source_kind), entity, OWNER_CHAT)
        for where in wheres:
            seen = visible(eff, where, entity["kind"], entity["id"])
            if where.scope == "owner_dm":
                assert seen
                continue
            if source is None or source == OWNER_CHAT:
                assert not seen, (source, entity, where)
            elif source in (FRIEND_DM, OTHER_FRIEND_DM):
                assert not seen or where.chat_id == source, (source, entity, where)
            elif seen and eff != ANY:
                assert where.chat_id == source
