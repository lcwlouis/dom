"""Plugin pages (plugins-as-builds spec §7): the page a plugin declares, as the document its sandboxed frame shows.

A page is up to 5 files under page/ (manifest.PAGE_TYPES), reviewed and hashed with the plugin's code. Dom shows it
in a frame that has no network, no storage, no popups and no navigation:

- The frame is an `<iframe sandbox="allow-scripts">` without `allow-same-origin`, so its origin is opaque.
- Its document is served with FRAME_CSP as a header (and the same policy as a `<meta>`), and with the CSP `sandbox`
  directive, so even loaded on its own it is sandboxed. The spec's `srcdoc` is not used: a srcdoc (or data: or blob:)
  document inherits the policy of the page that made it, whose `script-src` rightly has no 'unsafe-inline', so the
  page's own scripts could not run there.
- The page's own CSS, JS and SVG files are inlined by name. Nothing else is loaded: any other reference stays as it
  is and FRAME_CSP blocks it (the page check fails on that).
- Its only way out is `postMessage` to the shell, through BRIDGE: `dom.call(tool, args)`, `dom.send` on a page with
  `send = true`, and its size. Only the trusted shell handles files.

`frame_document` builds that document from the plugin's approved bytes. The page check (dom.desktop.checks) and the
apps origin (dom.web.plugin_pages) both serve exactly this.
"""

from __future__ import annotations

import base64
import hashlib
import html as markup
import json
import re
import secrets

from importlib.resources import files

from dom.plugins.manifest import PAGE_DIR, Plugin

AXE_VERSION = "4.14.1"
AXE_SHA256 = "29348999450cdf2849a8e70b7912fc2da85a849da39c0d0d5394f51d4a9ed95c"

FRAME_CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; "
    "font-src data:; media-src data: blob:; connect-src 'none'; form-action 'none'; base-uri 'none'; "
    "frame-src 'none'; worker-src 'none'; manifest-src 'none'"
)
SANDBOX = "allow-scripts"  # never allow-same-origin, allow-popups, allow-forms, allow-top-navigation or allow-modals

