# Less text on the dashboard (proposal, Dec 2026)

Not built. Walked every page at 390px and desktop on Dev (read-only). Screenshots here use the preview's made-up data, not Dev.

Rules used: non-critical always-on text → glyph (tap or hover for words); warnings once at setup, not every visit; Muse-like structure, Dom's own voice kept.

## How wordy is it now (phone)

| Page | Words on page | Words on first screen | Height |
|---|---|---|---|
| Memory | 1,053 | 175 | |
| Reminders | 633 | 70 | 7,300px |
| Settings | 661 | 62 | 5,400px |
| Today | 421 | 88 | |
| Tasks | 419 | 218 | |
| Context | 336 | | |
| Setup | 305 | 83 | |
| Between chats | 240 | 164 | |
| Waiting | 127 | | |

## Ranked by clutter removed

1. **For you: one-line cards.** Title only. Tap opens the body and *Let's do it / Not now*. Kind ("Coming up") and source ("From Dom's notes") become glyphs. Latest night first, older nights folded under "N older ideas".
2. **Reminders: actions behind ⋯.** Cancel/Delete per row → one ⋯ menu. Checkboxes and the bulk bar (Select all, Cancel, Reinstate, Delete) show only after tapping *Select*. Done and Cancelled become tabs with counts. About 7,300px → one screen.
3. **Settings → Models: one line per job.** Name, model, status dot. Host, Local/Cloud, fallbacks with Test/Move up, and the "tries its fallbacks in order…" paragraph open on tap. Drop the "06 JOBS / ROUTING" kicker.
4. **Memory: explanations → ⓘ.** Paragraphs at the top of Library/Inbox/Dom's notes go behind ⓘ. Hide the default "You · Only your DM" meta (show it only when it isn't the default). Fold unnamed pages and the long page list.
5. **Setup: done rows are one line.** ✓ + title. Only rows that need you stay open with their words and *What this means*.
6. **Tasks: one filter glyph.** The 9 filter chips → one filter button. Outcomes one line, full text on tap. The network-guard warning shows once at setup and as a ⚠ glyph on a held task, not as a banner every visit.
7. **Between chats: settings sentence → chips.** The sentence about what Dom may carry becomes three small chips. "Why" text → glyph.
8. **Today chrome.** Drop the "01 /" section kickers. The vibe card becomes a header chip when no preset is on. Presence stays one line. Hide Recent replies on phone (it's in Chats).
9. **Merge Spend and Usage** into one page with one total at the top.
10. **One "need you" count.** Today says "2 things need you" while Memory's Inbox says "15 need you". Show one number from one source.
11. **Chats:** chat descriptions and the vibe block behind tap.
12. **Jobs:** hide $0.00 cost, status as a glyph not a word.

## Before → after

### Today → For you
Before: each card is chip + title + body + source line + two buttons.

![For you before](less-text-2026-12/before-for-you.png)

After: titles only, one card open at a time, older ideas folded.

![For you after](less-text-2026-12/after-for-you.png)

### Reminders
Before: always-on bulk toolbar, checkbox and two buttons on every row, Done/Cancelled lists below.

![Reminders before](less-text-2026-12/before-reminders.png)

After: rows are title + date + ⋯. *Select* turns on checkboxes and the bulk bar.

![Reminders after](less-text-2026-12/after-reminders.png)

### Settings → Models
Before: one tall card per job (about 480px each) with fallbacks, hosts and an explanation.

![Settings before](less-text-2026-12/before-settings.png)

After: six jobs fit one screen. Detail opens on tap.

![Settings after](less-text-2026-12/after-settings.png)

## Not changed by this
- Dom's own words (card titles, presence line, replies) stay as he writes them.
- Warnings that need action now (restart to apply, a failing job) stay visible, as one line.
