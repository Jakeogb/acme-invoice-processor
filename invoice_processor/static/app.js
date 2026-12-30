// Invoices are written by outsiders, so their text is only ever added as plain
// text, never as HTML.

const $ = (id) => document.getElementById(id);
const all = (selector) => [...document.querySelectorAll(selector)];

const DECISIONS = {
  approve: ["Paid", "check"],
  hold: ["On hold", "hold"],
  reject: ["Rejected", "cross"],
  duplicate: ["Skipped", "skip"],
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
  review: "VP review",
  critique: "Critic",
  "second check": "Second check",
  backup: "Backup AI",
  payment: "Payment",
};
const FILTERS = [["All"], ["Paid", "approve"], ["On hold", "hold"], ["Rejected", "reject"], ["Skipped", "duplicate"]];

let state = null; // saved results
let activity = { jobs: [], version: null };
let filter;
const results = new Map(); // full results already fetched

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

// House style for what the AI writes: no long dashes, and a full sentence.
function tidy(text) {
  const plain = text.replace(/\s*[—–]\s*/g, ", ").replace(/…/g, "").trim();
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

function wording(event, record) {
  const message = event.message;
  if (event.stage === "review") return tidy(message.replace(/^VP agent says \w+: /, ""));
  if (event.stage === "critique") return tidy(message.replace("Critic agrees", "Agrees with the VP review").replace("Critic disagrees: ", ""));
  if (event.stage === "payment" && record?.paid) {
    return `Sent ${money(record.invoice.total, record.invoice.currency)}. A repeat of this invoice will be skipped.`;
  }
  if (event.stage === "second check") {
    return tidy(message
      .replace(/lookup_item\((.*?)\)/g, "stock of $1")
      .replace(/payment_history\((.*?)\)/g, "payments for $1")
      .replace(/^Found it /, ""));
  }
  if (event.stage !== "validation") return tidy(message);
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
    step.verdict = event.verdict || event.message.match(/ says? (hold|reject)\b/)?.[1] || step.verdict || "ok";
    step.model = event.model || step.model;
  }
  const noticed = record?.report?.findings.filter((f) => f.severity === "warn" && f.code !== "duplicate") || [];
  const rules = steps.findLast((s) => s.stage === "validation");
  if (rules && noticed.length) rules.lines.push(`Also noticed: ${noticed.map((f) => f.message).join(". ")}.`);
  return steps;
}

function stepRow(step, mode = "done") {
  const mark = mode === "next" ? el("span", { class: "blank" }) : icon(mode === "now" ? "arrow" : { ok: "check", hold: "hold", reject: "cross" }[step.verdict]);
  return el("div", { class: `step ${mode}` }, mark,
    el("div", {},
      el("div", { class: "name" }, el(mode === "next" ? "span" : "b", { text: STAGES[step.stage] || "Decision" }),
        step.model && step.model !== "offline" && el("span", { text: step.model })),
      ...step.lines.map((text) => el("p", { text }))));
}

const backLink = () => el("a", { href: "#inbox", class: "link back", text: "Back to the list" });

function outcomeOf(record) {
  const [word, mark] = DECISIONS[record.decision];
  const amount = record.invoice && money(record.invoice.total, record.invoice.currency);
  const summary = {
    approve: `${amount} was sent to ${record.invoice?.vendor}`.replace(/\.?$/, "."),
    duplicate: "This bill was already paid, so nothing was sent.",
  }[record.decision] || "Nothing has been paid.";
  return [backLink(),
    el("h1", {}, icon(mark, 34), word),
    el("p", { text: summary }),
    el("h3", { text: "Why" }),
    el("div", { class: "lines" }, ...record.reasons.map((text) => el("p", { text: tidy(text) }))),
    record.next_steps?.length > 0 && el("h3", { text: "What to do next" }),
    record.next_steps?.length > 0 && el("div", { class: "lines" }, ...record.next_steps.map((text) => el("p", { text }))),
    el("h2", { text: "How it was checked" }),
    ...stepsFrom(record.events, record).map((step) => stepRow(step)),
    el("p", { class: "none", text: `File: ${record.source_file}. AI: ${record.mode}.` })].filter(Boolean);
}

