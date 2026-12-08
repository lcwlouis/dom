- **The dashboard is built at release time.** Each release tag now carries the built dashboard in one commit of its
  own, and `main` holds only its sources, so `/update` works as before. Install from a release tag (the quick start
  shows how). A checkout of `main` shows "Dashboard not built" at `/app` until you run `npm run build` in `web/`, and
  `dom doctor` and `dom run` say so. `dom deploy` refuses a tag without the build before it stops Dom.
