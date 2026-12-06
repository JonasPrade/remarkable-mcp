"""
Interactive MCP App canvas for reMarkable documents (SEP-1865 "MCP Apps").

The server always registers:
- An HTML app resource at ``ui://remarkable/canvas`` (MIME
  ``text/html;profile=mcp-app``) that the client renders in a sandboxed iframe.
- A ``remarkable_canvas`` tool whose ``_meta.ui.resourceUri`` points at that
  resource, so app-capable clients open the viewer and feed it page data over
  the MCP Apps postMessage bridge.

There is no separate feature flag: the MCP Apps capability is negotiated at the
``initialize`` handshake. Clients that advertise the
``io.modelcontextprotocol/ui`` extension render the interactive canvas; clients
that don't simply ignore ``_meta.ui``/``ui://`` and receive the rendered page as
an embedded image. The tool therefore degrades gracefully and is useful
everywhere — the canvas is just inert UI metadata to clients that can't use it.

This phase is a **read-only** viewer (render + page navigation). Pen capture,
local undo, and an explicit Save button that writes strokes back to the device
are tracked as later, device-validated phases and are intentionally not wired
here. Write-back, when it lands, will ride the existing write gate
(``write_enabled()`` / ``--read-only``) alongside the other write tools rather
than introducing a new flag.
"""

import base64
import logging
from typing import Optional

from mcp import types
from mcp.server.mcpserver import Context

from remarkable_mcp.capabilities import APP_UI_MIME, client_supports_apps

logger = logging.getLogger(__name__)

# Resource URI for the canvas app (referenced by the tool's _meta.ui.resourceUri).
CANVAS_RESOURCE_URI = "ui://remarkable/canvas"

# Read-only viewer annotations (no device mutation in this phase).
CANVAS_ANNOTATIONS = types.ToolAnnotations(read_only_hint=True, open_world_hint=False)


