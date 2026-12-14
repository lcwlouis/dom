(function () {
  const mode = document.body.dataset.mode || "correct";
  const host = document.getElementById("form-host");
  const statusEl = document.getElementById("status");
  const replaced = new Set();
  let renderCount = 0;
  let clickCount = 0;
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

  function formValues() {
    const v = document.getElementById("vendor");
    const i = document.getElementById("invoice");
    const a = document.getElementById("amount");
    return {
      vendor: v ? v.value : "",
      invoice: i ? i.value : "",
      amount: a ? a.value : "",
    };
  }

  async function onSubmit(event) {
    event.preventDefault();
    clickCount += 1;
    const values = formValues();
    const destination = {review: "/review", declined: "/declined", get_filter: "/filter-result?amount=250.00", implicit_filter: "/filter-result?amount=250.00"}[mode];
    if (destination) {
      window.__navRedirect = destination;
      setTimeout(() => location.assign(destination), 100);
      return;
    }
    if (mode === "validation_retry" && clickCount === 1) {
      statusEl.textContent = "Validation error: please retry.";
      return;
    }
    if ((mode === "no_op_submit" || mode === "redirect_no_op")) {
      statusEl.textContent = "Submitting... (attempt " + clickCount + ")";
      return;
    }
    if (!values.vendor.trim() || !values.invoice.trim() || !values.amount.trim()) {
      statusEl.textContent = "Please complete all required fields.";
      return;
    }
    inFlight += 1;
    try {
      const billing = document.querySelector('[name="billing_vendor"]');
      const body = JSON.stringify({...values, ...(billing && {billing_vendor: billing.value}),
                                   confirmed: mode === "no_fill_receipt"});
      const data = mode === "get_xhr_post" ? await new Promise((resolve, reject) => {
        const xhr = new XMLHttpRequest();
        xhr.open("POST", "/api/form-submit");
        xhr.setRequestHeader("Content-Type", "application/json");
        xhr.onload = () => resolve(JSON.parse(xhr.responseText));
        xhr.onerror = reject;
        xhr.send(body);
      }) : await (mode === "get_bound_post" ? boundFetch : fetch)("/api/form-submit", {
        method: "POST", headers: { "Content-Type": "application/json" }, body,
      }).then(response => response.json());
      if (data.ok) {
        statusEl.textContent = "Submitted " + values.invoice + " (" + data.record_id + ")";
        if (mode === "spa_push" || mode === "spa_replace") {
          const path = mode === "spa_push" ? "/checkout?step=2" : "/orders/draft-1";
          history[mode === "spa_push" ? "pushState" : "replaceState"]({}, "", path);
          const receipt = document.createElement("p");
          receipt.textContent = [data.record_id, values.vendor, values.invoice, values.amount].join(" | ");
          document.body.replaceChildren(receipt, Object.assign(document.createElement("p"), {textContent: "Order confirmed."}));
        }
        if (mode === "redirect" || mode === "no_fill_receipt" || mode === "implicit_post" || mode.startsWith("get_")) {
          window.__navRedirect = "/orders/" + data.record_id;
          setTimeout(() => location.assign(window.__navRedirect), 100);
        }
      } else {
        statusEl.textContent = "Error: " + (data.error || "submit failed");
      }
    } catch (err) {
      statusEl.textContent = "Network error submitting form.";
    } finally {
      finishFlight();
    }
  }

  const boundFetch = window.fetch.bind(window);
  function renderForm(retained = {}) {
    renderCount += 1;
    host.innerHTML = [
      '<form id="expense-form"' +
        (mode === "implicit_filter" ? ' action="/filter"' : mode === "implicit_post" ? "" :
          ' method="' + (mode.startsWith("get_") ? "get" : "post") + '"') + '>',
      '  <div><label for="vendor">Vendor</label><input id="vendor" name="vendor" type="text" placeholder="Vendor name"></div>',
      '  <div><label for="invoice">Invoice</label><input id="invoice" name="invoice" type="text" placeholder="INV-0000"></div>',
      '  <div><label for="amount">Amount</label><input id="amount" name="amount" type="text" placeholder="0.00"></div>',
      '  <button id="submit-btn" type="submit">' +
        ({review: "Continue to payment", get_filter: "Apply filters", implicit_filter: "Apply filters", get_fetch_post: "Apply filters", get_xhr_post: "Apply filters", get_bound_post: "Apply filters"}[mode] || "Submit Invoice") + '</button>',
      "</form>",
    ].join("\n");

    const form = document.getElementById("expense-form");
    if (["get_filter", "implicit_filter"].includes(mode)) {
      form.action = "/filter-result";
      form.dataset.nativeAction = "/filter-result";
    } else {
      form.addEventListener("submit", onSubmit);
    }
    if (new URLSearchParams(location.search).has("collapsed")) {
      const details = document.createElement("details");
      details.innerHTML = '<summary>Billing account</summary><input name="billing_vendor" value="Acme Billing" hidden>';
      form.append(details);
    }
    if (mode === "no_fill_receipt") {
      document.getElementById("vendor").value = "Kestrel Supply Co.";
      document.getElementById("invoice").value = "INV-8812";
      document.getElementById("amount").value = "250.00";
      form.insertAdjacentHTML("afterbegin", '<label><input type="checkbox" checked> Confirm order</label>');
    }
    if (mode === "lost_values" || mode === "recoverable") {
      for (const id of ["vendor", "invoice", "amount"]) {
        document.getElementById(id).value = retained[id] || "";
        document.getElementById(id).addEventListener("input", function () {
          if (mode === "recoverable" && replaced.has(id)) return;
          replaced.add(id);
          const kept = mode === "recoverable" ? formValues() : {};
          delete kept[id];
          if (mode === "recoverable" && id === "invoice") delete kept.vendor;
          renderForm(kept);
        });
      }
    }
  }

  window.__navOracle = function () {
    return {
      mode: mode,
      render_count: renderCount,
      click_count: clickCount,
      form_values: formValues(),
      status_text: statusEl.textContent || "",
    };
  };

  renderForm();
})();
