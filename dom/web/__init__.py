"""Dom's owner dashboard."""

from pathlib import Path

# The Svelte app's built page (web/ -> `npm run build`). Release tags carry the build; a checkout of main does not.
APP_INDEX = Path(__file__).with_name("static") / "app" / "index.html"
NOT_BUILT = "The dashboard is not built. Run `npm ci && npm run build` in web/, or install from a release tag."