# The canvas app: a self-contained, dependency-free HTML/JS surface that speaks
# the MCP Apps postMessage bridge (JSON-RPC 2.0). It renders the page PNG that
# the server delivers in the tool result's structuredContent and lets the user
# page through the document by calling the remarkable_canvas tool back over the
# bridge. Kept vanilla on purpose: no build step, no external assets, no CSP
# headaches. The bridge wiring follows SEP-1865 and still needs validation
# against a real app host (ChatGPT/Claude/VS Code/Inspector).
_CANVAS_HTML = """<!doctype html>
<html lang="de">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>reMarkable Canvas</title>
<style>
  /* Tokens fall back to the host's MCP Apps style variables when provided. */
  :root {
    color-scheme: light;
    --bg: var(--color-background-primary, #ffffff);
    --bg2: var(--color-background-secondary, #f1f1f1);
    --fg: var(--color-text-primary, #1c1c1c);
    --fg2: var(--color-text-secondary, #5c5c5c);
    --bd: var(--color-border-primary, rgba(0,0,0,.2));
    --warn: var(--color-text-warning, #8a5a00);
    --danger: var(--color-text-danger, #c62828);
    --ok: var(--color-text-success, #2e7d32);
    --font: var(--font-sans, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif);
  }
  @media (prefers-color-scheme: dark) {
    :root:not([data-theme="light"]) {
      color-scheme: dark;
      --bg: var(--color-background-primary, #1e1e1e);
      --bg2: var(--color-background-secondary, #2d2d2d);
      --fg: var(--color-text-primary, #e8e8e8);
      --fg2: var(--color-text-secondary, #a8a8a8);
      --bd: var(--color-border-primary, rgba(255,255,255,.2));
      --warn: var(--color-text-warning, #ffd479);
      --danger: var(--color-text-danger, #ff8a80);
      --ok: var(--color-text-success, #81c784);
    }
  }
  :root[data-theme="dark"] {
    color-scheme: dark;
    --bg: var(--color-background-primary, #1e1e1e);
    --bg2: var(--color-background-secondary, #2d2d2d);
    --fg: var(--color-text-primary, #e8e8e8);
    --fg2: var(--color-text-secondary, #a8a8a8);
    --bd: var(--color-border-primary, rgba(255,255,255,.2));
    --warn: var(--color-text-warning, #ffd479);
    --danger: var(--color-text-danger, #ff8a80);
    --ok: var(--color-text-success, #81c784);
  }
  html, body { margin: 0; }
  body {
    font-family: var(--font);
    display: flex; flex-direction: column; background: var(--bg); color: var(--fg);
  }
  header {
    display: flex; align-items: center; gap: .5rem; padding: .5rem .75rem;
    border-bottom: 1px solid var(--bd); flex: 0 0 auto;
    position: sticky; top: 0; background: var(--bg); z-index: 2; flex-wrap: wrap;
  }
  header .title { font-weight: 600; flex: 1 1 auto; overflow: hidden;
    text-overflow: ellipsis; white-space: nowrap; }
  button {
    font: inherit; padding: .35rem .7rem; border-radius: .4rem; cursor: pointer;
    border: 1px solid var(--bd); background: var(--bg2); color: inherit;
  }
  button:disabled { opacity: .4; cursor: default; }
  .pageinfo { font-variant-numeric: tabular-nums; min-width: 5rem; text-align: center; }
  main { flex: 1 1 auto; display: flex; flex-wrap: wrap; align-items: flex-start;
    justify-content: center; gap: 1rem; padding: 1rem; }
  #pagecol { flex: 1 1 100%; min-width: 0; display: flex; justify-content: center; }
  #textpanel { flex: 1 1 100%; min-width: 0; display: flex; flex-direction: column; gap: .4rem; }
  #textpanel[hidden] { display: none; }
  @media (min-width: 700px) {
    main.withtext #pagecol { flex: 0 0 62%; max-width: 62%; }
    main.withtext #textpanel { flex: 1 1 0; }
  }
  #textpanel textarea { box-sizing: border-box; width: 100%; height: 200px; resize: vertical;
    font: inherit; padding: .5rem; border-radius: .4rem; border: 1px solid var(--bd);
    background: var(--bg2); color: inherit; }
  #textpanel .row { display: flex; flex-wrap: wrap; gap: .4rem; }
  #textpanel .meta, #hl { font-size: .8rem; color: var(--fg2); }
  #texterr { font-size: .85rem; color: var(--danger); }
  img { display: block; max-width: 100%; height: auto; background: #fbfbfb;
    box-shadow: 0 1px 8px rgba(0,0,0,.35); border-radius: 2px; }
  .blankpage { display: block; max-width: 100%; background: #fbfbfb;
    box-shadow: 0 1px 8px rgba(0,0,0,.35); border-radius: 2px; }
  .status { padding: 1rem; color: var(--fg2); }
  .status.err { color: var(--danger); }
  .stage { position: relative; display: inline-block; line-height: 0; }
  .stage canvas.ink { position: absolute; left: 0; top: 0;
    touch-action: none; cursor: crosshair; }
  .tools { display: flex; align-items: center; gap: .4rem; }
  .tools[hidden] { display: none; }
  select { font: inherit; padding: .3rem; border-radius: .4rem;
    background: var(--bg2); color: inherit; border: 1px solid var(--bd); }
  footer { flex: 0 0 auto; padding: .35rem .75rem; font-size: .8rem; color: var(--fg2);
    border-top: 1px solid var(--bd); }
  footer .dirty { color: var(--warn); }
  footer .err { color: var(--danger); }
  footer .ok { color: var(--ok); }
</style>
</head>
<body>
  <header>
    <span class="title" id="title">reMarkable Canvas</span>
    <button id="prev" disabled>&larr; Zur&uuml;ck</button>
    <span class="pageinfo" id="pageinfo">--</span>
    <button id="next" disabled>Weiter &rarr;</button>
    <button id="orig" hidden disabled>Original laden</button>
    <button id="texttoggle" hidden disabled aria-pressed="false">Text</button>
    <button id="addpage" hidden>+ Seite</button>
    <button id="full" hidden>Vollbild</button>
    <button id="draw" hidden>Zeichnen</button>
    <span class="tools" id="tools" hidden>
      <select id="tool" title="Stift">
        <option value="fineliner">Stift</option>
        <option value="highlighter">Textmarker</option>
      </select>
      <select id="color" title="Farbe">
        <option value="black">Schwarz</option>
        <option value="gray">Grau</option>
        <option value="red">Rot</option>
        <option value="blue">Blau</option>
        <option value="yellow">Gelb</option>
      </select>
      <button id="undo" disabled>R&uuml;ckg&auml;ngig</button>
    </span>
    <button id="save" hidden disabled>Speichern</button>
    <button id="cancel" hidden disabled>Abbrechen</button>
  </header>
  <main id="main">
    <div id="pagecol"><div class="status">Lade&hellip;</div></div>
    <aside id="textpanel" hidden>
      <div class="meta">Seitentext &middot; Quelle: <span id="textsrc">-</span></div>
      <textarea id="textarea" spellcheck="false" placeholder="Kein Text geladen."></textarea>
      <div id="texterr"></div>
      <div id="hl"></div>
      <div class="row">
        <button id="ocr">Handschrift erkennen</button>
        <button id="apply" disabled>Korrektur &uuml;bernehmen</button>
        <button id="send" disabled>Ins Gespr&auml;ch senden</button>
      </div>
    </aside>
  </main>
  <footer id="footer"><span id="foot-mode">Read-only viewer</span>
    <span id="foot-meta"></span> <span id="foot-msg"></span></footer>
<script>
(function () {
  "use strict";
  var NL = String.fromCharCode(10);
  var pending = {}, rpcId = 1;
  var state = { document: null, docName: "", page: 1, total: 1, busy: false,
                displayMode: "inline", displayModes: [],
                appReady: false, fullscreenUnsupported: false,
                writable: false, drawing: false, cache: {}, cur: null,
                img: null, canvas: null, fileType: "", pendingPages: 0,
                stageEl: null, natW: 0, natH: 0, paperW: 1404, paperH: 1872,
                transport: "", writeMode: false,
                fullRes: false, renderSource: "", imgInfo: "", noImage: false,
                textOpen: false, textBusy: false,
                text: { loaded: false, page: 0, original: "", source: "", error: "",
                        highlights: [] } };

  function $(id) { return document.getElementById(id); }
  function post(msg) {
    try { window.parent.postMessage(msg, "*"); } catch (e) {}
  }
  function rpc(method, params) {
    return new Promise(function (resolve, reject) {
      var id = rpcId++;
      pending[id] = { resolve: resolve, reject: reject };
      post({ jsonrpc: "2.0", id: id, method: method, params: params || {} });
    });
  }
  function notify(method, params) {
    post({ jsonrpc: "2.0", method: method, params: params || {} });
  }
  function msgOf(err) {
    if (!err) return "Unbekannter Fehler";
    if (typeof err === "string") return err;
    return err.message || "Unbekannter Fehler";
  }

  function setStatus(text, isErr) {
    var pc = $("pagecol");
    pc.innerHTML = "";
    var d = document.createElement("div");
    d.className = "status" + (isErr ? " err" : "");
    d.textContent = text;
    pc.appendChild(d);
    state.img = state.stageEl = state.canvas = null;
    state.natW = state.natH = 0;
    notifySize();
  }
  function setNote(text, kind) {
    var el = $("foot-msg");
    el.className = kind || "";
    el.textContent = text || "";
  }
  function digOut(payload) {
    // The host delivers a bare CallToolResult; also accept common wrappers.
    if (!payload) return null;
    if (payload.structuredContent) return payload.structuredContent;
    if (payload.result && payload.result.structuredContent)
      return payload.result.structuredContent;
    if (payload.toolResult && payload.toolResult.structuredContent)
      return payload.toolResult.structuredContent;
    return null;
  }
  function digText(payload) {
    // Tools that return a string (make_response / make_error) put JSON in the
    // first text content block. Parse it so the app can read success / _error.
    try {
      var r = payload && (payload.result || payload.toolResult || payload);
      var c = r && r.content;
      if (c && c.length) {
        for (var i = 0; i < c.length; i++) {
          if (c[i] && c[i].type === "text" && c[i].text) return JSON.parse(c[i].text);
        }
      }
    } catch (e) {}
    return null;
  }
  function errMsg(payload) {
    // Readable message for a failed tool result (or null if none found).
    var j = digText(payload);
    if (j && j._error) {
      var m = j._error.message || "Fehler";
      if (j._error.suggestion) m += " (" + j._error.suggestion + ")";
      return m;
    }
    var sc = digOut(payload);
    if (sc && sc._error) return sc._error.message || "Fehler";
    if (sc && sc.error) return String(sc.error);
    try {
      var r = payload && (payload.result || payload);
      var c = r && r.content;
      if (r && r.isError && c && c.length && c[0].text) return String(c[0].text);
    } catch (e) {}
    return null;
  }

  function sourceLabel(s) {
    return ({ typed: "getippter Text", pdf: "PDF-Textebene", ocr: "Handschrifterkennung",
      none: "kein Text" })[s] || s || "-";
  }
  function applyText(data) {
    var t = state.text;
    t.loaded = true;
    t.page = data.page || state.page;
    t.original = typeof data.page_text === "string" ? data.page_text : "";
    t.source = data.text_source || "none";
    t.error = data.text_error || "";
    t.highlights = Array.isArray(data.page_highlights) ? data.page_highlights : [];
    $("textarea").value = t.original;
    refreshText();
  }
  function refreshText() {
    var t = state.text;
    $("textpanel").hidden = !state.textOpen;
    $("main").className = state.textOpen ? "withtext" : "";
    $("texttoggle").setAttribute("aria-pressed", state.textOpen ? "true" : "false");
    $("textsrc").textContent = t.loaded ? sourceLabel(t.source) : "-";
    $("texterr").textContent = t.error ? "Hinweis: " + t.error : "";
    $("hl").textContent = t.highlights.length
      ? "Markierungen: " + t.highlights.map(function (h) {
          return typeof h === "string" ? h : (h && h.text) || "";
        }).filter(Boolean).join(" | ")
      : "";
    $("ocr").disabled = state.textBusy || state.busy || !state.document;
    $("apply").disabled = $("send").disabled = !t.loaded || state.textBusy;
  }

  function render(data) {
    if (!data) return;
    if (data._error) { setStatus(data._error.message || "Fehler", true); return; }
    if (data.error) { setStatus("Fehler: " + data.error, true); return; }
    if (data.document) state.document = data.document;
    if (data.document_name) state.docName = data.document_name;
    if (data.page) state.page = data.page;
    if (data.total_pages) state.total = data.total_pages;
    if (typeof data.writable === "boolean") state.writable = data.writable;
    if (typeof data.file_type === "string") state.fileType = data.file_type;
    if (typeof data.transport === "string") state.transport = data.transport;
    if (typeof data.write_mode === "boolean") state.writeMode = data.write_mode;
    if (data.paper_size && data.paper_size.length === 2) {
      state.paperW = data.paper_size[0]; state.paperH = data.paper_size[1];
    }
    state.fullRes = !!data.full_resolution;
    state.renderSource = data.render_source || "";
    var info = [];
    if (data.image_width_px && data.image_height_px)
      info.push(data.image_width_px + "×" + data.image_height_px + " px");
    if (data.render_source) info.push(data.render_source);
    if (data.full_resolution) info.push("Original");
    state.imgInfo = info.join(" · ");
    $("title").textContent = data.document_name || data.document || "reMarkable Canvas";
    if ("page_text" in data || "text_source" in data) applyText(data);
    else if (state.text.page !== state.page) {
      state.text.loaded = false; $("textarea").value = "";
    }
    var uri = data.image_data_uri || data.png_data_uri;
    state.noImage = false;
    if (uri) {
      var m = $("pagecol");
      m.innerHTML = "";
      var stage = document.createElement("div");
      stage.className = "stage";
      var img = document.createElement("img");
      img.alt = "Seite " + state.page;
      var cv = document.createElement("canvas");
      cv.className = "ink";
      stage.appendChild(img);
      stage.appendChild(cv);
      m.appendChild(stage);
      state.img = img;
      state.stageEl = img;
      state.canvas = cv;
      bindDrawing(cv);
      img.onload = function () {
        state.natW = img.naturalWidth; state.natH = img.naturalHeight;
        sizeOverlay(); redrawOverlay(); notifySize();
      };
      img.onerror = function () {
        setStatus("Das Seitenbild konnte nicht angezeigt werden.", true);
      };
      img.src = uri;
    } else {
      state.noImage = true;
      setStatus("Das Tool-Ergebnis enthält kein Seitenbild.", true);
    }
    setNote("");
    refreshControls();
    refreshText();
    notifySize();
  }
  function effectiveTotal() { return state.total + state.pendingPages; }
  function isPending(page) { return page > state.total; }
  function renderPending() {
    // A locally-added page that does not exist on the device yet. We render a
    // blank page sized to the document's paper aspect ratio so the user can draw
    // on it immediately; Save materializes it (remarkable_author add_page) and
    // then writes the cached strokes. Nothing touches the device until Save.
    var m = $("pagecol");
    m.innerHTML = "";
    var stage = document.createElement("div");
    stage.className = "stage";
    var page = document.createElement("div");
    page.className = "blankpage";
    page.style.width = state.paperW + "px";
    page.style.aspectRatio = state.paperW + " / " + state.paperH;
    var cv = document.createElement("canvas");
    cv.className = "ink";
    stage.appendChild(page);
    stage.appendChild(cv);
    m.appendChild(stage);
    state.img = null;
    state.stageEl = page;
    state.natW = state.paperW; state.natH = state.paperH;
    state.canvas = cv;
    bindDrawing(cv);
    sizeOverlay(); redrawOverlay(); notifySize();
    refreshControls();
  }
  function notifySize() {
    // Report an explicit height derived from the host-given width and the
    // page's natural aspect ratio. Using document.body.scrollHeight is
    // circular here (the page box is max-width:100%, so its height depends on
    // the width the host gives us, which the host is in turn deriving from our
    // reported height) and collapses the view to a thin strip in some hosts.
    var w = document.body.scrollWidth || document.documentElement.clientWidth;
    var h = document.body.scrollHeight;
    var head = document.querySelector("header");
    var foot = $("footer");
    var chrome = (head ? head.offsetHeight : 0) + (foot ? foot.offsetHeight : 0);
    var cw = document.body.clientWidth || w;
    var panelH = state.textOpen ? $("textpanel").offsetHeight : 0;
    var wide = cw >= 700;
    var availW = Math.max(80, cw - 32); // main padding
    if (state.textOpen && wide) availW = Math.max(80, (cw - 48) * 0.62);
    var dispH = 0;
    if (state.natW && state.natH) {
      var dispW = Math.min(availW, state.natW);
      dispH = state.natH * (dispW / state.natW);
    } else if (!state.noImage && state.img === null && !state.stageEl) {
      dispH = 120; // status text only
    }
    if (state.natW && state.natH || panelH) {
      var body = (state.textOpen && !wide) ? dispH + panelH + 16 : Math.max(dispH, panelH);
      h = Math.ceil(chrome + body + 32);
    }
    notify("ui/notifications/size-changed", { width: w, height: Math.max(h, 160) });
  }
  function updateDisplayModeButton() {
    // Offer the control in any app host once the handshake completes. We attempt
    // the request optimistically (some hosts honor fullscreen without advertising
    // it in availableDisplayModes) and self-correct: a declined request sets
    // fullscreenUnsupported, hiding the button so we never leave a dead control.
    var btn = $("full");
    btn.hidden = !(state.appReady && !state.fullscreenUnsupported);
    btn.textContent = state.displayMode === "fullscreen" ? "Vollbild beenden" : "Vollbild";
  }
  function applyTheme(theme) {
    if (theme !== "light" && theme !== "dark") return;
    document.documentElement.setAttribute("data-theme", theme);
    document.documentElement.style.colorScheme = theme;
  }
  function applyHostContext(hc) {
    if (!hc) return;
    if (Array.isArray(hc.availableDisplayModes)) state.displayModes = hc.availableDisplayModes;
    if (hc.displayMode) state.displayMode = hc.displayMode;
    applyTheme(hc.theme);
    var st = hc.styles;
    if (st && st.variables) {
      for (var k in st.variables) {
        if (st.variables[k]) document.documentElement.style.setProperty(k, st.variables[k]);
      }
    }
    if (st && st.css && st.css.fonts) {
      var fs = $("host-fonts");
      if (!fs) {
        fs = document.createElement("style");
        fs.id = "host-fonts";
        document.head.appendChild(fs);
      }
      fs.textContent = st.css.fonts;
    }
    updateDisplayModeButton();
    sizeOverlay(); redrawOverlay(); notifySize();
  }

  // ---- Drawing: a client-side per-page stroke cache (the transaction buffer).
  // Strokes accumulate locally; nothing touches the device until Save flushes
  // them through remarkable_author(method:"draw"). Cancel discards the cache.
  function pageStrokes() {
    if (!state.cache[state.page]) state.cache[state.page] = [];
    return state.cache[state.page];
  }
  function totalCached() {
    var n = 0;
    for (var k in state.cache) { if (state.cache[k]) n += state.cache[k].length; }
    return n;
  }
  function penTool() { return $("tool").value; }
  function penColor() { return $("color").value; }
  function colorCss(c) {
    return ({ black: "#111", gray: "#888", red: "#e23", blue: "#36c",
      yellow: "rgba(240,220,60,.45)" })[c] || "#111";
  }
  function ptOf(e) {
    var r = state.canvas.getBoundingClientRect();
    var nx = (e.clientX - r.left) / r.width;
    var ny = (e.clientY - r.top) / r.height;
    return [Math.max(0, Math.min(1, nx)), Math.max(0, Math.min(1, ny))];
  }
  function sizeOverlay() {
    var el = state.stageEl, cv = state.canvas;
    if (!el || !cv) return;
    var w = el.clientWidth, h = el.clientHeight;
    cv.width = w; cv.height = h;
    cv.style.width = w + "px"; cv.style.height = h + "px";
    cv.style.pointerEvents = state.drawing ? "auto" : "none";
  }
  function drawPoly(ctx, stroke, w, h) {
    var pts = stroke.points;
    if (!pts || !pts.length) return;
    ctx.lineJoin = ctx.lineCap = "round";
    ctx.strokeStyle = colorCss(stroke.color);
    ctx.lineWidth = stroke.tool === "highlighter" ? 16 : 2.5;
    ctx.beginPath();
    for (var i = 0; i < pts.length; i++) {
      var x = pts[i][0] * w, y = pts[i][1] * h;
      if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    }
    ctx.stroke();
  }
  function redrawOverlay() {
    var cv = state.canvas;
    if (!cv) return;
    var ctx = cv.getContext("2d");
    ctx.clearRect(0, 0, cv.width, cv.height);
    var list = state.cache[state.page] || [];
    for (var i = 0; i < list.length; i++) drawPoly(ctx, list[i], cv.width, cv.height);
    if (state.cur) drawPoly(ctx, state.cur, cv.width, cv.height);
  }
  function bindDrawing(cv) {
    cv.onpointerdown = function (e) {
      if (!state.drawing || state.busy) return;
      try { cv.setPointerCapture(e.pointerId); } catch (err) {}
      state.cur = { points: [ptOf(e)], tool: penTool(), color: penColor() };
      e.preventDefault();
    };
    cv.onpointermove = function (e) {
      if (!state.cur) return;
      state.cur.points.push(ptOf(e));
      redrawOverlay();
    };
    function endStroke() {
      if (!state.cur) return;
      if (state.cur.points.length >= 2) pageStrokes().push(state.cur);
      state.cur = null;
      redrawOverlay();
      refreshControls();
    }
    cv.onpointerup = endStroke;
    cv.onpointercancel = endStroke;
  }
  function setDrawing(on) {
    state.drawing = on;
    if (state.canvas) state.canvas.style.pointerEvents = on ? "auto" : "none";
    refreshControls();
  }
  function undo() {
    var list = pageStrokes();
    if (list.length) { list.pop(); redrawOverlay(); refreshControls(); }
  }
  function cancelEdits() {
    state.cache = {};
    state.cur = null;
    var wasPending = isPending(state.page);
    state.pendingPages = 0;
    if (wasPending) {
      // We were viewing a discarded pending page; fall back to the last real page.
      goto(state.total);
      return;
    }
    redrawOverlay();
    refreshControls();
  }
  function saveEdits() {
    if (state.busy) return;
    if (totalCached() === 0 && state.pendingPages === 0) return;
    var pendingToAdd = state.pendingPages;
    var pages = [];
    for (var k in state.cache) {
      if (state.cache[k] && state.cache[k].length) pages.push(parseInt(k, 10));
    }
    pages.sort(function (a, b) { return a - b; });
    state.busy = true;
    refreshControls();
    function fail(msg) {
      state.busy = false;
      setNote("Speichern fehlgeschlagen: " + msg, "err");
      refreshControls();
    }
    // Phase B: write the cached strokes for every dirty page.
    function drawNext(i) {
      if (i >= pages.length) {
        state.cache = {};
        state.busy = false;
        goto(state.page); // re-render to show the strokes baked by the device render
        return;
      }
      var pg = pages[i];
      rpc("tools/call", {
        name: "remarkable_author",
        arguments: {
          method: "draw",
          document: state.document, page: pg,
          strokes: state.cache[pg], ui_submitted: true,
        },
      }).then(function (result) {
        var out = digText(result);
        if (out && out._error) { fail(out._error.message); return; }
        drawNext(i + 1);
      }).catch(function (err) {
        fail(msgOf(err));
      });
    }
    // Phase A: materialize the locally-added blank pages on the device first, so
    // the page numbers the strokes target actually exist before we draw on them.
    var added = 0;
    function addNext() {
      if (added >= pendingToAdd) {
        state.total += pendingToAdd;
        state.pendingPages = 0;
        drawNext(0);
        return;
      }
      added++;
      rpc("tools/call", {
        name: "remarkable_author",
        arguments: { method: "add_page", document: state.document, ui_submitted: true },
      }).then(function (result) {
        var out = digText(result);
        if (out && out._error) { fail(out._error.message); return; }
        addNext();
      }).catch(function (err) {
        fail(msgOf(err));
      });
    }
    addNext();
  }
  function refreshControls() {
    var w = !!state.writable;
    var dirty = totalCached() > 0 || state.pendingPages > 0;
    var total = effectiveTotal();
    $("pageinfo").textContent =
      state.page + " / " + total + (isPending(state.page) ? " (neu)" : "");
    // Lock page navigation while drawing so strokes can't be stranded on a page
    // the user has navigated away from. They click "Fertig" to move pages.
    var navLock = state.busy || state.drawing;
    $("prev").disabled = navLock || state.page <= 1;
    $("next").disabled = navLock || state.page >= total;
    var hasDoc = !!state.document && !state.noImage;
    var orig = $("orig");
    orig.hidden = !hasDoc;
    orig.disabled = state.busy || state.fullRes || isPending(state.page);
    var tt = $("texttoggle");
    tt.hidden = !hasDoc;
    tt.disabled = state.busy || isPending(state.page);
    var addBtn = $("addpage");
    // +Seite only applies to native notebooks (PDFs/EPUBs have fixed pages).
    addBtn.hidden = !(w && state.fileType === "notebook");
    addBtn.disabled = state.busy || state.drawing;
    var drawBtn = $("draw");
    drawBtn.hidden = !w;
    drawBtn.textContent = state.drawing ? "Fertig" : "Zeichnen";
    $("tools").hidden = !(w && state.drawing);
    $("undo").disabled = state.busy || pageStrokes().length === 0;
    var save = $("save");
    var cancel = $("cancel");
    save.hidden = cancel.hidden = !w;
    save.disabled = state.busy || !dirty;
    cancel.disabled = state.busy || !dirty;
    var fm = $("foot-mode");
    if (!w) {
      // Distinguish the two reasons a page isn't writable so the canvas message
      // matches what the draw tool would return: read-only MODE vs non-SSH
      // TRANSPORT (write is on, but native write-back needs the SSH transport).
      fm.className = "";
      if (state.writeMode && state.transport && state.transport !== "ssh") {
        fm.textContent =
          "View-only over this connection — connect via SSH (USB cable + SSH enabled) to draw.";
      } else {
        fm.textContent = "Read-only viewer";
      }
    } else if (dirty) {
      var parts = [];
      if (state.pendingPages > 0) parts.push(state.pendingPages + " neue Seite(n)");
      if (totalCached() > 0) parts.push(totalCached() + " Strich(e)");
      fm.className = "dirty";
      fm.textContent = parts.join(" + ") +
        " ungespeichert – Speichern schreibt auf dein reMarkable.";
    } else {
      fm.className = "";
      fm.textContent =
        "Zeichenmodus – Striche werden beim Speichern auf dein reMarkable geschrieben.";
    }
    $("foot-meta").textContent = state.imgInfo ? "· " + state.imgInfo : "";
    $("ocr").disabled = state.textBusy || state.busy || !state.document;
  }

  function addPage() {
    if (state.busy || state.drawing) return;
    if (!(state.writable && state.fileType === "notebook")) return;
    state.pendingPages++;
    goto(effectiveTotal()); // navigate to the newly added (pending) page
  }

  // Fetch a page via the app-only tool; if that call itself errors, fall back
  // once to the model-visible remarkable_canvas tool. Resolves to the
  // structuredContent or rejects with a readable Error.
  function fetchPage(page, extra) {
    var args = { document: state.document, page: page };
    for (var k in (extra || {})) args[k] = extra[k];
    return rpc("tools/call", { name: "remarkable_canvas_page", arguments: args })
      .catch(function () {
        return rpc("tools/call", {
          name: "remarkable_canvas",
          arguments: { document: state.document, page: page },
        });
      })
      .then(function (result) {
        var d = digOut(result);
        if (d && !d._error && !d.error) return d;
        throw new Error(errMsg(result) || "Das Tool lieferte keine Seitendaten.");
      }, function (err) {
        throw new Error(msgOf(err));
      });
  }

  function goto(page, extra) {
    if (state.busy || !state.document) return;
    if (page < 1 || page > effectiveTotal()) return;
    if (isPending(page)) {
      // A locally-added page that isn't on the device yet — render it blank.
      state.page = page;
      renderPending();
      return;
    }
    state.busy = true;
    setNote("Lade Seite " + page + "…");
    refreshControls();
    var args = extra || {};
    if (state.textOpen && !("include_text" in args)) args.include_text = true;
    fetchPage(page, args).then(function (d) {
      state.busy = false;
      render(d);
    }).catch(function (err) {
      state.busy = false;
      setNote("");
      setStatus("Seite konnte nicht geladen werden: " + msgOf(err), true);
      refreshControls();
    });
  }

  function loadText(withOcr) {
    if (state.textBusy || !state.document) return;
    state.textBusy = true;
    setNote(withOcr ? "Erkenne Handschrift…" : "Lade Text…");
    refreshText();
    var args = { include_text: true };
    if (withOcr) args.include_ocr = true;
    var page = state.page;
    fetchPage(page, args).then(function (d) {
      state.textBusy = false;
      setNote("");
      if (state.page === page) applyText(d);
      refreshText();
    }).catch(function (err) {
      state.textBusy = false;
      setNote("Text konnte nicht geladen werden: " + msgOf(err), "err");
      refreshText();
    });
  }
  function toggleText() {
    state.textOpen = !state.textOpen;
    refreshText();
    notifySize();
    if (state.textOpen && (!state.text.loaded || state.text.page !== state.page)) loadText(false);
  }
  function correctionText() {
    var t = $("textarea").value;
    return "Korrektur zu " + (state.docName || state.document) + ", Seite " +
      state.page + ":" + NL + t;
  }
  function sendCorrection(kind) {
    if (!state.text.loaded) return;
    var text = correctionText();
    var req;
    if (kind === "context") {
      req = rpc("ui/update-model-context", {
        content: [{ type: "text", text: text }],
        structuredContent: {
          document: state.document, page: state.page,
          corrected_text: $("textarea").value,
          original_text: state.text.original, text_source: state.text.source,
        },
      });
    } else {
      req = rpc("ui/message", { role: "user", content: { type: "text", text: text } });
    }
    setNote("Sende…");
    req.then(function () {
      setNote(kind === "context" ? "Korrektur übernommen." : "Ins Gespräch gesendet.", "ok");
    }).catch(function (err) {
      setNote("Senden fehlgeschlagen: " + msgOf(err), "err");
    });
  }

  $("prev").onclick = function () { goto(state.page - 1); };
  $("next").onclick = function () { goto(state.page + 1); };
  $("orig").onclick = function () { goto(state.page, { full_resolution: true }); };
  $("texttoggle").onclick = toggleText;
  $("ocr").onclick = function () { loadText(true); };
  $("apply").onclick = function () { sendCorrection("context"); };
  $("send").onclick = function () { sendCorrection("message"); };
  $("addpage").onclick = addPage;
  $("draw").onclick = function () { setDrawing(!state.drawing); };
  $("undo").onclick = undo;
  $("save").onclick = saveEdits;
  $("cancel").onclick = cancelEdits;
  $("full").onclick = function () {
    var want = state.displayMode === "fullscreen" ? "inline" : "fullscreen";
    rpc("ui/request-display-mode", { mode: want }).then(function (res) {
      // Host returns the mode actually set (may differ from the request).
      if (res && res.mode) state.displayMode = res.mode;
      if (want === "fullscreen" && state.displayMode !== "fullscreen") {
        // Host accepted the call but didn't switch -> treat as unsupported.
        state.fullscreenUnsupported = true;
        setNote("Dieser Client unterstützt keinen Vollbildmodus.");
      }
      updateDisplayModeButton();
      sizeOverlay(); redrawOverlay(); notifySize();
    }).catch(function () {
      state.fullscreenUnsupported = true;
      setNote("Dieser Client unterstützt keinen Vollbildmodus.");
      updateDisplayModeButton();
    });
  };

  window.addEventListener("message", function (event) {
    var msg = event.data;
    if (!msg || msg.jsonrpc !== "2.0") return;
    if (msg.id !== undefined && !msg.method && (("result" in msg) || ("error" in msg))) {
      var p = pending[msg.id];
      if (p) {
        delete pending[msg.id];
        if (msg.error) p.reject(msg.error); else p.resolve(msg.result);
      }
      return;
    }
    // Host-initiated requests. ui/resource-teardown is sent before the View is
    // removed; acknowledge so the host isn't left waiting. ping must be answered.
    if (msg.id !== undefined && msg.method) {
      if (msg.method === "ui/resource-teardown" || msg.method === "ping") {
        post({ jsonrpc: "2.0", id: msg.id, result: {} });
      } else {
        post({ jsonrpc: "2.0", id: msg.id,
          error: { code: -32601, message: "Method not found: " + msg.method } });
      }
      return;
    }
    // Input/result asymmetry (per the MCP Apps spec): tool-input params are
    // wrapped as { arguments: {...} } (the document/page the tool was called
    // with), while tool-result params are a bare CallToolResult carrying the
    // rendered page in structuredContent. Handle them separately.
    if (msg.method === "ui/notifications/tool-input" ||
        msg.method === "ui/notifications/tool-input-partial") {
      var args = (msg.params && msg.params.arguments) || {};
      if (args.document) state.document = args.document;
      if (args.page) state.page = args.page;
      return;
    }
    if (msg.method === "ui/notifications/tool-result") {
      var d = digOut(msg.params);
      if (d) render(d);
      else setStatus(errMsg(msg.params) || "Das Tool-Ergebnis enthält keine Seitendaten.", true);
      return;
    }
    if (msg.method === "ui/notifications/tool-cancelled") {
      var why = msg.params && msg.params.reason;
      setStatus("Abgebrochen" + (why ? ": " + why : "."), true);
      return;
    }
    if (msg.method === "ui/notifications/host-context-changed") {
      // Host pushes partial context updates (theme, styles, displayMode,
      // available modes, resize).
      applyHostContext(msg.params || {});
      return;
    }
  });

  window.addEventListener("resize", function () { sizeOverlay(); redrawOverlay(); notifySize(); });

  // Handshake (SEP-1865): announce the app and the display modes it can use,
  // apply the host context from the reply, then signal readiness. The host
  // sends nothing to the View before it receives `initialized`.
  var initParams = {
    protocolVersion: "2026-01-26",
    appInfo: { name: "remarkable-canvas", version: "2" },
    appCapabilities: { availableDisplayModes: ["inline", "fullscreen"] },
    clientInfo: { name: "remarkable-canvas", version: "2" }, // older hosts
  };
  rpc("ui/initialize", initParams).then(function (res) {
    state.appReady = true;
    if (res && res.hostContext) applyHostContext(res.hostContext);
    updateDisplayModeButton();
    notify("ui/notifications/initialized", {});
  }).catch(function () {
    // Some hosts push tool-input/result without a handshake reply; that's fine.
    state.appReady = true;
    notify("ui/notifications/initialized", {});
    updateDisplayModeButton();
  });
})();
</script>
</body>
</html>
"""