# The opaque frame sees only confirmed strings. No file handle or upload message is part of its API.
BRIDGE = """(() => {
  "use strict";
  const parent = window.parent, pending = new Map();
  let next = 0, lastHeight = 0, viewer = null;
  const post = (message) => parent.postMessage({ dom: 1, ...message }, "*");
  const ask = (message) => new Promise((resolve, reject) => {
    const id = ++next;
    pending.set(id, { resolve, reject });
    post({ ...message, id });
  });
  const dom = {
    get viewer() { return viewer; },
    call(tool, args) {
      return ask({ kind: "call", tool: String(tool), args: args === undefined ? {} : args });
    },
    async send(file, options) {
      const said = options || {};
      let data;
      if (file instanceof Blob) data = await file.arrayBuffer();
      else if (file instanceof ArrayBuffer) data = file.slice(0);
      else if (ArrayBuffer.isView(file)) data = file.buffer.slice(file.byteOffset, file.byteOffset + file.byteLength);
      else if (typeof file === "string") data = new TextEncoder().encode(file).buffer;
      else throw new TypeError("dom.send takes a Blob, an ArrayBuffer, a typed array or text.");
      return ask({ kind: "send", data, caption: String(said.caption || ""), name: String(said.name || "") });
    },
  };
  Object.defineProperty(window, "dom", { value: Object.freeze(dom), writable: false, configurable: false });
  for (const name of ["RTCPeerConnection", "webkitRTCPeerConnection", "RTCDataChannel", "RTCRtpSender"]) {
    try { Object.defineProperty(window, name, { value: undefined, writable: false, configurable: false }); } catch {}
  }
  // A frame inside the page would be a fresh window with its own peer connection, and a srcdoc frame isn't stopped by
  // frame-src. So every frame, object or embed is removed as it is added: the observer runs before the task that would
  // load its document. Shadow roots are watched too, and the two ways to make one from markup are taken away.
  const NESTED = "iframe,frame,frameset,object,embed,fencedframe,portal";
  const prune = (records) => {
    for (const record of records) {
      for (const node of record.addedNodes) {
        if (node.nodeType !== 1) continue;
        if (node.matches(NESTED)) node.remove();
        else for (const inner of node.querySelectorAll(NESTED)) inner.remove();
      }
    }
  };
  const watch = (root) => new MutationObserver(prune).observe(root, { childList: true, subtree: true });
  watch(document);
  const attach = Element.prototype.attachShadow;
  const shadow = function (init) { const root = attach.call(this, init); watch(root); return root; };
  Object.defineProperty(Element.prototype, "attachShadow", { value: shadow, writable: false, configurable: false });
  for (const [owner, name] of [[Element.prototype, "setHTMLUnsafe"], [ShadowRoot.prototype, "setHTMLUnsafe"],
                               [Document, "parseHTMLUnsafe"]]) {
    try { Object.defineProperty(owner, name, { value: undefined, writable: false, configurable: false }); } catch {}
  }
  window.addEventListener("message", (event) => {
    if (event.source !== parent) return;
    const message = event.data;
    if (!message || message.dom !== 1) return;
    if (message.kind === "hello") {
      if (viewer !== null) return;
      const said = message.viewer || {};
      viewer = Object.freeze({ scope: String(said.scope), owner: said.owner === true, id: String(said.id) });
      window.dispatchEvent(new CustomEvent("dom:ready", { detail: viewer }));
      return;
    }
    if (message.kind === "fields" && Array.isArray(message.values) &&
        message.values.every(value => typeof value === "string")) {
      window.dispatchEvent(new CustomEvent("dom:fields", {detail:Object.freeze([...message.values])}));
      return;
    }
    const waiting = pending.get(message.id);
    if (!waiting) return;
    pending.delete(message.id);
    if (message.ok) waiting.resolve(message.result);
    else waiting.reject(new Error(String(message.error || "The call failed.")));
  });
  const size = () => {
    const height = Math.ceil(document.documentElement.scrollHeight);
    if (height !== lastHeight) { lastHeight = height; post({ kind: "resize", height }); }
  };
  new ResizeObserver(size).observe(document.documentElement);
  window.addEventListener("load", size);
})();"""

_LINK = re.compile(r"""<link\b[^>]*?\bhref\s*=\s*["']([^"'<>]+)["'][^>]*>""", re.IGNORECASE)
_SCRIPT = re.compile(r"""<script\b([^>]*?)\bsrc\s*=\s*["']([^"'<>]+)["']([^>]*)>\s*</script\s*>""", re.IGNORECASE)
_SVG_REF = re.compile(r"""(\b(?:src|href)\s*=\s*["'])([a-z0-9][a-z0-9_-]{0,31}\.svg)(["'])""", re.IGNORECASE)
_STYLESHEET = re.compile(r"""\brel\s*=\s*["']?stylesheet\b""", re.IGNORECASE)
_CLOSES = {".js": re.compile(r"</script", re.IGNORECASE), ".css": re.compile(r"</style", re.IGNORECASE)}
# A peer connection is the one way out of the frame its policy can't close (Chrome ignores CSP's `webrtc` directive):
# the bridge takes it from the frame's window and removes any nested frame (which would have its own), and a page that
# names either is refused outright. A name built at run time passes this check; the bridge is what holds.
_PEER = re.compile(r"RTC(?:PeerConnection|DataChannel|RtpSender|IceTransport)|webkitRTC", re.IGNORECASE)
# A nested frame would be a fresh window, with a peer connection of its own: the bridge removes any that is added, and a
# page that names one (or a declarative shadow root, which the bridge's observer can't see being made) is refused.
_NESTED = re.compile(r"<\s*(?:i?frame|frameset|object|embed|fencedframe|portal)\b|srcdoc|shadowrootmode|shadowroot\s*=",
                     re.IGNORECASE)


