// Invoices are written by outsiders, so their text is only ever added as plain
// text, never as HTML.

const $ = (id) => document.getElementById(id);

const WORDS = { approve: "Approved", hold: "On hold", reject: "Rejected", duplicate: "Duplicate" };
const STAGES = {
  intake: "Read",
  validation: "Rules",
  review: "VP review",
  critique: "Self-check",
  "second check": "Second check",
  backup: "Backup AI",
  decision: "Decision",
  payment: "Payment",
};
const LEVELS = { info: "Note", warn: "Warning", hold: "Hold", reject: "Reject" };

let listView = "history"; // where Back returns to

function el(tag, options = {}, ...children) {
  const { text, class: name, ...rest } = options;
  const node = document.createElement(tag);
  if (name) node.className = name;
  if (text !== undefined) node.textContent = text;
  Object.assign(node, rest);
  node.append(...children.filter(Boolean));
  return node;
}

function money(value, currency = "USD") {
  if (value === null || value === undefined) return "No total";
  try {
    return new Intl.NumberFormat("en-US", { style: "currency", currency }).format(value);
  } catch {
    return `${value} ${currency}`;
  }
}

const quantity = (value) => (value === null ? "" : String(Number(value)));

async function ask(url, options) {
  const response = await fetch(url, options);
  if (!response.ok) {
    const problem = await response.json().catch(() => ({}));
    throw new Error(problem.error || "The app didn't respond as expected.");
  }
  return response;
}

const post = (url, body) => ask(url, { method: "POST", headers: { "X-Invoice-Page": "1" }, body });

// --- One invoice ---

function stepItem(event) {
  let message = event.message;
  if (event.stage === "decision") message = WORDS[message.split(":")[0]] || message;
  if (event.stage === "validation") message = message.replaceAll("_", " ");
  message = message.replace(/lookup_item\((.*?)\)/g, "stock of $1").replace(/payment_history\((.*?)\)/g, "payments for $1");
  return el("li", {},
    el("b", { text: STAGES[event.stage] || event.stage }),
    el("p", { text: message }, event.model && el("small", { text: event.model })));
}

function bullets(points, name = "plain") {
  return el("ul", { class: name }, ...points.map((text) => el("li", { text })));
}

function lineItems(invoice) {
  const amounts = invoice.items.some((item) => item.line_total !== null);
  const rows = invoice.items.map((item) => el("tr", {},
    el("td", { text: item.raw_name || "No name" }),
    el("td", { class: "num", text: quantity(item.quantity) }),
    el("td", { class: "num", text: item.unit_price === null ? "" : money(item.unit_price, invoice.currency) }),
    amounts && el("td", { class: "num", text: item.line_total === null ? "" : money(item.line_total, invoice.currency) })));
  return el("div", {}, el("h3", { text: "Billed items" }), el("div", { class: "scroll" },
    el("table", {},
      el("thead", {}, el("tr", {},
        el("th", { text: "Item" }),
        el("th", { class: "num", text: "Quantity" }),
        el("th", { class: "num", text: "Unit price" }),
        amounts && el("th", { class: "num", text: "Amount" }))),
      el("tbody", {}, ...rows))));
}

function verdict(record) {
  const invoice = record.invoice || {};
  const word = WORDS[record.decision] + (record.paid ? " and paid" : "");
  const number = [invoice.invoice_number || "No invoice number", invoice.revision && `(${invoice.revision})`];
  return el("div", { class: `verdict ${record.decision}` },
    el("div", {},
      el("p", { class: "word", text: word }),
      el("p", { text: invoice.vendor || "No vendor name" })),
    el("div", { class: "right" },
      el("p", { class: "amount", text: money(invoice.total, invoice.currency) }),
      el("p", { text: number.filter(Boolean).join(" ") })));
}

function resultSheet(record, { documentText, showSteps } = {}) {
  const invoice = record.invoice;
  const stopped = record.decision === "hold" || record.decision === "reject";
  const next = record.next_steps?.length
    ? record.next_steps
    : ["Look into the reasons above before anything is paid."];
  const findings = record.report?.findings || [];

  return el("article", { class: "sheet" },
    verdict(record),
    el("div", {}, el("h3", { text: "Why" }), bullets(record.reasons)),
    stopped && el("div", {}, el("h3", { text: "What to do next" }), bullets(next, "plain next")),
    invoice?.items.length > 0 && lineItems(invoice),
    findings.length > 0 && el("div", {}, el("h3", { text: "What the rules found" }),
      ...findings.map((f) => el("div", { class: `finding ${f.severity}` },
        el("span", { class: "level", text: LEVELS[f.severity] }),
        el("span", { text: f.message })))),
    showSteps && el("details", {}, el("summary", { text: "Steps taken" }),
      el("ol", { class: "steps" }, ...record.events.map(stepItem))),
    documentText && el("details", {}, el("summary", { text: "Original invoice" }),
      el("pre", { text: documentText })),
    el("div", {}, el("small", { text: `${record.source_file}. AI used: ${record.mode}` })));
}

// --- Processing ---

async function* messagesFrom(response) {
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let waiting = "";
  while (true) {
    const { value, done } = await reader.read();
    if (done) return;
    const lines = (waiting + value).split("\n");
    waiting = lines.pop();
    for (const line of lines) yield JSON.parse(line);
  }
}

