// Invoices are written by outsiders, so their text is only ever added as plain
// text, never as HTML.

const $ = (id) => document.getElementById(id);
const all = (selector) => [...document.querySelectorAll(selector)];

// The word, its symbol, and what it means for the person reading it.
const DECISIONS = {
  approve: ["Paid", "check", "Passed every check"],
  hold: ["On hold", "hold", "Not paid, a person needs to decide"],
  reject: ["Rejected", "cross", "Not paid, and this is final"],
  duplicate: ["Skipped", "skip", "Already paid, nothing to do"],
};
const ICONS = {
  check: "M4 11l5 5L17 5",
  hold: "M7 4v13M14 4v13",
  cross: "M5 5l11 11M16 5L5 16",
  skip: "M4 10.5h13",
  arrow: "M4 10.5h13M12 5l5.5 5.5L12 16",
  open: "M8 4l6 6.5L8 17",
};
const STAGES = {
  intake: "Reader",
  validation: "Rules",
  review: "Automatic review",
  critique: "Double-check",
  "second check": "Second check",
  approval: "Approval",
  payment: "Payment",
};
const FILTERS = [["All"], ["Paid", "approve"], ["On hold", "hold"], ["Rejected", "reject"], ["Skipped", "duplicate"]];

let state = null; // saved results
let activity = { jobs: [], version: null };
let filter;
const results = new Map(); // full results already fetched

// A held invoice that was added again is only waiting once.
const meaningOf = (r) => {
  if (r.replaced) return "Checked again later";
  if (r.settled_by) return r.decision === "approve" ? "Approved after a hold" : "Rejected after a hold";
  return DECISIONS[r.decision][2];
};

// --- Building blocks ---

function el(tag, options = {}, ...children) {
  const { text, class: name, current, ...rest } = options;
  const node = document.createElement(tag);
  if (name) node.className = name;
  if (text !== undefined) node.textContent = text;
  if (current) node.setAttribute("aria-current", "true");
  Object.assign(node, rest);
  node.append(...children.filter(Boolean));
  return node;
}

function icon(name, size = 20) {
  const space = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(space, "svg");
  for (const [key, value] of Object.entries({ viewBox: "0 0 21 21", width: size, height: size, "aria-hidden": true })) {
    svg.setAttribute(key, value);
  }
  const path = document.createElementNS(space, "path");
  path.setAttribute("d", ICONS[name]);
  svg.append(path);
  return svg;
}

function money(value, currency) {
  if (value === null || value === undefined || value === "None") return "No total";
  try {
    return new Intl.NumberFormat("en-US", { style: "currency", currency: currency || "USD" }).format(value);
  } catch {
    return `${value} ${currency}`;
  }
}

const vendorOf = (invoice) => invoice?.vendor || "No vendor name";
const numberOf = (invoice) =>
  [invoice?.invoice_number || "No invoice number", invoice?.revision && `(${invoice.revision})`].filter(Boolean).join(" ");

function longDate(value) {
  return new Date(`${value}T00:00`).toLocaleDateString("en-US", { dateStyle: "long" });
}

// Which model did what belongs in the logs. The screens only say what happened.
const PLAIN = [
  [/^Read exactly from named fields.*/, "Read straight from the file"],
  [/^Rule-based reading only$/, "Read the vendor, dates, items and total"],
  [/^AI and rule-based readings agree$/, "Read twice, and both readings match"],
  [/^AI reader unavailable .*/, "Read once, because the second reading was not available"],
  [/^AI looked again because/, "Looked again because"],
  [/^AI filled in details .*/, "Filled in details the first reading missed"],
  [/^AI (unavailable: |review incomplete ).*/, "The review could not be finished"],
  [/ once the AI is available$/, " later"],
];

// House style: no long dashes, and a full sentence.
function tidy(text) {
  for (const [pattern, words] of PLAIN) text = text.replace(pattern, words);
  const plain = text
    .replace(/\s*[—–]\s*/g, ", ")
    .replace(/…/g, "")
    .replace(/\b\d{4}-\d{2}-\d{2}\b/g, longDate)
    .trim();
  return plain && plain[0].toUpperCase() + plain.slice(1);
}

