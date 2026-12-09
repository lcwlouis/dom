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

You can also ask Dom to draft a plugin in your DM. Review code and declared permissions before approving it.
The [plugin reference](reference.md) covers the manifest, trial runs, limits and network access.
