(function () {
  const mode = document.body.dataset.mode || "correct";
  let rows = [];
  window.__navReady = false;
  let pending = Promise.resolve();
  window.__navIdle = () => pending;

  let currentPage = 1;
  let clicks = 0;
  let domRevision = 0;

  const statusEl = document.getElementById("page-status");
  const listEl = document.getElementById("invoice-list");
  const prevBtn = document.getElementById("prev-btn");
  const nextBtn = document.getElementById("next-btn");

  async function render() {
    const response = await fetch("/api/invoices/" + currentPage);
    rows = await response.json();
    domRevision += 1;
    if (mode === "stale_index" && domRevision === 2) prevBtn.before(nextBtn);
    statusEl.textContent = "Page " + currentPage + " of 4";
    statusEl.dataset.page = String(currentPage);
    listEl.innerHTML = "";
    for (const row of rows) {
      const li = document.createElement("li");
      li.textContent = row.id + " | " + row.vendor + " | " + row.amount + " | " + row.status;
      listEl.appendChild(li);
    }
  }

  prevBtn.addEventListener("click", function () {
    clicks += 1;
    if (currentPage > 1) {
      currentPage -= 1;
    }
    pending = render();
  });

  nextBtn.addEventListener("click", function () {
    clicks += 1;
    if (mode === "looping_next") {
      currentPage = currentPage >= 3 ? 1 : currentPage + 1;
    } else {
      currentPage = Math.min(4, currentPage + 1);
    }
    pending = render();
  });

  window.__navOracle = function () {
    const target = rows.find(function (r) { return r.id === "INV-4011"; }) || null;
    return {
      mode: mode,
      page: currentPage,
      clicks: clicks,
      dom_revision: domRevision,
      rows: rows.map(function (r) { return r.id; }),
      target_present: Boolean(target),
      target_row: target,
    };
  };

  pending = render().then(() => { window.__navReady = true; });
})();
