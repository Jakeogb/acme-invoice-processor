// A short tour. The drawings copy the layout of the real screens on a 600 by 375
// grid, in gray shapes. Only the arrow and the thing it points at are red.

const shape = (tag, attributes, ...children) => {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
  node.append(...children);
  return node;
};
const box = (x, y, width, height, kind = "bar") => shape("rect", { x, y, width, height, rx: 3, class: kind });
const line = (d, kind) => shape("path", { d, class: kind });
const mark = (name, x, y, size = 14) =>
  shape("path", { d: ICONS[name], transform: `translate(${x} ${y}) scale(${size / 21})`, class: "mark" });
// Points right, down or up, with its tip at x, y.
const arrow = (x, y, turn = 0) =>
  shape("path", { d: "M-52 0H-4M-22 -17L-3 0L-22 17", transform: `translate(${x} ${y}) rotate(${turn})`, class: "arrow" });
const rows = (count, x, y, width, gap) =>
  Array.from({ length: count }, (_, i) => [
    box(x, y + i * gap, width * 0.5, 7), box(x + width * 0.82, y + i * gap, width * 0.18, 7),
    line(`M${x} ${y + 15 + i * gap}h${width}`, "rule"),
  ]).flat();

// The header every screen shares. "here" is the open tab.
const header = (here) => [
  shape("ellipse", { cx: 41, cy: 24, rx: 27, ry: 13, class: "ring" }), box(26, 21, 30, 6),
  ...[100, 162, 214].map((x, i) => box(x, 20, [46, 36, 42][i], 8, i === here ? "bar dark" : "bar")),
  box(458, 20, 70, 8), box(544, 13, 42, 22, "outline"),
  line("M0 48H600", "rule"),
];

// The invoices screen: a list, the invoice, and what the checks found.
const inbox = [
  line("M150 48V375M432 48V375", "rule"),
  box(12, 62, 60, 8, "bar dark"), ...rows(4, 12, 88, 126, 26),
  box(12, 202, 48, 8, "bar dark"), ...rows(3, 12, 228, 126, 26),
  box(166, 64, 250, 330, "paper"), box(182, 82, 88, 11, "bar dark"), box(340, 82, 60, 11, "bar dark"),
  ...[182, 262, 342].map((x) => box(x, 118, 50, 7)),
];

