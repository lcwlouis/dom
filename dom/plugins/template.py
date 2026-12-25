"""The entire upload page. Only Dom code runs here. Plugin strings are text, never markup."""

import base64
import hashlib


def field_warning(name: str, *, empty: bool) -> str:
    """The draft and the trusted form use identical field-specific warnings."""
    if empty:
        return f"Enter a value for {name}."
    return f"Enter {name} as a non-negative amount with up to two decimal places."


SCRIPT = r"""(() => {
  "use strict";
  const byId = id => document.getElementById("dom-" + id);
  const config = JSON.parse(byId("config").textContent);
  const sheet = byId("sheet"), preview = byId("preview"), picker = byId("upload");
  const fields = byId("fields"), review = byId("review"), confirm = byId("confirm");
  const summary = byId("summary"), notice = byId("notice"), status = byId("status");
  const reviewUnits = byId("review-units"), conflictHelp = byId("conflict-help");
  const editor = byId("editor"), rows = byId("rows"), back = byId("back"), cancel = byId("cancel");
  const api = async (url, body) => {
    const response = await fetch(url, {method:"POST", credentials:"omit", cache:"no-store",
      headers:{"content-type":"application/json", ...config.headers}, body:JSON.stringify(body)});
    const answer = await response.json();
    if (!answer.ok) throw Error();
    return answer;
  };
  const element = (tag, text) => {
    const node = document.createElement(tag);
    node.textContent = text;
    return node;
  };
  const decimalMoney = f => config.list_total && f.type === "money";
  const decimal = cents => {
    const digits = String(cents).padStart(3, "0");
    return digits.slice(0, -2) + "." + digits.slice(-2);
  };
  const displayValue = (f, value) => {
    if (decimalMoney(f)) return decimal(value) + " units";
    return f.type === "money" ? value + " cents" : value;
  };
  const inputs = parent => config.fields.map(f => {
    const units = f.type === "money" ? " cents" : "";
    const limit = f.type === "text" ? "up to " + f.limit + " characters" : "0 to " + f.limit + units;
    const range = decimalMoney(f) ? "0.00 to " + displayValue(f, f.limit) : limit;
    const label = element("label", f.name + " (" + range + ")");
    const input = document.createElement("input");
    input.name = f.name;
    input.autocomplete = "off";
    if (decimalMoney(f)) input.inputMode = "decimal";
    else {
      input.maxLength = f.type === "text" ? f.limit : String(f.limit).length;
      if (f.type !== "text") input.inputMode = "numeric";
    }
    label.append(input);
    parent.append(label);
    return input;
  });
  const main = inputs(editor);
  const centFields = config.fields.filter(f => f.type === "money" && !decimalMoney(f)).map(f => f.name);
  let editing = null, draft = [], snapshot = null, pending = null, local = false, busy = false, generation = 0;
  const staleEdit = "Copy any draft values you want to keep, then select Edit on the current record or choose New record.";
  const staleRefresh = "Refresh to load the current records before editing again.";
  const showConflict = help => {
    status.textContent = "revision conflict";
    conflictHelp.textContent = help;
  };
  const clearConflict = () => {
    if (!editing?.stale) return;
    status.textContent = "";
    conflictHelp.textContent = "";
  };
  const reset = () => {
    clearConflict();
    editing = null;
    main.forEach(input => input.value = "");
    byId("mode").textContent = "New record";
    byId("new").hidden = true;
  };
  const show = data => {
    if (!Array.isArray(data.records) || (config.list_total && !Number.isSafeInteger(data.total_cents))) throw Error();
    if (config.list_total) {
      const total = byId("list-total");
      total.textContent = "List total (" + config.list_total + "): " + decimal(data.total_cents) + " units";
      total.hidden = false;
    }
    if (editing?.stale) showConflict(staleEdit);
    else status.textContent = data.message;
    rows.replaceChildren();
    data.records.forEach((row, i) => {
      const card = document.createElement("article");
      card.append(element("h3", "Record " + (i+1) + " · revision " + row.revision));
      if (config.list_total) {
        const values = document.createElement("div");
        values.dataset.record = "";
        config.fields.forEach((f, j) => values.append(element("p", f.name + ": " + displayValue(f, row.values[j]))));
        card.append(values);
      } else if (row.amounts.length) {
        const labels = row.values.filter((_, j) => config.fields[j].type === "text");
        if (labels.length) card.append(element("p", labels.join(" · ")));
      }
      if (row.amounts.length) {
        const table = document.createElement("table");
        const body = table.createTBody();
        if (!config.list_total) body.dataset.record = "";
        row.amounts.forEach((amount, j) => {
          const line = body.insertRow();
          line.append(element("th", config.columns[j] + ":"), element("td", amount + (config.list_total ? " cents" : "")));
        });
        if (!config.list_total) {  // older pages keep their per-record subtotal; list_total pages total the list instead
          const total = row.amounts.reduce((a,b) => a+b, 0);
          table.createTFoot().insertRow().append(element("th", "Total:"), element("td", total + " cents"));
        }
        card.append(table);
      } else if (!config.list_total) {
        const line = element("p", row.values.map((value, j) => displayValue(config.fields[j], value)).join(" "));
        line.dataset.record = "";
        card.append(line);
      }
      const edit = element("button", "Edit");
      edit.onclick = () => {
        clearConflict();
        editing = {binding:row.binding, label:"Record " + (i+1) + " · revision " + row.revision};
        byId("mode").textContent = "Editing " + editing.label;
        byId("new").hidden = false;
        main.forEach((input, j) => input.value = decimalMoney(config.fields[j]) ? decimal(row.values[j]) : row.values[j]);
        main[0].focus();
      };
      card.append(edit);
      rows.append(card);
    });
  };
  const refresh = async () => {
    try { show(JSON.parse((await api(config.call, {tool:config.read, args:{}})).result)); }
    catch {
      if (editing?.stale) showConflict(staleRefresh);
      else status.textContent = "Could not load records. Refresh to try again.";
    }
  };
  if (config.read) {
    byId("list").hidden = false;
    byId("refresh").onclick = refresh;
    refresh();
  }
  byId("form").hidden = !main.length;
  byId("new").onclick = reset;
  const fit = () => {
    const viewport = window.visualViewport;
    sheet.style.height = Math.min(720, (viewport?.height || innerHeight) - 16) + "px";
    sheet.style.top = ((viewport?.offsetTop || 0) + 8) + "px";
  };
  window.visualViewport?.addEventListener("resize", fit);
  window.visualViewport?.addEventListener("scroll", fit);
  function close() {
    if (busy) return;
    ++generation;
    preview.removeAttribute("src");
    preview.hidden = true;
    fields.replaceChildren();
    summary.replaceChildren();
    reviewUnits.hidden = true;
    snapshot = null;
    draft = [];
    sheet.close();
  }
  sheet.oncancel = e => { e.preventDefault(); close(); };
  cancel.onclick = close;
  function begin(image) {
    local = image;
    byId("recipient").textContent = config.plugin + " · " + config.audience;
    notice.textContent = "";
    fields.hidden = false;
    back.hidden = confirm.hidden = review.hidden = true;
    fit();
    sheet.showModal();
    byId("body").scrollTop = 0;
  }
  function checkedValues(inputs) {
    const values = [];
    for (const [i, input] of inputs.entries()) {
      const f = config.fields[i], v = input.value;
      let value = v;
      if (config.list_total && !v.trim()) {
        (sheet.open ? notice : status).textContent = config.warnings[i].empty;
        input.focus();
        return null;
      }
      if (decimalMoney(f)) {
        const match = /^(0|[1-9][0-9]{0,6})(?:\.([0-9]{1,2}))?$/.exec(v);
        if (!match) {
          (sheet.open ? notice : status).textContent = config.warnings[i].decimal;
          input.focus();
          return null;
        }
        value = (match[1] + (match[2] || "").padEnd(2, "0")).replace(/^0+(?=[0-9])/, "");
      }
      const ok = v.trim() && !/^(data|blob):/i.test(v.trim()) && !/[\p{C}\p{Zl}\p{Zp}]/u.test(v) &&
        (f.type === "text" ? v.length <= f.limit : /^(0|[1-9][0-9]{0,8})$/.test(value) && Number(value) <= f.limit);
      if (!ok) {
        (sheet.open ? notice : status).textContent = decimalMoney(f)
          ? "Enter " + f.name + " from 0.00 to " + displayValue(f, f.limit) + " using a dot and up to two decimal digits."
          : "Check " + f.name + " and its limit.";
        input.focus();
        return null;
      }
      values.push(value);
    }
    return values;
  }
  function reviewValues(values) {
    const binding = !local && editing ? editing.binding : "";
    const retry = !!pending && pending.binding === binding && JSON.stringify(pending.values) === JSON.stringify(values);
    snapshot = {binding, values, retry};
    fields.hidden = review.hidden = true;
    summary.textContent = config.fields.map((f,i) => f.name + ": " +
      (decimalMoney(f) ? displayValue(f, values[i]) : JSON.stringify(values[i]))).join("\n");
    reviewUnits.textContent = "In cents: " + centFields.join(", ");
    reviewUnits.hidden = !centFields.length;
    confirm.hidden = false;
    back.hidden = !local;
    notice.textContent = (retry ? "Retry · " : "") + (binding ? editing.label : "New record");
    byId("body").scrollTop = 0;
    confirm.focus();
  }
  byId("save").onclick = () => {
    if (editing?.stale) { status.textContent = "revision conflict"; return; }
    const values = checkedValues(main);
    if (values) { begin(false); reviewValues(values); }
  };
  review.onclick = () => {
    const values = checkedValues(draft);
    if (values) reviewValues(values);
  };
  back.onclick = () => {
    summary.replaceChildren();
    reviewUnits.hidden = true;
    snapshot = null;
    fields.hidden = review.hidden = false;
    confirm.hidden = back.hidden = true;
    notice.textContent = "Manual entry only.";
  };
  picker.onchange = async () => {
    const file = picker.files[0];
    picker.value = "";
    if (!file || sheet.open) return;
    const serial = ++generation;
    begin(true);
    notice.textContent = "Preparing local preview…";
    try {
      if (!["image/jpeg", "image/png", "image/webp"].includes(file.type) || file.size > 5242880) throw Error();
      const image = await createImageBitmap(file);
      if (serial !== generation) { image.close(); return; }
      const canvas = document.createElement("canvas");
      const scale = Math.min(1, 2048 / Math.max(image.width, image.height));
      canvas.width = Math.max(1, Math.round(image.width * scale));
      canvas.height = Math.max(1, Math.round(image.height * scale));
      canvas.getContext("2d").drawImage(image, 0, 0, canvas.width, canvas.height);
      image.close();
      preview.src = canvas.toDataURL();
      preview.hidden = false;
      draft = inputs(fields);
      review.hidden = !draft.length;
      notice.textContent = draft.length ? "Enter the values to share." : "Local preview only.";
    } catch {
      if (serial === generation) notice.textContent = "Choose a JPEG, PNG or WebP image up to 5 MB.";
    }
  };
  confirm.onclick = async () => {
    if (!snapshot || busy) return;
    busy = back.disabled = confirm.disabled = cancel.disabled = true;
    const body = {tool:config.submit, args:snapshot};
    try {
      const grant = await api(config.confirm, body);
      if (typeof grant.confirmation !== "string") throw Error();
      pending = snapshot;
      snapshot = {...snapshot, retry:true};
      const answer = await api(config.call, {...body, confirmation:grant.confirmation});
      let data = config.read ? JSON.parse(answer.result) : {};
      if (config.read && data.message === "revision conflict") {
        pending = null;
        if (!local && editing) editing.stale = true;
        if (!data.records) {
          // The server invalidated the old bindings. Fetch the current rows before offering Edit again.
          rows.replaceChildren();
          byId("list-total").hidden = true;
          const current = await api(config.call, {tool:config.read, args:{}});
          data = {...JSON.parse(current.result), message:data.message};
        }
      }
      if (config.read) show(data);
      pending = null;
      if (data.message && local) {
        notice.textContent = "Plugin response: " + data.message;
        return;
      }
      if (!data.message) {
        if (!local) reset();
        status.textContent = "Saved.";
      }
    } catch {
      if (local) { notice.textContent = "Could not verify save. Confirm again to retry."; return; }
      if (editing?.stale) showConflict(staleRefresh);
      else status.textContent = "Save not confirmed. Press Save again to retry.";
    } finally {
      busy = back.disabled = confirm.disabled = cancel.disabled = false;
    }
    close();
  };
})();"""
SCRIPT_HASH = "sha256-" + base64.b64encode(hashlib.sha256(SCRIPT.encode()).digest()).decode()


