(function () {
  const mode = document.body.dataset.mode || "correct";
  const pages = {
    1: [
      { id: "INV-4001", vendor: "Alder Paper Co.", amount: "$320.00", status: "Paid" },
      { id: "INV-4002", vendor: "Bramble Freight Ltd.", amount: "$415.00", status: "Paid" },
      { id: "INV-4003", vendor: "Cinder Tools Inc.", amount: "$210.00", status: "Paid" },
    ],
    2: [
      { id: "INV-4004", vendor: "Dusk Textiles", amount: "$890.00", status: "Paid" },
      { id: "INV-4005", vendor: "Elmwood Press", amount: "$530.00", status: "Paid" },
      { id: "INV-4006", vendor: "Finch Logistics", amount: "$760.00", status: "Paid" },
    ],
    3: [
      { id: "INV-4007", vendor: "Gale Hardware", amount: "$610.00", status: "Paid" },
      { id: "INV-4008", vendor: "Harbor Crate Co.", amount: "$440.00", status: "Paid" },
      { id: "INV-4009", vendor: "Ironwood Mills", amount: "$920.00", status: "Paid" },
    ],
    4: [
      { id: "INV-4010", vendor: "Juniper Packaging", amount: "$310.00", status: "Paid" },
      { id: "INV-4011", vendor: "Bramble Freight Ltd.", amount: "$1,480.00", status: "Unpaid" },
      { id: "INV-4012", vendor: "Kestrel Supply Co.", amount: "$275.00", status: "Paid" },
    ],
  };

  let currentPage = 1;
  let clicks = 0;
  let domRevision = 0;

  const statusEl = document.getElementById("page-status");
  const listEl = document.getElementById("invoice-list");
  const prevBtn = document.getElementById("prev-btn");
  const nextBtn = document.getElementById("next-btn");

  function render() {
    domRevision += 1;
    statusEl.textContent = "Page " + currentPage + " of 4";
    statusEl.dataset.page = String(currentPage);
    listEl.innerHTML = "";
    for (const row of pages[currentPage]) {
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
    render();
  });

  nextBtn.addEventListener("click", function () {
    clicks += 1;
    if (mode === "looping_next") {
      currentPage = currentPage >= 3 ? 1 : currentPage + 1;
    } else {
      currentPage = Math.min(4, currentPage + 1);
    }
    render();
  });

  window.__navOracle = function () {
    const target = pages[currentPage].find(function (r) { return r.id === "INV-4011"; }) || null;
    return {
      mode: mode,
      page: currentPage,
      clicks: clicks,
      dom_revision: domRevision,
      rows: pages[currentPage].map(function (r) { return r.id; }),
      target_present: Boolean(target),
      target_row: target,
    };
  };

  render();
})();
