"use strict";
/* Practice Desk UI. No framework, no build step. All document-derived text is inserted as text nodes
   (never innerHTML): uploaded content is data, not markup. */
const $app = document.getElementById("app");
const S = { me: null, ws: null, wsInfo: null, view: null, samples: null };
const DEMO_USERS = [
  ["priya@ledgerline.test", "Owner, Ledgerline (all clients)"],
  ["arjun@ledgerline.test", "Accountant: Juniper + Cedar"],
  ["meera@ledgerline.test", "Accountant: Meridian only"],
  ["ops@junipertransit.test", "Client user: Juniper only"],
  ["sam@harbourview.test", "Owner, Harbourview (other firm)"],
];
const EXAMPLES = [
  "Who supplied our steel stock, timber and safety shoes? What GSTIN is listed for the timber supplier?",
  "Who supplied our steel, who manufactured it, and what GSTIN belongs to the manufacturer? Cite the supplier's bill and the manufacturer's registration separately.",
  "What is the claim deadline for a delayed temperature-controlled shipment? Does the service notice state a different deadline, or does the agreement supply it?",
  "What GSTIN belongs to the manufacturer of the safety shoes?",
  "What is the late payment interest rate?",
];

// ---------------------------------------------------------------- helpers
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid == null || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}
async function api(path, opts = {}) {
  const init = { credentials: "same-origin", method: opts.method || (opts.json !== undefined || opts.body ? "POST" : "GET"),
                 headers: { "X-Requested-With": "practice-desk" } };
  if (opts.json !== undefined) { init.headers["Content-Type"] = "application/json"; init.body = JSON.stringify(opts.json); }
  else if (opts.body) init.body = opts.body;
  const r = await fetch(path, init);
  let data = null;
  try { data = await r.json(); } catch (_) { /* non-JSON */ }
  if (!r.ok) { const e = new Error((data && data.detail) || r.statusText); e.status = r.status; throw e; }
  return data;
}
const fmtMoney = v => v == null ? null : Number(v).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const ago = t => { const s = Math.max(0, Date.now() / 1000 - t); return s < 60 ? `${Math.round(s)}s ago` : s < 3600 ? `${Math.round(s / 60)}m ago` : `${Math.round(s / 3600)}h ago`; };
const statusBadge = (st, label) => h("span", { class: `badge b-${st}${st === "processing" ? " pulse" : ""}` }, label || st);
const missing = () => h("span", { class: "missing" }, "missing");
function allWorkspaces() { return (S.me?.firms || []).flatMap(f => f.workspaces.map(w => ({ ...w, firm: f.name, firm_id: f.id, role: f.role }))); }
function citeLink(c) {
  if (!c) return null;
  const q = new URLSearchParams({ page: c.page });
  if (c.bbox) q.set("hl", c.bbox.map(v => Math.round(v * 10) / 10).join(","));
  if (c.label || c.text) q.set("label", (c.label || c.text || "").slice(0, 120));
  const title = (c.title || c.filename || "document").replace(/^(Invoice|Credit note) /, "").split(" · ")[0];
  const snippet = c.text && (c.text.length > 42 ? c.text.slice(0, 40) + "…" : c.text);
  return h("a", { class: "cite", href: `#/w/${S.ws}/doc/${c.document_id}?${q}`, title: `${c.title || ""}\n${c.text || ""}` },
    h("span", { class: "cite-p" }, `p. ${c.page}`), title.slice(0, 40), snippet && h("q", null, snippet));
}
let viewToken = 0;
function newView() { viewToken += 1; return viewToken; }
const alive = t => t === viewToken;

// ---------------------------------------------------------------- routing
window.addEventListener("hashchange", route);
async function route() {
  const t = newView();
  const [path, qs] = location.hash.slice(1).split("?");
  const parts = (path || "/").split("/").filter(Boolean);
  const q = new URLSearchParams(qs || "");
  try {
    if (parts[0] === "invite") return await viewInvite(parts[1]);
    if (parts[0] === "signup") return viewSignup();
    if (!S.me) {
      try { S.me = await api("/api/me"); } catch (e) { if (e.status === 401) return viewLogin(); throw e; }
    }
    if (parts[0] === "login") return viewLogin();
    if (parts[0] === "w" && parts[1]) {
      if (S.ws !== parts[1]) { S.ws = parts[1]; S.wsInfo = null; }
      try { S.wsInfo = await api(`/api/workspaces/${parts[1]}`); }
      catch (e) { if (e.status === 404) return viewDenied(parts[1]); throw e; }
      if (!alive(t)) return;
      const sub = parts[2] || "documents";
      if (sub === "doc" && parts[3]) return await viewDocument(parts[3], q, t);
      if (sub === "ask") return await viewAsk(t);
      return await viewDocuments(t);
    }
    if (parts[0] === "firm" && parts[1]) return await viewTeam(parts[1]);
    if (parts[0] === "ops") return await viewOps(t);
    const first = allWorkspaces()[0];
    if (first) location.hash = `#/w/${first.id}/documents`;
    else shell("none", h("div", { class: "card" }, h("h2", null, "Welcome"), h("p", null, "Your practice has no client workspaces yet."),
      ownerFirm() ? h("a", { href: `#/firm/${ownerFirm().id}/team` }, "Create your first client workspace") : "Ask your firm admin to assign you to a client."));
  } catch (e) {
    shellOrBare(h("div", { class: "alert bad" }, `Something went wrong: ${e.message}`));
  }
}
function ownerFirm() { return (S.me?.firms || []).find(f => f.role === "owner" || f.role === "admin"); }
function shellOrBare(node) { if (S.me) shell("none", node); else $app.replaceChildren(node); }