def _own(plugin: Plugin, reference: str, suffix: str) -> str | None:
    """The text of one of the page's own files named by `reference` (just its name, as in the same folder)."""
    path = PAGE_DIR + reference.removeprefix("./")
    data = plugin.files.get(path)
    if data is None or not path.endswith(suffix) or "/" in path[len(PAGE_DIR):]:
        return None
    return data.decode("utf-8")


def check_inlinable(plugin: Plugin) -> None:
    """A page's JS may not close its script tag, nor its CSS its style tag, once inlined, and no page file may name a
    peer connection, a nested frame (iframe, frame, object, embed, srcdoc) or a declarative shadow root. ValueError
    otherwise."""
    for path, data in plugin.files.items():
        if not path.startswith(PAGE_DIR):
            continue
        text = data.decode("utf-8")
        if _PEER.search(text):
            raise ValueError(f"{path} must not use peer connections (WebRTC).")
        if _NESTED.search(text):
            raise ValueError(f"{path} must not use frames, objects, embeds or declarative shadow roots.")
        for suffix, closing in _CLOSES.items():
            if path.endswith(suffix) and closing.search(text):
                raise ValueError(f"{path} must not contain {'</script' if suffix == '.js' else '</style'}.")


def frame_document(plugin: Plugin) -> str:
    """The frame's document: the policy as a `<meta>` and BRIDGE first, then the entry page with its own CSS, JS and SVG
    files inlined. Raises ValueError for a plugin without a page or a page that can't be inlined."""
    page = plugin.manifest.page
    if page is None:
        raise ValueError("This plugin has no page.")
    check_inlinable(plugin)
    html = plugin.files[page.entry].decode("utf-8")

    def stylesheet(match: re.Match) -> str:
        if not _STYLESHEET.search(match.group(0)):
            return match.group(0)
        css = _own(plugin, match.group(1), ".css")
        return match.group(0) if css is None else f"<style>\n{css}\n</style>"

    def script(match: re.Match) -> str:
        js = _own(plugin, match.group(2), ".js")
        if js is None:
            return match.group(0)
        attributes = f"{match.group(1)} {match.group(3)}".strip()
        attributes = re.sub(r"\b(?:defer|async)\b", "", attributes).strip()  # inline scripts run in order anyway
        return f"<script{' ' + attributes if attributes else ''}>\n{js}\n</script>"

    def svg(match: re.Match) -> str:
        image = _own(plugin, match.group(2), ".svg")
        if image is None:
            return match.group(0)
        encoded = base64.b64encode(image.encode("utf-8")).decode("ascii")
        return f"{match.group(1)}data:image/svg+xml;base64,{encoded}{match.group(3)}"

    html = _SVG_REF.sub(svg, _SCRIPT.sub(script, _LINK.sub(stylesheet, html)))
    head = (f'<meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="{FRAME_CSP}">'
            '<meta http-equiv="x-dns-prefetch-control" content="off">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1"><script>{BRIDGE}</script>')
    # First, before any of the page's bytes, so nothing of the page's (a script before its <head>, a <head> inside a
    # comment) runs before the bridge or hides it. The parser ignores the page's own doctype and <head> after this,
    # puts its head elements in this head and gives its <html lang> to the root.
    return f"<!doctype html><html><head>{head}</head>{html}"


def shots_key(name: str, digest: str) -> str:
    """Where a built version's page-check screenshots are kept (JSON: width → base64 PNG), for its review page."""
    return f"plugin-page-shots:{name}:{digest}"


def intake_config(plugin: Plugin, audience: str) -> dict:
    page = plugin.manifest.page
    if not page.uploads:
        return {}
    return {"uploads": True, "plugin": plugin.manifest.name, "audience": audience,
            "fields": list(page.fields), "submit": page.submit, "read": page.read}