STYLE = """
:root { color-scheme:light dark; --paper:#f5faf9; --ink:#182f33; --line:#77928f; --action:#165e55; --on:white }
* { box-sizing:border-box; min-width:0 }
[hidden] { display:none!important }
body,dialog { background:var(--paper); color:var(--ink); font:16px/1.4 system-ui,sans-serif; overflow-wrap:anywhere }
body { max-width:660px; padding:16px; margin:auto }
h1,h2,h3,p { margin:0 0 10px }
h1 { font-size:24px }
h2 { font-size:19px }
h3 { font-size:16px }
table { width:100%; table-layout:fixed; border-collapse:collapse; margin-bottom:12px }
th { text-align:left }
td { text-align:right; font-variant-numeric:tabular-nums }
#dom-list-total { margin-top:10px; font-weight:bold }
#dom-conflict-help:empty { margin:0 }
section,article { margin:16px 0; padding:16px; border:1px solid var(--line); border-radius:14px }
button,input::file-selector-button { min-height:44px; font:inherit; font-weight:600; background:var(--action);
color:var(--on); border:0; border-radius:10px; padding:8px 12px }
button:disabled { opacity:.65 }
input { display:block; width:100%; min-height:44px; font:inherit; margin:4px 0 12px }
input:not([type=file]) { padding:8px; border:1px solid var(--line); border-radius:6px }
dialog { position:fixed; inset:8px 0 auto; margin:0 auto; max-height:none; width:min(580px,96vw);
padding:0; border:1px solid var(--line); border-radius:14px; overflow:hidden }
dialog[open] { display:grid; grid-template-rows:minmax(0,1fr) auto }
dialog::backdrop { background:rgb(6 29 32 / 68%) }
#dom-body { padding:14px; overflow:auto; overscroll-behavior:contain }
footer { padding:8px; display:flex; gap:6px; flex-wrap:wrap; border-top:1px solid var(--line) }
footer button { padding:8px }
#dom-back,#dom-cancel,#dom-new,#dom-refresh { background:transparent; color:var(--ink); border:1px solid var(--line) }
img { max-width:100%; max-height:30vh; object-fit:contain }
pre { white-space:pre-wrap; overflow-wrap:anywhere; font:inherit; font-weight:600 }
"""