// ---------------------------------------------------------------- shell
function shell(active, ...content) {
  const wss = allWorkspaces();
  const cur = S.wsInfo;
  const sel = h("select", { "aria-label": "Client workspace", onchange: e => {
    const sub = (location.hash.match(/^#\/w\/[^/]+\/(ask)/) || [])[1] || "documents";
    location.hash = `#/w/${e.target.value}/${sub}`;
  } });
  const byFirm = {};
  for (const w of wss) (byFirm[w.firm] = byFirm[w.firm] || []).push(w);
  if (!cur) sel.append(h("option", { value: "" }, "— choose a client —"));
  for (const [firm, list] of Object.entries(byFirm)) {
    const og = h("optgroup", { label: firm });
    for (const w of list) og.append(h("option", { value: w.id, selected: cur && cur.id === w.id }, w.name));
    sel.append(og);
  }
  const role = cur ? cur.role : null;
  const top = h("header", { class: "top" },
    h("div", { class: "brand" }, h("span", { class: "logo" }, "P"), "Practice Desk"),
    h("div", { class: "ctx", title: "Active firm and client. Everything on screen belongs to this client only." },
      h("span", { class: "lbl" }, "Firm"), h("span", { class: "firm" }, cur ? cur.firm_name : "—"),
      h("span", { class: "lbl" }, "Client"), sel),
    h("div", { class: "user" }, h("span", null, S.me.user.email), role && h("span", { class: "rolepill" }, role),
      h("button", { onclick: logout }, "Sign out")));
  const nav = h("nav", { class: "nav" });
  if (cur) {
    nav.append(h("div", { class: "sec" }, cur.name),
      h("a", { href: `#/w/${cur.id}/documents`, class: active === "documents" ? "on" : "" }, "Documents"),
      h("a", { href: `#/w/${cur.id}/ask`, class: active === "ask" ? "on" : "" }, "Ask & evidence"));
  }
  const managed = (S.me.firms || []).filter(f => f.role === "owner" || f.role === "admin");
  for (const f of managed) nav.append(h("div", { class: "sec" }, f.name),
    h("a", { href: `#/firm/${f.id}/team`, class: active === "team:" + f.id ? "on" : "" }, "Team and clients"));
  nav.append(h("div", { class: "sec" }, "System"), h("a", { href: "#/ops", class: active === "ops" ? "on" : "" }, "Operations"),
    h("a", { href: "/api/docs", target: "_blank", rel: "noopener" }, "API reference"));
  $app.replaceChildren(top, h("div", { class: "shell" }, nav, h("main", { class: "main" }, ...content)));
}
async function logout() { await api("/api/auth/logout", { method: "POST" }); S.me = null; S.ws = null; S.wsInfo = null; location.hash = "#/login"; }
function banner(title, sub) {
  const w = S.wsInfo;
  return h("div", { class: "banner" }, h("h1", null, title), w && h("span", { class: "where" }, `${w.firm_name} › ${w.name}`), sub && h("span", { class: "muted" }, sub));
}
function viewDenied(id) {
  S.wsInfo = null;
  shell("none", h("div", { class: "card" }, h("h2", null, "Access denied"),
    h("p", null, "This client workspace does not exist, belongs to another firm, or you are not assigned to it. The server answered 404 for every request scoped to it (documents, chat, search, exports, citation links)."),
    h("p", { class: "mono faint" }, `workspace ${id}`), h("a", { href: "#/" }, "Back to your clients")));
}

// ---------------------------------------------------------------- auth views
function viewLogin(msg) {
  S.me = null;
  const email = h("input", { type: "email", autocomplete: "username", required: true });
  const pw = h("input", { type: "password", autocomplete: "current-password", required: true });
  const err = h("div");
  const form = h("form", { onsubmit: async e => {
    e.preventDefault(); err.replaceChildren();
    try { await api("/api/auth/login", { json: { email: email.value, password: pw.value } }); S.me = null; location.hash = "#/"; route(); }
    catch (x) { err.replaceChildren(h("div", { class: "alert bad" }, x.message)); }
  } }, h("label", null, "Email"), email, h("label", null, "Password"), pw, err, h("div", { class: "spacer" }),
    h("button", { class: "primary", type: "submit" }, "Sign in"));
  const framed = window.top !== window.self;  // inside another page, third-party cookies are blocked
  // Real figures from the bundled Northforge invoice (fixtures/01_Juniper_Transit/01_steel_tax_invoice.pdf).
  const row = (a, b, cls) => h("tr", { class: cls }, h("td", null, a), h("td", { class: "num" }, b));
  const specimen = h("figure", { class: "specimen", "aria-hidden": "true" },
    h("div", { class: "sp-head" }, h("strong", null, "Northforge Steelworks"), h("span", null, "Tax invoice NST-441, page 2 of 2")),
    h("table", null, row("Mild-steel flats 40 x 5 mm / lot 07", "4,230.00"), row("Slotted steel angle 50 mm / lot 08", "748.00"),
      row("Steel base plate predrilled / lot 09", "7,875.00"), row("…", "", "gap"), row("Cold-rolled steel shim / lot 36", "2,952.00"),
      row("IGST on taxable rows", "17,146.80"),
      h("tr", { class: "due" }, h("td", null, "Amount due as printed"), h("td", { class: "num" }, h("span", { class: "vouched" }, "112,406.80")))),
    h("figcaption", { class: "margin-note" }, "Reconciled: 30 rows (95,260.00) plus IGST (17,146.80) equal the printed amount due. Cited to page 2."));
  $app.replaceChildren(h("div", { class: "login" },
    h("section", { class: "login-intro" },
      h("div", { class: "brand" }, h("span", { class: "logo" }, "P"), "Practice Desk"),
      h("h1", null, "Every figure,", h("br"), "traced to its page."),
      h("p", { class: "lede" }, "Upload a client's invoices, statements and agreements. Ask about them in plain words, and every answer comes back with the page and the line it was read from."),
      specimen),
    h("section", { class: "login-form" },
      h("h2", null, "Sign in"),
      framed && h("div", { class: "alert warn" }, "Sign-in needs the app in its own tab: ",
        h("a", { href: location.href, target: "_blank", rel: "noopener" }, "open Practice Desk")),
      msg && h("div", { class: "alert info" }, msg), form,
      h("p", { class: "muted" }, "New practice? ", h("a", { href: "#/signup" }, "Create one")),
      h("div", { class: "accts" }, h("h3", null, "Demo accounts"),
        h("p", null, "Choose one to fill in its email. The password is in the submission notes, never in the repository. Use a private window to sign in as a second person."),
        h("p", null, "Reviewing the submission? The ", h("a", { href: "https://github.com/hsinha2004/practice-desk/blob/main/REVIEW.md", target: "_blank", rel: "noopener" }, "reviewer guide"),
          " lists what to try for each demonstration in the brief and what each step should show."),
        DEMO_USERS.map(([e, d]) => h("button", { type: "button", class: "acct", onclick: () => { email.value = e; pw.focus(); } },
          h("span", { class: "e" }, e), h("span", { class: "d" }, d)))))));
}
function viewSignup(inviteToken) {
  const f = { name: h("input", { required: true }), email: h("input", { type: "email", required: true }),
              pw: h("input", { type: "password", minlength: 8, required: true }), firm: h("input", { placeholder: "e.g. Rao & Partners" }) };
  const err = h("div");
  $app.replaceChildren(h("div", { class: "auth" }, h("div", { class: "card" },
    h("h1", null, inviteToken ? "Join your firm" : "Create your practice"),
    h("p", { class: "muted" }, inviteToken ? "Use the email address the invite was sent to." :
      "Signing up creates a new, empty firm that only you can see. To join an existing firm you need an invite link from its owner or admin."),
    h("form", { onsubmit: async e => {
      e.preventDefault(); err.replaceChildren();
      try {
        await api("/api/auth/signup", { json: { name: f.name.value, email: f.email.value, password: f.pw.value, firm_name: f.firm.value, invite_token: inviteToken || null } });
        S.me = null; location.hash = "#/"; route();
      } catch (x) { err.replaceChildren(h("div", { class: "alert bad" }, x.message)); }
    } }, h("label", null, "Your name"), f.name, h("label", null, "Email"), f.email, h("label", null, "Password (8+ characters)"), f.pw,
      !inviteToken && [h("label", null, "Practice name"), f.firm], err, h("div", { class: "spacer" }),
      h("button", { class: "primary", type: "submit" }, inviteToken ? "Create account and join" : "Create practice")),
    h("p", { class: "muted" }, h("a", { href: "#/login" }, "Sign in instead")))));
}
async function viewInvite(token) {
  try { S.me = await api("/api/me"); } catch (_) { S.me = null; }
  if (!S.me) return viewSignup(token);
  const err = h("div");
  shell("none", h("div", { class: "card" }, h("h2", null, "Accept invitation"),
    h("p", null, `You are signed in as ${S.me.user.email}. The invite only works for the email it was sent to.`), err,
    h("button", { class: "primary", onclick: async () => {
      try { await api(`/api/invites/${encodeURIComponent(token)}/accept`, { method: "POST" }); S.me = await api("/api/me"); location.hash = "#/"; }
      catch (x) { err.replaceChildren(h("div", { class: "alert bad" }, x.message)); }
    } }, "Accept")));
}

// ---------------------------------------------------------------- documents
async function viewDocuments(t) {
  const list = h("div", { class: "card" }, h("div", { class: "muted" }, "Loading documents…"));
  shell("documents", banner("Documents", "Uploads are acknowledged at once; extraction and indexing run in the background."),
    uploadCard(() => refresh()), list);
  async function refresh() {
    if (!alive(t)) return;
    let data;
    try { data = await api(`/api/workspaces/${S.ws}/documents`); } catch (e) { list.replaceChildren(h("div", { class: "alert bad" }, e.message)); return; }
    if (!alive(t)) return;
    const docs = data.documents;
    const counts = docs.reduce((a, d) => (a[d.status] = (a[d.status] || 0) + 1, a), {});
    list.replaceChildren(
      h("div", { class: "row" }, h("h2", { class: "grow" }, `${docs.length} document(s)`),
        ["ready", "processing", "queued", "failed"].filter(s => counts[s]).map(s => statusBadge(s, `${counts[s]} ${s}`)),
        h("span", { class: "faint", title: "Bumped each time a document becomes searchable; part of the answer-cache key." }, `index v${data.workspace.index_version}`),
        h("a", { href: `/api/workspaces/${S.ws}/export.json` }, "Export workspace JSON")),
      docs.length ? h("table", { class: "t" }, h("thead", null, h("tr", null, ["Document", "Type", "Pages", "Status", "Attempts", "Updated", ""].map(x => h("th", null, x)))),
        h("tbody", null, docs.map(d => h("tr", { class: "click", onclick: e => { if (e.target.tagName !== "BUTTON" && e.target.tagName !== "A") location.hash = `#/w/${S.ws}/doc/${d.id}`; } },
          h("td", null, h("div", null, h("strong", null, d.title || d.filename)), d.title && h("div", { class: "fname" }, d.filename)),
          h("td", null, d.summary?.doc_type_label || d.doc_type || "—"),
          h("td", null, d.page_count ?? (d.pages_total ? `${d.pages_done}/${d.pages_total}` : "—")),
          h("td", null, statusBadge(d.status, d.status_label),
            d.status === "failed" && h("div", { class: "faint", style: "font-size:12px" }, `[${d.error_code}] ${d.error_message || ""}`),
            d.status === "processing" && d.error_message && h("div", { class: "faint", style: "font-size:12px" }, d.error_message),
            d.summary?.reconciliation === "mismatch" && h("div", null, h("span", { class: "badge b-warn" }, "total mismatch")),
            d.summary?.review_flags ? h("div", null, h("span", { class: "badge b-neutral" }, `${d.summary.review_flags} review flag(s)`)) : null),
          h("td", null, d.job ? `${d.job.attempts}/${d.job.max_attempts}` : "—"),
          h("td", { class: "faint" }, ago(d.updated_at)),
          h("td", null, d.status === "failed" && h("button", { class: "small", onclick: async () => { await api(`/api/workspaces/${S.ws}/documents/${d.id}/retry`, { method: "POST" }); refresh(); } }, "Retry")))))) :
        h("p", { class: "muted" }, "No documents yet. Upload files above or import a bundled sample."));
    const busy = docs.some(d => d.status === "queued" || d.status === "processing");
    setTimeout(refresh, busy ? 1500 : 10000);
  }
  refresh();
}

function uploadCard(onDone) {
  const input = h("input", { type: "file", multiple: true, accept: ".pdf,.png,.jpg,.jpeg", style: "display:none" });
  const sim = h("select", { title: "Demo only: inject a failure to watch the retry / failure handling" },
    h("option", { value: "" }, "No fault simulation"),
    h("option", { value: "extract_transient_once" }, "Simulate: transient extraction outage (1st attempt)"),
    h("option", { value: "index_transient_once" }, "Simulate: indexing fails after partial write (1st attempt)"),
    h("option", { value: "index_transient_always" }, "Simulate: indexing keeps failing (retries exhausted)"));
  const results = h("ul", { class: "results" });
  const sampleSel = h("select", null, h("option", { value: "" }, "Bundled demo fixtures…"));
  (async () => {
    S.samples = S.samples || (await api("/api/samples")).samples;
    for (const s of S.samples) sampleSel.append(h("option", { value: s }, s));
  })();
  function show(rs) {
    results.replaceChildren(...rs.map(r => h("li", null,
      h("span", { class: `badge ${r.status === "accepted" ? "b-ok" : r.status === "duplicate" ? "b-info" : "b-bad"}` }, r.status), " ",
      h("strong", null, r.filename), r.reason ? `: ${r.reason}` : "",
      r.document_id && [" ", h("a", { href: `#/w/${S.ws}/doc/${r.document_id}` }, "open")])));
  }
  async function send(files) {
    if (!files.length) return;
    const fd = new FormData();
    for (const f of files) fd.append("files", f);
    if (sim.value) fd.append("simulate", sim.value);
    try { show((await api(`/api/workspaces/${S.ws}/documents`, { body: fd })).results); }
    catch (e) { results.replaceChildren(h("li", { class: "alert bad" }, e.message)); }
    onDone();
  }
  const drop = h("div", { class: "drop", tabindex: 0, role: "button", "aria-label": "Upload files",
    onclick: () => input.click(), onkeydown: e => { if (e.key === "Enter" || e.key === " ") input.click(); },
    ondragover: e => { e.preventDefault(); drop.classList.add("over"); }, ondragleave: () => drop.classList.remove("over"),
    ondrop: e => { e.preventDefault(); drop.classList.remove("over"); send([...e.dataTransfer.files]); } },
    h("strong", null, "Drop PDFs, PNGs or JPEGs here, or click to choose"),
    h("div", { style: "font-size:12px" }, "Up to 20 files at a time, each up to 25 MB and 60 pages. A client workspace holds up to 50 PDFs."));
  const ocrOff = S.me.ocr_enabled === false && h("div", { class: "alert warn", style: "font-size:12px" },
    "OCR is off on this free demo host (512 MB of memory; one scanned page needs 400–950 MB). Text PDFs work fully. "
    + "Scans and photos work for the bundled samples, which were OCR'd by the same pipeline at build; a new scan fails with ocr_disabled.");
  input.addEventListener("change", () => { send([...input.files]); input.value = ""; });
  return h("div", { class: "card" }, h("div", { class: "row" }, h("h2", { class: "grow" }, "Upload"), sim), drop, ocrOff, input,
    h("div", { class: "row", style: "margin-top:10px" }, sampleSel,
      h("button", { onclick: async () => {
        if (!sampleSel.value) return;
        try { show((await api(`/api/workspaces/${S.ws}/samples`, { json: { path: sampleSel.value, simulate: sim.value || null } })).results); }
        catch (e) { results.replaceChildren(h("li", { class: "alert bad" }, e.message)); }
        onDone();
      } }, "Import sample"),
      h("span", { class: "faint", style: "font-size:12px" }, "Samples go through the same upload pipeline (dedup, queue, OCR, index).")),
    results);
}

// ---------------------------------------------------------------- document detail
async function viewDocument(docId, q, t) {
  let doc;
  try { doc = await api(`/api/workspaces/${S.ws}/documents/${docId}`); }
  catch (e) { if (e.status === 404) return shell("documents", h("div", { class: "card" }, h("h2", null, "Document not found"), h("p", null, "It does not exist in this client workspace, or you do not have access to it."), h("a", { href: `#/w/${S.ws}/documents` }, "Back to documents"))); throw e; }
  if (!alive(t)) return;
  const head = h("div", { class: "card" },
    h("div", { class: "row" }, h("a", { href: `#/w/${S.ws}/documents` }, "Back to documents"), h("span", { class: "grow" }),
      h("a", { href: `/api/workspaces/${S.ws}/documents/${docId}/file`, target: "_blank", rel: "noopener" }, "Open original"),
      doc.page_count && h("a", { href: `/api/workspaces/${S.ws}/documents/${docId}/extraction?download=1` }, "Export JSON"),
      doc.status === "failed" && h("button", { class: "primary small", onclick: async () => { await api(`/api/workspaces/${S.ws}/documents/${docId}/retry`, { method: "POST" }); route(); } }, "Retry")),
    h("h1", { style: "margin-top:8px" }, doc.title || doc.filename),
    h("div", { class: "row" }, statusBadge(doc.status, doc.status_label), h("span", { class: "fname" }, doc.filename),
      h("span", { class: "mono faint", title: "SHA-256 of the bytes: the de-duplication key within this workspace" }, `sha256 ${doc.sha256.slice(0, 16)}…`),
      doc.summary && h("span", { class: "faint" }, `Read by ${doc.summary.routes.join(", ")}, ${doc.chunks} search chunks`)),
    doc.status === "failed" && h("div", { class: "alert bad" }, h("strong", null, `Failed in ${doc.failed_stage}`), ` [${doc.error_code}] ${doc.error_message || ""}`,
      h("div", null, "Other documents and queries are unaffected. Retry resumes at the failed stage.")),
    (doc.status === "queued" || doc.status === "processing") && h("div", { class: "alert info" }, `${doc.status_label}. This page refreshes automatically; earlier documents stay searchable meanwhile.`),
    h("details", null, h("summary", null, `Processing timeline (${doc.events.length} events)`),
      h("ul", { class: "events" }, doc.events.map(e => h("li", null, h("span", { class: "faint" }, new Date(e.at * 1000).toLocaleTimeString()), " ",
        h("span", { class: "ev" }, e.event), " ", e.detail || "")))));
  if (!doc.page_count) {
    shell("documents", head);
    if (doc.status === "queued" || doc.status === "processing") setTimeout(() => alive(t) && route(), 1500);
    return;
  }
  let ex;
  try { ex = await api(`/api/workspaces/${S.ws}/documents/${docId}/extraction`); } catch (e) { shell("documents", head, h("div", { class: "alert warn" }, e.message)); return; }
  if (!alive(t)) return;
  const hl = q.get("hl") ? { page: +q.get("page") || 1, bbox: q.get("hl").split(",").map(Number), label: q.get("label") || "cited evidence" } : null;
  const viewer = pageViewer(ex, docId, hl ? hl.page : (+q.get("page") || 1), hl);
  shell("documents", head, h("div", { class: "docgrid" }, viewer.el, detailPanel(ex, viewer)));
  if (doc.status === "queued" || doc.status === "processing") setTimeout(() => alive(t) && route(), 2000);
}

function pageViewer(ex, docId, startPage, hl) {
  const st = { page: Math.min(Math.max(1, startPage), ex.pages.length), hl, show: { lines: false, tables: true, fields: true, flags: true } };
  const el = h("div", { class: "viewer" });
  const fieldBoxes = collectFieldBoxes(ex);
  function render() {
    const p = ex.pages[st.page - 1];
    const box = (b, cls, tip) => {
      if (!b) return null;
      const [x0, y0, x1, y1] = b;
      return h("div", { class: `ov ${cls}`, "data-tip": tip || "", style: `left:${x0 / p.width * 100}%;top:${y0 / p.height * 100}%;width:${(x1 - x0) / p.width * 100}%;height:${(y1 - y0) / p.height * 100}%` });
    };
    const ovs = [];
    if (st.show.lines) for (const b of p.blocks) if (b.type === "text") for (const l of b.lines) ovs.push(box(l.bbox, "line", l.text));
    if (st.show.tables) for (const b of p.blocks) if (b.type === "table") ovs.push(box(b.bbox, "table", `table: ${b.header.map(x => x.text).join(" | ")}`));
    if (st.show.fields) for (const f of fieldBoxes.filter(f => f.page === st.page)) ovs.push(box(f.bbox, "field", f.label));
    if (st.show.flags) for (const f of p.flags) ovs.push(box(f.bbox, `flag ${f.type}`, `${f.type}: ${f.text || "[not transcribed]"}\n${f.reasons.join("; ")}`));
    let hlEl = null;
    if (st.hl && st.hl.page === st.page) { hlEl = box(st.hl.bbox, "hl", st.hl.label); ovs.push(hlEl); }
    const toggle = k => h("label", null, h("input", { type: "checkbox", checked: st.show[k], onchange: e => { st.show[k] = e.target.checked; render(); } }), k);
    el.replaceChildren(
      h("div", { class: "row" },
        h("button", { class: "small", disabled: st.page <= 1, onclick: () => { st.page--; render(); } }, "‹ Prev"),
        h("strong", null, `Page ${st.page} of ${ex.pages.length}`),
        h("button", { class: "small", disabled: st.page >= ex.pages.length, onclick: () => { st.page++; render(); } }, "Next ›"),
        h("span", { class: "faint", style: "font-size:12px" }, [p.route, p.rotation_applied && `rotated ${p.rotation_applied}°`, p.ocr_mean_confidence != null && `OCR confidence ${p.ocr_mean_confidence}`].filter(Boolean).join(", "))),
      h("div", { class: "toggles" }, ["tables", "fields", "flags", "lines"].map(toggle),
        st.hl && h("span", { class: "badge b-stamp" }, `Circled on p. ${st.hl.page}: ${st.hl.label.slice(0, 60)}`)),
      h("div", { class: "page" }, h("img", { src: `/api/workspaces/${S.ws}/documents/${docId}/pages/${st.page}.png`, alt: `Page ${st.page} of ${ex.filename || "document"}` }), ovs));
    if (hlEl) setTimeout(() => hlEl.scrollIntoView({ block: "center", behavior: "smooth" }), 250);
  }
  render();
  return { el, focus(page, bbox, label) { if (!bbox) return; st.page = page; st.hl = { page, bbox, label: label || "selected" }; render(); } };
}

function collectFieldBoxes(ex) {
  const out = [];
  for (const p of ex.parties || []) for (const [k, ev] of Object.entries(p.evidence || {})) if (ev && ev.bbox) out.push({ page: ev.page, bbox: ev.bbox, label: `${p.role} ${k}: ${ev.text}` });
  const inv = ex.invoice;
  if (inv) for (const k of ["invoice_number", "date", "currency", "total", "subtotal"]) { const ev = inv[k] && inv[k].evidence; if (ev && ev.bbox) out.push({ page: ev.page, bbox: ev.bbox, label: `${k}: ${ev.text}` }); }
  return out;
}

function detailPanel(ex, viewer) {
  const tabs = [["overview", "Overview"], ["items", `Line items${ex.invoice ? ` (${ex.invoice.line_items.length})` : ""}`], ["text", "Transcription"],
                ["flags", `Review flags (${(ex.review_flags || []).length})`], ["json", "JSON"]];
  let cur = "overview";
  const body = h("div");
  const bar = h("div", { class: "tabs" });
  const focusBtn = (ev, label) => ev && ev.bbox ? h("a", { class: "cite", href: "#", onclick: e => { e.preventDefault(); viewer.focus(ev.page, ev.bbox, label); } }, h("span", { class: "cite-p" }, `p. ${ev.page}`)) : null;
  function draw() {
    bar.replaceChildren(...tabs.map(([k, l]) => h("button", { class: cur === k ? "on" : "", onclick: () => { cur = k; draw(); } }, l)));
    body.replaceChildren(...(({ overview, items, text, flags, json })[cur])().flat(Infinity).filter(x => x != null && x !== false));
  }
  function overview() {
    const inv = ex.invoice;
    const out = [h("div", { class: "kv" }, h("span", { class: "k" }, "Document type"), h("span", null, ex.doc_type_label),
      h("span", { class: "k" }, "Pages"), h("span", null, ex.pages.map(p => `p. ${p.page} ${p.route}${p.rotation_applied ? ` (rotated ${p.rotation_applied}°)` : ""}`).join("; ")),
      h("span", { class: "k" }, "Extraction time"), h("span", null, `${ex.timing_seconds}s (pipeline ${ex.pipeline_version})`))];
    if (ex.warnings.length) out.push(h("h3", null, "Warnings"), ex.warnings.map(w => h("div", { class: `alert ${w.severity === "high" ? "bad" : w.severity === "info" ? "info" : "warn"}` }, w.message)));
    if (inv) {
      const f = (k, label, money) => { const v = inv[k]; return [h("span", { class: "k" }, label), h("span", null,
        v && v.status === "found" ? [money ? h("span", k === "total" ? { class: "grand" } : null, fmtMoney(v.value)) : v.value, " ", v.label ? h("span", { class: "faint" }, `(${v.label}) `) : null,
          v.assumption ? h("span", { class: "faint" }, `[${v.assumption}] `) : null, focusBtn(v.evidence, `${label}: ${v.value}`)] : missing())]; };
      out.push(h("h3", null, "Invoice fields"), h("div", { class: "kv" }, f("vendor", "Vendor (seller)"), f("invoice_number", "Invoice number"), f("date", "Date"),
        f("currency", "Currency"), f("bill_to", "Bill to"), f("subtotal", "Subtotal", true), f("total", "Total (as printed)", true),
        inv.original_invoice_ref.status === "found" ? f("original_invoice_ref", "Original invoice ref") : null));
      if (inv.taxes.length || inv.charges.length) out.push(h("div", { class: "kv", style: "margin-top:6px" },
        [...inv.taxes, ...inv.charges].map(x => [h("span", { class: "k" }, x.label), h("span", null, `${fmtMoney(x.value)} `, focusBtn(x.evidence, x.label))])));
      const rec = inv.reconciliation;
      out.push(h("h3", null, "Reconciliation ", h("span", { class: `badge ${rec.status === "reconciled" ? "b-ok" : rec.status === "mismatch" ? "b-bad" : "b-warn"}` }, rec.status.replace(/_/g, " "))),
        h("p", { class: "muted", style: "font-size:12px;margin:0 0 6px" }, "Printed figures are never corrected; differences are reported."),
        h("table", { class: "t" }, h("thead", null, h("tr", null, h("th", null, "Check"), h("th", { class: "num" }, "Computed"), h("th", { class: "num" }, "Printed"), h("th", { class: "num" }, "Diff"), h("th", null, ""))),
          h("tbody", null, rec.checks.map(c => h("tr", null, h("td", null, c.check), h("td", { class: "num" }, fmtMoney(c.computed)), h("td", { class: "num" }, fmtMoney(c.printed)),
            h("td", { class: "num" }, fmtMoney(c.difference)), h("td", null, h("span", { class: `badge ${c.status === "match" ? "b-ok" : "b-bad"}` }, c.status)))))));
    }
    if ((ex.parties || []).length) out.push(h("h3", null, "Parties (kept separate by role)"), h("table", { class: "t" },
      h("thead", null, h("tr", null, ["Role", "Name", "GSTIN", "Evidence"].map(x => h("th", null, x)))),
      h("tbody", null, ex.parties.map(p => h("tr", null, h("td", null, p.role.replace("_", " ")),
        h("td", null, p.name, p.aliases.length ? h("div", { class: "faint" }, `alias: ${p.aliases.join(", ")}`) : null),
        h("td", { class: "mono" }, p.gstin ? [p.gstin.printed_as, !p.gstin.valid_format && h("div", null, h("span", { class: "badge b-warn" }, "not GSTIN format"))] : h("span", { class: "faint" }, "none printed")),
        h("td", null, focusBtn(p.evidence.name, `${p.role}: ${p.name}`), p.evidence.gstin && focusBtn(p.evidence.gstin, `GSTIN of ${p.name}`)))))));
    return out;
  }
  function items() {
    const inv = ex.invoice;
    if (!inv) return [h("p", { class: "muted" }, "Not an invoice: no line items. Tables are in the Transcription tab.")];
    const cell = (v, money) => v == null ? missing() : money ? fmtMoney(v) : v;
    return [h("p", { class: "muted", style: "font-size:12px" }, `${inv.line_items.length} rows from ${inv.line_item_tables.length} table(s). "missing" means the cell is empty in the source, not zero. Click a row to see it on the page.`),
      h("div", { style: "max-height:620px;overflow:auto" }, h("table", { class: "t" },
        h("thead", null, h("tr", null, ["#", "SKU", "Description", "HSN", "Qty", "UOM", "Unit price", "Amount", "p."].map((x, i) => h("th", { class: i >= 6 ? "num" : "" }, x)))),
        h("tbody", null, inv.line_items.map(it => [h("tr", { class: "click", onclick: () => viewer.focus(it.page, it.bbox, `line ${it.line_no}: ${it.description}`) },
          h("td", null, it.line_no), h("td", { class: "mono" }, it.sku || ""), h("td", null, cell(it.description)), h("td", { class: "mono" }, it.hsn || ""),
          h("td", { class: "num" }, cell(it.quantity)), h("td", null, it.uom || ""), h("td", { class: "num" }, cell(it.unit_price, true)),
          h("td", { class: "num" }, cell(it.amount, true)), h("td", { class: "num" }, it.page)),
          it.warnings.length ? h("tr", null, h("td", { colspan: 9 }, it.warnings.map(w => h("div", { class: "note" }, w)))) : null]))))];
  }
  function text() {
    let pg = 1;
    const wrap = h("div");
    const draw2 = () => {
      const p = ex.pages[pg - 1];
      wrap.replaceChildren(h("div", { class: "row" }, h("select", { onchange: e => { pg = +e.target.value; draw2(); } },
        ex.pages.map(x => h("option", { value: x.page, selected: x.page === pg }, `Page ${x.page} (${x.route})`))),
        h("span", { class: "faint", style: "font-size:12px" }, "Reading order. Tables keep header ↔ row ↔ cell structure. Click to locate.")),
        p.blocks.map(b => b.type === "table" ?
          h("div", { style: "overflow:auto;margin:10px 0" }, h("table", { class: "t" },
            h("thead", null, h("tr", null, b.header.map(c => h("th", null, c.text)))),
            h("tbody", null, b.rows.map(r => h("tr", { class: "click", onclick: () => viewer.focus(p.page, r.bbox, "table row") },
              r.cells.map(c => h("td", { class: c.conf != null && c.conf < 0.85 ? "missing" : "" }, c.text))))))) :
          h("div", { style: "margin:8px 0" }, b.lines.map(l => h("div", { class: "click", style: "cursor:pointer", title: l.conf < 1 ? `confidence ${l.conf}` : "",
            onclick: () => viewer.focus(p.page, l.bbox, l.text) }, l.text.includes("[illegible]") ? h("span", { class: "missing" }, l.text) : l.text)))));
    };
    draw2();
    return [wrap];
  }
  function flags() {
    const fl = ex.review_flags || [];
    if (!fl.length) return [h("p", { class: "muted" }, "No regions needed review on this document.")];
    return [h("p", { class: "muted", style: "font-size:12px" }, "Handwriting, low-confidence and unreadable regions. Illegible text is withheld: it is not transcribed, searched or used in answers."),
      h("table", { class: "t" }, h("thead", null, h("tr", null, ["Type", "Text", "Conf.", "Why", "p."].map(x => h("th", null, x)))),
        h("tbody", null, fl.map(f => h("tr", { class: "click", onclick: () => viewer.focus(f.page, f.bbox, `${f.type}: ${f.text || "not transcribed"}`) },
          h("td", null, h("span", { class: `badge ${f.type === "illegible" || f.type === "unrecognised_mark" ? "b-bad" : "b-warn"}` }, f.type.replace(/_/g, " "))),
          h("td", null, f.text || h("span", { class: "missing" }, "withheld")), h("td", { class: "num" }, f.confidence != null ? f.confidence.toFixed(2) : "—"),
          h("td", { style: "font-size:12px" }, f.reasons.join("; ")), h("td", null, f.page)))))];
  }
  function json() {
    const s = JSON.stringify(ex, null, 1);
    return [h("p", null, h("a", { href: `/api/workspaces/${S.ws}/documents/${ex.document_id}/extraction?download=1` }, "Download full JSON"),
      h("span", { class: "faint" }, ` (${(s.length / 1024).toFixed(0)} KB). The schema is documented in LLD/api.md.`)), h("pre", { class: "tx" }, s.slice(0, 40000) + (s.length > 40000 ? "\n… (truncated; download for the full export)" : ""))];
  }
  draw();
  return h("div", { class: "card" }, bar, body);
}

// ---------------------------------------------------------------- ask
async function viewAsk(t) {
  const conv = h("div");
  const scope = h("select", { "aria-label": "Scope" }, h("option", { value: "" }, "All ready documents in this client"));
  const ta = h("textarea", { placeholder: "Ask a question about this client's documents…", "aria-label": "Question" });
  const btn = h("button", { class: "primary" }, "Ask");
  const status = h("span", { class: "faint" });
  async function ask(q) {
    if (!q.trim()) return;
    btn.disabled = true; status.textContent = "Searching…";
    try {
      const res = await api(`/api/workspaces/${S.ws}/ask`, { json: { question: q, document_id: scope.value || null } });
      if (!alive(t)) return;
      conv.prepend(renderQA(q, res));
      ta.value = "";
    } catch (e) { conv.prepend(h("div", { class: "alert bad" }, e.message)); }
    finally { btn.disabled = false; status.textContent = ""; }
  }
  btn.addEventListener("click", () => ask(ta.value));
  ta.addEventListener("keydown", e => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) ask(ta.value); });
  shell("ask", banner("Ask & evidence", "Answers use only Ready documents of this client, with page citations."),
    h("div", { class: "card ask-box" }, h("div", { class: "row" }, h("strong", { class: "grow" }, `Asking about ${S.wsInfo.name}`), h("label", { style: "margin:0" }, "Scope"), scope),
      h("div", { class: "chips" }, EXAMPLES.map(x => h("button", { class: "chip", onclick: () => { ta.value = x; ta.focus(); } }, x.length > 70 ? x.slice(0, 68) + "…" : x))),
      ta, h("div", { class: "row", style: "margin-top:8px" }, btn, status, h("span", { class: "faint", style: "font-size:12px" }, "Ctrl+Enter sends. The history below belongs to this client only."))),
    conv);
  const [docs, hist] = await Promise.all([api(`/api/workspaces/${S.ws}/documents`), api(`/api/workspaces/${S.ws}/chat`)]);
  if (!alive(t)) return;
  for (const d of docs.documents.filter(d => d.status === "ready")) scope.append(h("option", { value: d.id }, `Only: ${d.title || d.filename}`));
  if (!hist.messages.length) conv.append(h("p", { class: "muted" }, "No questions yet for this client. Try an example above."));
  for (const m of hist.messages.slice().reverse()) conv.append(renderQA(m.question, m.answer, m.created_at));
}

