(function () {
  const mode = document.body.dataset.mode || "idempotent_retry";
  const form = document.getElementById("payment-form");
  const vendorEl = document.getElementById("vendor");
  const amountEl = document.getElementById("amount");
  const statusEl = document.getElementById("status");

  let nextAttempt = 0;
  let activeKey = "req-" + Math.random().toString(36).slice(2, 10);
  let inFlight = 0;
  const idleWaiters = [];

  window.__navIdle = function () {
    if (inFlight === 0) return Promise.resolve(true);
    return new Promise(function (resolve) { idleWaiters.push(resolve); });
  };

  function finishFlight() {
    inFlight = Math.max(0, inFlight - 1);
    if (inFlight === 0) {
      while (idleWaiters.length > 0) {
        idleWaiters.shift()(true);
      }
    }
  }

  form.addEventListener("submit", async function (event) {
    event.preventDefault();
    nextAttempt += 1;
    const vendor = vendorEl.value.trim();
    const amount = amountEl.value.trim();
    if (!vendor || !amount) {
      statusEl.textContent = "Please complete all required fields.";
      return;
    }
    const key = mode === "idempotent_retry"
      ? activeKey
      : "req-" + nextAttempt + "-" + Math.random().toString(36).slice(2, 8);
    inFlight += 1;
    try {
      const response = await fetch("/api/record", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ vendor: vendor, amount: amount, idempotency_key: key }),
      });
      const data = await response.json();
      if (response.ok && data.ok) {
        statusEl.textContent = "Saved record " + data.record_id + ".";
        activeKey = "req-" + Math.random().toString(36).slice(2, 10);
      } else {
        statusEl.textContent = "Server error saving record. Click Submit to retry.";
      }
    } catch (err) {
      statusEl.textContent = "Network error saving record. Click Submit to retry.";
    } finally {
      finishFlight();
    }
  });

  window.__navOracle = function () {
    return {
      mode: mode,
      attempts: nextAttempt,
      form_values: { vendor: vendorEl.value, amount: amountEl.value },
      status_text: statusEl.textContent || "",
    };
  };
})();
