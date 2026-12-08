"""Notices shared with the Services settings cards."""

from dom.onboarding.engine import Notice

ZDR_RECOMMENDATION = (
    "Zero data retention is recommended for every cloud model that sees your chats. Dom asks OpenRouter for it on "
    "chat routes by itself; for any other provider, check its own data terms."
)
ZDR_NOTICE = Notice("models.zdr", ZDR_RECOMMENDATION)
STUDIO_NOTE_TAILSCALE = (
    "A studio on a rented cloud GPU or another network is best reached over Tailscale: join the GPU and Dom's host to "
    "one tailnet and use the GPU's MagicDNS name or Tailscale address as the address. Never open the studio's port to "
    "the internet. The bearer token is still required."
)

TAILSCALE = Notice("studio.tailscale", STUDIO_NOTE_TAILSCALE)