async function ask(url, options) {
  let response;
  try {
    response = await fetch(url, options);
  } catch {
    throw new Error("The app isn't running. Start it again with python web.py.");
  }
  if (!response.ok) {
    const problem = await response.json().catch(() => ({}));
    throw new Error(problem.error || "Something went wrong. Please try again.");
  }
  return response.json();
}

function post(url, fields = {}) {
  const body = new FormData();
  for (const [key, value] of Object.entries(fields)) body.set(key, value);
  return ask(url, { method: "POST", headers: { "X-Invoice-Page": "1" }, body });
}

function warn(message = "") {
  $("alert").textContent = message;
  $("alert").hidden = !message;
}

// --- The invoice ---

function sheet(invoice, { marks = [], callouts = [], decision = "hold" } = {}) {
  if (!invoice) {
    return el("article", { class: "sheet" }, el("h1", { text: "This file could not be read" }));
  }
  const marked = (name) => (marks.includes(name) ? "marked" : "");
  const cash = (value) => (value === null ? "" : money(value, invoice.currency));
  const due = invoice.due_date
    ? longDate(invoice.due_date)
    : invoice.due_date_raw ? `"${invoice.due_date_raw}"` : "Missing";
  const fact = (label, value, mark) => el("div", { class: marked(mark) }, el("b", { text: label }), value);
  const sum = (label, value, mark) =>
    value !== null && Number(value) !== 0 &&
    el("div", { class: marked(mark) }, el("span", { text: label }), el("span", { class: "amount", text: cash(value) }));

  const lines = invoice.items.map((item, position) => {
    const { quantity, unit_price: price } = item;
    const amount = item.line_total ?? (quantity !== null && price !== null ? quantity * price : null);
    return el("tr", { class: marked(`item ${position}`) },
      el("td", {}, el("b", { text: item.raw_name || "No name" })),
      el("td", { class: "amount", text: quantity === null ? "" : Number(quantity) }),
      el("td", { class: "amount", text: cash(price) }),
      el("td", { class: "amount", text: cash(amount) }));
  });

  return el("article", { class: "sheet" },
    el("div", { class: "top" },
      el("div", {}, el("h1", {}, el("span", { class: marked("vendor"), text: vendorOf(invoice) })), el("p", { text: "Invoice to Acme Corp" })),
      el("h1", {}, el("span", { class: marked("invoice_number"), text: numberOf(invoice) }))),
    el("div", { class: "facts" },
      fact("Invoice date", invoice.invoice_date ? longDate(invoice.invoice_date) : "Missing"),
      fact("Due date", due, "due_date"),
      fact("Terms", invoice.payment_terms || "Not stated", "payment_terms")),
    lines.length > 0 && el("div", { class: "scroll" }, el("table", {},
      el("thead", {}, el("tr", {}, el("th", { text: "Item" }),
        ...["Quantity", "Unit price", "Amount"].map((text) => el("th", { class: "amount", text })))),
      el("tbody", {}, ...lines))),
    ...callouts.map((text) => el("p", { class: "callout" }, icon(DECISIONS[decision][1]), el("span", { text }))),
    el("div", { class: "sums" },
      sum("Subtotal", invoice.subtotal, "subtotal"),
      sum("Tax", invoice.tax_amount, "tax"),
      sum("Shipping", invoice.shipping, "shipping"),
      el("div", { class: `total ${marked("total")}` }, el("span", { text: "Total" }),
        el("span", { class: "amount", text: money(invoice.total, invoice.currency) }))),
    invoice.notes && el("div", { class: `notes ${marked("notes")}` }, el("b", { text: "Notes on the invoice" }), invoice.notes));
}

// --- The checks ---

const isRepeat = (event) => event.stage === "validation" && event.message.startsWith("Rules say duplicate");

const wording = (event, record) => tidy(explain(event, record));

