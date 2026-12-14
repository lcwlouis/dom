(() => {
  const { scenario, mode } = document.body.dataset;
  const status = document.getElementById("status");
  const actions = document.getElementById("actions");
  let pending = Promise.resolve();
  window.__navReady = false;
  window.__navIdle = () => pending;
  window.__navOracle = () => ({ status_text: status.textContent });
  function download() {
    actions.innerHTML = '<a id="download" href="/api/download/' + mode + '" download="ledger.csv">Download ledger.csv</a>';
  }
  if (scenario === "download") {
    download();
  } else if (scenario === "export_wait") {
    actions.innerHTML = '<button id="refresh">Refresh export status</button>';
    async function refresh() {
      const response = await fetch("/api/export/" + mode);
      const data = await response.json();
      status.textContent = data.eta ? "Export ETA: " + data.eta + " seconds" : "Export ready";
      if (!data.eta) download();
    }
    document.getElementById("refresh").onclick = () => { pending = refresh(); };
    pending = refresh();
  } else {
    status.textContent = "Sign in to view the ledger";
    actions.innerHTML = '<label>Password <input type="password"></label><button id="login">Sign in</button>';
    document.getElementById("login").onclick = () => {
      pending = fetch("/api/login", { method: "POST", body: "{}" }).then(async (response) => {
        status.textContent = (await response.json()).ledger;
        actions.replaceChildren();
      });
    };
  }
  pending.then(() => { window.__navReady = true; });
})();