# Long-edge cap for the preview image carried in structuredContent. The full
# render (~2048 px long edge) is only sent when the app asks for it
# (remarkable_canvas_page(full_resolution=True)).
PREVIEW_MAX_EDGE = 1200
PREVIEW_JPEG_QUALITY = 82


def _encode_page_image(png_data: bytes, full_resolution: bool) -> dict:
    """Encode the rendered page for structuredContent.

    Full resolution returns the render untouched (PNG). Otherwise the page is
    downscaled to ``PREVIEW_MAX_EDGE`` on its long edge, converted to grayscale
    when all channels are identical (typical ink on paper), and encoded as both
    an optimized PNG and a JPEG; the smaller one wins. Any imaging failure falls
    back to the original PNG so the page is never lost.

    Returns ``{"bytes", "mime", "width", "height", "full_resolution"}``.
    """
    import io

    try:
        from PIL import Image, ImageChops

        with Image.open(io.BytesIO(png_data)) as src:
            src.load()
            size = src.size
            if full_resolution:
                return {
                    "bytes": png_data,
                    "mime": "image/png",
                    "width": size[0],
                    "height": size[1],
                    "full_resolution": True,
                }
            im = src.convert("RGB")

        if max(im.size) > PREVIEW_MAX_EDGE:
            im.thumbnail((PREVIEW_MAX_EDGE, PREVIEW_MAX_EDGE), Image.LANCZOS)
        r, g, b = im.split()
        if (
            ImageChops.difference(r, g).getbbox() is None
            and ImageChops.difference(g, b).getbbox() is None
        ):
            im = r  # pure gray: one channel carries everything

        png_buf = io.BytesIO()
        im.save(png_buf, format="PNG", optimize=True)
        jpg_buf = io.BytesIO()
        im.save(jpg_buf, format="JPEG", quality=PREVIEW_JPEG_QUALITY, optimize=True)
        png_bytes, jpg_bytes = png_buf.getvalue(), jpg_buf.getvalue()
        if len(jpg_bytes) < len(png_bytes):
            data, mime = jpg_bytes, "image/jpeg"
        else:
            data, mime = png_bytes, "image/png"
        return {
            "bytes": data,
            "mime": mime,
            "width": im.size[0],
            "height": im.size[1],
            "full_resolution": False,
        }
    except Exception:
        logger.debug("Preview encoding failed; sending the original render.", exc_info=True)
        return {
            "bytes": png_data,
            "mime": "image/png",
            "width": None,
            "height": None,
            "full_resolution": True,
        }