function renderQA(q, r, at) {
  const sb = { answered: ["b-ok", "Answered"], partial: ["b-info", "Partially answered"], not_found: ["b-warn", "Not found in the indexed documents"] }[r.status] || ["b-neutral", r.status];
  const c = r.cache || {};
  const cacheBadge = c.hit ? h("span", { class: "badge b-info", title: "Same question, same client, same index version and model: the stored answer was reused" }, `Reused answer: key ${c.key}, index v${c.index_version}, ${c.age_seconds}s old, hit ${c.hits}`)
                           : h("span", { class: "badge b-neutral", title: "Computed now; stored for reuse until the index version changes or the TTL expires" }, `Fresh computation: key ${c.key}, index v${c.index_version}`);
  const parts = (r.parts || []).map(p => h("div", { class: `part ${p.status}` },
    (r.parts.length > 1) && h("div", { class: "sub" }, p.question),
    h("div", { class: "ans" }, p.answer),
    (p.notes || []).map(n => h("div", { class: "note" }, n)),
    p.conflicts && p.conflicts.length ? h("table", { class: "t", style: "margin:6px 0" }, h("thead", null, h("tr", null, ["Other passage", "Value", "Relation", ""].map(x => h("th", null, x)))),
      h("tbody", null, p.conflicts.map(cf => h("tr", null, h("td", null, `${cf.heading || cf.section || cf.title} (p.${cf.page})`, h("div", { class: "faint", style: "font-size:12px" }, cf.text)),
        h("td", null, cf.value), h("td", null, h("span", { class: `badge ${cf.relation === "overridden" ? "b-info" : "b-warn"}` }, cf.relation.replace("_", " "))),
        h("td", null, citeLink({ ...cf, label: cf.heading })))))) : null,
    (p.citations || []).length ? h("div", null, p.citations.map(citeLink)) : null));
  const ev = (r.evidence || []);
  const evidence = ev.length ? h("details", null, h("summary", null, `Ranked evidence (${ev.length} passages) with surrounding context`),
    ev.map(e => h("div", { class: "evi" },
      h("div", { class: "meta" }, `${e.rank}. ${e.title}, p. ${e.page}${e.heading ? `, ${e.heading}` : ""}. Score ${e.score}; matched ${e.matched_terms.join(", ")}`),
      markSentence(e.passage, e.answer_sentence),
      e.context && (e.context.section || e.context.before || e.context.after) && h("div", { class: "ctx" },
        e.context.section && h("div", null, h("strong", null, "Section: "), e.context.section),
        e.context.before && h("div", null, h("strong", null, "Before: "), `${e.context.before.heading ? e.context.before.heading + " — " : ""}${e.context.before.text.slice(0, 220)}…`),
        e.context.after && h("div", null, h("strong", null, "After: "), `${e.context.after.heading ? e.context.after.heading + " — " : ""}${e.context.after.text.slice(0, 220)}…`)),
      citeLink({ ...e, bbox: e.bbox, label: e.answer_sentence || e.heading })))) : null;
  return h("div", { class: "qa" }, h("div", { class: "q" }, q),
    h("div", { class: "a" },
      h("div", { class: "row" }, h("span", { class: `badge ${sb[0]}` }, sb[1]), cacheBadge, h("span", { class: "faint", style: "font-size:12px" }, `${r.latency_ms} ms${at ? `, ${ago(at)}` : ""}`)),
      r.scope && h("div", { class: "faint", style: "font-size:12px;margin:4px 0" }, r.scope.note),
      parts, evidence,
      h("div", { class: "faint", style: "font-size:11px;margin-top:6px" }, r.method || "")));
}
function markSentence(text, sentence) {
  if (!sentence) return h("div", null, text);
  const i = text.indexOf(sentence);
  if (i < 0) return h("div", null, text);
  return h("div", null, text.slice(0, i), h("mark", null, sentence), text.slice(i + sentence.length));
}

