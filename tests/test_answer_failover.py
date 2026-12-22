"""One chat answer waits for an absent local server once per window, not once per tool round, and nothing learned leaves it.

Synthetic HTTP on a hand-moved clock: no request leaves the process and no test sleeps."""

import asyncio
import json
from functools import partial

import httpx
import pytest

from dom import llm
from dom.config import ModelEndpoint
from dom.effort import TurnEffort
from dom.llm import ChatClient, FallbackClient, ProviderBudgetError, observe_route, turn_effort
from dom.usage import ModelCallSkipped, counted_attempts, model_request
from test_escalation import answer, price_list, start, wire
from test_usage import usage_rows
from tghelpers import OWNER, drain_dispatch, no_sleep

HOME, LAB, SPARE, BACKUP = "home", "lab", "spare", "backup.example.test"
OPENROUTER = "openrouter.ai"
ABSENT = (5, httpx.ConnectTimeout)
UP = (1, 200)


class Net:
    """Providers by host. Each takes some seconds of the fake clock, then answers a status or raises an error."""

    def __init__(self, monkeypatch, **does):
        self.now, self.asked = 1000.0, []
        self.does = {HOME: ABSENT, LAB: ABSENT, SPARE: UP, BACKUP: UP, OPENROUTER: UP, **does}
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(self.respond))
        monkeypatch.setattr(llm, "monotonic", lambda: self.now)

    async def respond(self, request):
        host = request.url.host
        self.asked.append(host)
        seconds, result = self.does[host]
        self.now += seconds
        if isinstance(result, str):  # a stream that went silent, as ChatClient._stream marks it
            request.extensions["dom_stream_deadline"] = result
            result = httpx.ReadTimeout
        if not isinstance(result, int):
            raise result("synthetic", request=request)
        return httpx.Response(result, json={"choices": [{"message": {"role": "assistant", "content": host}}]})

    def route(self, *hosts):
        primary, *rest = [
            ChatClient(ModelEndpoint(
                base_url=f"http://{host}/v1" if "." not in host else f"https://{host}/api/v1", model=host,
            ), None, self.http, sleep=no_sleep) for host in hosts
        ]
        return FallbackClient(primary, *(rest or [None]))

    async def ask(self, client, **kwargs):
        """One model call of an answer, as `run_turn` makes it. Returns the hosts asked, in order."""
        before = len(self.asked)
        with observe_route(client) as route:
            reply = await client.complete([{"role": "user", "content": "hi"}], [], **kwargs)
        assert reply["content"] == self.asked[-1]
        assert route.used_fallback == (reply["content"] != client.primary.endpoint.model)  # what style reads
        return self.asked[before:]


@pytest.fixture
def net(monkeypatch):
    return partial(Net, monkeypatch)


def test_effort_selection_also_works_outside_the_event_loop():
    with one_answer() as effort:
        assert llm.current_effort() is effort


def one_answer():
    return turn_effort(TurnEffort("light", "default"))


@pytest.mark.parametrize("hosted", [BACKUP, OPENROUTER])
async def test_a_hosted_fallback_never_goes_ahead_of_a_recovered_local_server(net, hosted):
    net = net()
    client = net.route(HOME, hosted)
    with one_answer():
        assert await net.ask(client) == [HOME, hosted]
        net.does[HOME] = UP
        assert await net.ask(client) == [HOME]


# ---- the fix, through the real dispatcher ---------------------------------------------------------------------------


@pytest.mark.parametrize("wait, error", [(5, httpx.ConnectTimeout), (3, httpx.ConnectError)])
async def test_a_tool_reply_waits_once_for_an_absent_server_and_the_next_message_asks_it_again(
    make_app, monkeypatch, wait, error,
):
    app = make_app()
    now, attempts = 1000.0, []
    monkeypatch.setattr(llm, "monotonic", lambda: now)

    async def respond(request):
        nonlocal now
        if request.method == "GET":
            return price_list(request)
        model = json.loads(request.content)["model"]
        attempts.append(model)
        if model == "local":
            now += wait
            raise error("absent", request=request)
        now += 1
        return answer(len(attempts) if attempts.count("backup") % 5 else None)  # four tool rounds, then the reply

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        wire(app, http)
        endpoint = ModelEndpoint(base_url="http://spare/v1", model="backup")
        app.client = FallbackClient(app.client, ChatClient(endpoint, None, http, sleep=no_sleep, usage=app.dispatch.usage))
        await start(app)
        await drain_dispatch(app.dispatch)
        assert attempts == ["local"] + ["backup"] * 5
        await start(app, msg_id=2)  # five seconds after the failed connection: a new answer finds out for itself
        await drain_dispatch(app.dispatch)

    assert attempts == (["local"] + ["backup"] * 5) * 2
    rows = [row for row in usage_rows(app) if row[0] == "chat"]
    assert [(row[1], row[7]) for row in rows] == [("backup", 1)] * 10  # every local fallback reply recorded
    assert len([call for call in app.bot.of("send", OWNER) if call[2] == "hey"]) == 2