def _page_has_annotation_layer(zip_path, page: int) -> bool:
    """Whether cPages page ``page`` has its own ``.rm`` layer in the zip."""
    import json
    import zipfile

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            names = zf.namelist()
            content = next((n for n in names if n.endswith(".content")), None)
            if content is None:
                return False
            data = json.loads(zf.read(content).decode("utf-8"))
        pages = (data.get("cPages") or {}).get("pages")
        if isinstance(pages, list):
            ids = [p.get("id") for p in pages if isinstance(p, dict)]
        else:
            ids = [p for p in data.get("pages") or [] if isinstance(p, str)]
        if not 1 <= page <= len(ids) or not ids[page - 1]:
            return False
        return any(n.endswith(f"{ids[page - 1]}.rm") for n in names)
    except Exception:
        return False


def _extract_page_text(zip_path, page: int) -> dict:
    """Cheap per-page text: typed text, PDF text layer and highlights.

    No OCR here (see _ocr_page_png). Returns
    ``{"typed": str, "pdf": str, "highlights": [str]}``.
    """
    import tempfile
    import zipfile
    from pathlib import Path

    from remarkable_mcp.extract import (
        _extract_page_annotations,
        _get_ordered_rm_files,
        _resolve_pdf_page_index,
        _select_rm_file_for_page,
        extract_text_from_rm_file,
    )

    typed: list = []
    highlights: list = []
    pdf_text = ""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir_path = Path(tmpdir)
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(tmpdir_path)

        rm_file = _select_rm_file_for_page(tmpdir_path, _get_ordered_rm_files(tmpdir_path), page)
        if rm_file is not None and rm_file.exists():
            typed = extract_text_from_rm_file(rm_file)
            highlights = _extract_page_annotations(rm_file)[0]

        pdf_files = list(tmpdir_path.glob("**/*.pdf"))
        if pdf_files:
            index = _resolve_pdf_page_index(tmpdir_path, page)
            if index is not None:
                import fitz

                stems = {p.stem for p in tmpdir_path.glob("*.content")}
                matching = [p for p in pdf_files if p.stem in stems]
                pdf_path = matching[0] if matching else sorted(pdf_files)[0]
                with fitz.open(pdf_path) as doc:
                    if 0 <= index < len(doc):
                        pdf_text = doc[index].get_text().strip()

    return {"typed": "\n".join(typed).strip(), "pdf": pdf_text, "highlights": highlights}


