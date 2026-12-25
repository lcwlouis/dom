Acceptance fixtures (dom/desktop/acceptance.py). `tally` is the reference plugin: a tally a group shares, with a page
showing "Count: N" and the buttons "Add one" (+1) and "Take one" (-1), as the owner's page spec in
tests/test_plugin_acceptance.py asks. The controls below have no folders: each is the reference with the text
replacements in `CONTROL_EDITS` in that test file. Each is deliberately broken (except `read_back`) while its own
self-test still passes, so only acceptance can catch it. `records` and `expenses` are separate plugins.

- `missing_page`: no page, when the request asked for one.
- `no_storage`: storage = false, stub tools and a dead button: a valid manifest that keeps no state, when the request
  needs a shared tally (the manifest must not decide what is required).
- `inert`: "Add one" does nothing.
- `local_only`: "Add one" changes only the number on screen, never the stored state.
- `lost_write`: the tool answers with the new count but never saves it.
- `wrong_way`: "Add one" takes one away.
- `minus_adds`: "Take one" adds one.
- `double_display`: the page shows twice the count, and "Take one" does nothing.
- `per_viewer`: the wrong partition: each viewer keeps a tally of their own, so the group never shares one.
- `absolute`: the page sets the count it worked out from what it showed, so two viewers pressing at once lose one.
- `no_dedupe`: a press retried after a dropped connection counts twice.
- `no_dedupe_read_first`: the same, with a read before each change (so the first call of a press is not the write).
- `hidden_take`: "Take one" is in the page but `hidden`, so no one could press it.
- `retry_read_only`: `no_dedupe`, but a retried press only reads the count and shows nothing: the stored count is right,
  while the tab still shows the old count and "Not saved".
- `read_back` (passes): `no_dedupe`, but a retried press reads the stored count back and shows it, a legitimate way to
  recover from a dropped answer.

A spec that names a button the page doesn't have ("Add five") is tested against the reference with a wider spec.

The other wrong partition, a chat seeing another chat's state, can only come from Dom's own storage rule
(runner.storage_partition): the tests swap that rule for a broken one.
