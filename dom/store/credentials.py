"""Encrypted secrets, saved logins, desktop permissions, booking offers and secret requests. Part of `Store` (dom/store/store.py)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Callable

from dom.review import Revision, permission_revision, policy_revision, require


class PolicyNever(Exception):
    """The request's kind (or its site) is set to Never now: an approval is refused inside the claim, nothing written."""


def policy_rows(conn: sqlite3.Connection, action: str, site: str | None) -> tuple[str | None, str | None]:
    stored = conn.execute("SELECT policy FROM desktop_action_policies WHERE action = ?", (action,)).fetchone()
    rule = conn.execute(
        "SELECT policy FROM desktop_site_permissions WHERE site = ? AND action = ?", (site, action),
    ).fetchone() if site else None
    return (str(stored["policy"]) if stored is not None else None, str(rule["policy"]) if rule is not None else None)


class CredentialsMixin:
    # ---- encrypted secrets (v0.8.5 W3, shared with W4) -----------------------------------------------------------

    async def put_encrypted_secret(
        self, namespace: str, key: str, key_id: str, ciphertext: str, now: str,
    ) -> None:
        def upsert() -> None:
            with self._tx() as conn:
                conn.execute(
                    "INSERT INTO encrypted_secrets (namespace, key, key_id, ciphertext, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(namespace, key) DO UPDATE SET key_id = excluded.key_id, "
                    "ciphertext = excluded.ciphertext, updated_at = excluded.updated_at",
                    (namespace, key, key_id, ciphertext, now, now),
                )

        await self._run(upsert)

    async def get_encrypted_secret(self, namespace: str, key: str) -> dict[str, Any] | None:
        def select() -> dict[str, Any] | None:
            row = self._conn.execute(
                "SELECT namespace, key, key_id, ciphertext, created_at, updated_at "
                "FROM encrypted_secrets WHERE namespace = ? AND key = ?",
                (namespace, key),
            ).fetchone()
            return dict(row) if row is not None else None

        return await self._run(select)

    async def delete_encrypted_secret(self, namespace: str, key: str) -> bool:
        def delete() -> bool:
            with self._tx() as conn:
                cur = conn.execute(
                    "DELETE FROM encrypted_secrets WHERE namespace = ? AND key = ?",
                    (namespace, key),
                )
                return cur.rowcount > 0

        return await self._run(delete)

    async def list_encrypted_secrets(self, namespace: str) -> list[dict[str, Any]]:
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                "SELECT namespace, key, key_id, created_at, updated_at "
                "FROM encrypted_secrets WHERE namespace = ? ORDER BY key",
                (namespace,),
            )
        ])

    async def all_encrypted_secrets(self) -> list[dict[str, Any]]:
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                "SELECT namespace, key, key_id, ciphertext, created_at, updated_at "
                "FROM encrypted_secrets ORDER BY namespace, key",
            )
        ])

    async def count_encrypted_secrets(self) -> int:
        return await self._run(lambda: int(
            self._conn.execute("SELECT COUNT(*) FROM encrypted_secrets").fetchone()[0]
        ))

    async def replace_encrypted_secrets(self, items: list[tuple[str, str, str, str, str]]) -> None:
        def update_all() -> None:
            with self._tx() as conn:
                for namespace, key, key_id, ciphertext, updated_at in items:
                    conn.execute(
                        "UPDATE encrypted_secrets SET key_id = ?, ciphertext = ?, updated_at = ? "
                        "WHERE namespace = ? AND key = ?",
                        (key_id, ciphertext, updated_at, namespace, key),
                    )

        await self._run(update_all)

    # ---- saved logins & owner secrets metadata (v0.8.5 W3) -------------------------------------------------------

    async def list_saved_logins(self, site: str | None = None) -> list[dict[str, Any]]:
        def select() -> list[dict[str, Any]]:
            if site:
                rows = self._conn.execute(
                    "SELECT * FROM saved_logins WHERE site = ? ORDER BY updated_at DESC, id DESC",
                    (site,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM saved_logins ORDER BY site ASC, label ASC, id ASC",
                ).fetchall()
            return [dict(row) for row in rows]

        return await self._run(select)

    async def get_saved_login(self, login_id: int) -> dict[str, Any] | None:
        def select() -> dict[str, Any] | None:
            row = self._conn.execute("SELECT * FROM saved_logins WHERE id = ?", (login_id,)).fetchone()
            return dict(row) if row is not None else None

        return await self._run(select)

    async def create_saved_login(
        self,
        *,
        site: str,
        label: str,
        username_masked: str,
        has_username: bool,
        has_password: bool,
        match_subdomains: bool,
        now: str,
    ) -> int:
        def insert() -> int:
            with self._tx() as conn:
                cur = conn.execute(
                    "INSERT INTO saved_logins "
                    "(site, label, username_masked, has_username, has_password, match_subdomains, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (site, label, username_masked, int(has_username), int(has_password), int(match_subdomains), now, now),
                )
                return int(cur.lastrowid)

        return await self._run(insert)

    async def update_saved_login(
        self,
        login_id: int,
        *,
        site: str,
        label: str,
        username_masked: str,
        has_username: bool,
        has_password: bool,
        match_subdomains: bool,
        now: str,
    ) -> bool:
        def update() -> bool:
            with self._tx() as conn:
                cur = conn.execute(
                    "UPDATE saved_logins SET site = ?, label = ?, username_masked = ?, "
                    "has_username = ?, has_password = ?, match_subdomains = ?, updated_at = ? "
                    "WHERE id = ?",
                    (site, label, username_masked, int(has_username), int(has_password), int(match_subdomains), now, login_id),
                )
                return cur.rowcount == 1

        return await self._run(update)

    async def delete_saved_login(self, login_id: int) -> bool:
        def delete() -> bool:
            with self._tx() as conn:
                cur = conn.execute("DELETE FROM saved_logins WHERE id = ?", (login_id,))
                return cur.rowcount == 1

        return await self._run(delete)

    async def list_owner_secrets(self) -> list[dict[str, Any]]:
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                "SELECT key, label, created_at, updated_at FROM owner_secrets ORDER BY updated_at DESC, key ASC",
            )
        ])

    async def upsert_owner_secret(self, key: str, label: str, now: str) -> None:
        def upsert() -> None:
            with self._tx() as conn:
                conn.execute(
                    "INSERT INTO owner_secrets (key, label, created_at, updated_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET label = excluded.label, updated_at = excluded.updated_at",
                    (key, label, now, now),
                )

        await self._run(upsert)

    async def delete_owner_secret(self, key: str) -> bool:
        def delete() -> bool:
            with self._tx() as conn:
                cur = conn.execute("DELETE FROM owner_secrets WHERE key = ?", (key,))
                return cur.rowcount > 0

        return await self._run(delete)

    # ---- desktop browser permissions & approvals history (v0.8.5 W3) ---------------------------------------------

    async def desktop_action_policies(self) -> dict[str, str]:
        return await self._run(lambda: {
            row["action"]: row["policy"]
            for row in self._conn.execute("SELECT action, policy FROM desktop_action_policies")
        })

    async def set_desktop_action_policy(
        self, action: str, policy: str, now: str, *, unchanged_since: str | None = None,
    ) -> bool:
        """Store `action`'s policy. With `unchanged_since`, only if the stored policy is not Never and was last set no
        later than then (False is returned otherwise): an approval saved after its action ran never overwrites what
        the owner set meanwhile."""
        def upsert() -> bool:
            with self._tx() as conn:
                guard = " WHERE desktop_action_policies.policy <> 'never' AND desktop_action_policies.updated_at <= ?"
                cur = conn.execute(
                    "INSERT INTO desktop_action_policies (action, policy, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(action) DO UPDATE SET policy = excluded.policy, updated_at = excluded.updated_at"
                    + (guard if unchanged_since is not None else ""),
                    (action, policy, now, *(() if unchanged_since is None else (unchanged_since,))),
                )
                return cur.rowcount > 0

        return await self._run(upsert)

    async def desktop_action_policy_rows(self) -> dict[str, dict[str, str]]:
        """Each stored action policy with when it was last set: what a policy's revision is made of."""
        return await self._run(lambda: {
            row["action"]: {"policy": row["policy"], "updated_at": row["updated_at"]}
            for row in self._conn.execute("SELECT action, policy, updated_at FROM desktop_action_policies")
        })

    async def set_reviewed_desktop_action_policy(
        self, action: str, policy: str, now: str, *, default: str, revision: Revision,
    ) -> None:
        """Store `action`'s policy only if it is still the version the owner looked at (`policy_revision`, with
        `default` standing in for a policy never stored). The comparison and the write share one transaction, so
        a save made in between raises `ReviewChanged` and nothing is written."""
        def upsert() -> None:
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT policy, updated_at FROM desktop_action_policies WHERE action = ?", (action,),
                ).fetchone()
                current = (row["policy"], row["updated_at"]) if row is not None else (default, None)
                require(revision, policy_revision(action, *current))
                conn.execute(
                    "INSERT INTO desktop_action_policies (action, policy, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(action) DO UPDATE SET policy = excluded.policy, updated_at = excluded.updated_at",
                    (action, policy, now),
                )

        await self._run(upsert)

    async def list_desktop_site_permissions(self) -> list[dict[str, Any]]:
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                "SELECT site, action, policy, updated_at FROM desktop_site_permissions "
                "ORDER BY site ASC, action ASC",
            )
        ])

    async def get_desktop_site_permission(self, site: str, action: str) -> str | None:
        def select() -> str | None:
            row = self._conn.execute(
                "SELECT policy FROM desktop_site_permissions WHERE site = ? AND action = ?",
                (site, action),
            ).fetchone()
            return str(row["policy"]) if row is not None else None

        return await self._run(select)

    async def set_desktop_site_permission(self, site: str, action: str, policy: str, now: str) -> None:
        def upsert() -> None:
            with self._tx() as conn:
                conn.execute(
                    "INSERT INTO desktop_site_permissions (site, action, policy, updated_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(site, action) DO UPDATE SET policy = excluded.policy, updated_at = excluded.updated_at",
                    (site, action, policy, now),
                )

        await self._run(upsert)

    async def delete_desktop_site_permission(self, site: str, action: str) -> bool:
        def delete() -> bool:
            with self._tx() as conn:
                cur = conn.execute(
                    "DELETE FROM desktop_site_permissions WHERE site = ? AND action = ?",
                    (site, action),
                )
                return cur.rowcount > 0

        return await self._run(delete)

    async def clear_desktop_site_allows(self, action: str) -> int:
        def delete() -> int:
            with self._tx() as conn:
                cur = conn.execute(
                    "DELETE FROM desktop_site_permissions WHERE action = ? AND policy = 'allow'",
                    (action,),
                )
                return int(cur.rowcount)

        return await self._run(delete)

    async def create_desktop_permission_request(
        self,
        *,
        action: str,
        site: str,
        detail: str,
        token_hash: str,
        created_at: str,
        task_id: int | None = None,
        self_task_id: int | None = None,
    ) -> int:
        def insert() -> int:
            with self._tx() as conn:
                cur = conn.execute(
                    "INSERT INTO desktop_permission_history "
                    "(task_id, self_task_id, action, site, detail, status, decided_via, token_hash, created_at) "
                    "VALUES (?, ?, ?, ?, ?, 'pending', '', ?, ?)",
                    (task_id, self_task_id, action, site, detail, token_hash, created_at),
                )
                return int(cur.lastrowid)

        return await self._run(insert)

    async def set_desktop_permission_card(self, request_id: int, message_id: int) -> None:
        def update() -> None:
            with self._tx() as conn:
                conn.execute(
                    "UPDATE desktop_permission_history SET card_message_id = ? WHERE id = ?",
                    (message_id, request_id),
                )

        await self._run(update)

    async def get_desktop_permission_request(self, request_id: int) -> dict[str, Any] | None:
        def select() -> dict[str, Any] | None:
            row = self._conn.execute(
                "SELECT * FROM desktop_permission_history WHERE id = ?", (request_id,),
            ).fetchone()
            return dict(row) if row is not None else None

        return await self._run(select)

    async def desktop_policy(self, action: str, site: str | None) -> tuple[str | None, str | None]:
        """The stored global policy of `action` and, with a `site`, that site's rule for it: what `effective_policy`
        (dom/desktop/permissions.py) resolves."""
        return await self._run(lambda: policy_rows(self._conn, action, site))

    async def decide_desktop_permission_request(
        self, request_id: int, status: str, decided_via: str, decided_at: str, *, revision: str | None = None,
        never: Callable[[str | None, str | None], bool] | None = None, rule_site: str | None = None,
        save_allow: bool = False, then: Callable[[sqlite3.Connection], Any] | None = None,
    ) -> dict[str, Any] | None:
        """Settle a pending request. `revision`, when the decision brings one, must still be the request's
        (`ReviewChanged` otherwise, with nothing written); without one, its id names it, since what it asks is never
        rewritten once filed (dom/review.py).

        `never(stored, rule)`, for an approval, is asked of the request's stored policy and `rule_site`'s rule as they
        are inside this transaction: true raises `PolicyNever`, with nothing written, so a Never set while the card
        waited always wins. `save_allow` writes Allow always's rule in the same transaction: `rule_site`'s rule, or
        the global policy without one. `then(conn)` writes anything else the decision makes (an allowance), there too."""
        def update() -> dict[str, Any] | None:
            with self._tx() as conn:
                current = conn.execute(
                    "SELECT * FROM desktop_permission_history WHERE id = ? AND status = 'pending'", (request_id,),
                ).fetchone()
                if revision is not None and current is not None:
                    require(revision, permission_revision(current))
                if never is not None and current is not None and never(*policy_rows(conn, current["action"], rule_site)):
                    raise PolicyNever()
                if save_allow and current is not None:
                    if rule_site:
                        conn.execute(
                            "INSERT INTO desktop_site_permissions (site, action, policy, updated_at) VALUES (?, ?, 'allow', ?) "
                            "ON CONFLICT(site, action) DO UPDATE SET policy = excluded.policy, updated_at = excluded.updated_at",
                            (rule_site, current["action"], decided_at),
                        )
                    else:
                        conn.execute(
                            "INSERT INTO desktop_action_policies (action, policy, updated_at) VALUES (?, 'allow', ?) "
                            "ON CONFLICT(action) DO UPDATE SET policy = excluded.policy, updated_at = excluded.updated_at",
                            (current["action"], decided_at),
                        )
                if then is not None and current is not None:
                    then(conn)
                cur = conn.execute(
                    "UPDATE desktop_permission_history SET status = ?, decided_via = ?, decided_at = ? "
                    "WHERE id = ? AND status = 'pending'",
                    (status, decided_via, decided_at, request_id),
                )
                if cur.rowcount != 1:
                    return None
                row = conn.execute(
                    "SELECT * FROM desktop_permission_history WHERE id = ?", (request_id,),
                ).fetchone()
                return dict(row) if row is not None else None

        return await self._run(update)

    async def record_desktop_permission_event(
        self,
        *,
        action: str,
        site: str,
        detail: str,
        status: str,
        decided_via: str,
        at: str,
        task_id: int | None = None,
        self_task_id: int | None = None,
    ) -> int:
        def insert() -> int:
            with self._tx() as conn:
                cur = conn.execute(
                    "INSERT INTO desktop_permission_history "
                    "(task_id, self_task_id, action, site, detail, status, decided_via, token_hash, created_at, decided_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, '', ?, ?)",
                    (task_id, self_task_id, action, site, detail, status, decided_via, at, at),
                )
                return int(cur.lastrowid)

        return await self._run(insert)

    async def pending_desktop_permission_requests(self) -> list[dict[str, Any]]:
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                "SELECT id, task_id, self_task_id, action, site, detail, status, card_message_id, created_at "
                "FROM desktop_permission_history WHERE status = 'pending' ORDER BY id ASC",
            )
        ])

    async def list_desktop_permission_history(
        self, *, action: str = "", status: str = "", limit: int = 100,
    ) -> list[dict[str, Any]]:
        def select() -> list[dict[str, Any]]:
            clauses, params = [], []
            if action:
                clauses.append("action = ?")
                params.append(action)
            if status:
                clauses.append("status = ?")
                params.append(status)
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            params.append(max(1, min(limit, 500)))
            rows = self._conn.execute(
                f"SELECT id, task_id, self_task_id, action, site, detail, status, decided_via, created_at, decided_at "
                f"FROM desktop_permission_history {where} ORDER BY id DESC LIMIT ?",
                params,
            ).fetchall()
            return [dict(row) for row in rows]

        return await self._run(select)

    async def expire_desktop_permission_requests(self, now: str) -> list[dict[str, Any]]:
        def update() -> list[dict[str, Any]]:
            with self._tx() as conn:
                rows = [
                    dict(row) for row in conn.execute(
                        "SELECT id, card_message_id FROM desktop_permission_history WHERE status = 'pending'",
                    ).fetchall()
                ]
                if rows:
                    conn.execute(
                        "UPDATE desktop_permission_history SET status = 'expired', decided_via = 'timeout', decided_at = ? "
                        "WHERE status = 'pending'",
                        (now,),
                    )
                return rows

        return await self._run(update)

    # ---- booking offers (v0.8.6 W2) ------------------------------------------------------------------------------

    async def create_booking_offer(
        self, *, chat_id: int, scope: str, sender_id: int | None, friend: str, minutes: int,
        choose: Callable[[list[tuple[datetime, int]]], list[datetime]], context: str, at: str, expires_at: str, limit: int,
    ) -> tuple[int | None, list[datetime]]:
        """Choose and keep an offer in one transaction. `choose` gets what is held at this moment and returns the slots to
        offer (it is pure and quick: it runs inside the transaction, so two offers made at once never share a slot).
        Returns (id, slots); (None, []) when nothing was free, and (None, slots) when this chat already has `limit` open
        offers, so nothing was kept."""
        def insert() -> tuple[int | None, list[datetime]]:
            with self._tx() as conn:
                conn.execute(  # offers past their time are closed here too, so old rows do not wait for a restart
                    "UPDATE booking_offers SET state = 'expired', settled_at = ? WHERE state = 'offered' AND expires_at <= ?", (at, at),
                )
                conn.execute(
                    "DELETE FROM booking_offers WHERE state IN ('booked', 'declined', 'expired') AND settled_at < ?",
                    ((datetime.fromisoformat(at) - timedelta(days=14)).isoformat(),),
                )
                slots = choose(self._held_booking_slots(conn, at))
                (open_offers,) = conn.execute(
                    "SELECT COUNT(*) FROM booking_offers WHERE chat_id = ? AND state IN ('offered', 'awaiting', 'booking') AND expires_at > ?",
                    (chat_id, at),
                ).fetchone()
                if not slots or open_offers >= limit:
                    return None, slots
                cur = conn.execute(
                    "INSERT INTO booking_offers (chat_id, scope, sender_id, friend, minutes, slots, context, state, created_at, expires_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 'offered', ?, ?)",
                    (chat_id, scope, sender_id, friend, minutes, json.dumps([slot.isoformat() for slot in slots]), context, at, expires_at),
                )
                return int(cur.lastrowid), slots

        return await self._run(insert)

    async def get_booking_offer(self, offer_id: int) -> dict[str, Any] | None:
        def read() -> dict[str, Any] | None:
            row = self._conn.execute("SELECT * FROM booking_offers WHERE id = ?", (offer_id,)).fetchone()
            return dict(row) if row is not None else None

        return await self._run(read)

    @staticmethod
    def _held_booking_slots(conn: sqlite3.Connection, at: str, chat_id: int | None = None) -> list[tuple[datetime, int]]:
        """(start, minutes) of every slot not to be offered again: those in an open offer, and the one slot picked in an
        offer that is awaiting the owner, being booked or booked (a booked slot stays held until it is over, because
        Google's free/busy can lag behind the event just made). With `chat_id`, only that chat's."""
        now, held = datetime.fromisoformat(at), []
        for slots, minutes, picked, state, expires_at in conn.execute(
            "SELECT slots, minutes, picked, state, expires_at FROM booking_offers "
            "WHERE state IN ('offered', 'awaiting', 'booking', 'booked') AND (? IS NULL OR chat_id = ?)",
            (chat_id, chat_id),
        ).fetchall():
            if state == "offered":
                starts = json.loads(slots) if datetime.fromisoformat(expires_at) > now else []
            else:
                starts = [picked] if picked else []
            for raw in starts:
                start = datetime.fromisoformat(raw)
                if start + timedelta(minutes=minutes) > now:
                    held.append((start, minutes))
        return held

    async def chat_booking_slots(self, chat_id: int, at: str) -> list[tuple[datetime, int]]:
        """The meeting times Dom offered this chat that are still live: what a friend there may be told."""
        return await self._run(lambda: self._held_booking_slots(self._conn, at, chat_id))

    async def booking_offers_in(self, state: str) -> list[dict[str, Any]]:
        def read() -> list[dict[str, Any]]:
            return [dict(row) for row in self._conn.execute("SELECT * FROM booking_offers WHERE state = ? ORDER BY id", (state,)).fetchall()]

        return await self._run(read)

    async def move_booking_offer(
        self, offer_id: int, expect: str, state: str, at: str, *, unexpired_at: str | None = None, **fields: Any,
    ) -> bool:
        """Change an offer's state only while it is in `expect` (the check and the write are one statement, so of two
        picks at once exactly one wins), and with `unexpired_at` only while it is still open at that time. `fields` may
        set picked, email, event_id, friend and sender_id."""
        if not set(fields) <= {"picked", "email", "event_id", "friend", "sender_id"}:
            raise ValueError("unknown booking field")
        columns = "".join(f", {name} = ?" for name in fields)
        settled = state in ("booked", "declined", "expired")

        def update() -> bool:
            with self._tx() as conn:
                return conn.execute(
                    f"UPDATE booking_offers SET state = ?{columns}{', settled_at = ?' if settled else ''} WHERE id = ? AND state = ?"
                    f"{' AND expires_at > ?' if unexpired_at else ''}",
                    (state, *fields.values(), *([at] if settled else []), offer_id, expect, *([unexpired_at] if unexpired_at else [])),
                ).rowcount == 1

        return await self._run(update)

    async def sweep_booking_offers(self, at: str, *, keep_days: int = 14) -> list[dict[str, Any]]:
        """Close what can no longer be answered and forget what is old. An offer past its time is expired; one still
        `awaiting` the owner's tap when Dom starts has lost its card (a restart ends every pending request), so it is
        expired too and returned, so the friend can be told. A `booking` row is left alone: the event may already be at
        Google, so only a look there settles it (see `booking_offers_in`). Settled rows older than `keep_days` are deleted."""
        def sweep() -> list[dict[str, Any]]:
            with self._tx() as conn:
                lost = [dict(row) for row in conn.execute("SELECT * FROM booking_offers WHERE state = 'awaiting'").fetchall()]
                conn.execute("UPDATE booking_offers SET state = 'expired', settled_at = ? WHERE state = 'awaiting'", (at,))
                conn.execute(
                    "UPDATE booking_offers SET state = 'expired', settled_at = ? WHERE state = 'offered' AND expires_at <= ?", (at, at),
                )
                conn.execute(
                    "DELETE FROM booking_offers WHERE state IN ('booked', 'declined', 'expired') AND settled_at < ?",
                    ((datetime.fromisoformat(at) - timedelta(days=keep_days)).isoformat(),),
                )
                return lost

        return await self._run(sweep)

    async def latest_sender_name(self, chat_id: int, user_id: int) -> str:
        def read() -> str:
            row = self._conn.execute(
                "SELECT sender_name FROM messages WHERE chat_id = ? AND sender_user_id = ? AND is_bot = 0 AND sender_name != '' "
                "ORDER BY id DESC LIMIT 1", (str(chat_id), user_id),
            ).fetchone()
            return str(row[0]) if row is not None else ""

        return await self._run(read)

    # ---- E101 secure secret requests -----------------------------------------------------------------------------

    async def create_secret_request(
        self,
        *,
        label: str,
        reason: str,
        target: str,
        target_key: str,
        token_hash: str,
        created_at: str,
        expires_at: str,
    ) -> int:
        def insert() -> int:
            with self._tx() as conn:
                cur = conn.execute(
                    "INSERT INTO secret_requests "
                    "(label, reason, target, target_key, token_hash, status, created_at, expires_at) "
                    "VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)",
                    (label, reason, target, target_key, token_hash, created_at, expires_at),
                )
                return int(cur.lastrowid)

        return await self._run(insert)

    async def set_secret_request_card(self, request_id: int, message_id: int) -> None:
        def update() -> None:
            with self._tx() as conn:
                conn.execute(
                    "UPDATE secret_requests SET card_message_id = ? WHERE id = ?",
                    (message_id, request_id),
                )

        await self._run(update)

    async def get_secret_request(self, request_id: int) -> dict[str, Any] | None:
        def select() -> dict[str, Any] | None:
            row = self._conn.execute("SELECT * FROM secret_requests WHERE id = ?", (request_id,)).fetchone()
            return dict(row) if row is not None else None

        return await self._run(select)

    async def get_secret_request_by_hash(self, token_hash: str) -> dict[str, Any] | None:
        def select() -> dict[str, Any] | None:
            row = self._conn.execute("SELECT * FROM secret_requests WHERE token_hash = ?", (token_hash,)).fetchone()
            return dict(row) if row is not None else None

        return await self._run(select)

    async def pending_secret_requests(self, now: str) -> list[dict[str, Any]]:
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                "SELECT id, public_id, label, reason, target, target_key, status, card_message_id, created_at, expires_at "
                "FROM secret_requests WHERE status = 'pending' AND expires_at > ? ORDER BY id DESC",
                (now,),
            )
        ])

    async def resolve_secret_request(self, request_id: int, status: str, resolved_at: str) -> bool:
        def update() -> bool:
            with self._tx() as conn:
                cur = conn.execute(
                    "UPDATE secret_requests SET status = ?, resolved_at = ? "
                    "WHERE id = ? AND status = 'pending'",
                    (status, resolved_at, request_id),
                )
                return cur.rowcount == 1

        return await self._run(update)

    async def claim_secret_request(self, request_id: int) -> bool:
        """Atomically transition a pending request to `submitting` while its value is being written."""
        def update() -> bool:
            with self._tx() as conn:
                cur = conn.execute(
                    "UPDATE secret_requests SET status = 'submitting' "
                    "WHERE id = ? AND status = 'pending'",
                    (request_id,),
                )
                return cur.rowcount == 1

        return await self._run(update)

    async def reopen_secret_request(self, request_id: int) -> bool:
        """Revert a `submitting` request back to `pending` if writing the secret failed."""
        def update() -> bool:
            with self._tx() as conn:
                cur = conn.execute(
                    "UPDATE secret_requests SET status = 'pending', resolved_at = NULL "
                    "WHERE id = ? AND status = 'submitting'",
                    (request_id,),
                )
                return cur.rowcount == 1

        return await self._run(update)

    async def complete_secret_request(self, request_id: int, status: str, resolved_at: str) -> bool:
        """Finalize a request once its secret has been durably written. A request that crossed its expiry mid-write
        (`expired`) is finalized too: the secret exists, so the row must not claim otherwise."""
        def update() -> bool:
            with self._tx() as conn:
                cur = conn.execute(
                    "UPDATE secret_requests SET status = ?, resolved_at = ? "
                    "WHERE id = ? AND status IN ('submitting', 'expired')",
                    (status, resolved_at, request_id),
                )
                return cur.rowcount == 1

        return await self._run(update)

    async def latest_cancelled_secret_request(self) -> str | None:
        """Return the most recent cancellation timestamp for dismissal cooldown enforcement."""
        def select() -> str | None:
            row = self._conn.execute(
                "SELECT MAX(resolved_at) FROM secret_requests WHERE status = 'cancelled' AND resolved_at IS NOT NULL",
            ).fetchone()
            return str(row[0]) if row is not None and row[0] else None

        return await self._run(select)

    async def expire_secret_requests(self, now: str) -> list[dict[str, Any]]:
        def update() -> list[dict[str, Any]]:
            # This is checked on every dashboard poll. Only reserve the SQLite
            # writer when there's something to expire, then re-read under it.
            due = "status IN ('pending', 'submitting') AND expires_at <= ?"
            if not self._conn.execute(f"SELECT 1 FROM secret_requests WHERE {due} LIMIT 1", (now,)).fetchone():
                return []
            with self._tx() as conn:
                rows = [
                    dict(row) for row in conn.execute(
                        f"SELECT id, card_message_id FROM secret_requests WHERE {due}", (now,),
                    ).fetchall()
                ]
                if rows:
                    conn.execute(
                        f"UPDATE secret_requests SET status = 'expired', resolved_at = ? WHERE {due}",
                        (now, now),
                    )
                return rows

        return await self._run(update)