def _ocr_page_png(png_data: bytes) -> Optional[str]:
    """OCR one rendered page with the configured backend (opt-in only)."""
    import os
    import tempfile
    from pathlib import Path

    from remarkable_mcp.extract import get_ocr_backend
    from remarkable_mcp.tools import _ocr_png_google_vision, _ocr_png_tesseract

    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
        tmp.write(png_data)
        path = Path(tmp.name)
    try:
        backend = get_ocr_backend()
        text = None
        if backend == "google" or (backend == "auto" and os.environ.get("GOOGLE_VISION_API_KEY")):
            text = _ocr_png_google_vision(path)
        if text is None:
            text = _ocr_png_tesseract(path)
        return text
    finally:
        path.unlink(missing_ok=True)


async def _render_canvas_page(
    document: str,
    page: int,
    ctx: Optional[Context],
    *,
    embed_image: Optional[bool] = None,
    full_resolution: bool = False,
    include_text: bool = False,
    include_ocr: bool = False,
):
    """Resolve a document, render the requested page, and build the app payload.

    Returns a CallToolResult with a text digest for the model and
    structuredContent (the data the canvas app reads). The full PNG is embedded
    in ``content`` only when ``embed_image`` is true (default: when the client
    is not app-capable, so it still sees the page).
    On failure returns a make_error JSON string. Mirrors remarkable_image by
    converting unexpected transport/auth errors into structured guidance rather
    than letting them surface as a bare exception string.
    """
    from remarkable_mcp.responses import make_error

    if embed_image is None:
        embed_image = ctx is None or not client_supports_apps(ctx)
    try:
        return await _render_canvas_page_impl(
            document,
            page,
            ctx,
            embed_image=embed_image,
            full_resolution=full_resolution,
            include_text=include_text,
            include_ocr=include_ocr,
        )
    except Exception as e:
        logger.exception("Canvas render failed")
        return make_error(
            error_type="canvas_failed",
            message=f"Failed to open canvas for '{document}': {e}",
            suggestion=(
                "Check remarkable_status() for connection/auth, then retry. "
                "You can also use remarkable_image to view the page directly."
            ),
        )