function explain(event, record) {
  const message = event.message;
  if (event.stage === "review") return message.replace(/^VP agent says \w+: /, "");
  if (event.stage === "critique") return message.replace("Critic agrees", "Agrees with the automatic review").replace("Critic disagrees: ", "");
  if (event.stage === "payment" && record?.paid) {
    return `Sent ${money(record.invoice.total, record.invoice.currency)}. A repeat of this invoice will be skipped.`;
  }
  if (event.stage === "second check") {
    return message
      .replace(/lookup_item\((.*?)\)/g, "stock of $1")
      .replace(/payment_history\((.*?)\)/g, "payments for $1")
      .replace(/lookup_item/g, "Stock lookup")
      .replace(/payment_history/g, "Payment history")
      .replace(/\.;/g, ";")
      .replace(/^Found it /, "");
  }
  if (event.stage === "approval") return message.replace(/ by .*/, "");
  if (event.stage !== "validation") return message;
  if (isRepeat(event)) return "Same vendor, number, items and total as a bill that was already paid.";
  if (event.verdict === "ok") return "Stock, prices, total and payment history all pass.";
  const blocking = record?.report?.findings.filter((f) => ["hold", "reject"].includes(f.severity)) || [];
  if (blocking.length) return blocking.map((f) => f.message).join(". ") + ".";
  return record ? record.reasons.join(". ") : "Found a problem.";
}

// One step per check. What the same agent says in a row is kept together.
function stepsFrom(events, record) {
  const steps = [];
  for (const event of events) {
    if (!STAGES[event.stage]) continue;
    const last = steps.at(-1);
    const same = last?.stage === event.stage;
    const step = same ? last : { stage: event.stage, lines: [] };
    if (!same) steps.push(step);
    step.lines.push(wording(event, record));
    // Results saved by earlier versions only say the verdict in words.
    step.verdict = (isRepeat(event) && "skip") || event.verdict || event.message.match(/ says? (hold|reject)\b/)?.[1] || step.verdict || "ok";
  }
  const repeat = record?.decision === "duplicate";
  const noticed = record?.report?.findings.filter((f) => f.severity === "warn" && !repeat) || [];
  const rules = steps.findLast((s) => s.stage === "validation");
  if (rules && noticed.length) rules.lines.push(tidy(`Also noticed: ${noticed.map((f) => f.message).join(". ")}.`));
  return steps;
}

const expanded = new Set(); // finished checks someone opened, kept while the page redraws

// A finished check: one line, with the details behind an arrow.
function checkRow(step, key) {
  const node = el("details", { class: "check", open: expanded.has(key) },
    el("summary", {}, icon({ ok: "check", hold: "hold", reject: "cross", skip: "skip" }[step.verdict]),
      el("b", { text: STAGES[step.stage] }), icon("open", 18)),
    ...step.lines.map((text) => el("p", { text })));
  node.addEventListener("toggle", () => (node.open ? expanded.add(key) : expanded.delete(key)));
  return node;
}

// A check that is running or still to come.
function stepRow(step, mode) {
  const mark = mode === "next" ? el("span", { class: "blank" }) : icon("arrow");
  return el("div", { class: `step ${mode}` }, mark,
    el("div", {},
      el(mode === "next" ? "span" : "b", { text: STAGES[step.stage] || "Decision" }),
      ...step.lines.map((text) => el("p", { text }))));
}

const backLink = () => el("a", { href: "#inbox", class: "link back", text: "Back to the list" });

// For a repeat or a changed version: the payment that was already made.
function originalLink(record) {
  if (!record.report?.findings.some((f) => ["duplicate", "changed_after_payment"].includes(f.code))) return null;
  const { vendor, invoice_number: number } = record.invoice;
  const original = state.paid.find((r) => r.vendor === vendor && r.invoice_number === number && r.run_id !== record.run_id);
  return original && el("p", {}, el("a", { class: "link", href: `#inbox/${original.run_id}`, text: "See the original payment" }));
}