def valid_submission(page, tool, args) -> bool:
    """Only record operations with the declared ordered scalar values. Never accept an arbitrary payload."""
    if (not page.uploads or not page.submit or tool != page.submit or not isinstance(args, dict)
            or set(args) != {"op", "key", "revision", "values"}
            or not isinstance(args["op"], str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", args["op"])
            or not isinstance(args["key"], str) or not re.fullmatch(r"[a-zA-Z0-9_-]{0,64}", args["key"])
            or type(args["revision"]) is not int or not 0 <= args["revision"] <= 2**31 - 1
            or bool(args["key"]) != bool(args["revision"])
            or not isinstance(args["values"], list) or len(args["values"]) != len(page.fields)):
        return False
    for field, value in zip(page.fields, args["values"]):
        if not isinstance(value, str) or not value.isprintable() or not value.strip():
            return False
        if field["type"] == "integer":
            if not re.fullmatch(r"0|[1-9][0-9]{0,8}", value) or int(value) > field["limit"]:
                return False
        elif len(value) > field["limit"] or value.strip().lower().startswith(("data:", "blob:")):
            return False
    return len(json.dumps(args, ensure_ascii=False).encode()) <= 4096


class Confirmation:
    """One pending authorization per shell session. Only Dom's parent has the session header or token."""

    def __init__(self):
        self.pending = None

    def issue(self, page, tool, args, now):
        self.pending = None
        if not valid_submission(page, tool, args):
            return None
        token = secrets.token_urlsafe(32)
        self.pending = token, now + 60, json.dumps([tool, args], sort_keys=True)
        return token

    def allows(self, page, tool, args, token, now):
        if page.read and tool == page.read and args == {} and token is None:
            return True
        pending, self.pending = self.pending, None
        return bool(pending and token == pending[0] and now < pending[1]
                    and valid_submission(page, tool, args) and json.dumps([tool, args], sort_keys=True) == pending[2])


def callable_tools(plugin: Plugin, scope: str) -> dict[str, object]:
    """The plugin's own tools a page opened in a chat of `scope` may call: those whose scopes include it."""
    return {tool.name: tool for tool in plugin.manifest.tools if scope in tool.scopes}


# The shell: Dom's own page around the frame. It sizes the frame, says who is viewing once it loads, and relays the
# frame's calls to `call` (a same-origin POST, no cookies), answering each by its id. Its one script is allowed by its
# hash; its config is JSON in a non-script block. `frame-src` keeps the frame on Dom's frame URL: a page that tries to
# navigate its own frame elsewhere (to carry data out in the URL) is blocked.
SHELL_SCRIPT = r"""(() => {
  "use strict";
  const config = JSON.parse(document.getElementById("dom-config").textContent);
  const frame = document.getElementById("dom-page");
  const reply = (message) => frame.contentWindow.postMessage({ dom: 1, ...message }, "*");
  const api = async (url, body) => {  // same-origin, no cookies: the session is the header
    const response = await fetch(url, {
      method: "POST", credentials: "omit", cache: "no-store",
      headers: { "content-type": "application/json", ...(config.headers || {}) }, body: JSON.stringify(body),
    });
    return await response.json();
  };
  const base64 = (bytes) => {
    let binary = "";
    for (let at = 0; at < bytes.length; at += 32768) binary += String.fromCharCode.apply(null, bytes.subarray(at, at + 32768));
    return btoa(binary);
  };
  // Nothing is posted or downloaded without the viewer's own tap here, in Dom's shell, where the page can't reach.
  let asking = null;
  const choose = (label, text, picture, yes, no) => new Promise((done) => {
    if (asking) { done(false); return; }
    const bar = document.createElement("div");
    bar.setAttribute("role", "dialog");
    bar.setAttribute("aria-label", label);
    bar.style.cssText = "position:fixed;left:0;right:0;bottom:0;background:#fff;border-top:1px solid #888;padding:12px;"
      + "font:16px system-ui,sans-serif;color:#111;display:grid;gap:8px;z-index:1";
    const say = document.createElement("p");
    say.style.margin = "0";
    say.textContent = text;
    bar.append(say);
    if (picture) {
      const image = document.createElement("img");
      image.alt = "What will be posted";
      image.src = picture;
      image.style.cssText = "max-height:160px;max-width:100%;object-fit:contain;justify-self:start";
      bar.append(image);
    }
    const row = document.createElement("div");
    row.style.cssText = "display:flex;gap:8px";
    const finish = (answer) => { bar.remove(); asking = null; done(answer); };
    for (const [label, answer] of [[yes, true], [no, false]]) {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = label;
      button.style.cssText = "font:inherit;padding:8px 16px;min-height:44px";
      button.addEventListener("click", () => finish(answer));
      row.append(button);
    }
    bar.append(row);
    asking = bar;
    document.body.append(bar);
    row.firstChild.focus();
  });
  const confirm = (bytes, data, caption) => {
    const kind = bytes[0] === 0x89 ? "image/png" : bytes[0] === 0xff ? "image/jpeg" : "";
    return choose("Post to the chat", "Post this in the chat?" + (caption ? " “" + caption + "”" : ""),
                  kind ? "data:" + kind + ";base64," + data : "", "Post", "Don't post");
  };
  const send = async (message) => {  // into the page's own chat: the request names no chat
    if (!config.send) return { ok: false, error: "This page can't post into the chat." };
    if (!(message.data instanceof ArrayBuffer) || message.data.byteLength > 2 * 1024 * 1024) {
      return { ok: false, error: "Files can be at most 2 MB." };
    }
    const bytes = new Uint8Array(message.data), data = base64(bytes);
    if (!(await confirm(bytes, data, String(message.caption)))) return { ok: false, error: "Not posted." };
    try {
      const body = await api(config.send, { data, caption: String(message.caption), name: String(message.name) });
      return body && body.ok === true ? { ok: true, result: "posted" }
        : { ok: false, error: String((body && body.error) || "Not posted.") };
    } catch (error) {
      return { ok: false, error: "Not posted." };
    }
  };
  // This closure and its modal belong to the parent. No file, preview URL or token enters the iframe.
  const picker = document.getElementById("dom-upload");
  const sheet = document.getElementById("dom-sheet");
  const preview = document.getElementById("dom-preview");
  const fields = document.getElementById("dom-fields");
  const review = document.getElementById("dom-review");
  const confirmFields = document.getElementById("dom-confirm");
  const summary = document.getElementById("dom-summary");
  const notice = document.getElementById("dom-notice");
  let finish = null, snapshot = null, submitting = false, generation = 0;
  const dismiss = () => {
    if (submitting) return;
    ++generation;
    const resolve = finish;
    finish = snapshot = null;
    preview.removeAttribute("src");
    fields.replaceChildren();
    summary.replaceChildren();
    sheet.close();
    if (resolve) resolve({ok:false, error:"Not shared."});
  };
  const valid = (values) => Array.isArray(values) && values.length === config.fields.length &&
    config.fields.every((f, i) => {
      const v = values[i];
      return typeof v === "string" && v.trim() && !/^(data|blob):/i.test(v.trim()) &&
        (f.type === "integer" ? /^(0|[1-9][0-9]{0,8})$/.test(v) && Number(v) <= f.limit : v.length <= f.limit);
    });
  const showReview = (args) => {
    if (!valid(args.values)) { notice.textContent = "Check each field and its limit."; return; }
    snapshot = args;
    fields.hidden = review.hidden = true;
    summary.textContent = config.fields.map((f, i) => f.name + ": " + JSON.stringify(args.values[i])).join("\n");
    confirmFields.disabled = false;
    confirmFields.hidden = false;
    document.getElementById("dom-back").hidden = !!finish;
    notice.textContent = args.key ? "Edit record " + args.key + " at revision " + args.revision + "."
                                  : "Create a record with these values.";
  };
  const begin = () => {
    notice.textContent = "";
    review.hidden = fields.hidden = false;
    confirmFields.hidden = document.getElementById("dom-back").hidden = true;
    document.getElementById("dom-recipient").textContent = "Share with plugin " + config.plugin + " · " + config.audience;
    sheet.showModal();
  };
  if (picker) {
    sheet.oncancel = event => { event.preventDefault(); dismiss(); };
    document.getElementById("dom-cancel").onclick = dismiss;
    document.getElementById("dom-back").onclick = () => {
      summary.replaceChildren();
      snapshot = null;
      fields.hidden = review.hidden = false;
      confirmFields.hidden = document.getElementById("dom-back").hidden = true;
      notice.textContent = "";
    };
    picker.onchange = async () => {
      const file = picker.files[0];
      picker.value = "";
      if (!file || sheet.open) return;
      const serial = ++generation;
      begin();
      review.hidden = true;
      preview.hidden = true;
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
        notice.textContent = config.fields.length ? "Enter the values to share." : "Local preview only.";
        for (const f of config.fields) {
          const label = document.createElement("label"), input = document.createElement("input");
          label.textContent = f.name + (f.type === "integer" ? " (0 to " + f.limit + ")" : " (up to " + f.limit + " characters)");
          input.name = f.name;
          input.autocomplete = "off";
          input.maxLength = f.type === "integer" ? String(f.limit).length : f.limit;
          if (f.type === "integer") input.inputMode = "numeric";
          label.append(input);
          fields.append(label);
        }
        review.hidden = !config.fields.length;
      } catch {
        if (serial === generation) notice.textContent = "Choose a JPEG, PNG or WebP image up to 5 MB.";
      }
    };
    review.onclick = () => showReview({op:crypto.randomUUID(), key:"", revision:0,
      values:[...fields.querySelectorAll("input")].map(input => input.value)});
    confirmFields.onclick = async () => {
      if (!snapshot || submitting) return;
      submitting = true;
      confirmFields.disabled = true;
      document.getElementById("dom-back").disabled = true;
      const request = {tool:config.submit, args:snapshot};
      let answer;
      try {
        const grant = await api(config.confirm, request);
        if (!grant.ok || typeof grant.confirmation !== "string") throw Error();
        answer = await api(config.call, {...request, confirmation:grant.confirmation});
      } catch { answer = {ok:false, error:"Could not confirm the save."}; }
      submitting = false;
      confirmFields.disabled = document.getElementById("dom-back").disabled = false;
      if (finish) {
        finish(answer);
        finish = null;
      } else if (answer.ok) {
        // Record tools can reject a draft even when the tool itself ran successfully.
        let result;
        try { result = JSON.parse(answer.result); } catch {}
        if (typeof result?.message === "string" && result.message) {
          notice.textContent = "Plugin response: " + result.message;
          confirmFields.disabled = true;
          return;
        }
        reply({kind:"fields", values:snapshot.values});
      } else {
        notice.textContent = "Save not confirmed. Try again or cancel.";
        return;
      }
      dismiss();
    };
  }
  const submit = (message) => new Promise(resolve => {
    const args = message.args;
    if (sheet.open || !config.submit || message.tool !== config.submit || !args ||
        Object.keys(args).sort().join(",") !== "key,op,revision,values" || !valid(args.values) ||
        typeof args.key !== "string" || !/^[a-zA-Z0-9_-]{0,64}$/.test(args.key) ||
        typeof args.op !== "string" || !/^[a-zA-Z0-9_-]{1,64}$/.test(args.op) ||
        !Number.isSafeInteger(args.revision) || args.revision < 0 || args.revision > 2 ** 31 - 1 ||
        Boolean(args.key) !== Boolean(args.revision)) {
      resolve({ok:false, error:"This page accepts confirmed fields only."});
      return;
    }
    finish = resolve;
    begin();
    preview.hidden = true;
    showReview(args);
  });
  frame.addEventListener("load", () => reply({ kind: "hello", viewer: config.viewer }));
  window.addEventListener("message", async (event) => {
    if (event.source !== frame.contentWindow || event.origin !== "null") return;
    const message = event.data;
    if (!message || message.dom !== 1) return;
    if (message.kind === "resize") {
      const height = Math.max(120, Math.min(20000, Math.round(Number(message.height) || 0)));
      frame.style.height = height + "px";
      return;
    }
    if (!Number.isSafeInteger(message.id)) return;
    if (message.kind === "send") {
      reply({ id: message.id, ...(await send(message)) });
      return;
    }
    if (message.kind !== "call" || typeof message.tool !== "string") return;
    if (picker && !(config.read && message.tool === config.read && message.args &&
        Object.getPrototypeOf(message.args) === Object.prototype && !Object.keys(message.args).length)) {
      const result = await submit(message);
      reply({id: message.id, ok:result.ok === true, result:result.result, error:result.error});
      return;
    }
    let answer = { ok: false, error: "The call failed." };
    for (const wait of [0, 400, 1000, 2500]) {  // a busy plugin (one process at a time) is tried again
      if (wait) await new Promise((done) => setTimeout(done, wait));
      try {
        const body = await api(config.call, { tool: String(message.tool), args: message.args });
        answer = body && body.ok === true ? { ok: true, result: String(body.result) }
          : { ok: false, error: String((body && body.error) || "The call failed.") };
        if (!(body && body.busy === true)) break;
      } catch (error) { break; }
    }
    reply({ id: message.id, ...answer });
  });
})();"""
SHELL_SCRIPT_HASH = "sha256-" + base64.b64encode(hashlib.sha256(SHELL_SCRIPT.encode()).digest()).decode()


def shell_csp(frame_src: str, ancestors: str = "'none'") -> str:
    """The shell's policy: its own script by hash, calls to its own origin only, the frame only from `frame_src`."""
    return (f"default-src 'none'; script-src '{SHELL_SCRIPT_HASH}'; style-src 'unsafe-inline'; img-src data:; "
            f"connect-src 'self'; frame-src {frame_src}; form-action 'none'; base-uri 'none'; "
            f"frame-ancestors {ancestors}")


# Telegram Web shows a Mini App in an iframe of its own; the phone and desktop apps use a webview with no parent.
TELEGRAM_ANCESTORS = "https://web.telegram.org"

# The Mini App's first page (`/m`): Telegram opens it with the viewer's signed sign-in (`initData`) in the URL fragment,
# which never reaches a server by itself. The script sends it to `/api/open` once, takes it out of the address and
# history, and goes to the single-use shell it gets back. No telegram.org script is loaded.
MINI_APP_SCRIPT = """(async () => {
  "use strict";
  const say = (text) => { document.getElementById("dom-status").textContent = text; };
  const data = new URLSearchParams(location.hash.slice(1)).get("tgWebAppData");
  history.replaceState(null, "", location.pathname);
  const proxy = window.TelegramWebviewProxy;
  try { if (proxy && proxy.postEvent) { proxy.postEvent("web_app_ready", ""); proxy.postEvent("web_app_expand", ""); } }
  catch (error) {}
  if (!data) { say("Open this page from its button in Telegram."); return; }
  try {
    const response = await fetch("/api/open", {
      method: "POST", credentials: "omit", cache: "no-store",
      headers: { "content-type": "application/json" }, body: JSON.stringify({ init_data: data }),
    });
    if (response.ok) {
      const body = await response.json();
      if (body && typeof body.ticket === "string") { location.replace("/o/" + encodeURIComponent(body.ticket)); return; }
    }
    say(response.status === 429 ? "Too many opens just now. Try again in a minute." : "This page can't be opened here.");
  } catch (error) {
    say("This page can't be opened right now.");
  }
})();"""
MINI_APP_SCRIPT_HASH = "sha256-" + base64.b64encode(hashlib.sha256(MINI_APP_SCRIPT.encode()).digest()).decode()


def mini_app_csp() -> str:
    return (f"default-src 'none'; script-src '{MINI_APP_SCRIPT_HASH}'; style-src 'unsafe-inline'; img-src data:; "
            f"connect-src 'self'; form-action 'none'; base-uri 'none'; frame-ancestors {TELEGRAM_ANCESTORS}")


def mini_app_document() -> str:
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1"><link rel="icon" href="data:,">'
        "<title>Opening…</title><style>body{margin:0;font:16px system-ui,sans-serif;padding:24px;color:#222}</style>"
        '</head><body><main><p id="dom-status" role="status">Opening…</p></main>'
        f"<script>{MINI_APP_SCRIPT}</script></body></html>"
    )


