# Write your first plugin

Try the [units example](examples/units/) to see a Telegram command, a tool and a dashboard panel in one plugin.
You need Dom running on Linux with Bubblewrap and unprivileged user namespaces, or, on a host without
Bubblewrap such as a Mac, Docker. A plugin that uses the network runs in a Docker container on every host, the Pi
included: it also needs Docker, the plugin network and its firewall (`dom desktop-setup`; [Docker Desktop on a
Mac](../guides/desktop.md#docker-desktop-on-a-mac)) and a `[desktop] lan_probes` target that answers. On the Pi,
pull the plugin image yourself first: [Network plugins on the Pi](../guides/desktop.md#network-plugins-on-the-pi).
Use `dom doctor <home>` to see which plugin runner Dom uses and to verify the sandbox before installing a plugin.

1. From your Dom checkout, copy the example into the home you use to run Dom. If your home is elsewhere,
   replace `~/dom-home` in both commands.

   ```sh
   mkdir -p ~/dom-home/plugins
   cp -R docs/plugins/examples/units ~/dom-home/plugins/
   ```

2. Open **Settings → Plugins** and review the staged files and trial result. The example's trial checks the dashboard panel in an offline sandbox with disposable storage.
3. Approve the exact version from the dashboard or the card in your DM. Send `/km 5` in your DM to try the
   command, or open the plugin's panel on the dashboard.
4. Any edit to the files creates a version that needs review. Use **Settings → Plugins** or `/plugins` to
   retire or delete the plugin.

## Ask Dom to build one

Instead of writing a plugin yourself, ask Dom in your DM ("make me a plugin that shows the next bus"). With builds on,
he builds it as a project of its own, `projects/owner/plugin-<name>`, with tests, in a container with no internet.
The build is done only when its tests and an offline trial in the plugin sandbox pass, and only then does the plugin's
card come to you, with the build, its receipt and its tests on the review page. A plugin that reads the web is tested
against up to three sample pages fetched before the build's internet is cut; after you read the code, **Try it live**
runs its self-test once with the network on, and Approve waits for a check that passes. To change a plugin, ask
again: that is another build, and rejecting the update brings the approved version back. A plugin you installed by
hand (or one made before plugin projects) gets its project the first time you ask for a change, starting from a copy
of its installed files. See
[Plugin builds](../guides/desktop.md#builds-on-doms-projects).

When you keep asking for something he can't do, Dom may offer to build a plugin for it, at most once a week
([Dom's own life](../guides/doms-own-life.md#things-he-noticed)).

Review code and declared permissions before approving any plugin. The [plugin reference](reference.md) covers the
manifest, trial runs, limits and network access, a plugin's own page ([Pages](reference.md#pages)), and how a
plugin uses one of your saved secrets by name ([Saved secrets](reference.md#saved-secrets)).