# ---- the window -----------------------------------------------------------------------------------------------------


async def test_the_server_is_asked_again_when_the_window_ends_and_takes_over_once_it_is_back(net):
    net = net()
    client = net.route(HOME, SPARE)
    with one_answer():
        assert await net.ask(client) == [HOME, SPARE]
        failed_at = net.now - 1
        net.now = failed_at + llm.CONNECT_RECHECK_SECONDS - 0.5
        assert await net.ask(client) == [SPARE]  # being passed over does not extend the window
        assert await net.ask(client) == [HOME, SPARE]
        assert await net.ask(client) == [SPARE]  # a new failure starts a new window
        net.does[HOME] = UP
        net.now += llm.CONNECT_RECHECK_SECONDS
        assert await net.ask(client) == [HOME]
        assert await net.ask(client) == [HOME]
    assert llm.CONNECT_RECHECK_SECONDS <= 10


async def test_a_refusal_that_costs_no_time_is_never_passed_over(net):
    net = net(**{HOME: (0, httpx.ConnectError)})
    client = net.route(HOME, SPARE)
    with one_answer():
        assert await net.ask(client) == [HOME, SPARE]
        assert await net.ask(client) == [HOME, SPARE]


async def test_only_the_connection_attempt_itself_is_timed(net):
    """A busy server that answers 503 for a while and then refuses at once did not keep the answer waiting to connect."""
    net = net(**{HOME: (4, 503)})
    client = net.route(HOME, SPARE)

    async def restarting(_):
        net.does[HOME] = (0, httpx.ConnectError)

    client.primary._sleep = restarting
    with one_answer():
        assert await net.ask(client) == [HOME, HOME, SPARE]
        assert await net.ask(client) == [HOME, SPARE]


@pytest.mark.parametrize("host, failure", [
    (HOME, (5, 503)), (HOME, (5, 401)), (HOME, (5, 429)), (OPENROUTER, (5, 402)),
    (HOME, (5, httpx.ReadTimeout)), (HOME, (20, "first_byte")), (HOME, (20, "between_chunks")), (HOME, (90, "overall")),
    (HOME, (5, httpx.ReadError)), (HOME, (5, httpx.PoolTimeout)), (HOME, (5, httpx.RemoteProtocolError)),
    (BACKUP, ABSENT),  # a hosted provider
])
async def test_no_other_failure_changes_the_order(net, host, failure):
    net = net(**{host: failure})
    client = net.route(host, SPARE)
    with one_answer():
        full = [host, SPARE]
        assert await net.ask(client, once=True) == full
        assert await net.ask(client, once=True) == full


async def test_a_later_failure_of_another_kind_replaces_what_was_learned(net):
    net = net()
    client = net.route(HOME, SPARE)
    with one_answer():
        await net.ask(client)
        net.does |= {SPARE: (1, 503), HOME: (0, httpx.ReadError)}
        with pytest.raises(httpx.HTTPStatusError):
            await net.ask(client, once=True)
        net.does[SPARE] = UP
        assert await net.ask(client) == [HOME, SPARE]
        assert await net.ask(client) == [HOME, SPARE]


# ---- who may be asked -----------------------------------------------------------------------------------------------


async def test_a_provider_that_never_answered_is_not_moved_up(net):
    net = net(**{BACKUP: (1, 503)})
    client = net.route(HOME, BACKUP, SPARE)
    with one_answer():
        assert await net.ask(client, once=True) == [HOME, BACKUP, SPARE]
        assert await net.ask(client, once=True) == [HOME, BACKUP, SPARE]


