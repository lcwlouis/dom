"""Stage disk plugins and expose tools only for their currently approved bytes."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import shutil
import sqlite3
import tomllib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from difflib import unified_diff
from pathlib import Path
from tempfile import TemporaryDirectory

from dom import allowances
from dom.deletion import STALE_MESSAGE, hash_matches, prune_deletions, stage_deletion
from dom.home import Home
from dom.plugins import uploads
from dom.plugins.manifest import (
    CommandManifest, Manifest, PanelManifest, Plugin, ToolManifest, read_plugin, validate_name, validate_plugin,
)
from dom.plugins.runner import PluginBusy, PluginRunner, PluginsUnavailable
from dom.plugins.trial import test_run
from dom.store import Store

log = logging.getLogger(__name__)
PLUGIN_HASH = re.compile(r"[0-9a-f]{64}")
DRAFT_PREFIX = ".draft-"  # staging folders made by _write; never plugins


LIVE_TRIES = 3  # live checks per version (owner decision 2)
LIVE_FIRST = "Try it live first: a network plugin is approved only after its live check passes."


def update_key(name: str) -> str:
    """The one kv record of the update waiting on a plugin: which staged hash it is (`for`) and the approved version
    it replaced. Replaced or removed by every draft and every decision, so it never outlives that update."""
    return f"plugin-update:{name}:current"


def update_note(approved: str) -> str:
    """What a plugin update's card and review page say about the approved version it replaces."""
    return f"Updates approved version {approved[:12]}, which is off while this waits. Reject brings it back."


def _surfaces(manifest: Manifest) -> tuple:
    """What a plugin offers and where: anything here changing is shown to the owner as a surface change."""
    return (manifest.tools, manifest.commands, manifest.panels, manifest.network, manifest.storage, manifest.page,
            manifest.secrets)