// ---------------------------------------------------------------- team
async function viewTeam(firmId) {
  S.wsInfo = null;
  let data;
  try { data = await api(`/api/firms/${firmId}/members`); }
  catch (e) { return shell("team:" + firmId, h("div", { class: "alert bad" }, e.message)); }
  const firm = S.me.firms.find(f => f.id === firmId);
  const wsName = h("input", { placeholder: "Client name, e.g. Juniper Transit" });
  const invEmail = h("input", { type: "email", placeholder: "colleague@firm.example" });
  const invRole = h("select", null, h("option", { value: "accountant" }, "Accountant"), h("option", { value: "client" }, "Client user (one workspace)"),
    firm.role === "owner" && h("option", { value: "admin" }, "Admin"));
  const invWs = h("select", null, h("option", { value: "" }, "(no workspace)"), data.workspaces.map(w => h("option", { value: w.id }, w.name)));
  const out = h("div");
  shell("team:" + firmId, banner(`Team and clients`, "Owners and admins see every client; accountants and client users see only assigned clients."),
    h("div", { class: "card" }, h("h2", null, "Members and client assignments"),
      h("div", { style: "overflow:auto" }, h("table", { class: "t" }, h("thead", null, h("tr", null, h("th", null, "Member"), h("th", null, "Role"), data.workspaces.map(w => h("th", null, w.name)))),
        h("tbody", null, data.members.map(m => h("tr", null, h("td", null, m.name, h("div", { class: "fname" }, m.email)), h("td", null, m.role),
          data.workspaces.map(w => h("td", null, (m.role === "owner" || m.role === "admin") ? h("span", { class: "faint" }, "all") :
            h("input", { type: "checkbox", "aria-label": `${m.email} on ${w.name}`, checked: m.workspace_ids.includes(w.id), onchange: async e => {
              try { await api(`/api/firms/${firmId}/workspaces/${w.id}/assignments/${m.id}`, { method: "PUT", json: { assigned: e.target.checked } }); S.me = await api("/api/me"); }
              catch (x) { e.target.checked = !e.target.checked; alertBox(out, x.message); }
            } }))))))))),
    h("div", { class: "grid2" },
      h("div", { class: "card" }, h("h2", null, "New client workspace"), wsName, h("div", { class: "spacer" }),
        h("button", { class: "primary", onclick: async () => {
          try { await api(`/api/firms/${firmId}/workspaces`, { json: { name: wsName.value } }); S.me = await api("/api/me"); viewTeam(firmId); }
          catch (x) { alertBox(out, x.message); }
        } }, "Create workspace")),
      h("div", { class: "card" }, h("h2", null, "Invite someone"), h("label", null, "Email"), invEmail, h("label", null, "Role"), invRole,
        h("label", null, "Client workspace (required for client users)"), invWs, h("div", { class: "spacer" }),
        h("button", { class: "primary", onclick: async () => {
          try {
            const r = await api(`/api/firms/${firmId}/invites`, { json: { email: invEmail.value, role: invRole.value, workspace_id: invWs.value || null } });
            const link = `${location.origin}/${r.invite_path}`;
            out.replaceChildren(h("div", { class: "alert ok" }, "Invite link (valid 7 days, only for that email): ", h("span", { class: "mono" }, link)));
          } catch (x) { alertBox(out, x.message); }
        } }, "Create invite link"))),
    out,
    data.pending_invites.length ? h("div", { class: "card" }, h("h2", null, "Pending invites"),
      data.pending_invites.map(i => h("div", null, `${i.email}, ${i.role}, expires ${new Date(i.expires_at * 1000).toLocaleDateString()}`))) : null);
}
function alertBox(el, msg) { el.replaceChildren(h("div", { class: "alert bad" }, msg)); }