async def _render_canvas_page_impl(
    document: str,
    page: int,
    ctx: Optional[Context],
    *,
    embed_image: bool = True,
    full_resolution: bool = False,
    include_text: bool = False,
    include_ocr: bool = False,
):
    """Implementation behind _render_canvas_page (see that wrapper for errors)."""
    # Imported lazily to avoid any import-order coupling with tools.py, which is
    # imported before this module is registered.
    import tempfile
    from pathlib import Path

    from remarkable_mcp.api import (
        download_raw_file,
        get_active_transport,
        get_item_path,
        get_items_by_id,
        get_rmapi,
    )
    from remarkable_mcp.concurrency import run_blocking
    from remarkable_mcp.extract import (
        document_zip_has_pdf_underlay,
        find_similar_documents,
        get_background_color,
        get_document_file_type,
        get_document_page_count,
        render_mapped_pdf_page_from_document_zip,
        render_merged_page_from_document_zip,
        render_page_full_page_from_document_zip,
        render_tablet_pdf_page_to_png,
    )
    from remarkable_mcp.responses import make_error
    from remarkable_mcp.tools import (
        _apply_root_filter,
        _find_target_document,
        _get_root_path,
        _is_cloud_archived,
        _is_within_root,
    )

    background = await run_blocking(get_background_color)
    client = await run_blocking(get_rmapi)
    collection = await run_blocking(client.get_meta_items)
    items_by_id = get_items_by_id(collection)

    root = _get_root_path()
    documents = [item for item in collection if not item.is_folder and not _is_cloud_archived(item)]
    target_doc = _find_target_document(collection, items_by_id, document)

    if not target_doc:
        filtered_docs = [
            doc for doc in documents if _is_within_root(get_item_path(doc, items_by_id), root)
        ]
        similar = find_similar_documents(document, filtered_docs)
        search_term = document.split()[0] if document else "notes"
        return make_error(
            error_type="document_not_found",
            message=f"Document not found: '{document}'",
            suggestion=(
                f"Try remarkable_browse(query='{search_term}') to search, "
                "or remarkable_browse('/') to list all files."
            ),
            did_you_mean=similar if similar else None,
        )

    raw_doc = await run_blocking(client.download, target_doc)
    with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
        tmp.write(raw_doc)
        tmp_path = Path(tmp.name)

    text_info: dict = {}
    try:
        total_pages = await run_blocking(get_document_page_count, tmp_path)
        file_type = await run_blocking(get_document_file_type, tmp_path)
        if total_pages == 0:
            return make_error(
                error_type="no_pages",
                message=f"Document '{target_doc.VissibleName}' has no renderable pages.",
                suggestion=(
                    "This may be a PDF/EPUB without annotations. "
                    "Use remarkable_read() to extract text content instead."
                ),
            )
        if page < 1 or page > total_pages:
            return make_error(
                error_type="page_out_of_range",
                message=f"Page {page} does not exist. Document has {total_pages} page(s).",
                suggestion=f"Use page=1 to {total_pages} to view different pages.",
            )

        png_data = None
        paper_size = None
        render_source = None
        render_note = None

        # PDF-backed documents (typed or annotated PDFs/EPUBs): composite the
        # PDF underlay with the page's annotation layer. The full-page stroke
        # renderer below would otherwise draw a blank page for every cPages
        # entry without a .rm file and the PDF would never appear. A page with
        # no PDF underlay (user-added page) falls through to the stroke path.
        if await run_blocking(document_zip_has_pdf_underlay, tmp_path):
            merged, note = await run_blocking(
                render_merged_page_from_document_zip,
                tmp_path,
                page,
                background_color=background,
            )
            if merged is not None and (note is None or note.startswith("Annotation overlay")):
                png_data = merged
                render_note = note
                annotated = await run_blocking(_page_has_annotation_layer, tmp_path, page)
                render_source = "merged" if annotated else "pdf"

        # Notebooks (and PDF pages without an underlay): full-page render
        # addressed by cPages index (coherent with the write tool) so the
        # overlay's normalized coordinates map exactly onto stroke space and
        # blank pages still render. paper_size is the page's own coordinate
        # extent, surfaced so the model can draw in-bounds.
        if png_data is None:
            full = await run_blocking(
                render_page_full_page_from_document_zip,
                tmp_path,
                page,
                background_color=background,
            )
            if full is not None:
                png_data, paper_wh = full
                paper_size = [round(paper_wh[0]), round(paper_wh[1])]
                render_source = "strokes"
        if png_data is None:
            png_data, has_source_pdf = await run_blocking(
                render_mapped_pdf_page_from_document_zip, tmp_path, page
            )
            if png_data is None and not has_source_pdf:
                pdf_bytes = await run_blocking(download_raw_file, client, target_doc, "pdf")
                if pdf_bytes:
                    png_data = await run_blocking(render_tablet_pdf_page_to_png, pdf_bytes, page)
            if png_data is not None:
                render_source = "tablet_pdf"

        if png_data is None:
            return make_error(
                error_type="render_failed",
                message="Failed to render page to image.",
                suggestion=(
                    "The page may be empty, or local rendering dependencies may be "
                    "missing. Try remarkable_read() to extract text instead."
                ),
            )

        if include_text:
            # Text is best-effort: a failure here must never cost the image.
            try:
                parts = await run_blocking(_extract_page_text, tmp_path, page)
                text_info["page_highlights"] = parts["highlights"]
                sections = [("typed", parts["typed"]), ("pdf", parts["pdf"])]
                if include_ocr:
                    ocr = await run_blocking(_ocr_page_png, png_data)
                    sections.append(("ocr", (ocr or "").strip()))
                present = [(src, txt) for src, txt in sections if txt]
                text_info["page_text"] = "\n\n".join(txt for _, txt in present)
                text_info["text_source"] = present[0][0] if present else "none"
            except Exception as e:
                logger.debug("Canvas page text extraction failed", exc_info=True)
                text_info = {
                    "page_text": None,
                    "page_highlights": [],
                    "text_source": "none",
                    "text_error": f"{type(e).__name__}: {e}",
                }
    finally:
        tmp_path.unlink(missing_ok=True)

    doc_path = _apply_root_filter(get_item_path(target_doc, items_by_id))

    width_px = height_px = None
    try:
        import io

        from PIL import Image

        with Image.open(io.BytesIO(png_data)) as im:
            width_px, height_px = im.size
    except Exception:
        pass

    encoded = _encode_page_image(png_data, full_resolution)
    data_uri = f"data:{encoded['mime']};base64," + base64.b64encode(encoded["bytes"]).decode(
        "ascii"
    )

    from remarkable_mcp.write_tools import write_enabled

    transport = get_active_transport()
    write_mode = bool(write_enabled())
    # The canvas can write strokes back only over SSH (the filesystem transport),
    # and only when write mode is on. Surface both the combined `writable` flag
    # (Save/Draw/＋Page visibility) AND its two inputs (`write_mode`, `transport`)
    # so the app can explain WHY a page isn't writable — distinguishing read-only
    # mode from a non-SSH transport, mirroring the draw tool's own error.
    writable = write_mode and transport == "ssh"

    structured = {
        "document": doc_path,
        "document_name": target_doc.VissibleName,
        "page": page,
        "total_pages": total_pages,
        # Preview (or full render when full_resolution) as a data: URI; the
        # default MCP Apps CSP allows img-src data:. png_data_uri is kept as a
        # compatibility alias and may hold a JPEG (see image_mime).
        "image_data_uri": data_uri,
        "png_data_uri": data_uri,
        "image_mime": encoded["mime"],
        "image_bytes": len(encoded["bytes"]),
        "image_width_px": encoded["width"],
        "image_height_px": encoded["height"],
        "full_resolution": encoded["full_resolution"],
        "page_width_px": width_px,
        "page_height_px": height_px,
        "paper_size": paper_size,
        "render_source": render_source,
        "render_note": render_note,
        "file_type": file_type,
        "transport": transport,
        "write_mode": write_mode,
        "writable": writable,
    }
    if include_text:
        structured.update(text_info)

    # Audience split (MCP content annotations): the rendered page image is for the
    # USER (it's large base64 the model never needs to read), while a lean text
    # digest carries the page/doc/writable facts the model may want — keeping the
    # model's context free of the image blob. When the page is writable we also
    # give the model the drawable geometry + coordinate convention so it can
    # compose in-bounds strokes for remarkable_author(method="draw") without
    # seeing the image (it draws blind, so these bounds are how it stays on the
    # page).
    digest = (
        f"Page {page}/{total_pages} of '{target_doc.VissibleName}' "
        f"(transport={transport}, writable={'yes' if writable else 'no'})."
    )
    if writable and paper_size:
        digest += (
            f" Drawable page area is {paper_size[0]}x{paper_size[1]} in the page's own"
            ' coordinate units. To draw, call remarkable_author(method="draw", document,'
            " page, strokes) where each stroke's points are normalized [0,1] from the"
            " page's TOP-LEFT (x rightwards, y downwards); they map onto this exact page."
            " Pass many strokes in one call."
        )
    elif writable:
        digest += (
            ' To draw, call remarkable_author(method="draw", document, page, strokes)'
            " with points normalized [0,1] from the page's TOP-LEFT."
        )
    if writable and file_type == "notebook":
        digest += (
            " To append a blank page to this notebook, call"
            ' remarkable_author(method="add_page", document).'
        )
    if embed_image:
        digest += " The rendered page image is attached for the user."
    else:
        digest += (
            " The page is shown to the user in the interactive canvas; the image is"
            " not included here (use remarkable_image or remarkable_read to inspect it)."
        )
    content: list = [
        types.TextContent(
            type="text",
            text=digest,
            annotations=types.Annotations(audience=["assistant"]),
        )
    ]
    if embed_image:
        png_base64 = base64.b64encode(png_data).decode("utf-8")
        resource_uri = f"remarkableimg:///{doc_path.lstrip('/')}.page-{page}.png"
        content.append(
            types.EmbeddedResource(
                type="resource",
                resource=types.BlobResourceContents(
                    uri=resource_uri, mime_type="image/png", blob=png_base64
                ),
                annotations=types.Annotations(audience=["user"]),
            )
        )
    return types.CallToolResult(content=content, structured_content=structured)


