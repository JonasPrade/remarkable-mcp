// Bridge test for the reMarkable canvas MCP App.
// Usage: node run.js CANVAS_HTML FIXTURES_JSON   (needs the `playwright` module)
// Loads the app in a sandboxed iframe with the SEP-1865 default CSP and plays
// the host side of the postMessage JSON-RPC bridge.
const fs = require("fs");
const { chromium } = require("playwright");

const [htmlPath, fxPath] = process.argv.slice(2);
const FX = JSON.parse(fs.readFileSync(fxPath, "utf8"));
const CSP = "default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; " +
  "img-src 'self' data:; media-src 'self' data:; connect-src 'none'; frame-src 'none'; " +
  "object-src 'none'; base-uri 'self'";
const WATCH = "<script>window.addEventListener('securitypolicyviolation',function(e){" +
  "window.parent.postMessage({harness:'csp',directive:e.violatedDirective,uri:e.blockedURI},'*');});</script>";
const APP = fs.readFileSync(htmlPath, "utf8").replace(
  "<head>", "<head><meta http-equiv=\"Content-Security-Policy\" content=\"" + CSP + "\">" + WATCH);

// Host side, runs in the parent page.
const HOST_JS = `
window.H = { log: [], calls: [], flags: {}, initialized: false, csp: [], hostContext: {theme: "light"},
  initParams: null, early: false };
const iframe = document.getElementById("app");
function reply(id, result, error) {
  iframe.contentWindow.postMessage(error ? {jsonrpc:"2.0",id,error} : {jsonrpc:"2.0",id,result}, "*");
}
H.send = function (method, params, id) {
  if (!H.initialized) H.early = true;   // host must not talk before 'initialized'
  const m = {jsonrpc:"2.0", method, params};
  if (id !== undefined) m.id = id;
  iframe.contentWindow.postMessage(m, "*");
};
function errRes(msg) {
  return {isError:true, content:[{type:"text", text: JSON.stringify({_error:{type:"error", message:msg, suggestion:"x"}})}]};
}
function page(args, name) {
  const d = H.fx[args.document];
  if (!d) return errRes("Dokument nicht gefunden: " + args.document);
  const p = d.pages[args.page - 1];
  if (!p) return errRes("Seite nicht vorhanden: " + args.page);
  if (H.flags.notFoundAfterFirst && args.page > 1) return errRes("Dokument nicht gefunden: " + args.document);
  const full = !!args.full_resolution;
  const sc = {document: d.name, document_name: d.name, page: args.page, total_pages: d.pages.length,
    image_data_uri: full ? p.full : p.img, png_data_uri: full ? p.full : p.img, image_mime: "image/png",
    image_bytes: 1000, image_width_px: p.w * (full ? 2 : 1), image_height_px: p.h * (full ? 2 : 1),
    full_resolution: full, page_width_px: 1404, page_height_px: 1872, paper_size: [1404, 1872],
    render_source: d.render_source, render_note: "", file_type: d.file_type, transport: "cloud",
    write_mode: true, writable: false};
  if (args.include_text) {
    sc.page_text = args.include_ocr ? p.ocr : p.text;
    sc.page_highlights = [];
    sc.text_source = args.include_ocr ? "ocr" : d.text_source;
  }
  return {content: [{type:"text", text: "Seite " + args.page}], structuredContent: sc};
}
H.toolResult = function (doc, pg, args) { return page(Object.assign({document: doc, page: pg}, args||{})); };
window.addEventListener("message", (e) => {
  if (e.source !== iframe.contentWindow) return;
  const m = e.data;
  if (m && m.harness === "csp") { H.csp.push(m); return; }
  H.log.push(m);
  if (!m || m.jsonrpc !== "2.0") return;
  if (m.method === "ui/initialize") {
    H.initParams = m.params;
    reply(m.id, {protocolVersion: "2026-01-26", hostInfo: {name: "fake", version: "1"},
      hostCapabilities: {serverTools: {}}, hostContext: H.hostContext});
  } else if (m.method === "ui/notifications/initialized") {
    H.initialized = true;
  } else if (m.method === "tools/call") {
    H.calls.push({name: m.params.name, args: m.params.arguments});
    const f = H.flags;
    if (m.params.name === "remarkable_canvas_page" && (f.pageToolError || f.allErrors))
      return reply(m.id, null, {code: -32601, message: "Tool remarkable_canvas_page nicht verfuegbar"});
    if (m.params.name === "remarkable_canvas" && f.allErrors)
      return reply(m.id, null, {code: -32000, message: "Verbindung zum Tablet verloren"});
    reply(m.id, page(m.params.arguments));
  } else if (m.method === "ui/update-model-context" || m.method === "ui/message") {
    reply(m.id, {});
  } else if (m.id !== undefined && m.method === "ui/request-display-mode") {
    reply(m.id, {mode: "inline"});
  } else if (m.id !== undefined && m.method) {
    reply(m.id, {});
  }
});
`;

