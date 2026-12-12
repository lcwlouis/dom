"""Desktop browser permissions (R4), saved logins (R5), and owner-DM approval cards (E100)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from collections.abc import Awaitable, Callable, Iterable, Sequence
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from dom import allowances
from dom.review import CHANGED, Revision, ReviewChanged, permission_revision, policy_revision
from dom.desktop import tools as desktop_tools
from dom.desktop.sandbox import DEFAULT
from dom.notice import REVIEW_LABEL, link_button, send_notice
from dom.secrets import SECRET_VALUE_LIMIT, mask_username
from dom.store.credentials import PolicyNever, policy_rows

if TYPE_CHECKING:
    from dom.telegram.handlers import App

log = logging.getLogger(__name__)

DesktopAction = Literal[
    "visit_site", "fill_login", "download", "upload", "background_work",
    "calendar_create", "calendar_add", "calendar_move", "calendar_delete", "gmail_draft", "booking_confirm", "guest_desktop",
    "doc_create", "doc_append", "sheet_create", "sheet_append", "sheet_update", "build_night", "type_secret",
]
PermissionPolicy = Literal["ask", "allow", "never"]
ApprovalDecision = Literal["once", "always", "session", "invites", "reject"]

ACTIONS: tuple[DesktopAction, ...] = (
    "visit_site", "fill_login", "download", "upload", "background_work",
    "calendar_create", "calendar_add", "calendar_move", "calendar_delete", "gmail_draft", "booking_confirm", "guest_desktop",
    "doc_create", "doc_append", "sheet_create", "sheet_append", "sheet_update", "build_night", "type_secret",
)
POLICIES: tuple[PermissionPolicy, ...] = ("ask", "allow", "never")
SITE_SCOPED_ACTIONS: frozenset[str] = frozenset(("visit_site", "fill_login", "download", "upload"))
# Actions with one global policy, so Allow always flips that policy. The Google ones (W4) are owner-DM tool calls.
GOOGLE_ACTIONS: frozenset[str] = frozenset((
    "calendar_create", "calendar_add", "calendar_move", "calendar_delete", "gmail_draft", "booking_confirm",
    "doc_create", "doc_append", "sheet_create", "sheet_append", "sheet_update",
))
# Making a new calendar, and a desktop task for a group or a friend, never offer Allow always (a chat's day pass is
# the guest desktop's own, in dom/guest_desktop.py): no Allow
# always, and Allow is not a policy for them. Never turns the guest desktop off.
# A build night (one of Dom's own builds, overnight) is asked every time too: owner decision of 6 Dec.
ASK_EVERY_TIME: frozenset[str] = frozenset(("calendar_create", "guest_desktop", "build_night"))
# A booking card offers Allow once and Reject only: a friend's request is never approved for good from a tap. The owner can
# still set the policy to Allow on the dashboard, which is the one way to book without a card.
NO_ALLOW_ALWAYS: frozenset[str] = frozenset(("booking_confirm",))
# A change to an event with guests emails them: its card can allow invites to those addresses from now on.
INVITE_ACTIONS: frozenset[str] = frozenset(("calendar_add", "calendar_move", "calendar_delete"))
GLOBAL_ACTIONS: frozenset[str] = frozenset(("background_work", *(GOOGLE_ACTIONS - ASK_EVERY_TIME)))
# Actions whose lasting yes is an allowance (dom/allowances.py) rather than a policy: Allow always on the card makes
# the allowance the card names, and the action itself can only be Ask or Never. Typing a saved secret (stage 5 §4.5)
# is allowed for one secret on one site, never for every secret or every site.
ALLOWANCE_ACTIONS: dict[str, str] = {"type_secret": "site_secret"}
NO_ALLOW_POLICY: frozenset[str] = ASK_EVERY_TIME | frozenset(ALLOWANCE_ACTIONS)
# A policy as a Settings level (K2): Never is Off. An action in NO_ALLOW_POLICY offers Off and Ask first only.
LEVEL_POLICY: dict[str, PermissionPolicy] = {"off": "never", "ask": "ask", "allow": "allow"}
POLICY_LEVEL: dict[str, str] = {policy: level for level, policy in LEVEL_POLICY.items()}
LEVEL_WORDS = {"off": "Off", "ask": "Ask first", "allow": "Allow"}
APPROVAL_TIMEOUT = 900.0
CARD_LINES = 8  # lines on a Google approval card; the card never cuts a material detail, it goes dashboard-only instead
CARD_LINE_LIMIT = 200
DETAIL_LIMIT = 240
GOOGLE_DETAIL_LIMIT = 60_000  # a Google request keeps its complete details; past this it is not asked at all

DEFAULT_POLICIES: dict[DesktopAction, PermissionPolicy] = {
    "visit_site": "allow",
    "fill_login": "ask",
    "download": "ask",
    "upload": "ask",
    "background_work": "allow",
    "calendar_create": "ask",
    "calendar_add": "ask",
    "calendar_move": "ask",
    "calendar_delete": "ask",
    "gmail_draft": "ask",
    "doc_create": "ask",
    "doc_append": "ask",
    "sheet_create": "ask",
    "sheet_append": "ask",
    "sheet_update": "ask",
    "booking_confirm": "ask",
    "guest_desktop": "ask",
    "build_night": "ask",
    "type_secret": "ask",
}

ACTION_META: dict[DesktopAction, dict[str, str]] = {
    "visit_site": {
        "label": "Visit unfamiliar sites",
        "description": "Opening a website that has no per-site rule yet during an owner-requested desktop task.",
    },
    "fill_login": {
        "label": "Fill saved logins",
        "description": "Filling a saved username and password into a matching HTTPS login form via VNC keystrokes.",
    },
    "download": {
        "label": "Download files from desktop",
        "description": "Pulling non-screenshot files out of the sandbox desktop and sending them to Telegram.",
    },
    "upload": {
        "label": "Upload files",
        "description": "Uploading a sandbox file into a website form (Never also blocks staging /desktop files into the sandbox).",
    },
    "background_work": {
        "label": "Background work",
        "description": "Dom's self-directed desktop research tasks (Own work). Ask requires your tap before each task starts.",
    },
    "calendar_create": {
        "label": "Create a Dom calendar",
        "description": "Dom makes a new calendar of his own in your Google account. It is always asked, once per calendar.",
    },
    "calendar_add": {
        "label": "Add a calendar event",
        "description": "Dom adds an event to one of his own calendars. The card shows the title, time and attendees. An event with guests asks unless you allowed invites to every guest's address.",
    },
    "calendar_move": {
        "label": "Move a calendar event",
        "description": "Dom changes the time of an event on one of his own calendars. The card shows the old and new time. An event with guests asks unless you allowed invites to every guest's address.",
    },
    "calendar_delete": {
        "label": "Delete a calendar event",
        "description": "Dom deletes an event from one of his own calendars. The card shows what will be removed. An event with guests asks unless you allowed invites to every guest's address.",
    },
    "booking_confirm": {
        "label": "Confirm a booking",
        "description": "A friend picked a time Dom offered inside your meeting windows. The card shows who, where, when and why; "
        "Allow once books it on Dom's booking calendar. Allow skips the card for calendar-only bookings. A booking that invites a guest always asks.",
    },
    "gmail_draft": {
        "label": "Save a Gmail draft",
        "description": "Dom saves a draft in Gmail. The card shows the recipients, subject and the start of the text. Dom never sends mail.",
    },
    "doc_create": {
        "label": "Create a Google Doc",
        "description": "Dom makes a new document in his own Drive folder. The card shows the name and the start of the text.",
    },
    "doc_append": {
        "label": "Add to a Google Doc",
        "description": "Dom adds text to the end of a document he made or one you handed him. The card shows the file name and the text.",
    },
    "sheet_create": {
        "label": "Create a Google Sheet",
        "description": "Dom makes a new spreadsheet in his own Drive folder. The card shows the name and the first rows.",
    },
    "sheet_append": {
        "label": "Add rows to a Google Sheet",
        "description": "Dom adds rows below the data of a spreadsheet he made or one you handed him. The card shows the file name and the rows.",
    },
    "sheet_update": {
        "label": "Replace cells in a Google Sheet",
        "description": "Dom overwrites cells in a spreadsheet he made or one you handed him. The card shows the file name, the cells and what was there before.",
    },
    "guest_desktop": {
        "label": "Desktop task for a chat",
        "description": "A group or a friend asked Dom to look something up on the web. It runs read-only on a desktop of its own with none of "
        "your logins. Allowing a chat's request gives it a day pass: more of them run without a card until midnight, unless you revoke it. "
        "Never turns it off.",
    },
    "build_night": {
        "label": "Build nights",
        "description": "A night Dom spends building one of his own small projects instead of reading. Each one is asked: the card "
        "shows the project, its checks and the commands they run. It runs cut off from the internet and ends with a receipt "
        "his code checked. Never turns build nights off.",
    },
    "type_secret": {
        "label": "Type a saved secret",
        "description": "Dom types one of your saved secrets, by name, into a field on an HTTPS page during a desktop task, over "
        "keystrokes only, and never submits it. Each one is asked, or allowed for that secret on that site from the card. "
        "Never turns it off.",
    },
}

_DECISION_STATUS = {
    "once": "allowed_once",
    "always": "allowed_always",
    "session": "allowed_session",
    "invites": "allowed_once",  # this change once, and from now on invites to the card's guests (an allowance)
    "reject": "rejected",
}
class Refusal(str):
    """A refusal `decide` returns that the owner should see as it is (on a card's toast), not as "already handled"."""


SET_TO_NEVER = Refusal("It is set to Never now")
NEVER_LABEL = "Cancelled: set to Never"  # a card the owner's Never closed while it waited
_SETTLED_LABELS = {
    "allowed_once": "✅ Allowed once",
    "allowed_always": "✅ Allowed always",
    "allowed_session": "✅ Allowed today (+ screenshots)",
    "rejected": "❌ Rejected",
    "expired": "Expired",
    "cancelled": "Cancelled",
}


def effective_policy(action: str, stored: str | None, site_rule: str | None) -> PermissionPolicy:
    """What `(action, site)` resolves to from what is stored: a site rule (passed only for a site-scoped action on a
    canonical site) beats the global policy, a stored policy beats the default, and an action in NO_ALLOW_POLICY is
    never Allow. `DesktopPermissions.resolve` and the claim of an approval both resolve through this."""
    if site_rule in POLICIES:
        return site_rule  # type: ignore[return-value]
    policy = stored if stored in POLICIES else DEFAULT_POLICIES[action]  # type: ignore[index]
    return "ask" if action in NO_ALLOW_POLICY and policy == "allow" else policy  # type: ignore[return-value]


def _check_policy(action: str, policy: str) -> None:
    if action not in ACTIONS:
        raise ValueError("unknown desktop action")
    if policy not in POLICIES:
        raise ValueError("policy must be ask, allow, or never")
    if action in NO_ALLOW_POLICY and policy == "allow":
        raise ValueError("This one is always asked: choose Ask or Never.")


def action_levels(action: str) -> list[str]:
    """The Settings levels an action supports: no Allow for one that is always asked."""
    return ["off", "ask"] if action in NO_ALLOW_POLICY else ["off", "ask", "allow"]


def action_area(action: str) -> Literal["google", "desktop", "guests"]:
    """Where Settings shows an action: Google, Dom's desktop, or what friends and groups ask for."""
    if action == "guest_desktop":
        return "guests"
    return "google" if action in GOOGLE_ACTIONS else "desktop"


def _rule_site(action: str, site: str | None) -> str | None:
    """The site whose rule governs `action` there: only a site-scoped action on a canonical site has one."""
    return (normalize_site(site) if site else None) if action in SITE_SCOPED_ACTIONS else None


def normalize_site(raw: object) -> str | None:
    """Canonical public site hostname (lowercase, no www., no IP/LAN/public suffix), or None."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if "://" in text:
        try:
            text = urlsplit(text).hostname or ""
        except ValueError:
            return None
    return desktop_tools.site(text)


def host_matches_site(url: object, site: str, *, match_subdomains: bool = False) -> bool:
    """Strict HTTPS origin match (default port 443 only) for filling a saved login."""
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    if parts.scheme.lower() != "https" or not parts.hostname:
        return False
    if port is not None and port != 443:
        return False
    if "@" in parts.netloc or "\\" in url:
        return False
    host = parts.hostname.strip().lower().rstrip(".")
    canonical = site.strip().lower().removeprefix("www.").rstrip(".")
    if not canonical:
        return False
    if host == canonical or host == f"www.{canonical}":
        return True
    if match_subdomains:
        # Never allow subdomain matching against a shared public suffix or invalid site.
        if normalize_site(canonical) is None:
            return False
        if host.endswith("." + canonical):
            return True
    return False


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class _Request:
    id: int
    token: str
    future: asyncio.Future[str]


def _detail_limit(action: str) -> int:
    # A build night's detail is its whole card, which the Waiting page shows when Telegram cannot.
    return GOOGLE_DETAIL_LIMIT if action in GOOGLE_ACTIONS or action == "build_night" else DETAIL_LIMIT


def invites_label(count: int) -> str:
    """The guest card's button that makes `calendar_invite` allowances (stage 5 safety §4.3)."""
    return "Always allow invites to this address" if count == 1 else f"Always allow invites to these {count} addresses"


def card_fits(lines: Sequence[str]) -> bool:
    """Whether a Telegram card shows every line whole; one that would cut a line is approved on the dashboard."""
    return len(lines) <= CARD_LINES and all(len(" ".join(line.split())) <= CARD_LINE_LIMIT for line in lines)


def _allowable(kind: str, subject: str, target: str) -> bool:
    """Whether this allowance could be made: a card offers a lasting yes only then (`allowances.add` would raise)."""
    try:
        allowances.normalise(kind, subject, target)
    except ValueError:
        return False
    return True


def _allowable_invite(address: str) -> bool:
    """Whether an invite allowance could be made for this address: a card offers "Always allow invites" only then."""
    return _allowable("calendar_invite", "", address)


class DesktopPermissions:
    """R4 permission engine + R5 saved-login manager + E100 owner-DM approval cards."""

    def __init__(self, app: App):
        self.app = app
        # request_id -> (token_hash, asyncio.Future[str])
        self._waiters: dict[int, tuple[str, asyncio.Future[str]]] = {}
        # Requests whose card could not show every material detail: only the dashboard may approve them.
        self._dashboard_only: set[int] = set()
        self._no_session: set[int] = set()  # guest desktop requests that offer no timed session (an owner-started run)
        # Requests that belong to something a later change can take away (a calendar being removed): request id -> tag.
        self._tags: dict[int, str] = {}
        # Requests whose Allow always makes an allowance (ALLOWANCE_ACTIONS): request id -> (subject, target). Kept only
        # while the request waits, so a card answered after a restart can be allowed once but never makes one.
        self._allowances: dict[int, tuple[str, str]] = {}
        # Google requests whose change emails guests: request id -> their addresses, for "Always allow invites".
        self._invitees: dict[int, tuple[str, ...]] = {}
        self._invites_chosen: set[int] = set()  # of those, the ones the owner answered with it
        # Requests asked whatever the kind's policy (`run_governed(always_ask=True)`: guests, outside content, a booking
        # invite). Setting the kind to Allow would not stop the next one asking, so their cards offer no Allow always:
        # a guest card's "Always allow invites" is what stops it.
        self._always_ask: set[int] = set()

    def _now(self) -> str:
        return self.app.dispatch.now().astimezone(timezone.utc).isoformat()

    def has_pending(self) -> bool:
        return any(not fut.done() for _, fut in self._waiters.values())

    # ---- Global & per-site policies -------------------------------------------------------------------------------

    async def get_policies(self) -> dict[str, str]:
        stored = await self.app.store.desktop_action_policies()
        policies = {
            action: stored[action] if stored.get(action) in POLICIES else DEFAULT_POLICIES[action]
            for action in ACTIONS
        }
        return {action: "ask" if action in NO_ALLOW_POLICY and policy == "allow" else policy for action, policy in policies.items()}

    async def set_policy(self, action: str, policy: str) -> dict[str, str]:
        """The Access page's write: unrevisioned, as it always was. It sets a policy and never approves anything."""
        _check_policy(action, policy)
        await self.app.store.set_desktop_action_policy(action, policy, self._now())
        await self._policy_set(action, policy, f"Set desktop permission '{action}' to {policy}")
        return await self.get_policies()

    async def action_levels(self) -> list[dict[str, Any]]:
        """Each action as a Settings level (K2 design §7.3): its level, the levels it supports, and the revision a save
        must bring back, per action."""
        rows = await self.app.store.desktop_action_policy_rows()
        levels = []
        for action in ACTIONS:
            row = rows.get(action)
            stored, updated_at = (row["policy"], row["updated_at"]) if row is not None else (DEFAULT_POLICIES[action], None)
            levels.append({
                "id": action, "label": ACTION_META[action]["label"], "description": ACTION_META[action]["description"],
                "area": action_area(action), "level": POLICY_LEVEL[effective_policy(action, stored, None)],
                "levels": action_levels(action), "level_revision": policy_revision(action, stored, updated_at),
            })
        return levels

    async def set_level(self, action: str, level: str, revision: Revision) -> None:
        """Settings' write of one action's level. The store compares `revision` with the action's policy and writes it
        in one transaction, so a save made since raises ReviewChanged and nothing changes. Off is Never, with what
        Never does: the action's open cards close."""
        if action not in ACTIONS or level not in action_levels(action):
            raise ValueError("This one can't be set to that.")
        policy = LEVEL_POLICY[level]
        _check_policy(action, policy)
        await self.app.store.set_reviewed_desktop_action_policy(
            action, policy, self._now(), default=DEFAULT_POLICIES[action], revision=revision,  # type: ignore[index]
        )
        await self._policy_set(action, policy, f"Set '{ACTION_META[action]['label']}' to {LEVEL_WORDS[level]}")  # type: ignore[index]

    async def _policy_set(self, action: str, policy: str, event: str) -> None:
        """What follows a stored policy, however it was written."""
        await self.app.store.record_owner_event(event)
        if action == "guest_desktop" and policy == "never":  # no chat keeps a pass for something that is turned off
            await self.app.guest_desktop.clear_passes()
        await self.cancel_pending([action], if_never=True)  # a card still open for what is now Never goes inert

    async def list_site_rules(self) -> list[dict[str, Any]]:
        return await self.app.store.list_desktop_site_permissions()

    async def set_site_rule(self, site: str, action: str, policy: str | None) -> list[dict[str, Any]]:
        canonical = normalize_site(site)
        if canonical is None:
            raise ValueError("Enter a public site hostname like example.org.")
        if action not in SITE_SCOPED_ACTIONS:
            raise ValueError("Per-site rules apply to visit_site, fill_login, download, or upload.")
        if policy is None:
            await self.app.store.delete_desktop_site_permission(canonical, action)
            await self.app.store.record_owner_event(f"Removed site rule for {canonical} ({action})")
        else:
            if policy not in POLICIES:
                raise ValueError("policy must be ask, allow, or never")
            await self.app.store.set_desktop_site_permission(canonical, action, policy, self._now())
            await self.app.store.record_owner_event(f"Set site rule {canonical} ({action}) to {policy}")
        # Setting Never, or removing a rule so a global Never applies, closes that site's open cards for it.
        await self.cancel_pending([action], site=canonical, if_never=True)
        return await self.list_site_rules()

    async def clear_site_allows(self, action: str) -> int:
        if action not in SITE_SCOPED_ACTIONS:
            raise ValueError("unknown site-scoped action")
        removed = await self.app.store.clear_desktop_site_allows(action)
        if removed:
            await self.app.store.record_owner_event(f"Cleared {removed} per-site Allow rule(s) for {action}")
            await self.cancel_pending([action], if_never=True)  # a site the global Never now governs closes its cards
        return removed

    async def resolve(self, action: DesktopAction, site: str | None = None) -> PermissionPolicy:
        """Resolve effective policy for `(action, site)`: per-site rule overrides global default."""
        if action not in ACTIONS:
            raise ValueError("unknown desktop action")
        return effective_policy(action, *await self.app.store.desktop_policy(action, _rule_site(action, site)))

    async def still_allowed(
        self, action: DesktopAction, site: str = "", *, detail: str = "", task_id: int | None = None,
        self_task_id: int | None = None,
    ) -> str | None:
        """Checked right before an approved action runs: None, or why it may not, when the owner set it to Never after
        approving. Then it is recorded as blocked and the owner's DM history says it did not run."""
        if await self.resolve(action, site or None) != "never":
            return None
        await self.record_decision(
            action=action, site=site, detail=detail, status="blocked", decided_via="policy",
            task_id=task_id, self_task_id=self_task_id,
        )
        where = f" on {site}" if site else ""
        label = ACTION_META[action]["label"]
        await self.app.store.record_owner_event(f"{label}{where} was approved but not run: it is set to Never now.")
        return f"Blocked: {label.lower()} is set to Never{where}."

    # ---- Saved logins (R5) ----------------------------------------------------------------------------------------

    async def list_logins(self, site: str | None = None) -> list[dict[str, Any]]:
        """List non-secret saved-login metadata only. Passwords are never returned; usernames are masked."""
        canonical = normalize_site(site) if site else None
        rows = await self.app.store.list_saved_logins(site=canonical)
        return [
            {
                "id": row["id"],
                "site": row["site"],
                "label": row["label"],
                "username_hint": row["username_masked"],
                "has_username": bool(row["has_username"]),
                "has_password": bool(row["has_password"]),
                "match_subdomains": bool(row["match_subdomains"]),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
            for row in rows
        ]

    async def get_login_meta(self, login_id: int) -> dict[str, Any] | None:
        row = await self.app.store.get_saved_login(login_id)
        if row is None:
            return None
        return {
            "id": row["id"],
            "site": row["site"],
            "label": row["label"],
            "username_hint": row["username_masked"],
            "has_username": bool(row["has_username"]),
            "has_password": bool(row["has_password"]),
            "match_subdomains": bool(row["match_subdomains"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    async def save_login(
        self,
        *,
        site: str,
        label: str = "",
        username: str = "",
        password: str,
        match_subdomains: bool = False,
        login_id: int | None = None,
    ) -> dict[str, Any]:
        """Create or update a saved login. Secrets are encrypted in SecretStore('login', str(id))."""
        canonical = normalize_site(site)
        if canonical is None:
            raise ValueError("Enter a public site hostname like example.org (no IPs, LAN names, or shared suffixes).")
        clean_label = " ".join((label or "").split()).strip()[:80]
        clean_user = (username or "").strip()
        if len(clean_user) > 320:
            raise ValueError("Username can be at most 320 characters.")
        if login_id is None:
            if not isinstance(password, str) or not password or len(password) > SECRET_VALUE_LIMIT:
                raise ValueError(f"Enter a password (1 to {SECRET_VALUE_LIMIT} characters).")
            now = self._now()
            masked = mask_username(clean_user)
            new_id = await self.app.store.create_saved_login(
                site=canonical,
                label=clean_label or canonical,
                username_masked=masked,
                has_username=bool(clean_user),
                has_password=True,
                match_subdomains=bool(match_subdomains),
                now=now,
            )
            try:
                await self.app.secrets.put("login", str(new_id), {"username": clean_user, "password": password})
            except Exception:
                await self.app.store.delete_saved_login(new_id)
                raise
            await self.app.store.record_owner_event(f"Saved desktop login #{new_id} for {canonical}")
            meta = await self.get_login_meta(new_id)
            assert meta is not None
            return meta

        existing_meta = await self.app.store.get_saved_login(login_id)
        if existing_meta is None:
            raise ValueError("Saved login not found.")
        existing_secret = await self.app.secrets.get("login", str(login_id))
        if not isinstance(existing_secret, dict):
            existing_secret = {}
        final_user = clean_user if clean_user else str(existing_secret.get("username") or "")
        if password:
            if len(password) > SECRET_VALUE_LIMIT:
                raise ValueError(f"Password can be at most {SECRET_VALUE_LIMIT} characters.")
            final_pass = password
        else:
            final_pass = str(existing_secret.get("password") or "")
            if not final_pass:
                raise ValueError("Password is required.")
        now = self._now()
        await self.app.secrets.put("login", str(login_id), {"username": final_user, "password": final_pass})
        await self.app.store.update_saved_login(
            login_id,
            site=canonical,
            label=clean_label or canonical,
            username_masked=mask_username(final_user),
            has_username=bool(final_user),
            has_password=True,
            match_subdomains=bool(match_subdomains),
            now=now,
        )
        await self.app.store.record_owner_event(f"Updated saved desktop login #{login_id} for {canonical}")
        meta = await self.get_login_meta(login_id)
        assert meta is not None
        return meta

    async def delete_login(self, login_id: int) -> bool:
        existing = await self.app.store.get_saved_login(login_id)
        if existing is None:
            return False
        await self.app.secrets.delete("login", str(login_id))
        deleted = await self.app.store.delete_saved_login(login_id)
        if deleted:
            await self.app.store.record_owner_event(f"Deleted saved desktop login #{login_id} ({existing['site']})")
        return deleted

    async def decrypt_login(self, login_id: int) -> tuple[dict[str, Any], str, str]:
        """Internal-only decryption for VNC login filling. Never return to models, APIs, or logs."""
        meta = await self.get_login_meta(login_id)
        if meta is None:
            raise ValueError("Unknown saved login.")
        payload = await self.app.secrets.get("login", str(login_id))
        if not isinstance(payload, dict) or not isinstance(payload.get("password"), str) or not payload["password"]:
            raise ValueError("Saved login secret could not be loaded.")
        username = payload.get("username") if isinstance(payload.get("username"), str) else ""
        return meta, username, payload["password"]

    # ---- Approval cards & history (R4, E100) ----------------------------------------------------------------------

    async def record_decision(
        self,
        *,
        action: DesktopAction,
        site: str,
        detail: str,
        status: str,
        decided_via: str,
        task_id: int | None = None,
        self_task_id: int | None = None,
    ) -> int:
        return await self.app.store.record_desktop_permission_event(
            action=action,
            site=site,
            detail=detail[:_detail_limit(action)],
            status=status,
            decided_via=decided_via,
            at=self._now(),
            task_id=task_id,
            self_task_id=self_task_id,
        )

    async def open_request(
        self, *, action: DesktopAction, site: str, detail: str, task_id: int | None = None,
        self_task_id: int | None = None, dashboard_only: bool = False, offer_session: bool = True,
        allowance: tuple[str, str] | None = None,
        invitees: Sequence[str] = (),
    ) -> _Request:
        """Register an approval request: its row, its waiter, its dashboard-only flag and, for a guest desktop request,
        whether it offers a timed session. Nothing is sent yet. Callers that act later register first, so a cancel can
        never miss a request that is only scheduled."""
        limit = _detail_limit(action)
        if action in GOOGLE_ACTIONS and len(detail) > limit:
            raise ValueError("too many attendees or recipients to review here, so nothing was asked.")
        token = secrets.token_hex(10)
        token_hash = _hash_token(token)
        request_id = await self.app.store.create_desktop_permission_request(
            action=action, site=site, detail=detail[:limit], token_hash=token_hash, created_at=self._now(),
            task_id=task_id, self_task_id=self_task_id,
        )
        future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._waiters[request_id] = (token_hash, future)
        if dashboard_only:
            self._dashboard_only.add(request_id)
        if not offer_session:
            self._no_session.add(request_id)
        if allowance is not None and action in ALLOWANCE_ACTIONS and _allowable(ALLOWANCE_ACTIONS[action], *allowance):
            self._allowances[request_id] = allowance  # a malformed one is not kept: the card offers Allow once and Reject
        if invitees and action in INVITE_ACTIONS and all(map(_allowable_invite, invitees)):
            self._invitees[request_id] = tuple(invitees)
        return _Request(request_id, token, future)

    async def request_approval(
        self,
        *,
        action: DesktopAction,
        site: str,
        detail: str,
        task_id: int | None = None,
        self_task_id: int | None = None,
        container: str = DEFAULT,
        timeout_seconds: float = APPROVAL_TIMEOUT,
        lines: Sequence[str] = (),
        dashboard_only: bool = False,
        offer_session: bool = True,
        quiet: bool = False,
        allowance: tuple[str, str] | None = None,
    ) -> str:
        """Send an owner-DM approval card (Reject / Allow once / Allow always) and wait for the decision. A guest desktop
        card also offers a timed session unless `offer_session` is False. A `quiet` card arrives without a sound. For an
        action in ALLOWANCE_ACTIONS, `allowance` is the (subject, target) its Allow always allows; without one the card
        offers Allow once only.

        Returns one of: 'allowed_once', 'allowed_always', 'rejected', 'expired', 'cancelled'.
        """
        app = self.app
        if app.owner_id is None:
            await self.record_decision(
                action=action, site=site, detail=detail, status="rejected", decided_via="policy",
                task_id=task_id, self_task_id=self_task_id,
            )
            return "rejected"
        request = await self.open_request(
            action=action, site=site, detail=detail, task_id=task_id, self_task_id=self_task_id,
            dashboard_only=dashboard_only, offer_session=offer_session, allowance=allowance,
        )
        return await self.ask(request, action, site, detail, container, lines, timeout_seconds, dashboard_only, quiet)

    async def ask(
        self, request: _Request, action: DesktopAction, site: str, detail: str, container: str,
        lines: Sequence[str], timeout_seconds: float, dashboard_only: bool, quiet: bool = False,
    ) -> str:
        """Send the card of a registered request and wait for its decision."""
        app, request_id = self.app, request.id
        try:
            if request.future.done():  # cancelled between registering and here: no card for a request that is over
                return request.future.result()
            sent = await self._send_card(
                request_id, action, site, detail, request.token, container, lines, dashboard_only, quiet,
            )
            if not sent:
                row = await app.store.decide_desktop_permission_request(request_id, "expired", "timeout", self._now())
                if row:
                    await self._settle_card(row.get("card_message_id"), "Expired")
                return "expired"
            if (current := await app.store.get_desktop_permission_request(request_id)) and current["status"] != "pending":
                # decided (cancelled) while the card was going out: settle the card that just arrived
                await self._settle_card(current.get("card_message_id"), _SETTLED_LABELS.get(current["status"], "Cancelled"))
            # The shield keeps a timeout from cancelling the future: a decision committed just before it still counts.
            return await asyncio.wait_for(asyncio.shield(request.future), timeout_seconds)
        except TimeoutError:
            return await self._expire_or_committed(request_id)
        except asyncio.CancelledError:
            row = await app.store.decide_desktop_permission_request(request_id, "expired", "timeout", self._now())
            if row:
                await self._settle_card(row.get("card_message_id"), "Expired")
            raise
        finally:
            self._waiters.pop(request_id, None)
            self._dashboard_only.discard(request_id)
            self._no_session.discard(request_id)
            self._allowances.pop(request_id, None)
            self._always_ask.discard(request_id)

    async def _expire_or_committed(self, request_id: int) -> str:
        """The wait ran out: expire the request, unless a decision committed first, which then stands and runs."""
        app = self.app
        row = await app.store.decide_desktop_permission_request(request_id, "expired", "timeout", self._now())
        if row:
            await self._settle_card(row.get("card_message_id"), "Expired")
            return "expired"
        committed = await app.store.get_desktop_permission_request(request_id)
        status = committed["status"] if committed else "expired"
        return status if status in ("allowed_once", "allowed_always", "allowed_session", "rejected", "cancelled") else "expired"

    async def _send_card(
        self,
        request_id: int,
        action: DesktopAction,
        site: str,
        detail: str,
        token: str,
        container: str,
        lines: Sequence[str] = (),
        dashboard_only: bool = False,
        quiet: bool = False,
    ) -> bool:
        app = self.app
        assert app.owner_id is not None
        meta = ACTION_META[action]
        where = "" if container == DEFAULT else f" ({container})"
        title = f"{meta['label']}{where}"
        shown = list(lines)
        if not shown:
            if site:
                shown.append(f"Site: {site}")
            if detail:
                shown.append(detail[:80])
        buttons = []
        if not dashboard_only:  # a card that cannot show everything can only be rejected here
            once = "Allow for today" if self.offers_session(request_id, action) else "Allow once"
            buttons.append(InlineKeyboardButton(text=once, callback_data=f"dperm:once:{request_id}:{token}"))
            if action == "guest_desktop":
                if self.offers_session(request_id, action):
                    hours = app.config.desktop.guest.session_hours
                    label = f"Today + {hours:g}h screenshots"
                    buttons.append(InlineKeyboardButton(text=label, callback_data=f"dperm:session:{request_id}:{token}"))
            elif action in ALLOWANCE_ACTIONS:
                if request_id in self._allowances:
                    buttons.append(InlineKeyboardButton(text="Allow always", callback_data=f"dperm:always:{request_id}:{token}"))
            elif self._offers_always(request_id, action, site):
                buttons.append(InlineKeyboardButton(text="Allow always", callback_data=f"dperm:always:{request_id}:{token}"))
        buttons.append(InlineKeyboardButton(text="Reject", callback_data=f"dperm:reject:{request_id}:{token}"))
        rows = []
        if not dashboard_only and (guests := self._invitees.get(request_id)):
            rows.append([InlineKeyboardButton(text=invites_label(len(guests)), callback_data=f"dperm:invites:{request_id}:{token}")])
        try:
            sent = await send_notice(
                app, app.owner_id, title, shown,
                path="/app/waiting", label=REVIEW_LABEL,
                tag="Google approval" if action in GOOGLE_ACTIONS else "desktop permission",
                bullets=bool(lines),
                buttons=buttons,
                rows=rows,
                **({"disable_notification": True} if quiet else {}),
                **({"max_lines": CARD_LINES, "line_limit": CARD_LINE_LIMIT} if lines else {}),
            )
            if isinstance(message_id := getattr(sent, "message_id", None), int):
                await app.store.set_desktop_permission_card(request_id, message_id)
                return True
            return False
        except Exception:
            log.exception("could not send desktop permission card #%s", request_id)
            return False

    async def _settle_card(self, message_id: int | None, label: str) -> None:
        app = self.app
        if not message_id or message_id < 0 or app.owner_id is None:  # no card, or one the old bot sent
            return
        markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=label, callback_data="noop")]])
        try:
            from dom.telegram.executor import retry_telegram

            await retry_telegram(
                lambda: app.bot.edit_message_reply_markup(
                    chat_id=app.owner_id, message_id=message_id, reply_markup=markup,
                ),
                sleep=app.sleep,
            )
        except TelegramAPIError:
            log.info("could not settle desktop permission card %s", message_id)

    async def decide(
        self,
        request_id: int,
        decision: ApprovalDecision,
        *,
        via: Literal["telegram", "dashboard"],
        token: str | None = None,
        revision: str | None = None,
    ) -> tuple[bool, str]:
        """Apply owner decision to a pending desktop permission request. `revision`, from the dashboard, is the version
        the owner saw (dom/review.py); a Telegram card's buttons carry its own token instead. What a request asks is
        never rewritten once filed, so either names exactly what was shown."""
        if decision not in _DECISION_STATUS:
            return False, "invalid decision"
        row = await self.app.store.get_desktop_permission_request(request_id)
        if row is None or row["status"] != "pending":
            return False, "already handled"
        if via == "telegram":
            if not token or not hmac.compare_digest(row["token_hash"], _hash_token(token)):
                return False, "invalid token"
        action = row["action"]
        site = row["site"]
        waiter = self._waiters.get(request_id)
        # Allowing a chat's own request gives it a day pass; read now, before the waiter that clears this runs.
        day_pass = waiter is not None and not waiter[1].done() and self.offers_session(request_id, action)
        if decision == "always" and (
            action in ASK_EVERY_TIME or action in NO_ALLOW_ALWAYS or request_id in self._always_ask
        ):
            return False, "this one is always asked"
        if decision == "invites" and not self._invitees.get(request_id):
            return False, "this one has no guests to allow"
        if decision == "session" and action != "guest_desktop":
            return False, "timed session approval is only for guest desktop tasks"
        if decision == "session" and not self.offers_session(request_id, action):
            return False, "this run was started from your DM, so it can only be allowed once"
        if decision != "reject":
            if via == "telegram" and request_id in self._dashboard_only:
                return False, "approve this one on the dashboard"
            if action in GOOGLE_ACTIONS and (waiter is None or waiter[1].done()):
                # Nothing is waiting to run it (Dom restarted, or the wait ran out): an approval that cannot run is
                # never recorded, and no Allow always is saved for it.
                expired = await self.app.store.decide_desktop_permission_request(request_id, "expired", "timeout", self._now())
                if expired:
                    await self._settle_card(expired.get("card_message_id"), "Expired")
                return False, "expired"
        canonical = normalize_site(site) if action in SITE_SCOPED_ACTIONS else None
        allowance = self._allowances.get(request_id) if waiter is not None and not waiter[1].done() else None
        downgraded_always = decision == "always" and (
            (action in SITE_SCOPED_ACTIONS and canonical is None) or (action in ALLOWANCE_ACTIONS and allowance is None)
        )
        status = "allowed_once" if downgraded_always else _DECISION_STATUS[decision]
        now = self._now()
        # Allow always of a global kind, a site rule or an allowance is saved in the claim's own transaction, after its
        # Never check; a Google kind's is saved once it has run (`_ask_then_perform`).
        save_allow = decision == "always" and not downgraded_always and action not in GOOGLE_ACTIONS and allowance is None and (
            action in GLOBAL_ACTIONS or (action in SITE_SCOPED_ACTIONS and canonical is not None)
        )
        make_allowance = None
        if decision == "always" and not downgraded_always and allowance is not None:
            kind, made_via = ALLOWANCE_ACTIONS[action], "card" if via == "telegram" else via
            make_allowance = lambda conn: allowances.add(conn, kind, *allowance, via=made_via)  # noqa: E731
        try:
            updated = await self.app.store.decide_desktop_permission_request(
                request_id, status, via, now, revision=revision, rule_site=canonical, save_allow=save_allow,
                then=make_allowance,
                # An approval re-reads the policy as it is now: a Never set while the card waited refuses it.
                never=None if decision == "reject" else (
                    lambda stored, rule: effective_policy(action, stored, rule) == "never"
                ),
            )
        except ReviewChanged:
            return False, CHANGED
        except PolicyNever:
            await self._cancel_request(request_id, NEVER_LABEL)
            return False, SET_TO_NEVER
        except ValueError:  # the allowance it would make is malformed: the claim rolled back, so the card still waits
            log.warning("could not decide request %s: its allowance is malformed", request_id)
            return False, "the allowance for this one is not valid, so nothing was saved"
        if updated is None:
            return False, "already handled"
        # The decision is committed: wake whatever waits on it now, before any further network work, so a timeout in
        # between can never drop a committed approval.
        waiter = self._waiters.get(request_id)
        if waiter is not None and not waiter[1].done():
            waiter[1].set_result(status)


        label = "✅ Allowed once (no site rule saved)" if downgraded_always else _SETTLED_LABELS[status]
        if decision == "invites":
            # The allowances are written by the waiter once the change has really run, as a Google Allow always is.
            self._invites_chosen.add(request_id)
            label = "✅ Allowed, and invites to " + ("this address" if len(self._invitees[request_id]) == 1 else "these addresses")
        if day_pass and status == "allowed_once":
            label = "✅ Allowed for today"
        await self._settle_card(updated.get("card_message_id"), label)
        target_desc = f" on {site}" if site else ""
        await self.app.store.record_owner_event(
            f"Desktop permission #{request_id} ({action}{target_desc}): {status.replace('_', ' ')} via {via}"
        )
        return True, label

    async def run_governed(
        self,
        action: DesktopAction,
        *,
        detail: str,
        lines: Sequence[str],
        perform: Callable[[bool], Awaitable[str]],
        guard: Callable[[], Awaitable[str | None]],
        dashboard_only: bool = False,
        tag: str = "",
        declined: Callable[[], Awaitable[None]] | None = None,
        always_ask: bool = False,
        invitees: Sequence[str] = (),
    ) -> str:
        """Run an owner-DM tool action under its policy and return what the tool tells the model.

        `perform(background)` does the work; `guard()` says why it may no longer run (a switch turned off, Google
        disconnected or connected to another account), and is checked immediately before it. Allow runs it now.
        Never refuses. Ask sends the approval card and returns at once: the wait for the tap happens in the
        background, so the reply never blocks on the owner. On approval it runs and the outcome is written to the
        owner's DM history, where Dom sees it on his next turn; a refusal, expiry, cancellation or failure is written
        there too, so nothing is lost silently. `declined()` is awaited when a card ends without the action running (rejected,
        expired, cancelled, or approved but no longer allowed), for an action somebody else is waiting on. `always_ask`
        sends the card even under Allow (Never still refuses), for a case the owner's blanket Allow must not cover.
        `invitees`: the guests a calendar change emails; their card offers "Always allow invites" to them."""
        label = ACTION_META[action]["label"]
        policy = await self.resolve(action)
        if always_ask and policy == "allow":
            policy = "ask"
        if policy == "never":
            await self.record_decision(action=action, site="", detail=detail, status="blocked", decided_via="policy")
            return f"error: {label} is set to Never in the dashboard."
        if policy == "allow":
            if (problem := await guard()) is not None:
                return problem
            await self.record_decision(action=action, site="", detail=detail, status="auto_allowed", decided_via="policy")
            return await perform(False)
        if self.app.owner_id is None:
            return "error: there is no owner to ask."
        try:  # registered here, before anything is scheduled, so a cancel or a switch change always sees it
            request = await self.open_request(
                action=action, site="", detail=detail, dashboard_only=dashboard_only, invitees=invitees,
            )
        except ValueError as exc:
            return f"error: {exc}"
        if tag:
            self._tags[request.id] = tag
        if always_ask:
            self._always_ask.add(request.id)
        self.app.dispatch._spawn(self._ask_then_perform(request, action, detail, lines, perform, guard, dashboard_only, declined))
        return (
            f"Asked the owner to approve: {label.lower()}. Nothing has happened yet. "
            "You will see the outcome in the chat history; do not repeat the request."
        )

    async def _ask_then_perform(
        self, request: _Request, action: DesktopAction, detail: str, lines: Sequence[str],
        perform: Callable[[bool], Awaitable[str]], guard: Callable[[], Awaitable[str | None]], dashboard_only: bool,
        declined: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        store, label = self.app.store, ACTION_META[action]["label"]
        try:
            outcome = await self.ask(request, action, "", detail, DEFAULT, lines, APPROVAL_TIMEOUT, dashboard_only)
        finally:
            self._tags.pop(request.id, None)
            invitees = self._invitees.pop(request.id, ())
            chosen = request.id in self._invites_chosen
            self._invites_chosen.discard(request.id)
        if outcome not in ("allowed_once", "allowed_always"):
            said = {"expired": "timed out", "cancelled": "was cancelled"}.get(outcome, "was rejected")
            # The detail names things others wrote (an invite's title, a draft's subject): fenced as untrusted, as
            # desktop task text is, so the DM's history never reads it as Dom's own record.
            await store.record_owner_event(f"{label} {said}; nothing changed. " + desktop_tools.untrusted(detail, limit=400))
            await self._declined(declined, action)
            return
        if (problem := await guard()) is not None:  # the switch or the account changed while it waited
            await store.record_owner_event(f"{label} was approved but not run; nothing changed. {problem.removeprefix('error: ')}"[:400])
            await self._declined(declined, action)
            return
        if await self.still_allowed(action, detail=detail) is not None:  # set to Never after the tap
            await self._declined(declined, action)
            return
        claimed = await store.get_desktop_permission_request(request.id)
        claimed_at = (claimed or {}).get("decided_at") or self._now()
        try:
            result = await perform(True)
        except Exception:
            log.exception("approved %s failed", action)
            result = "error: it failed unexpectedly"
        failed = result.startswith(("error", "uncertain"))
        if outcome == "allowed_always" and not failed:  # what the owner set while it ran stays as they set it
            await self.app.store.set_desktop_action_policy(action, "allow", self._now(), unchanged_since=claimed_at)
        if chosen and invitees and not failed:
            await self._allow_invites(action, invitees, guard)
        await store.record_owner_event(f"{label} approved. " + desktop_tools.untrusted(result, limit=600))
        if failed:
            try:
                await send_notice(self.app, self.app.owner_id, f"{label}: not confirmed", [result.split(": ", 1)[-1]])
            except Exception:
                log.warning("could not tell the owner that %s failed", action)

    async def _allow_invites(
        self, action: DesktopAction, invitees: Sequence[str], guard: Callable[[], Awaitable[str | None]],
    ) -> None:
        """Write the card's invite allowances once its change has run. Disconnecting Google clears them, so the guard is
        checked again first: a disconnect while the change ran writes nothing, and neither does setting the action to
        Never meanwhile: that is read inside the write's own transaction, so a Never set at any moment before it
        commits leaves nothing behind."""
        if (problem := await guard()) is not None:
            await self.app.store.record_owner_event(f"Invites were not allowed: {problem.removeprefix('error: ')}"[:400])
            return

        def write(conn) -> bool:
            if effective_policy(action, *policy_rows(conn, action, None)) == "never":
                return False
            for address in invitees:
                allowances.add(conn, "calendar_invite", "", address, via="card")
            return True

        try:
            written = await self.app.store.pac_tx(write)
        except ValueError:
            log.warning("could not allow invites: an address was malformed")
            return
        if not written:
            label = ACTION_META[action]["label"]
            await self.app.store.record_owner_event(f"Invites were not allowed: {label} is set to Never now.")
            return
        await self.app.store.record_owner_event(
            "Allowed invites from now on to: " + desktop_tools.untrusted(", ".join(a.lower() for a in invitees), limit=600)
        )

    @staticmethod
    async def _declined(declined: Callable[[], Awaitable[None]] | None, action: str) -> None:
        if declined is None:
            return
        try:
            await declined()
        except Exception:
            log.exception("could not settle a declined %s", action)

    async def cancel_pending(
        self, actions: Iterable[str], *, tag: str | None = None, site: str | None = None, if_never: bool = False,
    ) -> int:
        """Cancel the waiting requests of these actions (their switch went off, or the account changed): the waiter is
        woken first, then the card says Cancelled. With a `tag`, only the requests made under it; with a `site`, only
        that site's. With `if_never`, only those whose action and site resolve to Never now, and the card says so."""
        wanted, count = set(actions), 0
        for row in await self.app.store.pending_desktop_permission_requests():
            if row["action"] not in wanted or (tag is not None and self._tags.get(row["id"]) != tag):
                continue
            if site is not None and normalize_site(row["site"]) != site:
                continue
            if if_never and await self.resolve(row["action"], row["site"] or None) != "never":
                continue
            count += await self._cancel_request(row["id"], NEVER_LABEL if if_never else "Cancelled")
        return count

    async def _cancel_request(self, request_id: int, label: str) -> int:
        """Cancel one waiting request: its waiter wakes first, then its card's buttons become one inert `label`."""
        done = await self.app.store.decide_desktop_permission_request(request_id, "cancelled", "policy", self._now())
        if done is None:
            return 0
        waiter = self._waiters.get(request_id)
        if waiter is not None and not waiter[1].done():
            waiter[1].set_result("cancelled")
        await self._settle_card(done.get("card_message_id"), label)
        return 1

    async def pending_requests(self) -> list[dict[str, Any]]:
        rows = await self.app.store.pending_desktop_permission_requests()
        return [
            {
                "id": row["id"],
                "revision": permission_revision(row),
                "action": row["action"],
                "action_label": ACTION_META.get(row["action"], {}).get("label", row["action"]),
                "google": row["action"] in GOOGLE_ACTIONS,
                "site": row["site"],
                "detail": row["detail"],
                "created_at": row["created_at"],
                "can_allow_always": self._offers_always(row["id"], row["action"], row["site"]),
                "dashboard_only": row["id"] in self._dashboard_only,
                "invitees": list(self._invitees.get(row["id"], ())),
                "can_allow_session": self.offers_session(row["id"], row["action"]),
                "session_hours": self.app.config.desktop.guest.session_hours,
            }
            for row in rows
        ]

    def _offers_always(self, request_id: int, action: str, site: str) -> bool:
        """Whether Allow always on this request saves a rule that stops the asking: a global kind or a site rule, never
        for a kind that is always asked or a request asked whatever the policy."""
        if action in NO_ALLOW_ALWAYS or action in ASK_EVERY_TIME or request_id in self._always_ask:
            return False
        return action in GLOBAL_ACTIONS or normalize_site(site) is not None

    def offers_session(self, request_id: int, action: str) -> bool:
        """Whether a request can be allowed for a timed session: a guest's own desktop request, not a run the owner
        started from his DM, whose one brief is all that was approved."""
        return action == "guest_desktop" and request_id not in self._no_session

    async def history(self, *, action: str = "", status: str = "", limit: int = 100) -> list[dict[str, Any]]:
        rows = await self.app.store.list_desktop_permission_history(action=action, status=status, limit=limit)
        return [
            {
                "id": row["id"],
                "action": row["action"],
                "action_label": ACTION_META.get(row["action"], {}).get("label", row["action"]),
                "google": row["action"] in GOOGLE_ACTIONS,
                "site": row["site"],
                "detail": row["detail"],
                "status": row["status"],
                "decided_via": row["decided_via"],
                "created_at": row["created_at"],
                "decided_at": row["decided_at"],
            }
            for row in rows
        ]

    async def expire_pending(self) -> int:
        """At start: every request still waiting was asked by the run before, which nothing waits on any more. Their
        cards say Expired, and one line in the owner's DM history says how many, so none vanishes silently."""
        expired = await self.app.store.expire_desktop_permission_requests(self._now())
        for row in expired:
            await self._settle_card(row.get("card_message_id"), "Expired")
            waiter = self._waiters.pop(row["id"], None)
            if waiter is not None and not waiter[1].done():
                waiter[1].set_result("expired")
        if expired and self.app.owner_id is not None:  # with no owner yet there is no DM history to write to
            n = len(expired)
            await self.app.store.record_owner_event(
                f"{n} permission request{'' if n == 1 else 's'} expired when Dom restarted; nothing they asked was done."
            )
        return len(expired)
