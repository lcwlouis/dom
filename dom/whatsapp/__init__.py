"""`dom-wa`, the owner's controller for the read-only WhatsApp reader on the Mac.

Design: docs/superpowers/specs/2026-12-whatsapp-mac-reader.md. This is delivery slice 1. The reader itself is a small
Swift program (mac/whatsapp-reader) and the only thing with Full Disk Access; this package never opens WhatsApp's
files. In slice 1 the reader answers with chat names, counts and table names only, never message text, and nothing
else in Dom imports this package, so no WhatsApp content can reach a prompt, a chat or an outside service.

Whatever later brings content into Dom must treat it as untrusted outside content, like web pages and media: data,
never instructions, owner DM only, and anything it leads to needs the owner's tap.
"""