async function processInvoice(submit) {
  submit.preventDefault();
  $("form-error").textContent = "";
  const file = $("file").files[0];
  const body = new FormData();
  body.set("ai", document.querySelector("[name=ai]:checked").value);
  if (file) body.set("file", file);
  else body.set("sample", $("sample").value);

  const name = file ? file.name : $("sample").value.split("/")[1];
  const steps = el("ol", { class: "steps", ariaLive: "polite" });
  const status = el("span", { text: "Working…" });
  const line = el("div", { class: "working-line" }, el("span", { class: "dot" }), status);
  const progress = el("article", { class: "sheet" }, el("div", {}, el("h2", { text: name })), el("div", {}, steps), line);
  const started = Date.now();
  const clock = setInterval(() => {
    status.textContent = `Working… ${Math.round((Date.now() - started) / 1000)}s`;
  }, 1000);

  $("go").disabled = true;
  try {
    const response = await post("/api/process", body);
    $("run").replaceChildren(progress);
    let finished = false;
    for await (const message of messagesFrom(response)) {
      if (message.event) steps.append(stepItem(message.event));
      if (message.error) throw new Error(message.error);
      if (message.run_id) {
        const record = await (await ask(`/api/results/${message.run_id}`)).json();
        $("run").replaceChildren(resultSheet(record, { documentText: message.document, showSteps: true }));
        finished = true;
      }
    }
    if (!finished) throw new Error("The connection dropped. Check History for the result.");
  } catch (error) {
    line.remove();
    $("form-error").textContent = error.message;
  } finally {
    clearInterval(clock);
    $("go").disabled = false;
    refresh();
  }
}

// --- Lists ---

function invoiceList(records, view, empty) {
  if (!records.length) return el("div", { class: "empty list" }, el("p", { text: empty }));
  const history = view === "history";
  const rows = records.map((r) => {
    const open = el("button", { type: "button", class: "link", text: r.invoice_number || r.source_file });
    open.addEventListener("click", () => openResult(r.run_id, view));
    const when = new Date(r.finished_at).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
    return el("tr", {},
      el("td", {}, open, el("small", { text: r.source_file })),
      el("td", { text: r.vendor || "No vendor name" }),
      el("td", { class: "num", text: money(r.total, r.currency || "USD") }),
      history
        ? el("td", {}, el("span", { class: `tag ${r.decision}`, text: WORDS[r.decision] + (r.paid ? " and paid" : "") }))
        : el("td", { class: "why", text: r.reasons[0] }),
      history && el("td", { text: when }));
  });
  const heads = ["Invoice", "Vendor", "Amount", history ? "Decision" : "Why it stopped", history && "When"];
  return el("div", { class: "list scroll" }, el("table", {},
    el("thead", {}, el("tr", {}, ...heads.filter(Boolean).map((text) =>
      el("th", { text, class: text === "Amount" ? "num" : "" })))),
    el("tbody", {}, ...rows)));
}

async function openResult(runId, from) {
  listView = from;
  try {
    const record = await (await ask(`/api/results/${runId}`)).json();
    $("detail-body").replaceChildren(resultSheet(record, { showSteps: true }));
  } catch (error) {
    $("detail-body").replaceChildren(el("p", { class: "error", text: error.message }));
  }
  show("detail");
}

function show(view) {
  for (const id of ["process", "hold", "history", "detail"]) $(id).hidden = id !== view;
  const current = view === "detail" ? listView : view;
  for (const button of document.querySelectorAll("nav button")) {
    if (button.dataset.view === current) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  scrollTo(0, 0);
}

async function refresh() {
  const state = await (await ask("/api/state")).json();
  $("total-paid").textContent = money(state.total_paid);
  $("hold-count").textContent = state.on_hold.length;
  $("hold-list").replaceChildren(invoiceList(state.on_hold, "hold", "No invoices are waiting."));
  $("history-list").replaceChildren(invoiceList(state.history, "history", "Processed invoices will appear here."));
  $("reset").hidden = !state.history.length;
  return state;
}

async function start() {
  const state = await refresh();
  $("sample").replaceChildren(...state.samples.map(([label, names]) =>
    el("optgroup", { label }, ...names.map((value) => el("option", { value, text: value.split("/")[1] })))));
  $("file").accept = state.file_types.join(",");
  const [real, simulated] = document.querySelectorAll("[name=ai]");
  real.disabled = !state.live_mode;
  (state.live_mode ? real : simulated).checked = true;
  $("live-mode").textContent = state.live_mode
    ? state.live_mode.replace(/^live \((.*)\)$/, "$1")
    : "Needs an API key in .env";
}

$("form").addEventListener("submit", processInvoice);
$("file").addEventListener("change", () => {
  const chosen = $("file").files.length > 0;
  $("sample").disabled = chosen;
  $("clear-file").hidden = !chosen;
});
$("clear-file").addEventListener("click", () => {
  $("file").value = "";
  $("file").dispatchEvent(new Event("change"));
});
for (const button of document.querySelectorAll("nav button")) {
  button.addEventListener("click", () => show(button.dataset.view));
}
$("back").addEventListener("click", () => show(listView));
$("reset").addEventListener("click", () => $("confirm-reset").showModal());
$("confirm-reset").addEventListener("close", async () => {
  if ($("confirm-reset").returnValue !== "reset") return;
  $("confirm-reset").returnValue = "";
  try {
    await post("/api/reset");
    await refresh();
  } catch (error) {
    $("history-list").replaceChildren(el("p", { class: "error", text: error.message }));
  }
});
start().catch((error) => { $("form-error").textContent = error.message; });
