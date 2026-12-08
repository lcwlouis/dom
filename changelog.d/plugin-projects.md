- **Dom can build a plugin.** A build can now make a plugin in its own project, `projects/owner/plugin-<name>`, with
  the plugin in `plugin/` and its tests in `tests/`. Dom fixes the commands, so you never state them. The tests call
  the plugin through Dom's `domtest` helper, the way the sandbox does. A new receipt check, `plugin`, loads the
  commit's `plugin/` folder with the usual plugin rules and runs its self-test offline in the plugin sandbox
  (Bubblewrap, or the container runner on a Mac). The receipt names the plugin's hash, what it offers and which runner
  ran it. A plugin build is done only when its tests and this check pass. No plugin card comes from a build yet.