// Why a repeat is skipped and not held.
function skippedNote() {
  return [
    el("h3", { text: "What to do next" }),
    el("div", { class: "lines" }, el("p", { text: "Nothing. The vendor already has the money." })),
    el("h3", { text: "Why it is not on hold" }),
    el("div", { class: "lines" },
      el("p", { text: "On hold means the invoice is not paid and a person needs to decide. This one is an exact repeat, so there is nothing to decide." }),
      el("p", { text: "If the items, prices or total had changed, it would be on hold." })),
  ];
}

function settleButtons(record) {
  const button = (text, decision, blocked) => {
    const node = el("button", { type: "button", text, disabled: Boolean(blocked) });
    node.addEventListener("click", () => confirmSettle(record, decision));
    return node;
  };
  return el("div", { class: "settle" },
    button("Approve and pay", "approve", record.cannot_pay), button("Reject", "reject"),
    record.cannot_pay && el("p", { text: record.cannot_pay }));
}

let settling;

function confirmSettle(record, decision) {
  const { invoice } = record;
  settling = { id: record.run_id, decision };
  const amount = invoice?.total && money(invoice.total, invoice.currency);
  $("confirm-title").textContent = decision === "approve" ? `Pay ${amount} to ${invoice.vendor}?`.replace(".?", "?") : "Reject this invoice?";
  $("confirm-yes").textContent = decision === "approve" ? "Approve and pay" : "Reject";
  $("confirm").showModal();
}

function outcomeOf(record) {
  const [word, mark] = DECISIONS[record.decision];
  const amount = record.invoice && money(record.invoice.total, record.invoice.currency);
  const summary = {
    approve: `${amount} was sent to ${record.invoice?.vendor}`.replace(/\.?$/, "."),
    duplicate: "This bill was already paid, so nothing was sent.",
    reject: "Nothing has been paid, and this decision is final.",
  }[record.decision] || "Nothing has been paid.";
  return [backLink(),
    el("h1", {}, icon(mark, 34), word),
    el("p", { text: summary }),
    el("h3", { text: record.settled_by ? "Why it was on hold" : "Why" }),
    el("div", { class: "lines" }, ...record.reasons.map((text) => el("p", { text: tidy(text) }))),
    record.next_steps?.length > 0 && el("h3", { text: "What to do next" }),
    record.next_steps?.length > 0 && el("div", { class: "lines" }, ...record.next_steps.map((text) => el("p", { text: tidy(text) }))),
    originalLink(record),
    ...(record.decision === "duplicate" ? skippedNote() : []),
    record.can_settle && settleButtons(record),
    el("h2", { text: "How it was checked" }),
    ...stepsFrom(record.events, record).map((step, i) => checkRow(step, `${record.run_id} ${i}`)),
    el("p", { class: "none" }, "File: ", record.original
      ? el("a", { class: "link", href: `/api/originals/${record.run_id}`, target: "_blank", rel: "noopener", text: record.source_file })
      : record.source_file)].filter(Boolean);
}

// What is still to come, given what has happened so far.
function remaining(job) {
  const over = job.invoice && Number(job.invoice.total) > Number(state.second_check_over);
  const order = [
    ["intake", "Reading the invoice"],
    ["validation", "Checking stock, prices and the total"],
    ["review", "Deciding whether this is safe to pay"],
    ["critique", "Challenging the automatic review"],
    ...(over ? [["second check", `Looking again, because the total is over ${money(state.second_check_over).replace(".00", "")}`]] : []),
    ["decision", "Pay, hold or reject"],
  ];
  const last = job.events.filter((e) => e.stage !== "backup").at(-1)?.stage;
  return { order, at: order.findIndex(([stage]) => stage === last) + 1 };
}

