# Changelog fragments

Every pull request that changes what Dom does for its owner adds **one new file** here, and never edits
`CHANGELOG.md`. Two pull requests then never touch the same file, so merging one does not make the others
conflict.

## Add a fragment

- Name it after your branch or a short slug of the change: `changelog.d/desktop-limits.md`. Use lowercase
  letters, digits and hyphens, and end it in `.md`. Pick a name no other open pull request is likely to use.
- Put the entry in it as a bullet, in the same plain style as `CHANGELOG.md`: a bold lead, then plain
  sentences that say what changes for the owner.

  ```md
  - **Longer desktop tasks.** Your tasks now get 50 steps (was 30) and 20 minutes (was a fixed 10).
  ```

- One bullet per change. A pull request with several unrelated changes may put several bullets in its one
  file, one per line. Indent a continuation line by two spaces.
- No heading, no version and no date in the file. Mention a migration or a manual step in the bullet itself.
- A change the owner will never notice (tests, refactors, CI) needs no fragment.
- Edit your own fragment in place when review changes the behaviour. Do not add a second one.

## Release

The release step joins the fragments, in file-name order, under a new `## [X.Y.Z] - date` heading at the top
of `CHANGELOG.md`, and deletes them. This README stays.

```sh
uv run python scripts/changelog.py release X.Y.Z
```

See [Cut a release](../CONTRIBUTING.md#cut-a-release).
