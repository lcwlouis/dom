"""Named desktop containers. Each has its own sandbox and worker; the hosts limit how many run at once."""

from __future__ import annotations

import asyncio
import logging
import re
from collections import defaultdict
from collections.abc import Awaitable, Callable
from contextvars import Context
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from typing import TYPE_CHECKING

from dom import projects, workspace
from dom.config import HOST_NAME
from dom.cross_chat import CARD_LIFETIME
from dom.desktop.client import SandboxError
from dom.desktop.files import drop_stale
from dom.desktop.sandbox import DEFAULT, GUEST, SELF_WORK, Host, LocalSandbox, RemoteSandbox, read_free_memory_mb
from dom.desktop.worker import ACTIVE, DesktopWorker, check_brief, start_sweep, stop_sweep

if TYPE_CHECKING:
    from dom.telegram.handlers import App

log = logging.getLogger(__name__)
NAME = re.compile(HOST_NAME)
NAME_RULE = "a container name is up to 24 lowercase letters, digits and hyphens, starting with a letter or digit"


@dataclass
class Lane:
    """One container: where it runs, the sandbox that starts and stops it, and the worker that runs its tasks."""

    name: str
    host: Host
    sandbox: LocalSandbox | RemoteSandbox
    worker: DesktopWorker
    # A dashboard stop in flight: `docker stop` can take a while, so it runs apart from the request that asked.
    stopping: asyncio.Task | None = field(default=None, compare=False)

    def status(self) -> str:
        if self.stopping is not None and not self.stopping.done():
            return "stopping"
        return self.sandbox.status()

    def reserved(self) -> bool:
        # An approval can yield before the task row exists. Keep its lane until it launches or is refused.
        return self.worker.control.locked() or self.worker.busy()

    def idle(self) -> bool:
        return (not self.reserved() and self.status() in ("stopped", "error")
                and not getattr(self.sandbox, "removal_failed", False))


GUEST_ONLY = "that desktop is kept for tasks that groups and friends ask for"
BUILDS_LOCAL = "builds run only in a local desktop container, where the projects folder is"


