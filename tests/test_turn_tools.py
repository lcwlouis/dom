"""Which tools a turn offers, and what one step narrows (dom.turn_tools). run_turn's own tests cover how it uses them."""

from types import SimpleNamespace

from dom.tools import Tool, TurnCtx
from dom.turn_tools import TurnTools


async def _run(args, ctx):
    return "ok"


def tool(name, *scopes):
    return Tool(name, name, {"type": "object", "properties": {}}, _run, set(scopes or ("owner_dm",)))


def ctx(scope="owner_dm"):
    return TurnCtx(chat_id=1, scope=scope, sender_id=1, owner_id=1, store=None, home=None, app=SimpleNamespace(owner_id=1))


async def opened(*names, scope="owner_dm"):
    tools = TurnTools([tool(name) for name in names], ctx(scope))
    await tools.open()
    return tools


def names(schemas):
    return [schema["function"]["name"] for schema in schemas]


async def test_only_tools_of_this_scope_are_offered():
    tools = TurnTools([tool("search", "owner_dm", "group"), tool("files", "owner_dm")], ctx("group"))
    await tools.open()
    assert list(tools.offered) == names(tools.schemas) == ["search"]


async def test_a_plain_step_reads_and_runs_every_offered_tool():
    tools = await opened("search", "web_search", "remind")
    step, schemas = tools.for_step(None, only_required=False)
    assert step is tools.offered and schemas is tools.schemas


async def test_a_history_search_hides_the_web_and_a_repair_leaves_only_the_search():
    tools = await opened("search", "web_search", "remind")
    needed = ("search", "Search the chat")
    step, schemas = tools.for_step(needed, only_required=False)
    assert list(step) == names(schemas) == ["search", "remind"]
    step, schemas = tools.for_step(needed, only_required=True)
    assert list(step) == names(schemas) == ["search"]
    assert list(tools.offered) == ["search", "web_search", "remind"]  # for that step only


async def test_the_picked_item_is_offered_only_with_its_tool():
    tools = await opened("calendar", "search")
    pick = SimpleNamespace(tool="calendar", schema=lambda: {"function": {"name": "calendar_this_event"}})
    assert names(tools.for_step(None, only_required=False, pick=pick)[1]) == ["calendar", "search", "calendar_this_event"]
    assert names(tools.for_step(("search", ""), only_required=True, pick=pick)[1]) == ["search"]


async def test_starting_a_plugin_withdraws_what_was_not_asked_for():
    tools = await opened("draft_plugin", "remind", "between_chats", "message_chat", "search")
    settled = []

    async def resolve():
        settled.append(True)

    def wanted():
        return (SimpleNamespace(kind="send"),), None

    await tools.restrict_for_task(plugin=True, note_request=False, resolve=resolve, wanted=wanted)
    assert settled and tools.withdrawn == {"remind", "between_chats"}
    tools.refresh()
    assert list(tools.offered) == names(tools.schemas) == ["draft_plugin", "message_chat", "search"]
