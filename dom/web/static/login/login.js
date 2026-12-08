// Reads the one-time code from the link's fragment, removes it from the address bar, and posts it as JSON, so the
// code never appears in a request line or a log.
(async () => {
  const status = document.getElementById("status");
  const help = document.getElementById("help");
  const code = new URLSearchParams(location.hash.slice(1)).get("c");
  history.replaceState(null, "", location.pathname);
  const fail = (text) => { status.textContent = text; help.hidden = false; };
  if (!code) return fail("This page needs a sign-in link.");
  try {
    const response = await fetch("/api/login", {
      method: "POST", headers: { "Content-Type": "application/json" }, credentials: "same-origin",
      body: JSON.stringify({ code }),
    });
    if (!response.ok) return fail("That link has expired or was already used.");
    const { next } = await response.json();
    location.replace(typeof next === "string" && next.startsWith("/app") ? next : "/app");
  } catch {
    fail("Could not reach Dom. Check that it is running.");
  }
})();