function progressOf(job) {
  const { order, at } = remaining(job);
  const next = order.slice(at).map(([stage, text], i) => stepRow({ stage, lines: [text] }, i ? "next" : "now"));
  const waiting = job.status === "waiting";
  return [backLink(),
    el("h1", { text: waiting ? "Waiting" : "Checking" }),
    el("p", { text: waiting ? "Other invoices are being checked first." : `Started ${job.seconds} seconds ago` }),
    el("progress", { max: order.length, value: at, ariaLabel: "Progress" }),
    el("p", { text: `Step ${Math.min(at + 1, order.length)} of ${order.length}` }),
    el("h2", { text: "Checks so far" }),
    ...stepsFrom(job.events).map((step, i) => checkRow(step, `${job.id} ${i}`)),
    ...(waiting ? [] : next)];
}

// --- Screens ---

function row(href, mark, invoice, detail, { current, arrow } = {}) {
  return el("a", { class: "row", href, current }, icon(mark, 18),
    el("div", { class: "who" }, el("b", { text: vendorOf(invoice) }), el("span", { text: detail })),
    el("div", { class: "amount", text: money(invoice?.total, invoice?.currency) }),
    arrow && icon("arrow", 17));
}

// Rebuilding a list would lose keyboard focus and scroll, so skip it when
// nothing changed.
function fill(id, key, build) {
  const node = $(id);
  const wanted = JSON.stringify(key);
  if (node.dataset.key === wanted) return;
  node.dataset.key = wanted;
  node.replaceChildren(...build());
}

const active = () => activity.jobs.filter((j) => j.status === "waiting" || j.status === "checking");

function drawAdd() {
  const { on_hold: holds, history } = state;
  const finished = history.filter((r) => r.decision !== "hold").slice(0, 3);
  $("needs-title").textContent = `On hold (${holds.length})`;
  fill("needs", holds.slice(0, 3), () => holds.length
    ? holds.slice(0, 3).map((r) => row(`#inbox/${r.run_id}`, "hold", r, tidy(r.reasons[0] || ""), { arrow: true }))
    : [el("p", { class: "none", text: "Nothing is on hold right now." })]);
  fill("finished", finished, () => finished.length
    ? finished.map((r) => row(`#inbox/${r.run_id}`, DECISIONS[r.decision][1], r, `${DECISIONS[r.decision][0]}: ${meaningOf(r).toLowerCase()}`, { arrow: true }))
    : [el("p", { class: "none", text: "Finished invoices will show up here." })]);
  const unread = activity.unsupported || [];
  $("inbox-note").textContent = unread.length ? `These files in the inbox folder can't be read: ${unread.join(", ")}` : "";
}

const closed = new Set(["Paid", "Rejected", "Skipped"]); // list groups that are folded

function drawList(selected) {
  const jobs = active();
  const groups = [
    ["On hold", "hold", state.on_hold],
    ["Paid", "check", state.paid],
    ["Rejected", "cross", state.rejected],
    ["Skipped", "skip", state.skipped],
  ];
  const key = [selected, jobs.map((j) => [j.id, !!j.invoice]), activity.version, [...closed]];
  fill("list", key, () => {
    const group = (name, count, rows, meaning) => {
      const node = el("details", { open: !closed.has(name) },
        el("summary", {}, `${name} (${count})`, icon("open", 18)),
        meaning && el("p", { class: "meaning", text: meaning }),
        ...(rows.length ? rows : [el("p", { class: "none", text: "None yet" })]));
      node.querySelector("summary").addEventListener("click", () => {
        if (node.open) closed.add(name);
        else closed.delete(name);
      });
      return node;
    };
    return [
      jobs.length > 0 && group("Checking now", jobs.length, jobs.map((j) =>
        row(`#job/${j.id}`, "arrow", j.invoice || { vendor: j.source_file }, j.invoice ? numberOf(j.invoice) : "Waiting", { current: j.id === selected }))),
      ...groups.map(([name, mark, records]) => group(name, records.length, records.map((r) =>
        row(`#inbox/${r.run_id}`, mark, r, numberOf(r), { current: r.run_id === selected })),
        name === "Paid" ? "Passed every check, or approved" : Object.values(DECISIONS).find(([word]) => word === name)[2])),
    ].filter(Boolean);
  });
}

