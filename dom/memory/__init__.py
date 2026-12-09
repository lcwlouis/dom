"""Layered memory (docs/superpowers/specs/2026-12-08-memory-redesign.md).

Facts live in SQLite with an id, a page, who said it, where, and a history: `db` holds the rows, `engine` is the one
commit path (change units, Undo, Forget), `visibility` decides who may see a fact. Dom's own life (SOUL, WORLD,
INTERESTS, journals) stays in Markdown, and his feelings about people stay in `dom_reflections`, never as facts.
"""