let browser;
const results = [];
async function open(opts) {
  opts = opts || {};
  const ctx = await browser.newContext({ viewport: { width: opts.width || 900, height: 900 },
    colorScheme: opts.colorScheme || "light" });
  const page = await ctx.newPage();
  const consoleCsp = [];
  page.on("console", (m) => { if (/Content Security Policy|Refused to/i.test(m.text())) consoleCsp.push(m.text()); });
  await page.setContent('<!doctype html><body><iframe id="app" sandbox="allow-scripts" style="width:880px;height:800px"></iframe></body>');
  await page.evaluate(([fx, flags, hc]) => { window.__pre = { fx, flags, hc }; }, [FX, opts.flags || {}, opts.hostContext || { theme: "light" }]);
  await page.addScriptTag({ content: HOST_JS });
  await page.evaluate(([fx, flags, hc, app]) => {
    H.fx = fx; H.flags = flags; H.hostContext = hc;
    document.getElementById("app").srcdoc = app;
  }, [FX, opts.flags || {}, opts.hostContext || { theme: "light" }, APP]);
  await page.waitForFunction(() => H.initialized, null, { timeout: 5000 });
  const t = { page, consoleCsp };
  t.frame = () => page.frames().find((f) => f !== page.mainFrame());
  if (!opts.noRender) {
    const doc = opts.doc || "Notizbuch";
    await page.evaluate(([doc, pg]) => {
      H.send("ui/notifications/tool-input", { arguments: { document: doc, page: pg } });
      H.send("ui/notifications/tool-result", H.toolResult(doc, pg));
    }, [doc, opts.page || 1]);
    await t.frame().waitForSelector("#pagecol img", { timeout: 5000 });
    await t.frame().waitForFunction(() => document.querySelector("#pagecol img").naturalWidth > 0);
  }
  t.log = () => page.evaluate(() => H.log);
  t.calls = () => page.evaluate(() => H.calls);
  t.pageinfo = () => t.frame().textContent("#pageinfo");
  return t;
}
async function waitPage(t, text) {
  await t.frame().waitForFunction((x) => document.getElementById("pageinfo").textContent.indexOf(x) === 0, text,
    { timeout: 5000 });
}
const eq = (a, b, m) => { if (JSON.stringify(a) !== JSON.stringify(b)) throw new Error((m || "") + " expected " + JSON.stringify(b) + " got " + JSON.stringify(a)); };
const ok = (c, m) => { if (!c) throw new Error(m); };

async function run(name, fn) {
  let t;
  try { t = await fn(); results.push([name, true]); console.log("PASS " + name); }
  catch (e) { results.push([name, false]); console.log("FAIL " + name + " :: " + String(e.message || e).split("\n")[0]); }
  finally { if (t && t.page) await t.page.context().close().catch(() => {}); }
}
const dis = (t, id) => t.frame().$eval("#" + id, (b) => b.disabled);
async function bodyText(t) { return t.frame().evaluate(() => document.body.innerText); }