UPLOAD_PICKER = """
<style>
#dom-intake, #dom-sheet { font:16px/1.45 system-ui,sans-serif; color:#182f33; background:#f5faf9; padding:16px }
#dom-sheet { width:min(560px,90vw); max-height:88vh; box-sizing:border-box; border:1px solid #b5ceca; border-radius:16px }
#dom-sheet::backdrop { background:rgb(6 29 32 / 68%) }
#dom-sheet h2 { margin:0 0 8px; font-size:21px }
#dom-sheet button, #dom-upload::file-selector-button { min-height:44px; font:inherit; background:#165e55; color:white;
border:0; border-radius:8px; padding:8px 14px; margin:4px 4px 4px 0 }
#dom-sheet #dom-cancel, #dom-sheet #dom-back { color:#164d47; background:#dcece9 }
#dom-preview { max-width:100%; max-height:35vh; object-fit:contain }
#dom-fields input { display:block; width:100%; box-sizing:border-box; min-height:44px; font:inherit;
padding:8px; border:1px solid #77928f; border-radius:6px; margin:4px 0 12px }
#dom-summary { white-space:pre-wrap; overflow-wrap:anywhere; font:inherit; font-weight:600 }
#dom-recipient { overflow-wrap:anywhere; font-weight:600 }
#dom-upload { max-width:100% }
</style>
<section id="dom-intake"><label>Dom · Private image preview<br>
<input id="dom-upload" type="file" accept="image/jpeg,image/png,image/webp"></label>
<div>Manual entry only. The image stays on this device.</div></section>
<dialog id="dom-sheet" aria-labelledby="dom-heading"><h2 id="dom-heading">Dom · Review sharing</h2>
<div id="dom-recipient"></div><p>Manual entry only. No image or file details are shared.</p>
<img id="dom-preview" hidden alt="Local preview"><p id="dom-notice" role="status"></p>
<div id="dom-fields"></div><pre id="dom-summary"></pre>
<button id="dom-review">Review values</button><button id="dom-back" hidden>Edit</button>
<button id="dom-confirm" hidden>Confirm and save</button><button id="dom-cancel">Cancel</button></dialog>
"""