async def test_every_blocked_local_server_before_the_one_that_answered_is_passed_over(net):
    net = net()
    client = net.route(HOME, LAB, SPARE, BACKUP)
    with one_answer():
        assert await net.ask(client) == [HOME, LAB, SPARE]
        assert await net.ask(client) == [SPARE]
        net.now += 4  # HOME failed five seconds before LAB: its window ends first, and the full order runs
        assert await net.ask(client) == [HOME, LAB, SPARE]


async def test_when_it_fails_the_configured_order_runs_with_each_provider_asked_once(net):
    net = net()
    client = net.route(HOME, SPARE, BACKUP)
    with one_answer():
        await net.ask(client)
        net.does[SPARE] = (1, 503)
        # BACKUP has not answered here, so it is reached only after the local server was really tried again
        assert await net.ask(client, once=True) == [SPARE, HOME, BACKUP]


@pytest.mark.parametrize("status", [503, 400])
async def test_the_last_provider_failing_raises_its_own_error_and_resets_the_order(net, status):
    net = net()
    client = net.route(HOME, SPARE)
    with one_answer():
        await net.ask(client)
        net.does[SPARE] = (1, status)
        net.asked.clear()
        with pytest.raises(httpx.HTTPStatusError) as failed:
            await net.ask(client, once=True)
        assert failed.value.response.status_code == status and net.asked == [SPARE, HOME]
        net.asked.clear()
        with pytest.raises(httpx.HTTPStatusError):  # the shorter recovery call starts at the top, as before
            await net.ask(client, once=True)
        assert net.asked == [HOME, SPARE]


@pytest.mark.parametrize("status", [503, 400])
async def test_a_server_that_came_back_answers_when_the_fallback_fails(net, status):
    net = net()
    client = net.route(HOME, SPARE)
    with one_answer():
        await net.ask(client)
        net.does |= {HOME: UP, SPARE: (1, status)}
        assert await net.ask(client, once=True) == [SPARE, HOME]
        assert await net.ask(client) == [HOME]


async def test_a_route_with_no_fallback_always_asks_its_only_provider(net):
    net = net()
    client = net.route(HOME)
    with one_answer():
        for _ in range(2):
            with pytest.raises(httpx.ConnectTimeout):
                await net.ask(client)
    assert net.asked == [HOME, HOME]


async def test_asking_the_fallbacks_directly_keeps_their_order(net):
    net = net()
    client = net.route(HOME, SPARE, BACKUP)
    with one_answer():
        await net.ask(client)
        net.asked.clear()
        with observe_route(client):
            await client.complete_on_fallback([], [])
        assert net.asked == [SPARE]
        assert await net.ask(client) == [SPARE]


# ---- spend ----------------------------------------------------------------------------------------------------------


async def test_the_spend_check_still_runs_before_the_provider_asked_first(net):
    net = net()
    client = net.route(HOME, SPARE)
    checks, allowed = [], True

    async def check():
        checks.append(len(net.asked))
        return allowed

    with model_request("chat", OWNER, check), one_answer(), counted_attempts() as count:
        await net.ask(client)
        assert await net.ask(client) == [SPARE]
        assert checks == [0, 1, 2] and count() == 3  # one check and one count for each request sent, none for the skipped one
        allowed = False
        with pytest.raises(ModelCallSkipped):
            await net.ask(client)
        assert net.asked == [HOME, SPARE, SPARE] and count() == 3


async def test_a_budget_refusal_is_counted_once_and_the_last_error_stands(net):
    net = net()
    client = net.route(HOME, OPENROUTER, BACKUP)
    with one_answer():
        await net.ask(client)
        net.does |= {OPENROUTER: (1, 402), BACKUP: (1, 503)}
        net.asked.clear()
        with pytest.raises(httpx.HTTPStatusError) as failed:
            await net.ask(client, once=True)
        assert net.asked == [HOME, OPENROUTER, BACKUP] and failed.value.response.status_code == 503

        client = net.route(HOME, OPENROUTER)
        net.does[OPENROUTER] = UP
        await net.ask(client)
        net.does[OPENROUTER] = (1, 402)
        with pytest.raises(ProviderBudgetError):  # not "every provider refused": the local one did not
            await net.ask(client, once=True)


