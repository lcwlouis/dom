- **Network plugins are tried live before approval.** A plugin build may name up to three public HTTPS sample pages.
  Dom's browser saves each one before the build's internet is cut, and the plugin's tests run against those saved
  pages. The receipt says the network was not tried. After you read the code, **Try it live** runs the plugin's
  self-test once with the network on, at most three times per version. Approve waits for a check that passes, and
  **Ask Dom to fix** sends a failed check back to Dom as an update build.