def shell_document(title: str, frame_url: str, config: dict) -> str:
    """The shell around a page's frame. `config`: {"call": URL, "viewer": {...}, "headers": {...}} for SHELL_SCRIPT,
    with "send" and "uploads" for pages that have them. An uploads page gets Dom's own file picker above the frame."""
    data = json.dumps(config, separators=(",", ":")).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    name = markup.escape(title)
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1"><link rel="icon" href="data:,">'
        f"<title>{name}</title><style>html,body{{margin:0;padding:0;background:#fff}}"
        "iframe{border:0;width:100%;display:block;height:100vh}</style></head><body>"
        f"{UPLOAD_PICKER if config.get('uploads') else ''}"
        f'<iframe id="dom-page" title="{name}" sandbox="{SANDBOX}" src="{markup.escape(frame_url)}"></iframe>'
        f'<script type="application/json" id="dom-config">{data}</script><script>{SHELL_SCRIPT}</script></body></html>'
    )


def axe_source() -> str:
    """The vendored axe-core the page check runs (dom/plugins/vendor), refused unless its bytes are the pinned ones."""
    data = files("dom.plugins").joinpath("vendor", "axe.min.js").read_bytes()
    if hashlib.sha256(data).hexdigest() != AXE_SHA256:
        raise ValueError("The vendored axe-core is not the pinned one.")
    return data.decode("utf-8")