class DesktopFleet:
    """Routes desktop tasks to named containers.

    `default` is the container that existed before there could be several. A remote host is one
    container, named after the host; the default and each remote host have a lane from the start. Any other name is a container on the local host, created on first use
    and forgotten once it is stopped and has no task (its browser profile stays on disk, so logins last)."""

    def __init__(
        self, app: App, *, free_memory: Callable[[], int | None] = read_free_memory_mb,
        sandbox_factory: Callable[[Host, str], LocalSandbox | RemoteSandbox] | None = None, **worker_options,
    ):
        self.app = app
        self.hosts = [Host(config, free_memory=free_memory) for config in app.config.desktop_hosts]
        self._factory = sandbox_factory or self._build
        self._options = worker_options
        self.lanes: dict[str, Lane] = {}
        self._warming: asyncio.Task | None = None
        self._warming_for: int | None = None
        non_guest = [h.config for h in self.hosts if not h.config.guest]
        first = non_guest[0] if non_guest else (self.hosts[0].config if self.hosts else None)
        self.default = first.name if first is not None and first.mode == "remote" else DEFAULT
        # The default container and every remote host (a remote host is one container) exist from the start, so
        # they are visible and usable without a first use. Starting any of them stays lazy.
        self.permanent = (
            [self.default, *(h.config.name for h in self.hosts if h.config.mode == "remote" and h.config.name != self.default)]
            if self.hosts else []
        )
        for name in self.permanent:
            self.lane(name)

    def _build(self, host: Host, name: str) -> LocalSandbox | RemoteSandbox:
        config, settings = self.app.config, host.config
        if settings.mode == "local":
            return LocalSandbox(config, name=name, host=host)
        return RemoteSandbox(
            settings.url, config.secret(settings.api_key_env),
            isolation_confirmed=settings.remote_isolation_confirmed, name=name, host=host,
        )

    def _resolve(self, name: str | None) -> tuple[str, Host]:
        if name is None or name == DEFAULT:
            name = self.default
        if not isinstance(name, str):
            raise ValueError(NAME_RULE)
        for host in self.hosts:
            if host.config.mode == "remote" and host.config.name == name and name != GUEST:  # guest is always local
                return name, host
        if not NAME.fullmatch(name):
            raise ValueError(NAME_RULE)
        for host in self.hosts:
            if host.config.mode == "local":
                return name, host
        raise ValueError(f"no local host is configured, so the only container is {self.default}")

    def lane(self, name: str | None = None) -> Lane:
        name, host = self._resolve(name)
        if name not in self.lanes:
            sandbox = self._factory(host, name)
            worker = DesktopWorker(self.app, sandbox, container=name, **self._options)
            self.lanes[name] = lane = Lane(name, host, sandbox, worker)
            if isinstance(sandbox, LocalSandbox):
                sandbox.reserved = lane.reserved
            if self.for_guests(lane):
                worker.guest_admit = partial(self._guest_refusal, lane)
        return self.lanes[name]

    @staticmethod
    def for_guests(lane: Lane) -> bool:
        """Whether this container is the one for tasks that groups and friends ask for; the owner's never run in it."""
        return lane.name == GUEST or lane.host.config.guest

    def has_guest_host(self) -> bool:
        """Whether a guest container can run: a local Docker host or a dedicated isolated remote guest host."""
        return any(
            host.config.mode == "local"
            or (host.config.mode == "remote" and host.config.guest and host.config.remote_isolation_confirmed)
            for host in self.hosts
        )

    def guest_lane(self) -> Lane | None:
        """Where a guest task runs: prefers a dedicated isolated remote guest host if configured, else a local guest container."""
        for host in self.hosts:
            if host.config.mode == "remote" and host.config.guest and host.config.remote_isolation_confirmed:
                return self.lane(host.config.name)
        try:
            return self.lane(GUEST)
        except ValueError:
            return None  # no local or remote guest host

    def containers(self) -> list[Lane]:
        """The containers worth showing: the default one and each remote host, and every other that is running or has a task."""
        return [lane for name, lane in self.lanes.items() if name in self.permanent or not lane.idle()]

    async def drop_idle(self) -> None:
        for name, lane in list(self.lanes.items()):
            if name in self.permanent or self.lanes.get(name) is not lane or not lane.idle():
                continue
            if isinstance(lane.sandbox, LocalSandbox) and lane.status() == "error":
                # Do not unregister a container before Docker confirms it is gone.
                try:
                    await lane.sandbox.stop()
                except SandboxError:
                    continue
            if self.lanes.get(name) is lane and lane.idle():
                del self.lanes[name]
                lane.host.sandboxes.pop(name, None)
                if (close := getattr(lane.sandbox, "close", None)) is not None:
                    await close()

    async def own_lane(self, name: str) -> tuple[Lane | None, str | None]:
        """The local container for a self-directed task, and why it may not start now (None when it may).
        A missing or remote lane is no lane: self-directed work runs only in a local container."""
        await self.drop_idle()
        try:
            lane = self.lane(name)
        except ValueError:
            lane = None
        if lane is None or lane.host.config.mode != "local":
            return None, "self-directed work needs a local desktop host"
        # Containers share the desktop bridge: wait until every other local one is stopped. The host's admission
        # check enforces the same at the start itself.
        others = sorted(
            other.name for other in self.lanes.values()
            if other is not lane and other.host.config.mode == "local" and other.status() not in ("stopped", "off")
        )
        if others:
            return lane, f"another desktop container is running ({', '.join(others)})"
        busy = [other.name for other in self.lanes.values() if other.host is lane.host and other is not lane and other.reserved()]
        return lane, await lane.host.refusal(lane.sandbox, busy=busy)

    def available(self) -> bool:
        return any(lane.worker.available() for lane in self.lanes.values())

    @staticmethod
    def _build_lane_refusal(lane: Lane) -> str | None:
        if lane.host.config.mode != "local" or lane.name == SELF_WORK:
            return BUILDS_LOCAL
        return None

    def owner_task_unavailable(self, *, build: bool = False) -> str | None:
        """Whether to offer owner work, without starting a container or taking a slot.

        Plugin drafts use the default lane. A regular desktop task can name any owner lane.
        """
        lanes = [lane for lane in self.lanes.values() if not build or lane.name == self.default]
        owner_lanes = [lane for lane in lanes if not self.for_guests(lane)]
        if lanes and not owner_lanes:
            return GUEST_ONLY
        if build and owner_lanes and (reason := self._build_lane_refusal(owner_lanes[0])):
            return reason
        if not any(lane.worker.available() for lane in owner_lanes):
            main = self.lanes.get(self.default)
            if main in owner_lanes and main.sandbox.status() == "error" and main.sandbox.error:
                return main.sandbox.error
            return "no owner desktop is available right now"
        return None

    async def _guest_refusal(self, lane: Lane) -> str | None:
        """Like `_refusal`, but a guest task may stop an owner container that is only idling (no task, no handoff) to
        make room: its logins stay in its profile on disk, and waiting out its idle timer would outlast the queue."""
        reason = await self._refusal(lane)
        if reason is None:
            return None
        freed = False
        for other in list(self.lanes.values()):
            idle = other.status() == "ready" and not other.reserved()
            if other is not lane and other.host is lane.host and idle and (stop := getattr(other.sandbox, "stop", None)) is not None:
                try:
                    if isinstance(other.sandbox, LocalSandbox):
                        # The owner can claim the computer while we wait for its lock.
                        if not await other.sandbox.stop_if_idle(reclaim=True):
                            continue
                    else:
                        await stop()
                    freed = True
                except SandboxError as exc:
                    log.warning("could not stop an idle desktop container to make room for a guest task (%s)", exc)
        return await self._refusal(lane) if freed else reason

    def prepare_owner_computer(self, proposal_id: int) -> None:
        """Overlap a local cold start with the wait for a card. No brief or task is passed here."""
        lane = self.lanes.get(self.default)
        if (lane is None or lane.host.config.mode != "local" or self.for_guests(lane)
                or lane.status() != "stopped" or self.app.stopping
                or self._warming is not None and not self._warming.done()):
            return
        self._warming_for = proposal_id
        self._warming = asyncio.create_task(self._prepare(lane, proposal_id), context=Context())

    async def release_preparation(self, proposal_id: int) -> None:
        """The owner declined this card or it expired. Leave a computer in actual use alone."""
        if self._warming_for != proposal_id or self._warming is None:
            return
        lane = self.lanes.get(self.default)
        if lane is None:
            return
        async with lane.worker.control:
            if self._warming_for != proposal_id or lane.worker.busy() or lane.worker._held():
                return
            self._warming_for = None
            if not self._warming.done():
                self._warming.cancel()
                return
        if isinstance(lane.sandbox, LocalSandbox):
            try:
                await lane.sandbox.stop_preparation(proposal_id)
            except SandboxError:
                log.warning("Could not stop the unused prepared desktop")

    async def _prepare(self, lane: Lane, proposal_id: int) -> None:
        try:
            row = await self.app.store.get_proposal(proposal_id)
            if (not row or row["status"] != "pending" or row["kind"] != "desktop_task"
                    or lane.worker.busy() or lane.worker.control.locked() or lane.worker._held()):
                return
            if await self._refusal(lane):
                return
            row = await self.app.store.get_proposal(proposal_id)
            if not row or row["status"] != "pending" or row["kind"] != "desktop_task":
                return
            if (self.app.stopping or lane.status() != "stopped" or lane.worker.busy()
                    or lane.worker.control.locked() or lane.worker._held()):
                return
            remaining = datetime.fromisoformat(row["created_at"]) + CARD_LIFETIME - self.app.dispatch.now()
            if remaining.total_seconds() <= 0:
                return
            # LocalSandbox serializes concurrent starts, checks admission under the host lock and
            # starts its normal idle timer. Never hold worker.control during a slow startup.
            if isinstance(lane.sandbox, LocalSandbox):
                await lane.sandbox.ensure_running(preparation=proposal_id, card_seconds=remaining.total_seconds())
            else:
                await lane.sandbox.ensure_running()
        except Exception as exc:
            # The card still decides the task. Never turn a failed optimization into a retry of it.
            log.warning("Desktop preparation skipped (%s)", type(exc).__name__)

    async def _refusal(self, lane: Lane) -> str | None:
        if lane.host.config.mode == "local" and lane.name != GUEST and await workspace.check_cap(self.app, fresh=True):
            return workspace.FULL_MESSAGE  # the mounted folder is over its cap: no new desktop work until it is cleared
        warming = self._warming if lane.name == self.default else None
        if lane.status() == "stopping" or (warming and not warming.done() and warming.cancelling()):
            return "the desktop is still stopping; try again in a moment"
        if lane.status() == "ready" or (lane.status() == "starting" and warming and not warming.done()
                                        and self._warming_for is not None and getattr(lane.sandbox, "start_admitted", False)):
            return None  # it already holds its slot
        busy = [other.name for other in self.lanes.values() if other.host is lane.host and other is not lane and other.reserved()]
        return await lane.host.refusal(lane.sandbox, busy=busy, memory=lane.host.config.mode == "local")

    async def enqueue_guest(self, brief: str, chat_id: int, title: str, asker: str) -> int:
        """Queue a task that a group or a friend asked for, once the owner allowed it."""
        await self.drop_idle()
        lane = self.guest_lane()
        if lane is None:
            raise ValueError("there is no desktop host for tasks like this")
        try:
            return await lane.worker.enqueue_guest(brief, chat_id, title, asker)
        finally:
            await self.drop_idle()

    def check_task(self, brief: object, container: object = None, build: dict | None = None) -> str:
        """The container an owner task with this brief would run in, or ValueError saying why it never could. Starts
        nothing and creates no container; whether it can run right now is `enqueue`'s call."""
        check_brief(brief)
        name, host = self._resolve(container)
        if name == GUEST or host.config.guest:
            raise ValueError(GUEST_ONLY)
        if build is not None and host.config.mode != "local":
            raise ValueError(BUILDS_LOCAL)
        return name

    async def enqueue(
        self, chat_id: int, brief: str, container: str | None = None, *,
        claim: Callable[[], Awaitable[str | None]] | None = None, build: dict | None = None,
    ) -> int:
        """`claim` is asked last, once nothing else stands in the way: it takes an approval that may be used only once,
        or returns why the task must not start. `build` makes the task a build on a project (dom.projects.build_spec)."""
        await self.drop_idle()
        lane = self.lane(container)
        if self.for_guests(lane):
            raise ValueError(GUEST_ONLY)
        if build is not None and (reason := self._build_lane_refusal(lane)):
            raise ValueError(reason)
        if build is not None and build.get("engine") == projects.SUBSCRIPTION:
            if not self.app.config.desktop.builds.subscription.enabled:
                raise ValueError("builds on the subscription are turned off ([desktop.builds.subscription] enabled = false)")
            if claim is None:  # every run is the owner's tap on its own card (owner decision, 2026-12-06)
                raise ValueError("a build on the subscription starts only from the owner's tap on its card")

        if build is not None:
            build = dict(build)
            build.pop("approved", None)  # only the claim below records the owner's tap

        async def admit() -> str | None:
            if reason := await self._refusal(lane):
                return reason
            if claim is None:
                return None
            if (reason := await claim()) is None and build is not None:
                build["approved"] = True  # the tap was taken: recorded in the task's snapshot (dom.projects.prepare)
            return reason

        try:
            return await lane.worker.enqueue(chat_id, brief, admit=admit, build=build)
        finally:
            await self.drop_idle()

    async def _lane_of(self, chat_id: int, task_id: int) -> Lane | None:
        row = await self.app.store.get_desktop_task(chat_id, task_id)
        return self.lanes.get(row["container"]) if row is not None and row["status"] in ACTIVE else None

    async def cancel(self, chat_id: int, task_id: int, *, expected_ref: str | None = None, wait_report: bool = True) -> bool:
        lane = await self._lane_of(chat_id, task_id)
        if lane is None:
            return False
        try:
            return await lane.worker.cancel(chat_id, task_id, expected_ref=expected_ref, wait_report=wait_report)
        finally:
            await self.drop_idle()

    async def resume(self, chat_id: int, task_id: int, steps: int) -> bool:
        lane = await self._lane_of(chat_id, task_id)
        return lane is not None and await lane.worker.resume(chat_id, task_id, steps)

    async def extend(self, chat_id: int, task_id: int, token: str, keep_going: bool) -> bool:
        lane = await self._lane_of(chat_id, task_id)
        return lane is not None and await lane.worker.extend(chat_id, task_id, token, keep_going)

    async def recover(self) -> None:
        """After a restart: remove every container the last process left, restart queued tasks, fail the rest."""
        await self._remove_check_containers()
        # In the background, so startup never waits on sbx: no project leaves a staging folder before it ends, and the
        # staging folders are cleared only once every lane below has stopped the container its previous process left.
        # When that fails partway, a lane's container may still be running: the sweep is cancelled instead, so every
        # desktop stays held until the next restart.
        ready = start_sweep(self.app)
        try:
            await self._recover_lanes()
        except BaseException:
            self.app.sandbox_sweep.cancel()
            raise
        ready.set()

    async def _recover_lanes(self) -> None:
        store, chat_id = self.app.store, self.app.owner_id
        rows = await store.desktop_tasks(chat_id, active=True) if chat_id is not None else []
        drop_stale(self.app.home.root, {row["id"] for row in rows if row["status"] == "queued"})
        by_container: dict[str, list[dict]] = defaultdict(list)
        for row in rows:
            by_container[row["container"]].append(row)
        for name in {*self.lanes, *by_container, *await self._leftovers()}:
            try:
                lane = self.lane(name)
            except ValueError as exc:
                for row in by_container.get(name, []):
                    failed = await store.update_desktop_task(row["id"], chat_id, ACTIVE, "failed", error=str(exc))
                    if failed:
                        await self._report(failed)
                continue
            lane_rows = []
            for row in by_container.get(name, []):
                is_guest_task = row.get("guest_chat_id") is not None
                if is_guest_task != self.for_guests(lane):
                    failed = await store.update_desktop_task(
                        row["id"], chat_id, ACTIVE, "failed",
                        error="desktop host role changed between owner and guest across restart",
                    )
                    if failed:
                        await self._report(failed)
                    continue
                lane_rows.append(row)
            await lane.worker.recover(lane_rows)
        await self.drop_idle()

    async def _remove_check_containers(self) -> None:
        local = next((lane.sandbox for lane in self.lanes.values() if hasattr(lane.sandbox, "remove_check_containers")), None)
        if local is None:
            return
        try:
            if removed := await local.remove_check_containers():
                log.info("removed %d build check container(s) a previous process left", removed)
        except SandboxError as exc:
            log.warning("could not remove build check containers left by a previous process (%s)", exc)

    async def _leftovers(self) -> list[str]:
        local = next((lane.sandbox for lane in self.lanes.values() if hasattr(lane.sandbox, "existing_names")), None)
        if local is None:
            return []
        try:
            return await local.existing_names()
        except SandboxError as exc:
            log.warning("could not list desktop containers left by a previous process (%s)", exc)
            return []

    async def _report(self, row: dict) -> None:
        try:
            await self.app.dispatch.report_desktop_task(row)
        except Exception as exc:
            log.warning("could not report desktop task %s (%s)", row["id"], type(exc).__name__)

    async def close(self) -> None:
        if self._warming is not None and not self._warming.done():
            if not self._warming.cancelling():
                self._warming.cancel()
            await asyncio.gather(self._warming, return_exceptions=True)
        await stop_sweep(self.app)
        lanes = list(self.lanes.values())
        for lane in lanes:
            # A dashboard stop still running in the background finishes before the sandbox is closed under it.
            if lane.stopping is not None and not lane.stopping.done():
                await asyncio.gather(lane.stopping, return_exceptions=True)
        for lane in lanes:
            await lane.worker.close()
        for lane in lanes:
            if (close := getattr(lane.sandbox, "close", None)) is not None:
                await close()