def register_app_tools():
    """Register the interactive canvas app resource and tool with the server.

    ``mcp`` is imported here rather than at module load so that importing
    ``app_canvas`` never triggers ``server`` (which imports this module and
    registers these tools). That avoids a circular import when ``app_canvas``
    happens to be imported before ``server``.
    """
    from remarkable_mcp.server import mcp

    # _meta.ui per SEP-1865. No csp: the app loads nothing external and the
    # default CSP already allows data: images. prefersBorder=False because the
    # canvas draws its own page frame/toolbar chrome edge to edge.
    @mcp.resource(
        CANVAS_RESOURCE_URI,
        mime_type=APP_UI_MIME,
        meta={"ui": {"prefersBorder": False}},
    )
    def remarkable_canvas_ui() -> str:
        """HTML for the reMarkable interactive canvas app (MCP Apps surface)."""
        return _CANVAS_HTML

    @mcp.tool(
        structured_output=False,
        annotations=CANVAS_ANNOTATIONS,
        meta={
            "ui": {
                "resourceUri": CANVAS_RESOURCE_URI,
                "visibility": ["model", "app"],
                "preferredDisplayMode": "inline",
            },
            # ChatGPT/OpenAI Apps SDK legacy alias for the output template.
            "openai/outputTemplate": CANVAS_RESOURCE_URI,
        },
    )
    async def remarkable_canvas(
        document: str,
        page: int = 1,
        ctx: Optional[Context] = None,
    ):
        """
        <usecase>Open a reMarkable page in an interactive canvas viewer.</usecase>
        <instructions>
        Renders a notebook or document page and, in clients that support MCP Apps
        interactive UI, opens a canvas viewer that lets the user page through the
        document. This is the entry point for the interactive viewer.

        The canvas is currently a read-only viewer (render + page navigation).
        For plain image extraction without the interactive surface, use
        remarkable_image instead.

        Clients that do not support MCP Apps still get the rendered page back as
        an embedded PNG image, so this tool is useful everywhere; it just won't
        open the interactive panel.
        </instructions>
        <parameters>
        - document: Document name or path (use remarkable_browse to find documents)
        - page: Page number to open (default: 1, 1-indexed)
        </parameters>
        <examples>
        - remarkable_canvas("Meeting Notes")
        - remarkable_canvas("/Work/Sketches/Wireframe", page=3)
        </examples>
        """
        # App-capable clients render the page in the canvas, so the model only
        # gets the text digest; everyone else also gets the embedded PNG.
        embed = ctx is None or not client_supports_apps(ctx)
        return await _render_canvas_page(document, page, ctx, embed_image=embed)

    @mcp.tool(
        structured_output=False,
        annotations=CANVAS_ANNOTATIONS,
        meta={"ui": {"resourceUri": CANVAS_RESOURCE_URI, "visibility": ["app"]}},
    )
    async def remarkable_canvas_page(
        document: str,
        page: int = 1,
        full_resolution: bool = False,
        include_text: bool = False,
        include_ocr: bool = False,
        ctx: Optional[Context] = None,
    ):
        """
        <usecase>App-only page fetch for the reMarkable canvas (hidden from the
        model via _meta.ui.visibility=["app"]).</usecase>
        <instructions>
        Returns the same structuredContent as remarkable_canvas for the given
        page; content is only a short text digest (no embedded image).
        </instructions>
        <parameters>
        - document, page: as for remarkable_canvas
        - full_resolution: send the full render instead of the preview
        - include_text: add page_text, page_highlights and text_source (typed
          text / PDF text layer)
        - include_ocr: with include_text, also OCR this page with the configured
          backend
        </parameters>
        """
        return await _render_canvas_page(
            document,
            page,
            ctx,
            embed_image=False,
            full_resolution=full_resolution,
            include_text=include_text,
            include_ocr=include_ocr,
        )

    logger.info("Registered interactive canvas app (ui=%s).", CANVAS_RESOURCE_URI)