async def test_cancelling_the_call_asks_nobody_else(net):
    net = net()
    client = net.route(HOME, SPARE)
    waiting = asyncio.Event()
    respond = client.fallback.http._transport.handler

    async def run():
        with one_answer():
            await net.ask(client)

            async def hang(request):
                net.asked.append(request.url.host)
                waiting.set()
                await asyncio.Future()

            client.fallback.http._transport.handler = hang
            try:
                await net.ask(client)
            finally:
                client.fallback.http._transport.handler = respond

    async with asyncio.timeout(3):
        task = asyncio.create_task(run())
        await waiting.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert net.asked == [HOME, SPARE, SPARE]


# ---- nothing leaves the answer --------------------------------------------------------------------------------------


async def test_interleaved_answers_on_one_client_learn_separately(net):
    net = net()
    client = net.route(HOME, SPARE)
    turns = {name: asyncio.Event() for name in "ab"}
    log = []

    async def chat(name, other, chat_id):
        async def allowed():
            return True

        with model_request("chat", chat_id, allowed), one_answer():
            for _ in range(3):
                await turns[name].wait()
                turns[name].clear()
                log.append((name, await net.ask(client)))
                turns[other].set()

    async with asyncio.timeout(3):
        turns["a"].set()
        await asyncio.gather(chat("a", "b", 1), chat("b", "a", 2))
    # b's first call comes right after a's failure, and asks the local server all the same
    assert log[:4] == [("a", [HOME, SPARE]), ("b", [HOME, SPARE]), ("a", [SPARE]), ("b", [SPARE])]
    assert len(log) == 6


async def test_calls_in_flight_together_do_not_share_a_result(net):
    """b is waiting on the fallback while a learns, reuses and finishes: neither side's state reaches the other."""
    net = net()
    client = net.route(HOME, SPARE)
    held, release = asyncio.Event(), asyncio.Event()
    respond = net.respond

    async def handler(request):
        response = await respond(request)
        if json.loads(request.content)["messages"][0]["content"] == "slow":
            held.set()
            await release.wait()
        return response

    net.http._transport.handler = handler

    async def slow():
        with one_answer(), observe_route(client):
            await client.complete([{"role": "user", "content": "slow"}], [])
        return True

    async with asyncio.timeout(3):
        task = asyncio.create_task(slow())
        await held.wait()
        with one_answer():
            assert await net.ask(client) == [HOME, SPARE]
            release.set()
            assert await task
            assert await net.ask(client) == [SPARE]
        with one_answer():
            assert await net.ask(client) == [HOME, SPARE]


async def observed_call(client):
    with observe_route(client):
        await client.complete([], [])


async def test_a_task_started_inside_the_answer_neither_reads_nor_changes_what_it_learned(net):
    net = net()
    client = net.route(HOME, SPARE)
    async with asyncio.timeout(3):
        with one_answer():
            # its context is a copy that holds the same answer, as a tool's does (dispatch runs each in its own task)
            assert await asyncio.create_task(net.ask(client)) == [HOME, SPARE]
            assert await net.ask(client) == [HOME, SPARE]
            assert await asyncio.create_task(net.ask(client)) == [HOME, SPARE]
            assert await net.ask(client) == [SPARE]
            net.asked.clear()
            await asyncio.gather(*(observed_call(client) for _ in range(2)))
    assert sorted(net.asked) == sorted([SPARE, SPARE, HOME, HOME])


async def test_work_that_is_not_the_answers_own_chat_call_keeps_the_full_order(net):
    net = net(**{HOME: (1, httpx.ConnectTimeout), SPARE: (0, 200)})  # quick enough that the window stays open throughout
    client, other = net.route(HOME, SPARE), net.route(HOME, SPARE)

    async def allowed():
        return True

    with one_answer():
        await net.ask(client)
        assert await net.ask(client) == [SPARE]
        net.asked.clear()
        await client.complete([], [])  # not observed: a helper call that shares the client
        assert net.asked == [HOME, SPARE]
        for kind in ("desktop", "escalation", "job"):
            with model_request(kind, OWNER, allowed):
                net.asked.clear()
                with observe_route(client):
                    await client.complete([], [])
                assert net.asked == [HOME, SPARE]
        assert await net.ask(client) == [SPARE]  # none of that changed what the answer knows
        assert await net.ask(other) == [HOME, SPARE]  # another route to the same servers
        assert await net.ask(other) == [SPARE]
        with one_answer():
            assert await net.ask(other) == [HOME, SPARE]
    assert await net.ask(client) == [HOME, SPARE]  # and outside any answer
    assert await net.ask(client) == [HOME, SPARE]