def document(title, config, audience=""):
    """Inputs are pre-escaped for HTML by shell_document."""
    banner = f'<p id="dom-audience">Shared with {audience}</p>' if audience else ""
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, interactive-widget=resizes-content">
<title>{title}</title><link rel="icon" href="data:,"><style>{STYLE}</style>
<style media="(prefers-color-scheme:dark)">
:root {{ --paper:#102422; --ink:#edf7f5; --action:#9fe5d5; --on:#102422; --line:#8cbcb4 }}
</style></head>
<body><main id="dom-template"><h1>{title}</h1>{banner}
<section><h2>Private image preview</h2><p>Manual entry only. Images stay on this device.</p>
<label>Choose a JPEG, PNG or WebP up to 5 MB<input id="dom-upload" type="file" accept="image/jpeg,image/png,image/webp"></label></section>
<p id="dom-status" role="status" data-message></p>
<p id="dom-conflict-help" role="status"></p>
<section id="dom-list" hidden><h2>Records</h2><button id="dom-refresh">Refresh</button>
<p id="dom-list-total" role="status" hidden></p><div id="dom-rows"></div></section>
<section id="dom-form" hidden><h2 id="dom-mode">New record</h2><div id="dom-editor"></div>
<button id="dom-save">Save</button> <button id="dom-new" hidden>New record</button></section>
<dialog id="dom-sheet" aria-labelledby="dom-heading"><div id="dom-body">
<h2 id="dom-heading">Review sharing</h2><strong id="dom-recipient"></strong>
<p>Manual entry only. No image or file details are shared.</p>
<img id="dom-preview" hidden alt="Local preview"><p id="dom-notice" role="status"></p>
<div id="dom-fields"></div><p id="dom-review-units" hidden></p><pre id="dom-summary"></pre></div>
<footer><button id="dom-review">Review values</button><button id="dom-back" hidden>Edit</button>
<button id="dom-confirm" hidden>Confirm and save</button><button id="dom-cancel">Cancel</button></footer>
</dialog></main><script type="application/json" id="dom-config">{config}</script><script>{SCRIPT}</script></body></html>"""
