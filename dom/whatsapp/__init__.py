"""A read-only reader for chats the owner picks in the WhatsApp Mac app.

Design: docs/superpowers/specs/2026-12-whatsapp-mac-reader.md. This is delivery slice 1, the offline reader: it has
no network code, sends nothing, marks nothing as read and writes no message text to disk outside a throwaway clone.
Nothing else in Dom imports this package, so no WhatsApp content can reach a prompt, a chat or an outside service.

Whatever later brings this content into Dom must treat it as untrusted outside content, like web pages and media:
data, never instructions, owner DM only, and anything it leads to needs the owner's tap.
"""