class PluginRegistry:
    def __init__(
        self, home: Home, store: Store, on_change: Callable[[], Awaitable[None]] | None = None,
        *, runner: PluginRunner | None = None, is_running: Callable[[str], bool] | None = None,
    ):
        self.home = home.scoped(allow_private=False)
        self.store = store
        self.lock = asyncio.Lock()
        self.runner = runner or PluginRunner(home=home.root, store=store)
        # Limit snapshots to this registry and the actual requesting task.
        # Background work started by that task must never inherit a stale listing.
        self._inventories: dict[asyncio.Task, tuple[dict[str, Plugin], list[dict]] | None] = {}
        self._trial_lock = asyncio.Lock()
        self._trials: dict[tuple[str, str], asyncio.Task[dict | None]] = {}
        self.on_change = on_change  # called after the owner approves, rejects, disables or deletes a plugin
        self.is_running = is_running or self.runner.is_running

    def _read_all(self) -> dict[str, Plugin]:
        found = {}
        try:
            folder = self.home._regular_path("plugins")
            if not folder.exists():
                return found
            paths = sorted(folder.iterdir())
        except (OSError, ValueError, RuntimeError) as error:
            log.warning("Could not scan plugins: %s", type(error).__name__)
            return found
        for path in paths:
            if path.name.startswith(DRAFT_PREFIX) or (not path.is_dir() and not path.is_symlink()):
                continue
            try:
                plugin = read_plugin(path)
                found[plugin.manifest.name] = plugin
            except (OSError, ValueError, RecursionError) as error:
                log.warning("Skipping invalid plugin %r: %s", path.name, type(error).__name__)
        return found

    def _write(self, plugin: Plugin) -> None:
        name = plugin.manifest.name
        parent = self.home._regular_path("plugins")
        target = self.home._regular_path(f"plugins/{name}")
        parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink() or (target.exists() and not target.is_dir()):
            raise ValueError("The plugin path must be a regular directory.")
        with TemporaryDirectory(prefix=".draft-", dir=parent) as temporary:
            staged = Path(temporary) / "draft"
            for relative, contents in plugin.files.items():
                path = staged / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(contents)
            previous = Path(temporary) / "previous"
            if target.exists():
                target.rename(previous)
            try:
                staged.rename(target)
            except OSError:
                if previous.exists():
                    previous.rename(target)
                raise

    def _clean_drafts(self) -> None:
        try:
            parent = self.home._regular_path("plugins")
            leftovers = sorted(parent.glob(DRAFT_PREFIX + "*")) if parent.is_dir() else []
        except (OSError, ValueError, RuntimeError) as error:
            log.warning("Could not clean plugin drafts: %s", type(error).__name__)
            return
        for path in leftovers:
            try:
                if path.is_symlink() or not path.is_dir():
                    path.unlink()
                    continue
                # A crash between the two renames in _write leaves the old version here. Put it back.
                previous = path / "previous"
                if previous.is_dir() and not previous.is_symlink():
                    name = tomllib.loads((previous / "plugin.toml").read_text(encoding="utf-8")).get("name")
                    validate_name(name)
                    if not (parent / name).exists():
                        previous.rename(parent / name)
                shutil.rmtree(path)
            except (OSError, ValueError, UnicodeError):
                log.warning("Could not clean plugin draft %r", path.name)

    async def cleanup_drafts(self) -> None:
        """Remove staging folders a crashed draft left behind. Run once at startup."""
        async with self.lock:
            await asyncio.to_thread(self._clean_drafts)

    def _queue_trial(self, plugin: Plugin) -> asyncio.Task[dict | None]:
        key = plugin.manifest.name, plugin.hash
        if key not in self._trials:
            self._trials[key] = asyncio.create_task(self._run_trial(plugin))
        return self._trials[key]

    async def _run_trial(self, plugin: Plugin) -> dict | None:
        key = plugin.manifest.name, plugin.hash
        try:
            async with self._trial_lock:
                result = await asyncio.to_thread(test_run, self.runner, plugin)
                await self.store.set_plugin_test_run(*key, result)
                return result
        except (PluginBusy, PluginsUnavailable):
            return None  # Leave the result unset so a later scan can retry.
        except Exception:
            log.exception("Could not finish plugin test run for %s", key[0])
            return None
        finally:
            self._trials.pop(key, None)

    async def draft(self, plugin: Plugin, *, tested: dict | None = None, build: dict | None = None) -> dict | None:
        """Stage these exact bytes at plugins/<name>/ as pending. `tested` is the trial a build's plugin check already
        ran on them (dom.plugins.built), stored as this hash's test run so it never runs twice; without it the trial
        runs now. `build` is what the review page shows of the build that made them (`build_info`)."""
        async with self.lock:
            name = plugin.manifest.name
            rows = await self.store.list_plugins()
            if any(row["name"] == name and row["status"] == "approved" and row["hash"] == plugin.hash for row in rows):
                raise ValueError("This plugin version is already approved.")
            await self._check_commands(plugin, rows)
            replaces = await self._live_version(next((row for row in rows if row["name"] == name), None))
            if replaces is not None and replaces["hash"] != plugin.hash:  # an update: Reject brings that version back
                await self.store.kv_set(update_key(name), json.dumps({**replaces, "for": plugin.hash}))
            else:
                await self.store.kv_delete(update_key(name))
            await asyncio.to_thread(self._write, plugin)
            await self.store.stage_plugins([(name, plugin.hash, json.dumps(asdict(plugin.manifest)))])
            await self.store.set_plugin_status(name, plugin.hash, "pending")
            if build is not None:
                await self.store.kv_set(f"plugin-build:{name}:{plugin.hash}", json.dumps(build, ensure_ascii=False))
            if tested is not None:
                await self.store.set_plugin_test_run(name, plugin.hash, tested)
                return tested
            trial = self._queue_trial(plugin)
        return await asyncio.shield(trial)

    async def _live_version(self, row: dict | None) -> dict | None:
        """The approved version a new draft would replace: the live one, or the one an update that still waits replaced
        (the owner never turned it off). Its hash and test run; None when nothing approved is in use."""
        if row is None or not row["approved_hash"]:
            return None
        if row["status"] == "approved" and row["hash"] == row["approved_hash"]:
            return {"hash": row["hash"], "test_run": row["test_run_json"]}
        if row["status"] == "pending":
            earlier = await self.update_of(row["name"], row["hash"])
            if earlier is not None and earlier["hash"] == row["approved_hash"]:
                return earlier
        return None

    async def update_of(self, name: str, digest: str) -> dict | None:
        """For a version staged as an update of an approved one: that version's hash and test run, else None."""
        raw = await self.store.kv_get(update_key(name))
        try:
            found = json.loads(raw) if raw else None
        except ValueError:
            return None
        if not isinstance(found, dict) or found.get("for") != digest or not isinstance(found.get("hash"), str):
            return None
        return {"hash": found["hash"], "test_run": found.get("test_run")}

    async def _restore(self, name: str, digest: str, *, why: str = "Rejected") -> str | None:
        """Reject an update by putting back the approved version it replaced (spec §5), only if its saved snapshot
        hashes to the approved hash. The row becomes that version's first, then the files follow, then the update's
        record goes: a crash or a failed write in between leaves the row approved and the update's bytes on disk, so
        the next scan stages them pending again, still an update, and Reject can bring the approved version back.
        None when this is no update or the snapshot does not match (then it is rejected as any version is)."""
        earlier = await self.update_of(name, digest)
        row = next((row for row in await self.store.list_plugins() if row["name"] == name), None)
        if earlier is None or row is None or row["hash"] != digest or row["approved_hash"] != earlier["hash"]:
            return None
        try:
            snapshot = json.loads(await self.store.kv_get(f"plugin-files:{name}") or "{}")
            plugin = validate_plugin(name, {path: text.encode("utf-8") for path, text in snapshot.items()})
        except (ValueError, TypeError, AttributeError, tomllib.TOMLDecodeError):
            plugin = None
        if plugin is None or plugin.hash != earlier["hash"]:
            log.warning("Not restoring plugin %s: its approved snapshot does not match the approved hash", name)
            await self.store.record_owner_event(
                f"Could not bring back plugin {name} ({earlier['hash'][:12]}): its saved copy does not match the approved hash"
            )
            return None
        if not await self.store.restore_plugin(name, digest, plugin.hash, json.dumps(asdict(plugin.manifest)), earlier.get("test_run")):
            return None  # the row moved on meanwhile
        try:
            await asyncio.to_thread(self._write, plugin)
        except (OSError, ValueError) as error:
            log.warning("Could not write plugin %s back: %s", name, type(error).__name__)
            await self._scan()  # the update's bytes are still there: pending again, and still an update
            await self.store.record_owner_event(
                f"Could not bring back plugin {name} ({plugin.hash[:12]}): writing its files failed; the update waits again"
            )
            return "Could not bring back the approved version. The update waits again; try Reject once more."
        await self.store.kv_delete(update_key(name))
        await self.store.record_owner_event(
            f"{why} plugin {name} ({digest[:12]}); the approved version ({plugin.hash[:12]}) is back"
        )
        return "Rejected"

    async def lapse(self, name: str, digest: str) -> None:
        """An update's card expired unanswered: put the approved version it replaced back, as Reject does, so the old
        version is not left off with nothing waiting. A new plugin's version stays pending (nothing ran before it)."""
        async with self.lock:
            restored = await self._restore(name, digest, why="Nobody answered the update to")
        if restored == "Rejected" and self.on_change is not None:
            try:
                await self.on_change()
            except Exception:
                log.exception("could not update after a plugin update expired")

    async def live(self, name: str, digest: str) -> dict | None:
        """This version's live checks: how many ran, the last result and whether it passed; None before the first."""
        raw = await self.store.kv_get(f"plugin-live:{name}:{digest}")
        try:
            found = json.loads(raw) if raw else None
        except ValueError:
            return None
        return found if isinstance(found, dict) and isinstance(found.get("tries"), int) else None

    async def live_check(self, name: str, digest: str) -> dict:
        """The owner's Try it live (spec §4, decision 2): a reviewed, pending network plugin's self-test, run once with
        the network on, at most LIVE_TRIES times per hash. The self-test takes no arguments, so nothing of Dom's goes
        out with it. Raises ValueError with what the owner should do instead.

        The tries count per hash and never reset (Review again clears only the result). A result belongs to the review
        it followed: it is stored only while that very review stands (`plugin-reviewed` holds a new token each time),
        and Approve takes a pass only from the review that stands now."""
        key = f"plugin-live:{name}:{digest}"
        async with self.lock:
            plugin = (await self._scan()).get(name)
            if plugin is None or plugin.hash != digest:
                raise ValueError("Plugin changed. Open the dashboard to review the current version.")
            if not plugin.manifest.network:
                raise ValueError("Only a network plugin has a live check.")
            row = next((row for row in await self.store.list_plugins() if row["name"] == name), None)
            if row is None or row["hash"] != digest or row["status"] != "pending":
                raise ValueError("Only a version waiting for your review can be tried live.")
            review = await self.store.kv_get(f"plugin-reviewed:{name}:{digest}")
            if not review:
                raise ValueError("Read the code first: a plugin goes online only after your review.")
            before = await self.live(name, digest) or {"tries": 0}
            if before["tries"] >= LIVE_TRIES:
                raise ValueError(f"This version was tried live {LIVE_TRIES} times already. Ask Dom to fix it instead.")
            await self.store.kv_set(key, json.dumps({**before, "tries": before["tries"] + 1}))  # counted even if it hangs
        try:
            async with self._trial_lock:
                result = await asyncio.to_thread(test_run, self.runner, plugin, network=True)
        except (PluginBusy, PluginsUnavailable) as error:
            async with self.lock:  # it never ran: the try is not used up, and a result another check stored stays
                now = await self.live(name, digest)
                if now is not None and now["tries"] > 0:
                    await self.store.kv_set(key, json.dumps({**now, "tries": now["tries"] - 1}))
            raise ValueError(str(error) or "Plugins are busy. Try again in a moment.") from None
        async with self.lock:  # only onto the version it ran on, still waiting: never after a delete, a decision or a new review
            row = next((row for row in await self.store.list_plugins() if row["name"] == name), None)
            now = await self.live(name, digest)
            current = await self.store.kv_get(f"plugin-reviewed:{name}:{digest}")
            if row is None or row["hash"] != digest or row["status"] != "pending" or now is None or current != review:
                raise ValueError("Plugin changed while it was tried live. Open the dashboard to review the current version.")
            found = {"tries": now["tries"], "result": result, "review": review,
                     "passed": result["error"] is None and result["label"] == "self-test"}
            await self.store.kv_set(key, json.dumps(found))
        await self.store.record_owner_event(
            f"Tried plugin {name} ({digest[:12]}) live: {'passed' if found['passed'] else 'failed'}"
        )
        return found

    async def build_info(self, name: str, digest: str) -> dict | None:
        """The build that made this version (its task, project, commit, receipt lines and its tests, which are not
        shipped), or None for a plugin that was not built."""
        raw = await self.store.kv_get(f"plugin-build:{name}:{digest}")
        try:
            found = json.loads(raw) if raw else None
        except ValueError:
            return None
        return found if isinstance(found, dict) else None

    async def _check_commands(self, plugin: Plugin, rows: list[dict]) -> None:
        # A disabled plugin keeps its files but gives up its command names.
        name = plugin.manifest.name
        live = {row["name"] for row in rows if row["status"] in ("approved", "pending") and row["name"] != name}
        mine = {command.name for command in plugin.manifest.commands}
        for other in (await asyncio.to_thread(self._read_all)).values():
            taken = mine & {command.name for command in other.manifest.commands}
            if other.manifest.name in live and taken:
                raise ValueError(f"/{min(taken)} is already a command of plugin {other.manifest.name}.")

    async def review_again(self, name: str, digest: str) -> tuple[Plugin, dict | None]:
        """Send a rejected or retired version back to the owner's review. Nothing runs again until the owner reads
        the code and approves this hash; the caller files the review card. Raises ValueError with the reason."""
        async with self.lock:
            found = await self._scan()
            if name not in found or found[name].hash != digest:
                raise ValueError("This version of the plugin is no longer on disk.")
            rows = await self.store.list_plugins()
            row = next((row for row in rows if row["name"] == name and row["hash"] == digest), None)
            if row is None or row["status"] != "disabled":
                raise ValueError("Only a rejected or retired plugin can be reviewed again.")
            await self._check_commands(found[name], rows)
            if not await self.store.reopen_plugin(name, digest):
                raise ValueError("Only a rejected or retired plugin can be reviewed again.")
            await self.store.record_owner_event(f"Sent plugin {name} ({digest[:12]}) back to review")
            return found[name], json.loads(row["test_run_json"] or "null")

    async def _scan_rows(self) -> tuple[dict[str, Plugin], list[dict]]:
        """One directory scan and the resulting registry rows, used together under the registry lock."""
        found = await asyncio.to_thread(self._read_all)
        rows = await self.store.stage_plugins([
            (name, plugin.hash, json.dumps(asdict(plugin.manifest))) for name, plugin in found.items()
        ])
        for row in rows:
            plugin = found.get(row["name"])
            if plugin and row["status"] != "disabled" and row["test_run_json"] is None and plugin.hash == row["hash"]:
                self._queue_trial(plugin)
        return found, rows

    async def _scan(self) -> dict[str, Plugin]:
        found, _ = await self._scan_rows()
        return found

    async def scan(self) -> dict[str, Plugin]:
        async with self.lock:
            found = await self._scan()
            trials = self._matching_trials(found)
        await asyncio.gather(*(asyncio.shield(trial) for trial in trials))
        return found

    def _matching_trials(self, found: dict[str, Plugin]) -> list[asyncio.Task[dict | None]]:
        return [trial for (name, digest), trial in self._trials.items()
                if name in found and found[name].hash == digest]

    async def listing(self) -> list[dict]:
        async with self.lock:
            found, rows = await self._scan_rows()
        listing = []
        for row in rows:
            manifest = json.loads(row["manifest_json"])
            ended = None
            if row["status"] == "disabled":
                # Decisions since v0.8.2 record how a plugin ended; before that, an approved snapshot means it was retired.
                ended = await self.store.kv_get(f"plugin-ended:{row['name']}:{row['hash']}") or (
                    "retired" if row["approved_hash"] == row["hash"] else "rejected"
                )
            listing.append({
                **row, "ended": ended, "available": row["name"] in found and found[row["name"]].hash == row["hash"],
                "network": manifest["network"], "storage": manifest.get("storage", False),
                "page": manifest.get("page"),
                "test_run": json.loads(row["test_run_json"] or "null"),
            })
        return listing

    @staticmethod
    def _matching_approved(found: dict[str, Plugin], rows: list[dict]) -> list[Plugin]:
        return [
            found[row["name"]] for row in rows
            if row["status"] == "approved" and row["name"] in found
            and found[row["name"]].hash == row["approved_hash"]
        ]

    async def _approved(self) -> list[Plugin]:
        return self._matching_approved(*await self._scan_rows())

    async def _view(self) -> tuple[dict[str, Plugin], list[dict]]:
        """Only for describing tools and receipts. Approval and execution always call the fresh scan."""
        task = asyncio.current_task()
        if task is not None and (held := self._inventories.get(task)) is not None:
            return held
        async with self.lock:
            view = await self._scan_rows()
        if task is not None and task in self._inventories:
            self._inventories[task] = view
        return view

    async def build_versions(self) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
        """Read live and pending versions from the same fresh scan for a build status check."""
        found, rows = await self._view()
        live = {(p.manifest.name, p.hash) for p in self._matching_approved(found, rows)}
        pending = {(row["name"], row["hash"]) for row in rows if row["status"] == "pending"}
        return live, pending

    async def approved(self) -> list[Plugin]:
        return self._matching_approved(*await self._view())

    @asynccontextmanager
    async def inventory(self) -> AsyncIterator[None]:
        """Reuse one approved listing across a read-only view's scopes. Each scope still filters its tools.
        Execution through approved_folder and approval decisions always rescan under the lock."""
        task = asyncio.current_task()
        if task is None or task in self._inventories:
            yield
            return
        self._inventories[task] = None
        try:
            yield
        finally:
            del self._inventories[task]

    async def review(self, name: str, digest: str) -> dict | None:
        validate_name(name)
        if not PLUGIN_HASH.fullmatch(digest):
            return None
        async with self.lock:
            plugin = (await self._scan()).get(name)
            if plugin is None or plugin.hash != digest:
                return None
            row = next(row for row in await self.store.list_plugins() if row["name"] == name)
            old = json.loads(await self.store.kv_get(f"plugin-files:{name}") or "{}")
            current = {path: content.decode("utf-8") for path, content in plugin.files.items()}
            documents = []
            for path in sorted(old.keys() | current.keys()):
                previous, text = old.get(path, ""), current.get(path, "")
                changes = list(unified_diff(previous.splitlines(), text.splitlines(), lineterm=""))[2:] if old else []
                documents.append({"path": path, "text": text, "changes": changes, "removed": path not in current})
            reviewed = await self.store.kv_get(f"plugin-reviewed:{name}:{digest}") is not None
            surfaces_changed = False
            if "plugin.toml" in old:
                try:
                    surfaces_changed = _surfaces(Manifest.parse(old["plugin.toml"])) != _surfaces(plugin.manifest)
                except (ValueError, tomllib.TOMLDecodeError):
                    surfaces_changed = True
            return {
                "plugin": plugin, "status": row["status"], "documents": documents, "reviewed": reviewed,
                "surfaces_changed": surfaces_changed, "test_run": json.loads(row["test_run_json"] or "null"),
                "build": await self.build_info(name, digest),
                "replaces": (await self.update_of(name, digest) or {}).get("hash") if row["status"] == "pending" else None,
                "live": await self.live(name, digest) if plugin.manifest.network else None,
            }

    async def mark_reviewed(self, name: str, digest: str) -> None:
        key = f"plugin-reviewed:{name}:{digest}"
        async with self.lock:
            if await self.store.kv_get(key) is None:
                await self.store.kv_set(key, secrets.token_hex(16))  # a new token per review: a live check names its own
                await self.store.record_owner_event(f"Reviewed plugin {name} ({digest[:12]}) code on the dashboard")

    async def decide(self, name: str, digest: str, decision: str) -> str:
        label = await self._decide(name, digest, decision)
        if label in ("Approved", "Rejected", "Disabled") and self.on_change is not None:
            try:
                await self.on_change()
            except Exception:
                log.exception("could not update after a plugin decision")
        return label

    async def _decide(self, name: str, digest: str, decision: str) -> str:
        async with self.lock:
            found = await self._scan()
            if decision != "disable" and (name not in found or found[name].hash != digest):
                return "Plugin changed. Open the dashboard to review the current version."
            snapshot = None
            if decision == "approve":
                review = await self.store.kv_get(f"plugin-reviewed:{name}:{digest}")
                if not review:
                    return "Open the dashboard to review this plugin before approving."
                live = await self.live(name, digest) or {}
                if found[name].manifest.network and not (live.get("passed") is True and live.get("review") == review):
                    return LIVE_FIRST
                snapshot = {path: content.decode("utf-8") for path, content in found[name].files.items()}
            if decision == "reject" and (restored := await self._restore(name, digest)) is not None:
                return restored
            # The card named each secret it uses: approving this version allows exactly those, in the same transaction.
            secrets = found[name].manifest.secrets if decision == "approve" else ()
            if not await self.store.decide_plugin(name, digest, decision, snapshot, secrets):
                return "already handled"
            await self.store.kv_delete(update_key(name))  # whatever was decided, that update is over
            label = {"approve": "Approved", "reject": "Rejected", "disable": "Disabled"}[decision]
            await self.store.record_owner_event(f"{label} plugin {name} ({digest[:12]})")
            return label

    def _inspect_for_delete(self, name: str, db_row: dict | None) -> tuple[Path, bool, str | None]:
        """Inspect disk + DB state of `name`. Returns (folder, on_disk, live_hash_or_None)."""
        target = self.home._regular_path(f"plugins/{name}")
        on_disk = target.exists()
        if on_disk:
            if target.is_symlink() or not target.is_dir():
                raise ValueError("The plugin path must be a regular directory.")
            try:
                disk_hash = read_plugin(target).hash
            except (OSError, ValueError, RecursionError):
                disk_hash = db_row["hash"] if db_row is not None else None
            if db_row is not None and disk_hash is not None and db_row["hash"] != disk_hash:
                return target, True, disk_hash  # changed on disk since staged
            return target, True, disk_hash
        return target, False, db_row["hash"] if db_row is not None else None

    async def delete(self, name: str, expected_hash: str) -> str:
        """Move a plugin's files into the deletion archive and remove its DB/KV state in one tx.
        Refuses if mid-call or if the plugin changed since confirmation."""
        validate_name(name)
        if not expected_hash:
            return STALE_MESSAGE
        async with self.lock:
            if self.is_running is not None and self.is_running(name):
                return f"Cannot delete plugin {name} while it is running."
            snapshot = await self.store.plugin_state_snapshot(name)
            db_row = snapshot["plugin"]
            target, on_disk, live_hash = await asyncio.to_thread(self._inspect_for_delete, name, db_row)
            if db_row is None and not on_disk:
                return "Unknown plugin"
            if live_hash is not None and not hash_matches(live_hash, expected_hash):
                return STALE_MESSAGE
            if db_row is not None and not hash_matches(db_row["hash"], expected_hash):
                return STALE_MESSAGE
        event_at = datetime.now(timezone.utc).isoformat()
        event_text = f"Deleted plugin {name}"
        try:
            archive = await asyncio.to_thread(
                stage_deletion,
                self.home.root,
                "plugin",
                name,
                event_text=event_text,
                event_at=event_at,
                rows=snapshot,
                sources=[target] if on_disk else [],
            )
        except (OSError, ValueError) as error:
            log.warning("could not stage deletion archive for plugin %s: %s", name, type(error).__name__)
            return "Could not archive plugin before deleting."

        async with self.lock:
            try:
                if self.is_running is not None and self.is_running(name):
                    await asyncio.to_thread(archive.rollback)
                    return f"Cannot delete plugin {name} while it is running."
                # Re-check hash under self.lock (the same lock draft() and decide() use) so a concurrent
                # draft or approval is never deleted unseen.
                snapshot = await self.store.plugin_state_snapshot(name)
                db_row = snapshot["plugin"]
                target, on_disk, live_hash = await asyncio.to_thread(self._inspect_for_delete, name, db_row)
                if db_row is None and not on_disk:
                    await asyncio.to_thread(archive.rollback)
                    return "Unknown plugin"
                if (
                    (live_hash is not None and not hash_matches(live_hash, expected_hash))
                    or (db_row is not None and not hash_matches(db_row["hash"], expected_hash))
                ):
                    await asyncio.to_thread(archive.rollback)
                    return STALE_MESSAGE
                archive.sources = [target] if on_disk else []
                await asyncio.to_thread(archive.update_rows, snapshot)
                await asyncio.to_thread(archive.move_in)
                result = await self.store.delete_plugin(
                    name, expected_hash, event_text, event_at, allow_missing_row=on_disk,
                )
            except (OSError, ValueError, sqlite3.Error) as error:
                log.warning("could not delete plugin %s: %s", name, type(error).__name__)
                await asyncio.to_thread(archive.rollback)
                return "Could not delete plugin."
            if result != "deleted":
                await asyncio.to_thread(archive.rollback)
                return STALE_MESSAGE if result == "stale" else "Unknown plugin"
            await asyncio.to_thread(archive.commit)
            await self.store.pac_tx(allowances.remove_for_plugin, name)
            # Viewers' uploads to its page go with it, and never into the deletion archive (spec §7); the rows went with
            # the plugin's row.
            await asyncio.to_thread(uploads.wipe_folder, self.home.root, name)

        if self.on_change is not None:
            try:
                await self.on_change()
            except Exception:
                log.exception("could not update after deleting plugin %s", name)
        await asyncio.to_thread(prune_deletions, self.home.root)
        return "Deleted"

    async def entries(self, scope: str) -> list[tuple[Plugin, ToolManifest]]:
        unique: dict[str, tuple[Plugin, ToolManifest]] = {}
        collisions = set()
        for plugin in await self.approved():
            for tool in plugin.manifest.tools:
                if scope not in tool.scopes:
                    continue
                name = plugin.tool_name(tool)
                if name in unique:
                    collisions.add(name)
                unique[name] = (plugin, tool)
        return [entry for name, entry in unique.items() if name not in collisions]

    async def approved_tools(self, scope: str) -> list[dict]:
        return [
            {"type": "function", "function": {
                "name": plugin.tool_name(tool), "description": tool.description, "parameters": tool.parameters,
            }}
            for plugin, tool in await self.entries(scope)
        ]

    async def approved_folder(self, plugin: Plugin) -> Path | None:
        """The plugin's folder if exactly this version is still approved. The runner pins the hash again."""
        async with self.lock:
            if not any(p.manifest.name == plugin.manifest.name and p.hash == plugin.hash for p in await self._approved()):
                return None
            return self.home._regular_path(f"plugins/{plugin.manifest.name}")

    async def command_entries(self, scope: str) -> list[tuple[Plugin, CommandManifest]]:
        """Approved commands offered in `scope`. A name two approved plugins declare is offered by neither."""
        unique: dict[str, tuple[Plugin, CommandManifest]] = {}
        collisions = set()
        for plugin in await self.approved():
            for command in plugin.manifest.commands:
                if command.name in unique:
                    collisions.add(command.name)
                unique[command.name] = (plugin, command)
        return [entry for name, entry in unique.items() if name not in collisions and scope in entry[1].scopes]

    async def panel_entries(self) -> list[tuple[Plugin, PanelManifest]]:
        return [(plugin, panel) for plugin in await self.approved() for panel in plugin.manifest.panels]