(async () => {
  browser = await chromium.launch();

  await run("handshake shape (appInfo, appCapabilities, nothing before initialized)", async () => {
    const t = await open();
    const p = await t.page.evaluate(() => H.initParams);
    eq(p.protocolVersion, "2026-01-26");
    eq(p.appInfo.name, "remarkable-canvas"); ok(p.appInfo.version, "appInfo.version");
    eq(p.appCapabilities.availableDisplayModes, ["inline", "fullscreen"]);
    const log = await t.log();
    const iInit = log.findIndex((m) => m.method === "ui/initialize");
    const iDone = log.findIndex((m) => m.method === "ui/notifications/initialized");
    ok(iInit === 0 && iDone > iInit, "order initialize -> initialized");
    ok(!(await t.page.evaluate(() => H.early)), "host sent before initialized");
    return t;
  });

  await run("first page renders under default CSP (img data:, no violation)", async () => {
    const t = await open();
    const nw = await t.frame().$eval("#pagecol img", (i) => i.naturalWidth);
    ok(nw > 0, "naturalWidth " + nw);
    eq(await t.page.evaluate(() => H.csp), [], "csp violations");
    eq(t.consoleCsp, [], "csp console");
    eq(await t.pageinfo(), "1 / 10");
    ok(/strokes/.test(await t.frame().textContent("#footer")), "footer shows render_source");
    return t;
  });

  await run("typed PDF page and blank page render", async () => {
    const t = await open({ doc: "Tipp.pdf" });
    ok((await t.frame().$eval("#pagecol img", (i) => i.naturalWidth)) > 0);
    const t2 = await open({ doc: "Leer" });
    ok((await t2.frame().$eval("#pagecol img", (i) => i.naturalWidth)) > 0);
    await t2.page.context().close();
    return t;
  });

  await run("paging next/prev to page 10, boundary states (10 pages)", async () => {
    const t = await open();
    ok(await dis(t, "prev"), "prev disabled on p1"); ok(!(await dis(t, "next")));
    for (let i = 2; i <= 10; i++) { await t.frame().click("#next"); await waitPage(t, i + " / 10"); }
    ok(await dis(t, "next"), "next disabled on p10"); ok(!(await dis(t, "prev")));
    await t.frame().click("#prev"); await waitPage(t, "9 / 10");
    ok(!(await dis(t, "next")));
    return t;
  });

  await run("boundaries on 1-page documents", async () => {
    const t = await open({ doc: "Tipp.pdf" });
    ok(await dis(t, "prev") && await dis(t, "next"));
    eq(await t.pageinfo(), "1 / 1");
    return t;
  });

  await run("app-only tool used for paging (no remarkable_canvas)", async () => {
    const t = await open();
    await t.frame().click("#next"); await waitPage(t, "2 / 10");
    const calls = await t.calls();
    eq(calls.map((c) => c.name), ["remarkable_canvas_page"]);
    eq(calls[0].args, { document: "Notizbuch", page: 2 });
    return t;
  });

  await run("fallback to remarkable_canvas once when page tool errors", async () => {
    const t = await open({ flags: { pageToolError: true } });
    await t.frame().click("#next"); await waitPage(t, "2 / 10");
    eq((await t.calls()).map((c) => c.name), ["remarkable_canvas_page", "remarkable_canvas"]);
    return t;
  });

  await run("error: tool-result with _error JSON text is readable", async () => {
    const t = await open({ noRender: true });
    await t.page.evaluate(() => H.send("ui/notifications/tool-result",
      { isError: true, content: [{ type: "text", text: JSON.stringify({ _error: { type: "not_found", message: "Dokument 'X' nicht gefunden", suggestion: "Pruefe den Namen" } }) }] }));
    await t.frame().waitForFunction(() => /nicht gefunden/.test(document.body.innerText));
    ok(/Pruefe den Namen/.test(await bodyText(t)), "suggestion shown");
    return t;
  });

  await run("error: tool-result without structuredContent is not blank", async () => {
    const t = await open({ noRender: true });
    await t.page.evaluate(() => H.send("ui/notifications/tool-result", { content: [{ type: "text", text: "hallo" }] }));
    await t.frame().waitForFunction(() => /keine Seitendaten/.test(document.body.innerText));
    return t;
  });

  await run("error: JSON-RPC error on paging (both tools) shows message", async () => {
    const t = await open({ flags: { allErrors: true } });
    await t.frame().click("#next");
    await t.frame().waitForFunction(() => /Verbindung zum Tablet verloren/.test(document.body.innerText));
    eq((await t.calls()).length, 2, "one fallback only");
    return t;
  });

  await run("error: document not found on paging shows message", async () => {
    const t = await open({ flags: { notFoundAfterFirst: true } });
    await t.frame().click("#next");
    await t.frame().waitForFunction(() => /Dokument nicht gefunden/.test(document.body.innerText));
    return t;
  });

  await run("tool-cancelled shows message", async () => {
    const t = await open({ noRender: true });
    await t.page.evaluate(() => H.send("ui/notifications/tool-cancelled", { reason: "Nutzer-Abbruch" }));
    await t.frame().waitForFunction(() => /Abgebrochen: Nutzer-Abbruch/.test(document.body.innerText));
    return t;
  });

  await run("theme dark from hostContext", async () => {
    const t = await open({ hostContext: { theme: "dark" } });
    eq(await t.frame().evaluate(() => document.documentElement.getAttribute("data-theme")), "dark");
    eq(await t.frame().evaluate(() => getComputedStyle(document.body).backgroundColor), "rgb(30, 30, 30)");
    return t;
  });

  await run("theme light default and host-context-changed to dark", async () => {
    const t = await open();
    eq(await t.frame().evaluate(() => getComputedStyle(document.body).backgroundColor), "rgb(255, 255, 255)");
    await t.page.evaluate(() => H.send("ui/notifications/host-context-changed", { theme: "dark" }));
    await t.frame().waitForFunction(() => getComputedStyle(document.body).backgroundColor === "rgb(30, 30, 30)");
    return t;
  });

  await run("prefers-color-scheme dark fallback without hostContext theme", async () => {
    const t = await open({ hostContext: {}, colorScheme: "dark" });
    eq(await t.frame().evaluate(() => getComputedStyle(document.body).backgroundColor), "rgb(30, 30, 30)");
    return t;
  });

  await run("host style variables applied", async () => {
    const t = await open({ hostContext: { theme: "light", styles: { variables: { "--color-background-primary": "#123456" } } } });
    eq(await t.frame().evaluate(() => getComputedStyle(document.body).backgroundColor), "rgb(18, 52, 86)");
    return t;
  });

  await run("text panel loads text with include_text and shows source", async () => {
    const t = await open({ doc: "Tipp.pdf" });
    await t.frame().click("#texttoggle");
    await t.frame().waitForFunction(() => document.getElementById("textarea").value.length > 0);
    eq(await t.frame().inputValue("#textarea"), "Getippter Text auf Seite 1");
    ok(/PDF-Textebene/.test(await t.frame().textContent("#textsrc")), "text_source shown");
    const c = (await t.calls()).pop();
    eq(c.args.include_text, true); ok(!c.args.include_ocr, "no ocr");
    return t;
  });

  await run("Handschrift erkennen sends include_ocr", async () => {
    const t = await open();
    await t.frame().click("#texttoggle");
    await t.frame().waitForFunction(() => !document.getElementById("ocr").disabled);
    await t.frame().click("#ocr");
    await t.frame().waitForFunction(() => /Erkannte Handschrift Seite 1/.test(document.getElementById("textarea").value));
    const c = (await t.calls()).pop();
    eq([c.args.include_text, c.args.include_ocr], [true, true]);
    ok(/Handschrifterkennung/.test(await t.frame().textContent("#textsrc")));
    return t;
  });

  await run("Korrektur uebernehmen -> ui/update-model-context payload", async () => {
    const t = await open({ doc: "Tipp.pdf" });
    await t.frame().click("#texttoggle");
    await t.frame().waitForFunction(() => document.getElementById("textarea").value.length > 0);
    await t.frame().fill("#textarea", "Korrigierter Text");
    await t.frame().click("#apply");
    await t.frame().waitForFunction(() => /bernommen/.test(document.getElementById("foot-msg").textContent));
    const m = (await t.log()).find((x) => x.method === "ui/update-model-context");
    eq(m.params.content, [{ type: "text", text: "Korrektur zu Tipp.pdf, Seite 1:\nKorrigierter Text" }]);
    eq(m.params.structuredContent, { document: "Tipp.pdf", page: 1, corrected_text: "Korrigierter Text",
      original_text: "Getippter Text auf Seite 1", text_source: "pdf" });
    return t;
  });

  await run("Ins Gespraech senden -> ui/message payload", async () => {
    const t = await open({ doc: "Tipp.pdf" });
    await t.frame().click("#texttoggle");
    await t.frame().waitForFunction(() => document.getElementById("textarea").value.length > 0);
    await t.frame().fill("#textarea", "Neu");
    await t.frame().click("#send");
    await t.frame().waitForFunction(() => /Gespr/.test(document.getElementById("foot-msg").textContent));
    const m = (await t.log()).find((x) => x.method === "ui/message");
    eq(m.params, { role: "user", content: { type: "text", text: "Korrektur zu Tipp.pdf, Seite 1:\nNeu" } });
    return t;
  });

  await run("Original laden requests full_resolution", async () => {
    const t = await open();
    const before = await t.frame().$eval("#pagecol img", (i) => i.naturalWidth);
    await t.frame().click("#orig");
    await t.frame().waitForFunction((b) => document.querySelector("#pagecol img").naturalWidth > b, before);
    const c = (await t.calls()).pop();
    eq(c.name, "remarkable_canvas_page"); eq(c.args.full_resolution, true); eq(c.args.page, 1);
    ok(await dis(t, "orig"), "button disabled once full-res");
    return t;
  });

  await run("size-changed sent with height>100 (also on text toggle)", async () => {
    const t = await open();
    const sizes = async () => (await t.log()).filter((m) => m.method === "ui/notifications/size-changed");
    const s1 = await sizes();
    ok(s1.length > 0 && s1.every((m) => m.params.height > 100), "heights " + JSON.stringify(s1.map((m) => m.params)));
    await t.frame().click("#texttoggle");
    await t.frame().waitForFunction(() => document.getElementById("textarea").offsetHeight > 0);
    ok((await sizes()).length > s1.length, "new size-changed after toggle");
    return t;
  });

  await run("teardown and ping requests are answered", async () => {
    const t = await open();
    const res = await t.page.evaluate(() => new Promise((resolve) => {
      const got = {};
      const h = (e) => { if (e.data && (e.data.id === 9001 || e.data.id === 9002) && ("result" in e.data)) { got[e.data.id] = e.data.result;
        if (Object.keys(got).length === 2) { window.removeEventListener("message", h); resolve(got); } } };
      window.addEventListener("message", h);
      H.send("ui/resource-teardown", {reason: "x"}, 9001);
      H.send("ping", undefined, 9002);
    }));
    eq(res, { 9001: {}, 9002: {} });
    return t;
  });

  await browser.close();
  const failed = results.filter((r) => !r[1]).length;
  console.log("SUMMARY " + (results.length - failed) + "/" + results.length + " passed, " + failed + " failed");
  process.exit(failed ? 1 : 0);
})().catch((e) => { console.log("FATAL " + e.stack); process.exit(2); });
