- **Network plugins are tried live before approval.** A plugin build may name up to three public HTTPS sample pages.
  Before the build's internet is cut, Dom fetches each one once from the build's container, without your browser's
  logins or cookies, and skips any your site rules don't allow. The plugin's tests run against those saved pages, and
  the receipt says the network was not tried. After you read the code, **Try it live** runs the plugin's self-test
  once with the network on, at most three times per version, and the card shows the result. Approve waits for a
  check that passes, and **Ask Dom to fix** sends a failed check back to Dom as an update build.