async function drawInbox(kind, id) {
  $("inbox").classList.toggle("open", Boolean(id));
  if (kind === "job") {
    const job = activity.jobs.find((j) => j.id === id);
    if (job?.run_id) return location.replace(`#inbox/${job.run_id}`);
    if (!job) return location.replace("#inbox");
    drawList(id);
    if (job.status === "failed") {
      $("paper").replaceChildren(sheet(job.invoice));
      $("outcome").replaceChildren(backLink(), el("h1", { text: "Not checked" }),
        el("p", { text: "Something went wrong with this invoice, and the log has the details. Check with the bank before adding it again." }));
      delete $("paper").dataset.key;
      delete $("outcome").dataset.key;
      return;
    }
    fill("paper", [id, !!job.invoice], () => [job.invoice ? sheet(job.invoice) : el("article", { class: "sheet" }, el("h1", { text: job.source_file }))]);
    fill("outcome", [id, job.status, job.seconds, job.events.length], () => progressOf(job));
    return;
  }

  const shown = id || state.on_hold[0]?.run_id || state.history[0]?.run_id;
  if (id) {
    const home = [["Paid", state.paid], ["Rejected", state.rejected], ["Skipped", state.skipped]].find(([, records]) => records.some((r) => r.run_id === id));
    if (home && $("list").dataset.opened !== id) closed.delete(home[0]);
    $("list").dataset.opened = id;
  }
  drawList(shown);
  if (!shown) {
    fill("paper", "empty", () => [el("article", { class: "sheet" }, el("h1", { text: "No invoices yet" }), el("p", {}, el("a", { class: "link", href: "#add", text: "Add an invoice" }), " and it will show up here."))]);
    fill("outcome", "empty", () => []);
    return;
  }
  if (!results.has(shown)) results.set(shown, await ask(`/api/results/${shown}`));
  const record = results.get(shown);
  if (route()[0] === "inbox" && (route()[1] || shown) !== shown) return; // moved on while loading
  const onItems = record.report?.findings.filter((f) => ["hold", "reject"].includes(f.severity) && f.marks?.some((m) => m.startsWith("item"))) || [];
  fill("paper", [shown, record.decision], () => [sheet(record.invoice, {
    marks: record.marks, callouts: [...new Set(onItems.map((f) => f.message))], decision: record.settled_by ? "hold" : record.decision,
  })]);
  fill("outcome", [shown, record.decision, record.cannot_pay], () => outcomeOf(record));
}

function drawHistory() {
  const words = $("search").value.trim().toLowerCase();
  const amount = words.replace(/[$,]/g, "");
  const records = state.history.filter((r) =>
    (!filter || (r.decision === filter && !r.replaced)) &&
    ([r.vendor, r.invoice_number, r.source_file].some((v) => (v || "").toLowerCase().includes(words)) ||
      (/^\d[\d.]*$/.test(amount) && (r.total || "").startsWith(amount))));
  $("total-paid").textContent = money(state.total_paid);
  fill("filters", filter || "", () => FILTERS.map(([label, decision]) => {
    const button = el("button", { type: "button", class: "pick", text: label });
    button.setAttribute("aria-pressed", filter === decision);
    button.addEventListener("click", () => {
      filter = decision;
      drawHistory();
    });
    return button;
  }));
  fill("records", [activity.version, filter, words], () => {
    if (!records.length) {
      return [el("p", { class: "none", text: state.history.length || filter || words ? "No invoices match." : "Checked invoices will show up here." })];
    }
    const rows = records.map((r) => {
      const [word, mark] = DECISIONS[r.decision];
      const when = new Date(r.finished_at).toLocaleString("en-US", { month: "long", day: "numeric", hour: "numeric", minute: "2-digit" });
      const line = el("tr", {},
        el("td", {}, el("b", { text: vendorOf(r) })),
        el("td", { text: numberOf(r) }),
        el("td", { class: "amount", text: money(r.total, r.currency) }),
        el("td", {}, el("span", { class: "decision" }, icon(mark, 18), word), el("span", { class: "meaning", text: meaningOf(r) })),
        el("td", { text: when }),
        el("td", {}, el("a", { class: "decision", href: `#inbox/${r.run_id}` }, "Open", icon("arrow", 17))));
      line.addEventListener("click", () => {
        location.hash = `#inbox/${r.run_id}`;
        setTimeout(toTop);
      });
      return line;
    });
    return [el("div", { class: "scroll" }, el("table", {},
      el("thead", {}, el("tr", {}, ...["Vendor", "Invoice", "Amount", "Decision", "Checked", ""].map((text) =>
        el("th", { text, class: text === "Amount" ? "amount" : "" })))),
      el("tbody", {}, ...rows)))];
  });
}

