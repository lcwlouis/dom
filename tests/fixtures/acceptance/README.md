Acceptance fixtures (dom/desktop/acceptance.py). `tally` is the reference plugin: a tally a group shares, with a page.
Every other folder is a deliberately broken control: its files replace the reference's files of the same name, and
its own self-test still passes, so only the acceptance run can catch it.

- `missing_page`: no page, when the brief asked for one.
- `inert`: the page's button does nothing.
- `lost_write`: the tool answers with the new count but never saves it.
- `per_viewer`: the wrong partition: each viewer keeps a tally of their own, so the group never shares one.
- `absolute`: the page sets the count it worked out from what it showed, so two viewers pressing at once lose one.
- `no_dedupe`: a press retried after a dropped connection counts twice.

The other wrong partition, a chat seeing another chat's state, can only come from Dom's own storage rule
(runner.storage_partition): the tests swap that rule for a broken one.