// What is still to come, given what has happened so far.
function remaining(job) {
  const over = job.invoice && Number(job.invoice.total) > Number(state.second_check_over);
  const order = [
    ["intake", "Reading the invoice"],
    ["validation", "Checking stock, prices and the total"],
    ["review", "Deciding whether this is safe to pay"],
    ["critique", "Challenging the VP review"],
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
    el("p", { text: waiting ? "Another invoice is being checked first." : `Started ${job.seconds} seconds ago` }),
    el("progress", { max: order.length, value: at, ariaLabel: "Progress" }),
    el("p", { text: `Step ${Math.min(at + 1, order.length)} of ${order.length}` }),
    el("h2", { text: "Checks so far" }),
    ...stepsFrom(job.events).map((step) => stepRow(step)),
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
  $("needs-title").textContent = `Needs you (${holds.length})`;
  fill("needs", holds.slice(0, 3), () => holds.length
    ? holds.slice(0, 3).map((r) => row(`#inbox/${r.run_id}`, "hold", r, tidy(r.reasons[0] || ""), { arrow: true }))
    : [el("p", { class: "none", text: "Nothing needs you right now." })]);
  fill("finished", finished, () => finished.length
    ? finished.map((r) => row(`#inbox/${r.run_id}`, DECISIONS[r.decision][1], r, DECISIONS[r.decision][0], { arrow: true }))
    : [el("p", { class: "none", text: "Finished invoices will show up here." })]);
  for (const button of all("[data-ai]")) {
    const real = button.dataset.ai === "real";
    button.setAttribute("aria-pressed", real === activity.real_ai);
    button.disabled = real && !state.live_mode;
    if (button.disabled) button.title = "Add an API key to .env to use real AI";
  }
  $("inbox-note").textContent = [
    state.inbox && `You can also save invoices to this folder, and they will be checked on their own: ${state.inbox}`,
    activity.unsupported?.length && `These files in it can't be read: ${activity.unsupported.join(", ")}`,
  ].filter(Boolean).join(". ");
}

const closed = new Set(["Paid", "Rejected"]); // list groups that are folded

function drawList(selected) {
  const jobs = active();
  const groups = [
    ["On hold", "hold", state.on_hold],
    ["Paid", "check", state.paid],
    ["Rejected", "cross", state.rejected],
  ];
  const key = [selected, jobs.map((j) => [j.id, !!j.invoice]), activity.version, [...closed]];
  fill("list", key, () => {
    const group = (name, count, rows) => {
      const node = el("details", { open: !closed.has(name) },
        el("summary", {}, `${name} (${count})`, icon("open", 18)),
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
        row(`#inbox/${r.run_id}`, mark, r, numberOf(r), { current: r.run_id === selected })))),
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
    const home = [["Paid", state.paid], ["Rejected", state.rejected]].find(([, records]) => records.some((r) => r.run_id === id));
    if (home && $("list").dataset.opened !== id) closed.delete(home[0]);
    $("list").dataset.opened = id;
  }
  drawList(shown);
  if (!shown) {
    fill("paper", "empty", () => [el("article", { class: "sheet" }, el("h1", { text: "No invoices yet" }), el("p", { text: "Add one and it will show up here." }))]);
    fill("outcome", "empty", () => []);
    return;
  }
  if (!results.has(shown)) results.set(shown, await ask(`/api/results/${shown}`));
  const record = results.get(shown);
  if (route()[0] === "inbox" && (route()[1] || shown) !== shown) return; // moved on while loading
  const onItems = record.report?.findings.filter((f) => ["hold", "reject"].includes(f.severity) && f.marks?.some((m) => m.startsWith("item"))) || [];
  fill("paper", shown, () => [sheet(record.invoice, {
    marks: record.marks, callouts: [...new Set(onItems.map((f) => f.message))], decision: record.decision,
  })]);
  fill("outcome", shown, () => outcomeOf(record));
}

function drawHistory() {
  const words = $("search").value.trim().toLowerCase();
  const records = state.history.filter((r) =>
    (!filter || r.decision === filter) &&
    [r.vendor, r.invoice_number, r.source_file].some((v) => (v || "").toLowerCase().includes(words)));
  $("total-paid").textContent = money(state.total_paid);
  $("reset").hidden = !state.history.length;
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
      return [el("p", { class: "none", text: state.history.length ? "No invoices match." : "Checked invoices will show up here." })];
    }
    const rows = records.map((r) => {
      const [word, mark] = DECISIONS[r.decision];
      const when = new Date(r.finished_at).toLocaleString("en-US", { month: "long", day: "numeric", hour: "numeric", minute: "2-digit" });
      const line = el("tr", {},
        el("td", {}, el("b", { text: vendorOf(r) })),
        el("td", { text: numberOf(r) }),
        el("td", { class: "amount", text: money(r.total, r.currency) }),
        el("td", {}, el("span", { class: "decision" }, icon(mark, 18), word)),
        el("td", { text: when }),
        el("td", {}, el("a", { class: "decision", href: `#inbox/${r.run_id}` }, "Open", icon("arrow", 17))));
      line.addEventListener("click", () => { location.hash = `#inbox/${r.run_id}`; });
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
  $("status").textContent = count
    ? `Checking ${count} invoice${count === 1 ? "" : "s"} now`
    : "New invoices are checked automatically";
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
    if (news.version !== activity.version || !state) state = await ask("/api/state");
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

for (const button of all("[data-ai]")) {
  button.addEventListener("click", () => act(async () => {
    await post("/api/ai", { ai: button.dataset.ai });
    await update();
  }));
}

$("open-samples").addEventListener("click", () => {
  $("sample-list").replaceChildren(...state.samples.flatMap(([title, samples]) => [
    el("h3", { text: title }),
    ...samples.map((sample) => {
      const button = el("button", { type: "button" },
        el("span", { class: "row" },
          el("span", { class: "who" }, el("b", { text: vendorOf(sample) }), el("span", { text: `${numberOf(sample)}, ${sample.name.split(".").pop().toUpperCase()} file` })),
          el("span", { class: "amount", text: money(sample.total, sample.currency) })));
      button.addEventListener("click", () => act(async () => {
        $("samples").close();
        const { job } = await post("/api/process", { sample: sample.name });
        await update();
        location.hash = `#job/${job}`;
      }));
      return button;
    }),
  ]));
  $("samples").showModal();
});

$("search").addEventListener("input", drawHistory);
$("reset").addEventListener("click", () => $("confirm").showModal());
$("confirm").addEventListener("close", () => {
  if ($("confirm").returnValue !== "reset") return;
  $("confirm").returnValue = "";
  act(async () => {
    await post("/api/reset");
    await update();
  });
});
// --- Tutorial ---

// Each instruction has a place on the picture, as a percentage across and down.
// The pictures are screenshots of this app: retake them if the screens change.
const TOUR = [
  {
    title: "Add an invoice",
    lead: "This is where you start. Checking begins as soon as you add a file.",
    picture: "add",
    alt: "The Add an invoice screen",
    steps: [
      ["Drag an invoice onto the page, or press Choose a file.", 40.0, 58.3],
      ["No invoice handy? Press Try a sample and pick one.", 23.5, 70.5],
      ["Pick who does the checking. Real AI needs a key and costs a cent or two per invoice. Simulated AI is free.", 69.2, 70.5],
      ["Or save invoices to this folder. It stands in for the invoice email, and they are checked without a click.", 66.2, 76.1],
    ],
  },
  {
    title: "Watch it being checked",
    lead: "Several agents check each invoice. Real AI can take up to a minute.",
    picture: "checking",
    alt: "An invoice being checked, with the current step highlighted",
    steps: [
      ["The bar shows how far along it is.", 83.3, 29.2],
      ["Finished checks stay here with what they found.", 87.2, 35.7],
      ["The red band is the check happening now.", 98.0, 60.5],
      ["This is the invoice as the app read it. You can leave this screen and the check keeps going.", 45.0, 28.1],
    ],
  },
  {
    title: "Read the decision",
    lead: "If something is wrong, nothing is paid and the app shows you where.",
    picture: "hold",
    alt: "An invoice on hold, with the problem line marked in red",
    steps: [
      ["The decision is at the top.", 91.0, 18.8],
      ["The problem is marked in red on the invoice.", 39.2, 51.9],
      ["Why it stopped, in plain words.", 80.2, 28.3],
      ["What to do next. This happens outside the app, for example by calling the vendor.", 87.0, 39.9],
    ],
  },
  {
    title: "Know what each result means",
    lead: "The inbox sorts every invoice for you. Press a heading to open or close it.",
    picture: "paid",
    alt: "The inbox with invoices on hold, paid and rejected",
    steps: [
      ["On hold means a person needs to look at it.", 11.4, 16.1],
      ["Paid means every check passed. Payments here are simulated, so no real money moves.", 9.2, 50.4],
      ["Rejected means it can't be paid as sent.", 11.8, 87.3],
      ["Every decision comes with its reasons, even a payment.", 80.2, 28.7],
    ],
  },
  {
    title: "Look back at any invoice",
    lead: "History keeps every decision the app has made.",
    picture: "history",
    alt: "The History screen with every past decision",
    steps: [
      ["Show only paid, on hold, rejected or skipped invoices. Skipped means it was already paid.", 39.8, 28.0],
      ["Search by vendor or invoice number.", 94.8, 28.0],
      ["Press any row to see the full story.", 94.5, 40.7],
      ["Start over resets the demo. Old results are archived, not deleted.", 85.8, 19.7],
    ],
  },
];
let page = 0;

function showTour(at) {
  page = at;
  const { title, lead, picture, alt, steps } = TOUR[page];
  $("tour-count").textContent = `Step ${page + 1} of ${TOUR.length}`;
  $("tour-title").textContent = title;
  $("tour-lead").textContent = lead;
  $("tour-steps").replaceChildren(...steps.map(([text], i) => el("li", {}, el("span", { class: "number", text: i + 1 }), el("span", { text }))));
  $("tour-picture").replaceChildren(
    el("img", { src: `/static/tutorial/${picture}.png`, alt, width: 1800, height: 1125 }),
    ...steps.map(([, x, y], i) => {
      const mark = el("span", { class: "number", text: i + 1, ariaHidden: "true" });
      mark.style.left = `${x}%`;
      mark.style.top = `${y}%`;
      return mark;
    }));
  $("tour-back").disabled = page === 0;
  $("tour-next").textContent = page === TOUR.length - 1 ? "Start" : "Next";
  $("tour-again").checked = localStorage.getItem("tutorial") !== "off";
  if (!$("tour").open) $("tour").showModal();
}

$("help").addEventListener("click", () => showTour(0));
$("tour-back").addEventListener("click", () => showTour(page - 1));
$("tour-next").addEventListener("click", () => {
  if (page < TOUR.length - 1) showTour(page + 1);
  else $("tour").close();
});
$("tour-close").addEventListener("click", () => $("tour").close());
$("tour-again").addEventListener("change", () => localStorage.setItem("tutorial", $("tour-again").checked ? "on" : "off"));

// Opening the app lands on the plain address. Refreshing a screen doesn't.
if (!location.hash) {
  history.replaceState(null, "", "#add");
  if (localStorage.getItem("tutorial") !== "off") showTour(0);
}
addEventListener("hashchange", draw);
keepUp();