const route = () => location.hash.slice(1).split("/");

async function draw() {
  if (!state) return;
  const [kind, id] = route();
  const screen = { inbox: "inbox", job: "inbox", history: "history" }[kind] || "add";
  for (const name of ["add", "inbox", "history"]) $(name).hidden = name !== screen;
  for (const link of all("nav a")) {
    if (link.hash === `#${screen}`) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  const count = active().length;
  $("status").textContent = count ? `Checking ${count} invoice${count === 1 ? "" : "s"} now` : "";
  try {
    if (screen === "add") drawAdd();
    if (screen === "history") drawHistory();
    if (screen === "inbox") await drawInbox(kind, id);
  } catch (error) {
    warn(error.message);
  }
}

// --- Keeping up to date ---

let lost = false;

async function update() {
  try {
    const news = await ask("/api/activity");
    if (news.version !== activity.version || !state) {
      state = await ask("/api/state");
      results.clear();
    }
    activity = news;
    if (lost) warn();
    lost = false;
  } catch (error) {
    lost = true;
    warn(error.message);
  }
  await draw();
}

async function keepUp() {
  await update();
  setTimeout(keepUp, active().length ? 600 : 1500);
}

// --- Actions ---

async function act(action) {
  warn();
  try {
    await action();
  } catch (error) {
    warn(error.message);
  }
}

const add = (files) => act(async () => {
  let first;
  for (const file of files) {
    const { job } = await post("/api/process", { file });
    first ||= job;
  }
  if (!first) return;
  await update();
  location.hash = `#job/${first}`;
  setTimeout(toTop);
});

$("choose").addEventListener("click", () => $("file").click());
$("file").addEventListener("change", async () => {
  await add([...$("file").files]);
  $("file").value = "";
});
// A file dropped anywhere is added, instead of the browser opening it.
addEventListener("dragover", (event) => {
  event.preventDefault();
  $("drop").classList.add("over");
});
addEventListener("dragleave", (event) => {
  if (!event.relatedTarget) $("drop").classList.remove("over");
});
addEventListener("drop", (event) => {
  event.preventDefault();
  $("drop").classList.remove("over");
  add([...event.dataTransfer.files]);
});

$("search").addEventListener("input", drawHistory);

$("confirm-no").addEventListener("click", () => $("confirm").close());
$("confirm-yes").addEventListener("click", () => act(async () => {
  $("confirm").close();
  const { id, decision } = settling;
  try {
    await post(`/api/results/${id}/${decision}`);
  } finally {
    results.delete(id);
    await update();
  }
  location.hash = `#inbox/${id}`;
  setTimeout(toTop);
}));

// A link starts a screen fresh: from the top, and showing what it promises. The
// browser's Back button keeps the search and place someone had.
document.addEventListener("click", (event) => {
  const link = event.target.closest('a[href^="#"]');
  if (!link) return;
  if (link.hash === "#history") {
    filter = undefined;
    $("search").value = "";
  }
  if (link.hash === "#inbox") closed.delete("On hold");
  setTimeout(toTop);
});

function toTop() {
  scrollTo(0, 0);
  for (const id of ["paper", "outcome"]) $(id).scrollTop = 0;
}

// Opening the app lands on the plain address. Refreshing a screen doesn't.
const justOpened = !location.hash;
if (justOpened) history.replaceState(null, "", "#add");
addEventListener("hashchange", draw);
keepUp();