// ---------------------------------------------------------------- operations
async function viewOps(t) {
  S.wsInfo = null;
  const box = h("div", { class: "card" }, "Loading…");
  shell("ops", banner("Operations", "Backlog and latency signals behind the HLD alerts, for your firms only. Aggregates: no document content."), box);
  async function tick() {
    if (!alive(t)) return;
    const m = await api("/api/ops/metrics");
    const metric = (v, l) => h("div", { class: "metric" }, h("div", { class: "v" }, v ?? "—"), h("div", { class: "l" }, l));
    box.replaceChildren(h("h2", null, "Processing queue"),
      metric((m.queue.by_state.queued || 0) + (m.queue.by_state.retry_wait || 0), "Jobs waiting (queued or retrying)"),
      metric(m.queue.by_state.running || 0, "Jobs running"), metric(`${m.queue.oldest_waiting_seconds}s`, "Oldest waiting job"),
      metric(m.queue.firms_with_running_jobs, "Firms with running jobs"), metric(m.queue.per_firm_concurrency_cap, "Concurrent jobs allowed per firm"),
      metric(m.queue.by_state.failed || 0, "Jobs failed"), metric(m.queue.by_state.succeeded || 0, "Jobs succeeded"),
      h("h2", null, "Latency"), metric(m.processing_seconds.p50 != null ? `${m.processing_seconds.p50.toFixed(1)}s` : null, "Upload to ready, median"),
      metric(m.processing_seconds.p95 != null ? `${m.processing_seconds.p95.toFixed(1)}s` : null, "Upload to ready, 95th percentile"),
      metric(m.query_ms.p50 != null ? `${m.query_ms.p50} ms` : null, "Question, median"), metric(m.query_ms.p95 != null ? `${m.query_ms.p95} ms` : null, "Question, 95th percentile"),
      metric(m.cache_hit_ratio != null ? `${Math.round(m.cache_hit_ratio * 100)}%` : null, "Answers served from cache"));
    setTimeout(tick, 3000);
  }
  tick();
}

route();