const TOUR = [
  {
    title: "Drop in an invoice",
    about: "An arrow shows a document being dropped into the large box on the Add invoice screen.",
    draw: () => [
      ...header(0), box(210, 64, 180, 14, "bar dark"),
      box(40, 96, 520, 156, "target"),
      line("M273 104h38l16 16v50h-54z", "page"), line("M311 104v16h16", "page"),
      box(282, 130, 36, 5), box(282, 141, 36, 5), box(282, 152, 24, 5),
      arrow(300, 234, 90),
      box(40, 278, 80, 9, "bar dark"), box(316, 278, 80, 9, "bar dark"),
      ...rows(3, 40, 304, 244, 26), ...rows(3, 316, 304, 244, 26),
    ],
  },
  {
    title: "It gets checked, and paid if all is right",
    about: "An arrow points at the list of finished checks, to the right of the invoice.",
    draw: () => [
      ...header(1), ...inbox, ...rows(4, 182, 156, 218, 30), box(320, 300, 80, 11, "bar dark"),
      box(446, 64, 90, 13, "bar dark"), box(438, 90, 154, 206, "target"),
      ...[0, 1, 2, 3].flatMap((i) => [mark("check", 446, 100 + i * 46, 20), box(476, 102 + i * 46, 60, 7, "bar dark"), box(476, 115 + i * 46, 104, 6)]),
      arrow(434, 278),
    ],
  },
  {
    title: "If not, it goes on hold and red shows why",
    about: "An arrow points at the line marked in red on an invoice that is on hold.",
    draw: () => [
      ...header(1), ...inbox, box(178, 180, 226, 28, "target"),
      ...rows(4, 182, 160, 218, 30), box(320, 300, 80, 11, "bar dark"),
      mark("hold", 442, 60, 22), box(470, 64, 70, 13, "bar dark"),
      ...[0, 1, 2].flatMap((i) => [box(446, 100 + i * 40, 134, 6), box(446, 112 + i * 40, 96, 6)]),
      arrow(172, 194),
    ],
  },
  {
    title: "Then approve it or reject it",
    about: "An arrow points at two buttons beside an invoice that is on hold.",
    draw: () => [
      ...header(1), ...inbox, ...rows(4, 182, 160, 218, 30), box(320, 300, 80, 11, "bar dark"),
      mark("hold", 442, 60, 22), box(470, 64, 70, 13, "bar dark"),
      ...[0, 1, 2].flatMap((i) => [box(446, 100 + i * 34, 134, 6), box(446, 111 + i * 34, 96, 6)]),
      box(438, 216, 154, 90, "target"),
      box(448, 226, 134, 30, "outline"), mark("check", 456, 233, 16), box(480, 238, 80, 7, "bar dark"),
      box(448, 266, 134, 30, "outline"), mark("cross", 456, 273, 16), box(480, 278, 50, 7, "bar dark"),
      arrow(434, 261),
    ],
  },
  {
    title: "Find every invoice in History",
    about: "An arrow points up at the History tab, above a table of past invoices.",
    draw: () => [
      ...header(2), box(206, 10, 58, 28, "target"), box(214, 20, 42, 8, "bar dark"),
      box(24, 66, 90, 14, "bar dark"),
      ...[24, 66, 108].map((x) => box(x, 98, 36, 18, "outline")), box(446, 98, 130, 18, "outline"),
      ...Array.from({ length: 8 }, (_, i) => [
        box(24, 142 + i * 28, 90, 7), box(330, 142 + i * 28, 50, 7), mark(["check", "hold", "check", "cross", "check", "skip", "hold", "check"][i], 416, 138 + i * 28, 13),
        box(436, 142 + i * 28, 40, 7), box(536, 142 + i * 28, 40, 7), line(`M24 ${158 + i * 28}H576`, "rule"),
      ]).flat(),
      arrow(235, 44, -90),
    ],
  },
];
let page = 0;

function showTour(at) {
  page = at;
  const { title, about, draw: drawing } = TOUR[page];
  $("tour-title").textContent = title;
  $("tour-count").textContent = `${page + 1} of ${TOUR.length}`;
  $("tour-drawing").replaceChildren(shape("svg", { viewBox: "0 0 600 375", role: "img", "aria-label": about }, ...drawing()));
  $("tour-back").hidden = page === 0;
  $("tour-next").textContent = page === TOUR.length - 1 ? "Done" : "Next";
  if (!$("tour").open) $("tour").showModal();
  $("tour-next").focus();
}

// Help says what the results mean, and can start the tour again.
$("guide-results").append(...Object.values(DECISIONS).map(([word, symbol, meaning]) =>
  el("div", { class: "row" }, icon(symbol), el("div", { class: "who" }, el("b", { text: word }), el("span", { text: meaning })))));
$("help").addEventListener("click", () => $("guide").showModal());
$("guide-close").addEventListener("click", () => $("guide").close());
$("guide-tour").addEventListener("click", () => {
  $("guide").close();
  showTour(0);
});
$("tour-back").addEventListener("click", () => showTour(page - 1));
$("tour-next").addEventListener("click", () => {
  if (page < TOUR.length - 1) showTour(page + 1);
  else $("tour").close();
});
$("tour-close").addEventListener("click", () => $("tour").close());

// Asked once. After that, the tour is under Help.
$("tour-no").addEventListener("click", () => $("welcome").close());
$("tour-yes").addEventListener("click", () => {
  $("welcome").close();
  showTour(0);
});
$("welcome").addEventListener("close", () => localStorage.setItem("tour", "offered"));
if (justOpened && !localStorage.getItem("tour")) $("welcome").showModal();
