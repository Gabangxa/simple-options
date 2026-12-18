"use strict";

const state = {
  coin: null,
  chain: null,
  expiry: null,          // selected expiry code
  legs: [],              // {symbol, side, quantity}, plus entry_price (your average) on a Bybit position
  legExpiry: null,       // expiry code shared by all legs
  priceAt: "market",
  feesOn: safeGet("feesOn") !== "false",
  feeRate: Number(safeGet("feeRate") || "0.03"),
  analysis: null,
  scrolledFor: null,
  gammaOn: safeGet("gamma") === "on",  // optional overlay; off unless the user turned it on
  history: {},           // per coin: {data, error, fetchedAt} from /api/history
  // the last hedge simulation, and the request it answered (JSON), so a result is never shown as current for other inputs
  hedge: { result: null, key: null, error: null, running: false },
  held: null,            // the Bybit position in the builder: {coin, code, expiry, entry_fees}
  account: { data: null, error: null },   // your Bybit positions, from /api/account
  alertNote: null,                        // the last alert action's outcome, shown under the positions
  // how each option's IV responds when the what-if price moves: skew, strike or moneyness
  volRule: ["skew", "strike", "moneyness"].includes(safeGet("volRule")) ? safeGet("volRule") : "skew",
  // the trade finder: its last answer, and the request it answered (JSON), as for the hedge simulator
  finder: { open: true, expiry: null, result: null, key: null, error: null, running: false },
  // the market read: volatility, skew, open contracts and the perpetual, from /api/market-read
  read: { coin: null, data: null, error: null },
  readOpen: null,        // which of its details is open: "price", "vol", "skew", "oi", "crowd" or null
  outlookOpen: new Set(),  // the positions whose "what it needs" detail is open, by key
};

const $ = (id) => document.getElementById(id);
const REFRESH_MS = 15000;
// open contracts and the perpetual change slowly, and the server caches them for longer still
const READ_REFRESH_MS = 60000;
const SVG = "http://www.w3.org/2000/svg";

/* ---------- formatting ---------- */

function decimalsFor(ref) {
  const a = Math.abs(ref);
  if (a >= 1000) return 0;
  if (a >= 10) return 2;
  if (a >= 1) return 3;
  return 4;
}
// one formatter per number of decimals: toLocaleString builds a new one on every call, and a chart's
// tooltips can call this thousands of times per render (a 30-day replay: about 80 ms that way)
const NUMBER_FORMATS = new Map();
function num(n, d = 0) {
  if (!NUMBER_FORMATS.has(d)) {
    NUMBER_FORMATS.set(d, new Intl.NumberFormat("en-US", { minimumFractionDigits: d, maximumFractionDigits: d }));
  }
  return NUMBER_FORMATS.get(d).format(Number(n));
}
function price(n, ref) {
  return num(n, decimalsFor(ref ?? n));
}
function moneyDecimals(ref) {
  return Math.max(decimalsFor(ref), Math.abs(ref) < 50 ? 2 : 0);
}
function money(n, ref, signed = false) {
  const text = num(Math.abs(n), moneyDecimals(ref ?? n));
  // a result that rounds to nothing, such as a break-even's, carries no sign
  if (!/[1-9]/.test(text)) n = 0;
  if (!signed) return (n < 0 ? "-" : "") + text;
  return (n > 0 ? "+" : n < 0 ? "-" : "") + text;
}
function pct(n, d = 1, signed = true) {
  const s = signed && n > 0 ? "+" : "";
  return `${s}${n.toFixed(d)}%`;
}
function dayLabel(days) {
  if (days < 1) return `${Math.round(days * 24)} hours`;
  const rounded = Math.round(days * 4) / 4;
  return `${rounded % 1 === 0 ? rounded.toFixed(0) : rounded} day${rounded === 1 ? "" : "s"}`;
}
function dateLabel(date) {
  return date.toLocaleDateString("en-GB", { weekday: "short", day: "numeric", month: "short" });
}
function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (v !== null && v !== undefined && v !== false) node.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) if (c !== null && c !== undefined) node.append(c.nodeType ? c : String(c));
  return node;
}
/* theme colours, read from the CSS tokens so charts follow light and dark mode */
function C(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(`--${name}`).trim();
}
function rgb(hex) {
  const h = hex.replace("#", "");
  const full = h.length === 3 ? h.split("").map((c) => c + c).join("") : h;
  return [0, 2, 4].map((i) => parseInt(full.slice(i, i + 2), 16));
}
function svg(tag, attrs = {}) {
  const node = document.createElementNS(SVG, tag);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
  return node;
}

/* ---------- api ---------- */

async function api(path, body, method = "POST") {
  const res = await fetch(path, body ? {
    method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  } : undefined);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const detail = typeof data.detail === "string" ? data.detail
      : Array.isArray(data.detail) ? data.detail.map((d) => d.msg).join("; ") : `Request failed (${res.status})`;
    throw new Error(detail);
  }
  return data;
}

/* ---------- feed status ---------- */

function setFeed(kind, text) {
  const feed = $("feed");
  feed.className = `feed ${kind}`;
  feed.replaceChildren(el("span", { class: "dot", "aria-hidden": "true" }), text);
}

/* ---------- coins ---------- */

async function loadCoins() {
  try {
    const data = await api("/api/coins");
    const saved = safeGet("coin");
    const coins = data.coins.length ? data.coins : ["BTC"];
    $("coins").replaceChildren(...coins.map((c) =>
      el("button", { type: "button", "aria-pressed": "false", "data-coin": c, onclick: () => selectCoin(c) }, c)));
    selectCoin(coins.includes(saved) ? saved : coins.includes("BTC") ? "BTC" : coins[0]);
  } catch (e) {
    setFeed("down", e.message);
  }
}

function selectCoin(coin) {
  if (coin === state.coin) return;
  if (state.legs.length && !confirm(`Switching to ${coin} clears your current position. Continue?`)) return;
  switchCoin(coin);
}

function switchCoin(coin) {
  legsChanged();
  state.coin = coin;
  state.legs = [];
  state.legExpiry = null;
  state.expiry = null;
  state.analysis = null;
  forgetHedgeRun();
  forgetFinder();
  safeSet("coin", coin);
  for (const b of $("coins").children) b.setAttribute("aria-pressed", String(b.dataset.coin === coin));
  resetLevers();
  renderPosition();
  loadChain();
  loadRead();
}

function safeGet(k) { try { return localStorage.getItem(k); } catch { return null; } }
function safeSet(k, v) { try { localStorage.setItem(k, v); } catch { /* storage unavailable */ } }

/* ---------- chain ---------- */

let chainTimer = null;

async function loadChain() {
  clearTimeout(chainTimer);
  const coin = state.coin;
  try {
    const chain = await api(`/api/chain/${coin}`);
    if (coin !== state.coin) return;
    state.chain = chain;
    const asOf = new Date(chain.as_of).toLocaleTimeString("en-GB");
    if (chain.source === "demo") setFeed("demo", `Demo data, not live prices (${asOf})`);
    else setFeed("live", `Live from Bybit, updated ${asOf}`);
    const codes = chain.expiries.map((e) => e.code);
    if (!codes.includes(state.expiry)) state.expiry = state.legExpiry && codes.includes(state.legExpiry)
      ? state.legExpiry : defaultExpiry(chain);
    renderExpiries();
    renderChain();
    renderFinder();
    if (state.legs.length) analyze(); else renderPosition();
  } catch (e) {
    setFeed("down", e.message);
  } finally {
    chainTimer = setTimeout(loadChain, REFRESH_MS);
  }
}

function defaultExpiry(chain) {
  // the first expiry at least a week out, which suits a first trade idea
  const pick = chain.expiries.find((e) => e.days >= 7) || chain.expiries[0];
  return pick ? pick.code : null;
}

function currentExpiry() {
  return state.chain?.expiries.find((e) => e.code === state.expiry) || null;
}

function renderExpiries() {
  const box = $("expiries");
  box.replaceChildren(...state.chain.expiries.map((e) => {
    const locked = state.legExpiry && state.legExpiry !== e.code;
    const d = new Date(e.expiry);
    const r = readOf(e.code);
    const tag = r?.vol_tag;
    return el("button", {
      type: "button", role: "tab", "aria-selected": String(e.code === state.expiry),
      disabled: locked,
      title: locked ? "Your position uses another expiry. Clear it to switch." : tag ? volTitle(r) : null,
      onclick: () => { state.expiry = e.code; state.scrolledFor = null; renderExpiries(); renderChain(); renderFinder(); if (!state.legs.length) renderPosition(); },
    }, d.toLocaleDateString("en-GB", { day: "numeric", month: "short" }), el("small", {}, dayLabel(e.days)),
    tag ? el("small", { class: `vol-tag ${tag}` }, `IV ${tag}`) : null);
  }));
}

function renderChain() {
  const exp = currentExpiry();
  const body = $("chain-body");
  if (!exp) { body.replaceChildren(); return; }
  const fwd = exp.forward;
  $("forward").replaceChildren(
    `${state.coin} forward for this expiry: `, el("strong", {}, price(fwd)),
    ` USDT. Expires ${dateLabel(new Date(exp.expiry))}, 08:00 UTC.`);

  const held = new Map(state.legs.map((l) => [l.symbol, l.side]));
  let atmIndex = 0, best = Infinity;
  exp.rows.forEach((r, i) => { const d = Math.abs(r.strike - fwd); if (d < best) { best = d; atmIndex = i; } });

  const quoteCells = (q, kind) => {
    const cls = kind === "call" ? "c" : "p";
    if (!q) return [el("td", { class: `${cls} muted` }, ""), el("td", { class: cls }), el("td", { class: cls }), el("td", { class: cls })];
    const side = held.get(q.symbol);
    const btn = (s, value) => el("td", { class: `${cls} pick ${s === "buy" ? "ask" : "bid"}${side === s ? " held" : ""}` },
      el("button", {
        type: "button", disabled: !(value > 0),
        title: value > 0 ? `${s === "buy" ? "Buy" : "Sell"} ${q.symbol} at ${price(value, fwd)}` : "No price available",
        onclick: () => addLeg(q.symbol, s),
      }, value > 0 ? price(value, fwd) : "none"));
    const iv = el("td", { class: `${cls} muted`, title: q.spread_iv_points != null ? `Bid to ask spread: ${q.spread_iv_points.toFixed(1)} vol points` : null }, `${(q.mark_iv * 100).toFixed(1)}%`);
    const delta = el("td", { class: `${cls} muted` }, (Math.abs(q.delta) < 0.005 ? 0 : q.delta).toFixed(2));
    return kind === "call" ? [btn("sell", q.bid), btn("buy", q.ask), iv, delta] : [delta, iv, btn("sell", q.bid), btn("buy", q.ask)];
  };

  const read = readOf(exp.code);
  const interest = new Map((read?.strikes || []).filter((s) => s.listed).map((s) => [strikeKey(s.strike), s]));
  const most = Math.max(0, ...[...interest.values()].map((s) => Math.max(s.calls, s.puts)));
  const strikeCell = (strike) => {
    const oi = interest.get(strikeKey(strike));
    if (!oi || !(most > 0)) return el("td", { class: "strike" }, price(strike, fwd));
    const at = (k) => k != null && strikeKey(k) === strikeKey(strike);
    const marks = [
      at(read.max_pain) ? "max pain" : null,
      at(read.most_calls) ? "most calls" : null,
      at(read.most_puts) ? "most puts" : null,
    ].filter(Boolean);
    return el("td", { class: "strike", title: oiTitle(oi, fwd) }, price(strike, fwd),
      marks.length ? el("button", {
        type: "button", class: "oi-mark", title: "What this means", onclick: () => openRead("oi"),
      }, marks.join(", ")) : null,
      el("span", { class: "oi-bars", "aria-hidden": "true" },
        el("i", { class: "c", style: `width: calc(${(50 * oi.calls / most).toFixed(2)}% - 1px)` }),
        el("i", { class: "p", style: `width: calc(${(50 * oi.puts / most).toFixed(2)}% - 1px)` })));
  };

  body.replaceChildren(...exp.rows.map((r, i) => el("tr", {
    class: [i === atmIndex ? "atm" : "", r.strike < fwd ? "itm-call" : "", r.strike > fwd ? "itm-put" : ""].join(" "),
  }, ...quoteCells(r.call, "call"), strikeCell(r.strike), ...quoteCells(r.put, "put"))));
  renderRead(exp);

  if (state.scrolledFor !== exp.code) {
    state.scrolledFor = exp.code;
    const row = body.children[atmIndex];
    const scroller = $("chain-scroll");
    if (row) scroller.scrollTop = Math.max(row.offsetTop - scroller.clientHeight / 2, 0);
  }
}

/* ---------- the market read ---------- */

let readTimer = null;
let readSeq = 0;

async function loadRead() {
  clearTimeout(readTimer);
  const coin = state.coin, seq = ++readSeq;
  if (state.read.coin !== coin) state.read = { coin, data: null, error: null };
  try {
    const data = await api(`/api/market-read/${coin}`);
    if (seq !== readSeq) return;
    state.read = { coin, data, error: null };
  } catch (e) {
    if (seq !== readSeq) return;
    state.read = { ...state.read, error: e.message };     // an earlier reading stays up, marked as stale
  }
  readTimer = setTimeout(loadRead, READ_REFRESH_MS);
  if (state.chain && state.chain.coin === coin) { renderExpiries(); renderChain(); }
}

function readOf(code) {
  if (state.read.coin !== state.coin || !state.read.data) return null;
  return state.read.data.expiries.find((e) => e.code === code) || null;
}

function strikeKey(k) { return Number(k).toPrecision(12); }
function volPct(v) { return `${(v * 100).toFixed(1)}%`; }
function coins(n) { return `${num(n, n >= 1000 ? 0 : n >= 10 ? 1 : 2)} ${state.coin}`; }

function volTitle(r) {
  return `Implied volatility ${volPct(r.atm_iv)} at the money, against ${volPct(r.realized_vol)} `
    + `in the price's moves over the last ${r.lookback_days} days`;
}

function oiTitle(s, ref) {
  const deribit = s.deribit_calls + s.deribit_puts, all = s.calls + s.puts;
  return `Open contracts at ${price(s.strike, ref)}: ${coins(s.calls)} in calls, ${coins(s.puts)} in puts`
    + (all > 0 && deribit > 0 ? ` (${Math.round(100 * deribit / all)}% on Deribit)` : "");
}

function openRead(which) {
  state.readOpen = state.readOpen === which ? null : which;
  renderRead(currentExpiry());
}

const SKEW_WORDS = { puts: "puts cost more", calls: "calls cost more", balanced: "balanced" };

function renderRead(exp) {
  const box = $("read");
  if (!exp) { box.replaceChildren(); return; }
  const { data, error } = state.read.coin === state.coin ? state.read : { data: null, error: null };
  if (!data) {
    box.replaceChildren(el("p", { class: "read-note" }, error ? `Market read unavailable: ${error}` : "Reading the market..."));
    return;
  }
  const r = readOf(exp.code);
  if (!r) { box.replaceChildren(); return; }
  const crowd = data.crowd;
  const chip = (key, label, value, cls = "") => el("button", {
    type: "button", class: "read-chip", "aria-expanded": String(state.readOpen === key), "aria-controls": "read-detail",
    onclick: () => openRead(key),
  }, el("small", {}, label), el("span", { class: cls }, value));
  const p = data.price;
  const chips = el("div", { class: "read-chips", role: "group", "aria-label": "Market read for this expiry" },
    "price" in data ? chip("price", "Price", p ? `${pct(p.change_24h_pct)} in 24 hours` : "no reading") : null,
    chip("vol", "Volatility", r.vol_tag || "no reading", r.vol_tag ? `tag-${r.vol_tag}` : ""),
    chip("skew", "Skew", SKEW_WORDS[r.skew_tag] || "no reading"),
    chip("oi", "Open contracts", r.max_pain != null ? `max pain ${price(r.max_pain, exp.forward)}` : "none"),
    chip("crowd", "Perpetual", crowd?.funding_annual != null ? `funding ${pct(crowd.funding_annual * 100)} a year` : "no reading"));
  const parts = [chips];
  if (r.call_oi + r.put_oi > 0) {
    parts.push(el("p", { class: "read-legend" }, "Bars on each strike: open contracts in ",
      el("span", { class: "swatch c", "aria-hidden": "true" }), " calls and ",
      el("span", { class: "swatch p", "aria-hidden": "true" }), " puts",
      data.positioning_problem ? " on Bybit." : ", on Bybit and Deribit."));
  }
  if (error) parts.push(el("p", { class: "read-note" }, `Not refreshed: ${error}`));
  const old = $("read-detail");
  const scrolled = old ? old.scrollTop : 0;
  if (state.readOpen) {
    const detail = { price: priceDetail, vol: volDetail, skew: skewDetail, oi: oiDetail, crowd: crowdDetail }[state.readOpen](r, data, exp);
    parts.push(el("div", { class: "read-detail", id: "read-detail" }, ...detail));
  }
  box.replaceChildren(...parts);
  if ($("read-detail")) $("read-detail").scrollTop = scrolled;
}

function shortDay(iso) {
  return new Date(iso).toLocaleDateString("en-GB", { day: "numeric", month: "short" });
}

function readTable(heads, rows, currentIndex = -1) {
  return el("table", { class: "read-table" },
    el("thead", {}, el("tr", {}, ...heads.map((h) => el("th", {}, h)))),
    el("tbody", {}, ...rows.map((cells, i) => el("tr", { class: i === currentIndex ? "current" : "" },
      ...cells.map((c) => el("td", {}, c ?? "-"))))));
}

function expiryRows(data) {
  // the chain's dates, so the tables read like the tabs above them
  return (state.chain?.expiries || []).map((e) => [e, data.expiries.find((x) => x.code === e.code)]).filter(([, x]) => x);
}

function priceDetail(r, data) {
  const p = data.price, b = data.benchmark;
  const out = [];
  if (!p) {
    out.push(el("p", {}, data.price_problem || "The price could not be read."));
  } else {
    const ref = p.last;
    out.push(el("p", {}, `${p.symbol} is at `, el("strong", {}, price(p.last, ref)), `, ${p.change_24h_pct >= 0 ? "up" : "down"} `,
      el("strong", {}, pct(Math.abs(p.change_24h_pct), 1, false)), ` on 24 hours ago (low ${price(p.low_24h, ref)}, high ${price(p.high_24h, ref)}).`,
      p.change_7d_pct != null ? ` Over the last 7 days: ${pct(p.change_7d_pct)}.` : ""));
    if (p.low_30d != null) {
      const place = p.place_30d == null ? "" : `: it sits ${Math.round(p.place_30d * 100)}% of the way up that range`
        + (p.place_30d <= 0.15 ? ", near its low" : p.place_30d >= 0.85 ? ", near its high" : "");
      out.push(el("p", {}, `Over the last 30 days it traded between ${price(p.low_30d, ref)} and ${price(p.high_30d, ref)}${place}.`));
    }
  }
  if (b) {
    const parts = [`${b.coin}, read here for the crypto market as a whole: `, el("strong", {}, pct(b.change_24h_pct)), " in 24 hours"];
    if (b.change_7d_pct != null) parts.push(`, ${pct(b.change_7d_pct)} over 7 days`);
    parts.push(".");
    if (b.lead_7d_points != null) {
      const lead = b.lead_7d_points;
      parts.push(` Over those 7 days ${data.coin} did ${Math.abs(lead).toFixed(1)} percentage points ${lead >= 0 ? "better" : "worse"} than ${b.coin}.`);
    }
    out.push(el("p", {}, ...parts));
    const v = b.vol_index;
    if (v) {
      const mood = v.percentile >= 80 ? "options across the market are priced for big moves"
        : v.percentile <= 20 ? "options across the market are priced for calm" : "about middling";
      out.push(el("p", {}, `Deribit's ${b.coin} volatility index (${v.name}) is `, el("strong", {}, v.value.toFixed(1)),
        `, higher than on ${Math.round(v.percentile)}% of days in the past year: ${mood}.`));
    }
  } else if (data.benchmark_problem) {
    out.push(el("p", { class: "read-note" }, data.benchmark_problem));
  }
  out.push(el("p", { class: "read-note" }, "Context, not a forecast. Moves over 7 and 30 days are from daily closes of the "
    + "USDT perpetual; the last 24 hours are from its price now."));
  return out;
}

function volDetail(r, data, exp) {
  const out = [];
  if (r.atm_iv == null) {
    out.push(el("p", {}, "There are too few prices on this date to read its volatility."));
  } else if (r.realized_vol == null) {
    out.push(el("p", {}, `At the money, options on ${shortDay(exp.expiry)} are priced at ${volPct(r.atm_iv)} implied volatility. `,
      data.history_problem || "There are no past moves to compare it with."));
  } else {
    const diff = r.iv_to_realized - 1;
    const more = diff >= 0 ? `${Math.round(diff * 100)}% more` : `${Math.round(-diff * 100)}% less`;
    const verdict = {
      cheap: "cheap against recent moves",
      usual: "about usual, as implied volatility tends to sit a little above the moves that follow",
      rich: "rich against recent moves",
    }[r.vol_tag];
    out.push(el("p", {}, `At the money, options on ${shortDay(exp.expiry)} are priced at `, el("strong", {}, volPct(r.atm_iv)),
      ` implied volatility. Over the last ${r.lookback_days} days the price moved at `, el("strong", {}, volPct(r.realized_vol)),
      `, so these options price in ${more} movement than the price has been making: ${verdict}.`));
  }
  const idx = data.vol_index;
  if (idx) {
    out.push(el("p", {}, `Deribit's ${data.coin} volatility index (${idx.name}, 30 days ahead) is `, el("strong", {}, idx.value.toFixed(1)),
      `, higher than on ${Math.round(idx.percentile)}% of days in the past year (range ${idx.low.toFixed(1)} to ${idx.high.toFixed(1)}).`));
  } else if (data.vol_index_problem) {
    out.push(el("p", { class: "read-note" }, data.vol_index_problem));
  }
  const rv = data.realized;
  if (rv["7"] != null) {
    out.push(el("p", {}, `The price moved at ${volPct(rv["7"])} over the last 7 days`,
      rv["30"] != null ? `, ${volPct(rv["30"])} over 30` : "", rv["90"] != null ? ` and ${volPct(rv["90"])} over 90` : "", "."));
  }
  const rows = expiryRows(data);
  out.push(readTable(["Date", "IV at the money", "Price moved", "Over", "Reading"],
    rows.map(([e, x]) => [shortDay(e.expiry), x.atm_iv != null ? volPct(x.atm_iv) : null,
      x.realized_vol != null ? volPct(x.realized_vol) : null, `${x.lookback_days} days`, x.vol_tag]),
    rows.findIndex(([e]) => e.code === exp.code)));
  out.push(el("p", { class: "read-note" }, "Past moves are not a forecast. Implied volatility from 10% below the price's "
    + "recent moves to 20% above them reads as usual; below that band is cheap, above it rich. Each date is compared with "
    + "as many past days as it has left, from 7 to 90."));
  return out;
}

function skewDetail(r, data, exp) {
  const out = [];
  if (r.risk_reversal_points == null) {
    out.push(el("p", {}, "There are too few prices on this date to read its skew."));
  } else {
    const gap = Math.abs(r.risk_reversal_points).toFixed(1);
    const side = {
      puts: `puts cost ${gap} vol points more. The market pays more for protection against a fall than for a bet on a rise, so calls are the cheaper side: a bought put pays the higher price, and a put spread sells some of it back.`,
      calls: `calls cost ${gap} vol points more. The market pays more for a bet on a rise than for protection against a fall, so puts are the cheaper side: a bought call pays the higher price, and a call spread sells some of it back.`,
      balanced: "calls and puts are priced within a vol point of each other.",
    }[r.skew_tag];
    out.push(el("p", {}, `On ${shortDay(exp.expiry)}, the call with a delta of 0.25 is priced at `, el("strong", {}, volPct(r.call_25d_iv)),
      " implied volatility and the put with a delta of -0.25 at ", el("strong", {}, volPct(r.put_25d_iv)), `: ${side}`));
    if (r.butterfly_points != null) {
      const bf = r.butterfly_points;
      out.push(el("p", {}, bf > 0
        ? `On average the two sit ${bf.toFixed(1)} vol points above at-the-money: big moves either way are priced higher than small ones.`
        : `On average the two sit ${Math.abs(bf).toFixed(1)} vol points below at-the-money: big moves are priced no higher than small ones.`));
    }
  }
  const rows = expiryRows(data);
  out.push(readTable(["Date", "0.25 call", "-0.25 put", "Call less put", "Reading"],
    rows.map(([e, x]) => [shortDay(e.expiry), x.call_25d_iv != null ? volPct(x.call_25d_iv) : null,
      x.put_25d_iv != null ? volPct(x.put_25d_iv) : null,
      x.risk_reversal_points != null ? `${x.risk_reversal_points > 0 ? "+" : ""}${x.risk_reversal_points.toFixed(1)}` : null,
      SKEW_WORDS[x.skew_tag]]),
    rows.findIndex(([e]) => e.code === exp.code)));
  out.push(el("p", { class: "read-note" }, "The skew is part of every price in the app already: the what-if tools and the "
    + "chance of profit read it. This shows which side it favours."));
  return out;
}

function oiDetail(r, data, exp) {
  const out = [];
  const fwd = exp.forward;
  const total = r.call_oi + r.put_oi;
  if (!(total > 0)) {
    out.push(el("p", {}, "No open contracts were found on this date."));
  } else {
    const share = Math.round(100 * r.deribit_oi / total);
    out.push(el("p", {}, `Open contracts on ${shortDay(exp.expiry)}: `, el("strong", {}, coins(r.call_oi)), " in calls and ",
      el("strong", {}, coins(r.put_oi)), " in puts",
      r.put_call != null ? ` (puts per call: ${r.put_call.toFixed(2)})` : "",
      r.deribit_oi > 0 ? `, ${share}% of them on Deribit.` : ", all on Bybit."));
    const unlisted = (k) => r.strikes.find((s) => s.strike === k && !s.listed) ? " (not listed on Bybit)" : "";
    const facts = [];
    if (r.most_calls != null) facts.push(`Most calls: ${price(r.most_calls, fwd)}${unlisted(r.most_calls)}.`);
    if (r.most_puts != null) facts.push(`Most puts: ${price(r.most_puts, fwd)}${unlisted(r.most_puts)}.`);
    if (r.max_pain != null) facts.push(`Max pain: ${price(r.max_pain, fwd)}${unlisted(r.max_pain)}, the price at which these options would pay their holders the least if they settled there.`);
    out.push(el("p", {}, facts.join(" ")));
    const top = [...r.strikes].sort((a, b) => (b.calls + b.puts) - (a.calls + a.puts)).slice(0, 8)
      .sort((a, b) => a.strike - b.strike);
    out.push(readTable(["Strike", "Calls", "Puts", "On Deribit"],
      top.map((s) => [price(s.strike, fwd) + (s.listed ? "" : " *"), coins(s.calls), coins(s.puts),
        s.calls + s.puts > 0 ? `${Math.round(100 * (s.deribit_calls + s.deribit_puts) / (s.calls + s.puts))}%` : null])));
    if (top.some((s) => !s.listed)) out.push(el("p", { class: "read-note" }, "* Listed on Deribit only."));
  }
  if (data.positioning_problem) out.push(el("p", { class: "read-note" }, data.positioning_problem));
  out.push(el("p", { class: "read-note" }, "This is where contracts sit, not where the price is going. Some traders "
    + "expect the price to drift toward max pain into expiry, and the dealers on the other side of a large strike can slow "
    + "the price near it while they hedge; neither is reliable."));
  return out;
}

function crowdDetail(r, data) {
  const c = data.crowd;
  if (!c) return [el("p", {}, data.crowd_problem || "The perpetual could not be read.")];
  const out = [];
  if (c.funding_rate != null) {
    const sign = c.funding_rate > 0 ? "Positive funding means traders holding leveraged longs pay those holding shorts: the crowd leans long."
      : c.funding_rate < 0 ? "Negative funding means traders holding shorts pay those holding longs: the crowd leans short."
      : "Zero funding means neither side pays the other.";
    out.push(el("p", {}, `Funding on ${c.symbol} last settled at ${pct(c.funding_rate * 100, 4)}`,
      c.funding_hours ? ` for ${c.funding_hours} hours` : "", ", ",
      c.funding_annual != null ? el("strong", {}, `${pct(c.funding_annual * 100)} a year`) : "", " at that rate",
      c.funding_week_annual != null ? `; over the past week, ${pct(c.funding_week_annual * 100)} a year` : "", `. ${sign}`));
  }
  if (c.long_share != null) {
    out.push(el("p", {}, `${Math.round(c.long_share * 100)}% of Bybit accounts holding ${c.symbol} are net long`,
      c.long_share_before != null ? `, against ${Math.round(c.long_share_before * 100)}% a week ago.` : "."));
  }
  if (c.open_interest != null) {
    const change = c.open_interest_before ? c.open_interest / c.open_interest_before - 1 : null;
    out.push(el("p", {}, `Open interest on the perpetual: ${coins(c.open_interest)}`,
      change != null ? `, ${change >= 0 ? "up" : "down"} ${Math.abs(change * 100).toFixed(1)}% on a week ago.` : "."));
  }
  out.push(el("p", { class: "read-note" }, "Context, not a forecast: on their own these readings say little about where "
    + "the price goes next. Very lopsided ones show a crowded trade, which can unwind sharply either way."));
  return out;
}

/* ---------- position ---------- */

function addLeg(symbol, side) {
  hideError();
  if (state.legExpiry && state.legExpiry !== state.expiry) {
    showError("All options in a position must share one expiry. Clear the position to use another date.");
    return;
  }
  legsChanged();
  const existing = state.legs.find((l) => l.symbol === symbol);
  if (existing) {
    if (existing.side === side) existing.quantity += 1;
    else existing.side = side;
  } else {
    state.legs.push({ symbol, side, quantity: 1 });
  }
  state.legExpiry = state.expiry;
  renderExpiries();
  renderChain();
  renderPosition();
  analyze({ reveal: true });
}

function revealWork() {
  // on narrow screens the position sits below the chain; bring it into view
  // the sticky header wraps to different heights, so measure it rather than guess
  if (window.matchMedia("(max-width: 1100px)").matches) {
    const header = document.querySelector(".bar").offsetHeight;
    const top = $("pos-title").getBoundingClientRect().top + window.scrollY - header - 12;
    window.scrollTo({ top, behavior: "smooth" });
  }
}

function removeLeg(symbol) {
  legsChanged();
  state.legs = state.legs.filter((l) => l.symbol !== symbol);
  if (!state.legs.length) { state.legExpiry = null; state.analysis = null; state.finder.open = true; resetLevers(); renderFinder(); }
  renderExpiries();
  renderChain();
  renderPosition();
  if (state.legs.length) analyze();
}

/* ---------- start panel and example trades ---------- */

function exampleTrades() {
  const exp = currentExpiry();
  if (!exp) return [];
  const rows = exp.rows.filter((r) => r.call && r.put);
  const fwd = exp.forward;
  const ok = (q, side) => q && (side === "buy" ? q.ask > 0 : q.bid > 0);
  const atm = rows.reduce((best, r) => (!best || Math.abs(r.strike - fwd) < Math.abs(best.strike - fwd) ? r : best), null);
  const above = rows.filter((r) => r.strike > fwd);
  const below = rows.filter((r) => r.strike < fwd).reverse();
  const out = [];
  if (above[0] && ok(above[0].call, "buy")) out.push({
    title: "Buy a call", why: "You expect the price to rise.",
    legs: [{ symbol: above[0].call.symbol, side: "buy", quantity: 1 }],
  });
  if (below[0] && ok(below[0].put, "buy")) out.push({
    title: "Buy a put", why: "You expect the price to fall.",
    legs: [{ symbol: below[0].put.symbol, side: "buy", quantity: 1 }],
  });
  if (atm && ok(atm.call, "buy") && ok(atm.put, "buy")) out.push({
    title: "Buy a straddle", why: "You expect a big move but do not know which way.",
    legs: [{ symbol: atm.call.symbol, side: "buy", quantity: 1 }, { symbol: atm.put.symbol, side: "buy", quantity: 1 }],
  });
  const far = above.slice(2).find((r) => ok(r.call, "sell"));
  if (above[0] && far && ok(above[0].call, "buy")) out.push({
    title: "Buy a call spread", why: "You expect a moderate rise and want to pay less.",
    legs: [{ symbol: above[0].call.symbol, side: "buy", quantity: 1 }, { symbol: far.call.symbol, side: "sell", quantity: 1 }],
  });
  return out;
}

function useExample(ex) {
  hideError();
  legsChanged();
  state.legs = ex.legs.map((l) => ({ ...l }));
  state.legExpiry = state.expiry;
  resetLevers();
  renderExpiries();
  renderChain();
  renderPosition();
  analyze({ reveal: true });
}

function renderStart() {
  const examples = exampleTrades();
  return el("div", { class: "start" },
    el("p", { class: "start-lead" }, "Pick an option in the chain to see what it costs, what you could make or lose, and how that changes with price, time and volatility."),
    el("ol", { class: "steps" },
      el("li", {}, "Choose an expiry date above the chain."),
      el("li", {}, "Click an ", el("strong", {}, "ask"), " price to buy that option."),
      el("li", {}, "Add a second option if you want a straddle, strangle or spread.")),
    examples.length ? el("div", { class: "examples" },
      el("p", { class: "examples-title" }, "Or start from an example for this expiry:"),
      el("div", { class: "example-list" }, ...examples.map((ex) =>
        el("button", { type: "button", class: "example", onclick: () => useExample(ex) },
          el("span", { class: "ex-title" }, ex.title), el("span", { class: "ex-why" }, ex.why))))) : null,
    el("div", { class: "preview" },
      el("p", { class: "examples-title" }, "Once you pick, this side of the screen shows:"),
      el("ul", {},
        el("li", {}, "What you pay, the most you can lose and gain, and your break-even price"),
        el("li", {}, "What-if levers for price, days and volatility, explained in plain words"),
        el("li", {}, "A profit chart and a price-by-day heatmap"),
        el("li", {}, "Which assumption your result depends on most"))));
}

function describeLeg(symbol) {
  const parts = symbol.split("-");
  const kind = parts[3] === "C" ? "call" : "put";
  return { strike: Number(parts[2]), kind };
}

function renderPosition() {
  const box = $("legs");
  const showWork = state.legs.length > 0 && state.analysis;
  for (const id of ["whatif-sheet", "charts-sheet", "sens-sheet", "gamma-sheet"]) $(id).hidden = !showWork;
  $("facts").hidden = !showWork;

  document.querySelector(".desk").classList.toggle("has-position", state.legs.length > 0);
  renderHeldBox();
  if (!state.legs.length) {
    box.replaceChildren(renderStart());
    return;
  }
  const details = new Map((state.analysis?.legs || []).map((d) => [d.symbol, d]));
  const ref = currentExpiry()?.forward ?? 1;
  box.replaceChildren(...state.legs.map((leg) => {
    const { strike, kind } = describeLeg(leg.symbol);
    const d = details.get(leg.symbol);
    const total = d ? d.entry_price * leg.quantity : null;
    const sideBtn = (s) => el("button", {
      type: "button", class: s, "aria-pressed": String(leg.side === s),
      onclick: () => { legsChanged(); leg.side = s; renderPosition(); renderChain(); analyze(); },
    }, s === "buy" ? "Buy" : "Sell");
    const warn = d && d.spread_iv_points != null && d.spread_iv_points > 5
      ? el("p", { class: "warn" }, `Wide market: bid and ask are ${d.spread_iv_points.toFixed(1)} vol points apart, so getting in and out is costly.`)
      : null;
    return el("div", { class: "leg" },
      el("div", { class: "side", role: "group", "aria-label": "Buy or sell" }, sideBtn("buy"), sideBtn("sell")),
      el("div", { class: "what" }, `${price(strike, ref)} ${kind}`, el("small", {}, leg.symbol)),
      el("label", { class: "qty" }, "Qty",
        el("input", {
          type: "number", min: "0.01", step: "0.01", value: String(leg.quantity),
          "aria-label": `Quantity for ${leg.symbol}`,
          onchange: (ev) => {
            const v = Number(ev.target.value);
            if (v > 0) { legsChanged(); leg.quantity = v; renderPosition(); analyze(); } else ev.target.value = String(leg.quantity);
          },
        })),
      el("div", { class: "cost" }, total == null ? "" : money(total, ref),
        el("small", {}, total == null ? "" : leg.side === "buy" ? "you pay" : "you receive")),
      el("button", { type: "button", class: "remove", "aria-label": `Remove ${leg.symbol}`, onclick: () => removeLeg(leg.symbol) }, "×"),
      warn);
  }));
}

function showError(msg) { const e = $("error"); e.textContent = msg; e.hidden = false; }
function hideError() { $("error").hidden = true; }

/* ---------- analysis ---------- */

let analyzeTimer = null;
let analyzeSeq = 0;
// scrolling before the result renders lands short: the page is not full height yet
let revealAfterAnalyze = false;

function analyze({ reveal = false } = {}) {
  if (reveal) revealAfterAnalyze = true;
  clearTimeout(analyzeTimer);
  analyzeTimer = setTimeout(runAnalyze, 60);
}

async function runAnalyze() {
  if (!state.legs.length) return;
  const seq = ++analyzeSeq;
  try {
    const result = await api("/api/analyze", {
      coin: state.coin, legs: state.legs, price_at: state.priceAt,
      include_fees: state.feesOn, fee_rate_pct: state.feeRate, entry_fees: state.held?.entry_fees ?? null,
      vol_rule: state.volRule,
      move_pct: Number($("move").value), days_elapsed: Number($("days").value), iv_change: Number($("iv").value),
    });
    if (seq !== analyzeSeq) return;
    state.analysis = result;
    hideError();
    syncDaySlider(result.days_to_expiry);
    renderPosition();
    renderFacts(result);
    renderReadout(result);
    renderPayoff(result);
    renderHeat(result);
    renderSens(result);
    renderGamma();
  } catch (e) {
    if (seq !== analyzeSeq) return;
    state.analysis = null;
    renderPosition();
    showError(e.message);
  }
  // reveal on errors too, so the message is not left off-screen
  if (revealAfterAnalyze) { revealAfterAnalyze = false; revealWork(); }
}

function syncDaySlider(dte) {
  const s = $("days");
  s.max = String(Math.max(dte, 0.01));
  s.step = dte < 3 ? String(1 / 24) : "0.25";
  if (Number(s.value) > dte) s.value = String(dte);
  updateLeverLabels();
}

function updateLeverLabels() {
  $("move-out").textContent = pct(Number($("move").value), 1);
  const days = Number($("days").value);
  $("days-out").textContent = days === 0 ? "today" : dayLabel(days);
  const iv = Number($("iv").value);
  // a number even at zero: the price rule can still move IV, and the readout says by how much
  $("iv-out").textContent = `${iv > 0 ? "+" : ""}${iv} points`;
}

function resetLevers() {
  $("move").value = "0"; $("days").value = "0"; $("iv").value = "0";
  updateLeverLabels();
}

function renderFacts(a) {
  const ref = a.forward;
  const fees = a.fees_included;
  const be = a.breakevens.map((b, i) => `${price(b, ref)} (${pct(a.breakeven_moves[i])})`).join(" or ");
  const exitCost = -a.now.pnl;
  const settlement = !fees ? ""
    : a.delivery_fee_applies ? ` If it expires in the money, a ${a.delivery_fee_rate_pct.toFixed(3).replace(/0+$/, "")}% settlement fee applies instead.`
    : " No settlement fee on daily options.";
  const items = [
    [state.held ? "You paid" : "You pay", `${money(a.net_premium + a.entry_fees, ref)} USDT`,
      fees ? `premium ${money(a.net_premium, ref)} plus fees ${money(a.entry_fees, ref)}`
        : `${pct(100 * a.net_premium / (a.forward * Math.max(...a.legs.map((l) => l.quantity))), 2, false)} of the ${state.coin} price`],
    ["Most you can lose", `${money(a.max_loss, ref)} USDT`, fees ? "if the options expire worthless, fees included" : "if the options expire worthless"],
    ["Most you can gain", a.max_gain == null ? "No limit" : `${money(a.max_gain, ref)} USDT`,
      a.max_gain == null ? "grows as the price keeps rising" : fees ? "capped by the option you sold, after fees" : "capped by the option you sold"],
    ["Break-even at expiry", be || "none", fees ? "price needed at expiry to get your money back, after fees" : "price needed at expiry to get your money back"],
    ["Chance of profit at expiry", `${(a.prob_profit_at_expiry * 100).toFixed(0)}%`,
      a.smile_used ? "as the market prices it, read from its volatility skew"
        : `as priced by the market, at ${(a.reference_iv * 100).toFixed(0)}% implied volatility`],
  ];
  if (fees) items.push(["Trading fees", `${money(a.entry_fees, ref)} USDT`,
    `to open, at ${a.fee_rate_pct}%. About ${money(a.exit_fees_now, ref)} more to close before expiry.${settlement}`]);
  if (state.priceAt === "market" || fees) items.push(["Cost to get out today", `${money(exitCost, ref)} USDT`,
    state.priceAt === "market" && fees ? "bid to ask spread plus fees to open and close"
      : fees ? "fees to open and close" : "the bid to ask spread"]);
  $("facts").replaceChildren(...items.map(([dt, dd, small]) =>
    el("div", {}, el("dt", {}, dt), el("dd", {}, dd, el("small", {}, small)))));
}

function renderReadout(a) {
  const s = a.scenario;
  const ref = a.forward;
  const when = new Date(new Date(a.as_of).getTime() + s.days_elapsed * 86400000);
  const atExpiry = Math.abs(s.days_elapsed - a.days_to_expiry) < 1e-6;
  const whenText = s.days_elapsed === 0 ? "today" : atExpiry ? `at expiry (${dateLabel(when)})` : `on ${dateLabel(when)}, ${dayLabel(s.days_elapsed)} from now`;
  const ivText = scenarioIvText(a);
  const gain = s.pnl >= 0;
  $("readout").replaceChildren(
    `If ${state.coin} is at `, el("b", {}, price(s.forward, ref)), ` (${pct(100 * (s.forward / a.forward - 1))}) ${whenText}`,
    atExpiry ? "" : ` and ${ivText}`,
    `, the position is worth `, el("b", {}, `${money(s.value, ref)} USDT`), `: a `,
    el("b", { class: gain ? "pos" : "neg" }, `${gain ? "gain" : "loss"} of ${money(Math.abs(s.pnl), ref)}`),
    a.fees_included ? " after fees" : "",
    ` (${pct(s.pnl_pct_of_premium, 0)} of what you paid).`);
}

function scenarioIvText(a) {
  // what the volatility lever and the price rule do together, as the IVs the scenario prices each option at
  const today = a.legs.map((l) => l.mark_iv);
  const then = a.scenario.ivs?.length === today.length ? a.scenario.ivs : null;
  if (!then) {
    const c = a.scenario.iv_change;
    return c === 0 ? "implied volatility is unchanged" : `implied volatility is ${Math.abs(c)} points ${c > 0 ? "higher" : "lower"}`;
  }
  if (then.every((v, i) => Math.abs(v - today[i]) < 0.0005)) return "implied volatility is unchanged";
  const list = (vs) => vs.map((v) => `${(100 * v).toFixed(1)}%`).join(" and ");
  if (today.length === 1) {
    const d = 100 * (then[0] - today[0]);
    return `implied volatility is ${list(then)} (${d > 0 ? "+" : ""}${d.toFixed(1)} points)`;
  }
  return `implied volatility is ${list(then)} (today ${list(today)})`;
}

/* ---------- charts ---------- */

function niceStep(span, count) {
  const raw = (span || 1) / count;
  const mag = 10 ** Math.floor(Math.log10(raw));
  return [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw);
}

function niceTicks(lo, hi, count = 5) {
  const step = niceStep(hi - lo, count);
  const out = [];
  for (let v = Math.ceil(lo / step) * step; v <= hi + 1e-9; v += step) out.push(Number(v.toPrecision(12)));
  return out;
}

function renderPayoff(a) {
  const W = 760, H = 320, m = { l: 70, r: 18, t: 14, b: 40 };
  const xs = a.curve_prices;
  const series = [a.curve_today, a.curve_at_scenario_day, a.curve_at_expiry];
  let lo = Math.min(...series.flat(), 0), hi = Math.max(...series.flat(), 0);
  // with unlimited upside, cap the view so the shape near the strikes stays readable
  if (a.max_gain == null) hi = Math.min(hi, a.net_premium * 6);
  const pad = (hi - lo) * 0.08; lo -= pad; hi += pad;
  const x = (v) => m.l + (v - xs[0]) / (xs[xs.length - 1] - xs[0]) * (W - m.l - m.r);
  const y = (v) => m.t + (hi - Math.min(Math.max(v, lo), hi)) / (hi - lo) * (H - m.t - m.b);
  const root = svg("svg", { viewBox: `0 0 ${W} ${H}` });

  const gx = svg("g", { class: "axis" });
  for (const t of niceTicks(lo, hi, 5)) {
    gx.append(svg("line", { x1: m.l, x2: W - m.r, y1: y(t), y2: y(t), stroke: t === 0 ? C("chart-zero") : C("chart-grid") }));
    const lab = svg("text", { x: m.l - 8, y: y(t) + 4, "text-anchor": "end" }); lab.textContent = money(t, a.forward, true); gx.append(lab);
  }
  for (const t of niceTicks(xs[0], xs[xs.length - 1], 6)) {
    const lab = svg("text", { x: x(t), y: H - m.b + 18, "text-anchor": "middle" }); lab.textContent = price(t, a.forward); gx.append(lab);
  }
  const xl = svg("text", { x: (m.l + W - m.r) / 2, y: H - 4, "text-anchor": "middle" }); xl.textContent = `${state.coin} price (USDT)`; gx.append(xl);
  root.append(gx);

  // shade the area where the expiry payoff is positive
  const profitBand = svg("g");
  for (let i = 1; i < xs.length; i++) {
    if (a.curve_at_expiry[i] > 0 && a.curve_at_expiry[i - 1] > 0) {
      profitBand.append(svg("rect", { x: x(xs[i - 1]), y: m.t, width: x(xs[i]) - x(xs[i - 1]) + 0.5, height: H - m.t - m.b, fill: C("gain-soft"), opacity: "0.55" }));
    }
  }
  root.insertBefore(profitBand, gx);

  const marker = (v, label, color, dash) => {
    root.append(svg("line", { x1: x(v), x2: x(v), y1: m.t, y2: H - m.b, stroke: color, "stroke-dasharray": dash || "", "stroke-width": 1 }));
    const t = svg("text", { x: x(v) + 4, y: m.t + 11, fill: color }); t.textContent = label; root.append(t);
  };
  marker(a.forward, "Now", C("muted"), "2 3");
  if (Math.abs(a.scenario.forward - a.forward) / a.forward > 0.002) marker(a.scenario.forward, "What-if", C("accent"), "4 3");

  const path = (vals, attrs) => {
    const d = vals.map((v, i) => `${i ? "L" : "M"}${x(xs[i]).toFixed(1)},${y(v).toFixed(1)}`).join("");
    root.append(svg("path", { d, fill: "none", ...attrs }));
  };
  path(a.curve_today, { stroke: C("muted"), "stroke-width": 1.5, "stroke-dasharray": "5 4" });
  path(a.curve_at_expiry, { stroke: C("ink"), "stroke-width": 1.75 });
  path(a.curve_at_scenario_day, { stroke: C("accent"), "stroke-width": 2.75 });

  for (const b of a.breakevens) {
    if (b < xs[0] || b > xs[xs.length - 1]) continue;
    root.append(svg("circle", { cx: x(b), cy: y(0), r: 3.5, fill: C("panel"), stroke: C("ink"), "stroke-width": 1.5 }));
  }
  root.append(svg("circle", { cx: x(a.scenario.forward), cy: y(a.scenario.pnl), r: 5, fill: C("accent"), stroke: C("dot-ring"), "stroke-width": 2 }));
  $("payoff").replaceChildren(root);
}

function heatColor(t) {
  const mid = rgb(C("heat-mid")), gain = rgb(C("heat-gain")), loss = rgb(C("heat-loss"));
  const s = Math.sign(t) * Math.abs(t) ** 0.7;
  const to = s >= 0 ? gain : loss;
  const k = Math.min(Math.abs(s), 1);
  return `rgb(${mid.map((c, i) => Math.round(c + (to[i] - c) * k)).join(",")})`;
}

function renderHeat(a) {
  const rows = a.grid_days.length, cols = a.grid_prices.length;
  const W = 760, m = { l: 78, r: 18, t: 8, b: 40 };
  const cw = (W - m.l - m.r) / cols, ch = 22;
  const H = m.t + rows * ch + m.b;
  const flat = a.grid_pnl.flat();
  const scale = Math.max(a.net_premium, Math.min(Math.max(...flat), a.net_premium * 4));
  const root = svg("svg", { viewBox: `0 0 ${W} ${H}` });
  const asOf = new Date(a.as_of).getTime();

  a.grid_pnl.forEach((row, r) => {
    row.forEach((v, c) => {
      const rect = svg("rect", {
        class: "cell", x: m.l + c * cw, y: m.t + r * ch, width: cw + 0.8, height: ch + 0.8, fill: heatColor(v / scale), "shape-rendering": "crispEdges",
      });
      const title = svg("title");
      title.textContent = `${price(a.grid_prices[c], a.forward)} on ${dateLabel(new Date(asOf + a.grid_days[r] * 86400000))}: ${money(v, a.forward, true)} USDT`;
      rect.append(title);
      rect.addEventListener("click", () => {
        $("move").value = String(Math.round(1000 * (a.grid_prices[c] / a.forward - 1)) / 10);
        $("days").value = String(a.grid_days[r]);
        updateLeverLabels();
        analyze();
      });
      root.append(rect);
    });
    const lab = svg("text", { x: m.l - 8, y: m.t + r * ch + ch / 2 + 4, "text-anchor": "end" });
    lab.textContent = r === 0 ? "Today" : r === rows - 1 ? "Expiry" : dateLabel(new Date(asOf + a.grid_days[r] * 86400000)).replace(/^\w+ /, "");
    root.append(lab);
  });

  const x = (v) => m.l + (v - a.grid_prices[0]) / (a.grid_prices[cols - 1] - a.grid_prices[0]) * (cols - 1) * cw + cw / 2;
  for (const t of niceTicks(a.grid_prices[0], a.grid_prices[cols - 1], 6)) {
    const lab = svg("text", { x: x(t), y: m.t + rows * ch + 18, "text-anchor": "middle" }); lab.textContent = price(t, a.forward); root.append(lab);
  }
  const xl = svg("text", { x: (m.l + W - m.r) / 2, y: H - 4, "text-anchor": "middle" }); xl.textContent = `${state.coin} price (USDT)`; root.append(xl);

  // current price and what-if crosshair
  root.append(svg("line", { x1: x(a.forward), x2: x(a.forward), y1: m.t, y2: m.t + rows * ch, stroke: C("ink"), "stroke-dasharray": "2 3", "pointer-events": "none" }));
  const sx = Math.min(Math.max(x(a.scenario.forward), m.l), W - m.r);
  const sy = m.t + (a.scenario.days_elapsed / Math.max(a.days_to_expiry, 1e-9)) * (rows - 1) * ch + ch / 2;
  root.append(svg("line", { x1: sx, x2: sx, y1: m.t, y2: m.t + rows * ch, stroke: C("accent"), "stroke-width": 1.5, "pointer-events": "none" }));
  root.append(svg("line", { x1: m.l, x2: W - m.r, y1: sy, y2: sy, stroke: C("accent"), "stroke-width": 1.5, "pointer-events": "none" }));
  root.append(svg("circle", { cx: sx, cy: sy, r: 6, fill: C("accent"), stroke: C("dot-ring"), "stroke-width": 2, "pointer-events": "none" }));
  $("heat").replaceChildren(root);
}

function renderSens(a) {
  const max = Math.max(...a.sensitivities.map((s) => Math.abs(s.pnl)), 1e-9);
  $("sens").replaceChildren(...a.sensitivities.map((s) => {
    const isPrice = s.lever === "price";
    const color = isPrice ? C("accent") : s.pnl >= 0 ? C("gain") : C("loss");
    const value = isPrice ? `±${money(s.pnl, a.forward)}` : money(s.pnl, a.forward, true);
    return el("div", { class: "row" },
      el("span", {}, s.label),
      el("div", { class: "track", "aria-hidden": "true" }, el("div", { class: "fill", style: `width:${(100 * Math.abs(s.pnl) / max).toFixed(1)}%;background:${color}` })),
      el("span", { class: "val" }, `${value} USDT`));
  }));
}

/* ---------- gamma trading (optional) ---------- */

// Analysis only: it never changes the position, and while it is off it makes no requests.
// A new daily close appears once a day, so ten minutes old is still fresh enough.
const HISTORY_MAX_AGE_MS = 10 * 60 * 1000;
// renderGamma runs after every analyze, so a failed fetch waits a while before trying again
const HISTORY_RETRY_MS = 60 * 1000;
let historySeq = 0;
let historyLoading = null;  // coin with a history request in flight

function historyIsStale(coin) {
  const entry = state.history[coin];
  if (!entry) return true;
  return Date.now() - entry.fetchedAt > (entry.error ? HISTORY_RETRY_MS : HISTORY_MAX_AGE_MS);
}

async function loadHistory(coin) {
  if (historyLoading === coin) return;
  historyLoading = coin;
  const seq = ++historySeq;
  let entry;
  try {
    entry = { data: await api(`/api/history/${coin}`), error: null, fetchedAt: Date.now() };
  } catch (e) {
    // keep the last good days on screen, so a failed refresh does not blank the chart
    entry = { data: state.history[coin]?.data ?? null, error: e.message, fetchedAt: Date.now() };
  }
  if (seq !== historySeq) return;  // a request for another coin has started since
  historyLoading = null;
  state.history[coin] = entry;
  if (coin === state.coin) renderGamma();
}

function renderGamma() {
  // a fault in the optional overlay stays in its own sheet: it must never clear the core analysis
  try {
    drawGamma();
  } catch (e) {
    console.error(e);
    $("gamma-readout").replaceChildren(`Gamma trading could not be shown: ${e.message}`);
    $("gamma-history").replaceChildren();
  }
  renderHedge();
}

function drawGamma() {
  const on = state.gammaOn;
  const toggle = $("gamma-toggle");
  // the label says what a press does, so the state is announced as shown or hidden, not as pressed
  toggle.setAttribute("aria-expanded", String(on));
  toggle.textContent = on ? "Turn off" : "Turn on";
  $("gamma-body").hidden = !on;
  const readout = $("gamma-readout"), past = $("gamma-history");
  const a = state.analysis;
  if (!on || !a) { readout.replaceChildren(); past.replaceChildren(); return; }
  const g = a.gamma_trading;
  if (!g) {
    // the page is served fresh from disk, so it can be newer than a server started earlier
    readout.replaceChildren("Restart Simple Options to see gamma trading: the server running now is older than this page.");
    past.replaceChildren();
    return;
  }
  if (!g.long_gamma) {
    readout.replaceChildren(
      "Gamma trading does not apply to this position at today's price: once hedged, a move in either ",
      "direction would earn it little or nothing, or cost it. It works with bought calls, puts, straddles and strangles.");
    past.replaceChildren();
    return;
  }
  if (g.breakeven_move === 0) {
    // with no break-even line there is nothing to hold past moves against
    readout.replaceChildren("At today's price this position is not losing value to time decay, so there is no daily move it has to beat.");
    past.replaceChildren();
    return;
  }
  // theta is a rate: with under a day left, a full day of it can be more than the option is still worth
  const lastDay = a.days_to_expiry < 1;
  readout.replaceChildren(
    `${lastDay ? "To keep up with time decay" : "To pay for one day of time decay"}, ${state.coin} needs to move about `,
    el("b", {}, `±${money(g.breakeven_move, a.forward)} USDT`), ` (±${pct(g.breakeven_move_pct, 2, false)}) a day. `,
    lastDay ? "Less than a day is left before expiry, so this is how fast the option is losing value now, not a full day's cost. "
      : "This assumes you re-hedge once a day with the perpetual future: bigger days pay, smaller days cost. ",
    "Trading fees on each re-hedge and funding on the perpetual are not included.");
  const coin = state.coin;
  if (historyIsStale(coin)) loadHistory(coin);
  const entry = state.history[coin];
  past.replaceChildren(...(entry ? historyView(coin, entry, a, g)
    : [el("p", { class: "sub" }, `Loading the last 30 days of ${coin} prices…`)]));
}

function historyView(coin, entry, a, g) {
  const out = [];
  const h = entry.data;
  const be = g.breakeven_move_pct;
  // The implied volatility the break-even line stands for: one option's own IV, and for a spread
  // each leg's IV weighted by its gamma. reference_iv weights the bought legs by premium, so with
  // skew it can land on the other side of realized from the line drawn below.
  const beVol = be / 100 * Math.sqrt(365);
  if (h && h.days.length) {
    const vol = (v) => `${(100 * v).toFixed(1)}%`;
    const n = h.days.length;
    const bigger = h.days.filter((d) => Math.abs(d.move_pct) > be).length;
    out.push(
      el("p", {}, "Your break-even works out to ", el("b", {}, vol(beVol)), " implied volatility. ",
        h.realized_vol_30d == null ? `There is not yet a full 30 days of ${coin} prices to compare it with.`
          : [`Over the last 30 days ${coin} realized `, el("b", {}, vol(h.realized_vol_30d)),
            h.realized_vol_7d == null ? "." : ` (last 7 days: ${vol(h.realized_vol_7d)}).`]),
      el("p", {}, "On ", el("b", {}, `${bigger} of the last ${n} days`), " it moved more than your break-even.",
        h.rms_daily_move_pct_30d == null ? "" : ` A typical day moved about ±${pct(h.rms_daily_move_pct_30d, 2, false)}.`),
      // each key wraps together with its label on narrow screens
      el("p", { class: "legend" },
        el("span", { class: "legend-item" }, el("span", { class: "key k-bigger" }), "Moved more than break-even"),
        el("span", { class: "legend-item" }, el("span", { class: "key k-smaller" }), "Moved less"),
        el("span", { class: "legend-item" }, el("span", { class: "key k-be" }), `Break-even ±${pct(be, 2, false)}`)),
      el("div", {
        class: "chart moves", role: "img",
        "aria-label": `How far ${coin} moved each day over the last ${n} days: ${bigger} moved more than your break-even of ±${pct(be, 2, false)}`,
      }, movesChart(h.days, be)),
      el("p", { class: "sub" },
        `Each bar is one day's move of the ${h.symbol} perpetual future, up or down, from one daily close to the next (UTC). `,
        "These are past moves, not a forecast.",
        h.source === "demo" ? " Demo data: a made-up price path, not real history." : ""));
  } else if (h) {
    out.push(el("p", { class: "sub" }, `No daily prices are available for ${coin} yet.`));
  }
  if (entry.error) {
    out.push(el("p", { class: "error" }, `Recent daily prices did not load: ${entry.error} `,
      el("button", {
        type: "button", class: "retry",
        onclick: (ev) => { ev.currentTarget.disabled = true; loadHistory(coin); },
      }, "Try again")));
  }
  return out;
}

// history dates are UTC days; formatting them in local time could show the day before
function utcDayLabel(iso, opts = { day: "numeric", month: "short" }) {
  return new Date(`${iso}T00:00:00Z`).toLocaleDateString("en-GB", { ...opts, timeZone: "UTC" });
}

// rounded at the tip, square at the baseline
function barPath(x, top, w, base) {
  const r = Math.min(4, w / 2, base - top);
  return `M${x},${base}V${top + r}A${r},${r} 0 0 1 ${x + r},${top}H${x + w - r}A${r},${r} 0 0 1 ${x + w},${top + r}V${base}Z`;
}

function movesChart(days, be) {
  const W = 760, H = 230, m = { l: 52, r: 64, t: 12, b: 32 };
  const sizes = days.map((d) => Math.abs(d.move_pct));
  const hi = Math.max(...sizes, be, 0.1) * 1.12;
  const base = H - m.b;
  const slot = (W - m.l - m.r) / days.length;
  const bw = Math.min(slot * 0.68, 24);
  const y = (v) => m.t + (hi - v) / hi * (base - m.t);
  const root = svg("svg", { viewBox: `0 0 ${W} ${H}` });

  for (const t of niceTicks(0, hi, 4)) {
    root.append(svg("line", { x1: m.l, x2: W - m.r, y1: y(t), y2: y(t), stroke: t === 0 ? C("chart-zero") : C("chart-grid") }));
    const lab = svg("text", { x: m.l - 8, y: y(t) + 4, "text-anchor": "end" }); lab.textContent = `${t}%`; root.append(lab);
  }

  // the quiet bars reuse the recessive grey of the zero line, so the days that beat break-even stand out
  const gain = C("gain"), quiet = C("chart-zero");
  days.forEach((d, i) => {
    const size = sizes[i];
    const x0 = m.l + i * slot;
    const day = svg("g", { class: "day" });
    const tip = svg("title");
    tip.textContent = `${utcDayLabel(d.date, { weekday: "short", day: "numeric", month: "short" })}: `
      + `${d.move_pct >= 0 ? "up" : "down"} ${size.toFixed(2)}%, closed at ${price(d.close)} USDT`;
    // the whole column answers the pointer, not just the painted bar
    day.append(tip,
      svg("rect", { class: "hit", x: x0, y: m.t, width: slot, height: base - m.t, fill: "transparent" }),
      svg("path", { d: barPath(x0 + (slot - bw) / 2, y(size), bw, base), fill: size > be ? gain : quiet }));
    root.append(day);
    // a date every week, counted back from the newest day so it is always labelled
    if ((days.length - 1 - i) % 7 === 0) {
      const lab = svg("text", { x: x0 + slot / 2, y: base + 18, "text-anchor": "middle" }); lab.textContent = utcDayLabel(d.date); root.append(lab);
    }
  });

  root.append(svg("line", { x1: m.l, x2: W - m.r, y1: y(be), y2: y(be), stroke: C("ink"), "stroke-width": 1.5, "stroke-dasharray": "5 4", "pointer-events": "none" }));
  const lab = svg("text", { x: W - m.r + 6, y: y(be) + 4 }); lab.textContent = `±${pct(be, 2, false)}`; root.append(lab);
  return root;
}

/* ---------- hedge simulator (optional, inside gamma trading) ---------- */

// It asks the server only when the user presses Run: a run is up to a couple of seconds of work,
// and each result belongs to the inputs it was run with. Like the readings above it starts from
// today's price, so the what-if levers do not change it.
const HEDGE_MAX_DAYS = 30;      // the server's limit: each day is 24 more hourly steps on every path
const HEDGE_DEFAULT_DAYS = 7;
let hedgeSeq = 0;
// Until the user edits them, the days and the volatility follow the position and the coin's recent prices.
let hedgeTouched = { days: false, vol: false };

function forgetHedgeRun() {
  // a new coin starts from its own defaults, and an answer still on its way, or on screen, is for the old coin
  hedgeSeq++;
  state.hedge = { result: null, key: null, error: null, running: false };
  $("hedge-status").textContent = "";
  hedgeTouched = { days: false, vol: false };
}

function hedgeMaxDays(a) {
  // whole days, counted as the server counts them, so the horizon never runs past expiry
  return Math.min(HEDGE_MAX_DAYS, Math.floor(a.days_to_expiry));
}

function hedgeMode() {
  return document.querySelector('input[name="hedge-mode"]:checked').value;
}

function hedgeNumber(id) {
  // an empty or unreadable box is not zero
  const text = $(id).value.trim();
  return text === "" ? NaN : Number(text);
}

function hedgeRequest() {
  const [rule, setting] = $("hedge-rule").value.split(":");
  const mode = hedgeMode();
  return {
    coin: state.coin, legs: state.legs, price_at: state.priceAt, mode,
    days: hedgeNumber("hedge-days"), rule,
    every_hours: rule === "time" ? Number(setting) : 24,
    band: rule === "band" ? Number(setting) : 0.1,
    // a percentage on the page, a decimal for the server; a replay moves at the past's own volatility
    vol: mode === "simulated" ? hedgeNumber("hedge-vol") / 100 : null,
    fee_pct: hedgeNumber("hedge-fee"),
    funding_pct: hedgeNumber("hedge-funding"),
  };
}

function hedgeProblem(body, maxDays) {
  // checked here so the message is in plain words rather than the server's validation text
  if (!Number.isInteger(body.days) || body.days < 1 || body.days > maxDays) {
    return maxDays === 1 ? "This position can be held for 1 day only: it expires in under 2 days."
      : `Hold for a whole number of days, from 1 to ${maxDays}.`;
  }
  if (body.mode === "simulated" && !(body.vol >= 0.05 && body.vol <= 3)) return "Choose a volatility from 5% to 300%.";
  if (!(body.fee_pct >= 0 && body.fee_pct <= 1)) return "The fee per trade can be from 0% to 1%.";
  if (!(body.funding_pct >= -1 && body.funding_pct <= 1)) return "Funding every 8 hours can be from -1% to 1%.";
  return null;
}

async function runHedge() {
  const a = state.analysis;
  if (!a || state.hedge.running) return;
  const body = hedgeRequest();
  const problem = hedgeProblem(body, hedgeMaxDays(a));
  if (problem) {
    state.hedge.error = { message: problem, retry: false };
    renderHedge();
    return;
  }
  // Run settles the inputs: the defaults stop following the market, so a result cannot go out of date by itself
  hedgeTouched.days = true;
  if (body.mode === "simulated") hedgeTouched.vol = true;
  // the legs are edited in place, so the request is written down before waiting for the answer
  const key = JSON.stringify(body);
  const seq = ++hedgeSeq;
  state.hedge.running = true;
  state.hedge.error = null;
  $("hedge-status").textContent = "Running the simulation…";
  renderHedge();
  try {
    const result = await api("/api/hedge-sim", body);
    if (seq !== hedgeSeq) return;
    state.hedge = { result, key, error: null, running: false };
    $("hedge-status").textContent = "Simulation finished.";
  } catch (e) {
    if (seq !== hedgeSeq) return;
    // the page is served fresh from disk, so it can be newer than a server started earlier
    const old = e.message === "Not Found";
    const message = old ? "Restart Simple Options to use the simulator: the server running now is older than this page." : e.message;
    state.hedge.running = false;
    state.hedge.error = { message, retry: !old };
    $("hedge-status").textContent = `The simulation did not run: ${message}`;
  }
  renderHedge();
}

function renderHedge() {
  // a fault in the simulator stays in its own block: the readings above and the position keep working
  try {
    drawHedge();
  } catch (e) {
    console.error(e);
    $("hedge-out").replaceChildren(el("p", { class: "error" }, `The hedge simulator could not be shown: ${e.message}`));
  }
}

function drawHedge() {
  const box = $("hedge-sim");
  const a = state.analysis;
  const g = a?.gamma_trading;
  // not long gamma: the "does not apply" reading above already says why, so the block stays out of the way
  box.hidden = !(state.gammaOn && g?.long_gamma);
  if (box.hidden) return;
  const maxDays = hedgeMaxDays(a);
  const enough = maxDays >= 1;
  for (const id of ["hedge-form", "hedge-assume", "hedge-out"]) $(id).hidden = !enough;
  $("hedge-note").hidden = enough;
  if (!enough) return;
  syncHedgeControls(a, g, maxDays);
  const run = $("hedge-run");
  run.disabled = state.hedge.running;
  run.textContent = state.hedge.running ? "Running…" : "Run simulation";
  $("hedge-out").replaceChildren(...hedgeView());
}

function syncHedgeControls(a, g, maxDays) {
  const days = $("hedge-days");
  // a new position, or a day passing, can bring the limit below a value the user settled on
  const limitMoved = Number(days.max) !== maxDays;
  days.max = String(maxDays);
  if (!hedgeTouched.days) days.value = String(Math.min(HEDGE_DEFAULT_DAYS, maxDays));
  else if (limitMoved && hedgeNumber("hedge-days") > maxDays) days.value = String(maxDays);
  // the default is how far the coin has actually been moving, else the volatility the break-even stands for
  const beVol = g.breakeven_move_pct ? g.breakeven_move_pct / 100 * Math.sqrt(365) : null;
  const realized = state.history[state.coin]?.data?.realized_vol_30d ?? null;
  if (!hedgeTouched.vol) {
    const vol = realized ?? beVol ?? a.reference_iv;
    $("hedge-vol").value = String(Math.min(300, Math.max(5, Math.round(100 * vol))));
  }
  const share = (v) => pct(100 * v, 1, false);
  $("hedge-vol-hint").textContent = beVol != null && realized != null ? `Break-even ${share(beVol)}, last 30 days ${share(realized)}`
    : beVol != null ? `Break-even ${share(beVol)}`
      : realized != null ? `Last 30 days ${share(realized)}` : `Implied today ${share(a.reference_iv)}`;
  $("hedge-vol-field").hidden = hedgeMode() !== "simulated";
}

function hedgeView() {
  const h = state.hedge;
  const out = [];
  if (h.error) {
    out.push(el("p", { class: "error" },
      h.error.retry ? `The simulation did not run: ${h.error.message} ` : h.error.message,
      h.error.retry ? el("button", { type: "button", class: "retry", onclick: () => runHedge() }, "Try again") : null));
  }
  const r = h.result;
  if (!r) return out;
  // the result stays for comparison, but never passes for the answer to inputs it was not run with
  const stale = h.key !== JSON.stringify(hedgeRequest());
  if (stale) out.push(el("p", { class: "stale-note" }, "Settings or position changed since this run. Run again to update."));
  out.push(el("div", { class: `hedge-result${stale || h.running ? " dim" : ""}` },
    ...(r.mode === "replay" ? replayView(r) : simulatedView(r))));
  return out;
}

function hedgeRuleText(r) {
  if (r.rule === "band") return `whenever delta drifts past ±${r.band.toFixed(2)} per bought option`;
  return { 1: "every hour", 4: "every 4 hours", 8: "every 8 hours", 24: "once a day" }[r.every_hours];
}

function volText(v) {
  return `${Number((100 * v).toFixed(1))}%`;
}

function premiumExceeded(r) {
  return `That is more than the ${money(r.premium, r.forward)} USDT premium you paid: `
    + "once you hedge, fees, funding and moves between re-hedges can cost more than the premium.";
}

function hedgeCosts(r, averaged) {
  const c = r.costs, ref = r.forward;
  // a cheap option's hedge can cost less than the smallest amount shown at its forward's precision
  const smallest = 10 ** -moneyDecimals(ref);
  const amount = (v) => v > 0 && v < smallest / 2 ? `under ${money(smallest, ref)}` : money(v, ref);
  // positive funding was paid; a short hedge is paid when the rate is positive
  const funding = c.funding === 0 ? "no funding"
    : `funding ${amount(Math.abs(c.funding))} USDT (${c.funding > 0 ? "paid" : "received"})`;
  const trades = averaged ? `about ${Math.round(c.trades)}` : String(c.trades);
  return el("p", {}, `Fees ${averaged ? "averaged" : "came to"} ${amount(c.fees)} USDT and ${funding}, over ${trades} hedge trades.`);
}

function hedgeLegend(r, kind) {
  const key = (cls, text) => el("span", { class: "legend-item" }, el("span", { class: `key ${cls}` }), text);
  return el("p", { class: "legend" },
    key(`k-hedged-${kind}`, "Hedged"), key(`k-unhedged-${kind}`, "Not hedged"),
    key("k-be", `Premium paid, ${money(-r.premium, r.forward, true)}`));
}

function hedgeAssumptions(r) {
  const prices = r.mode === "simulated"
    ? `prices follow a random walk at ${volText(r.vol)} volatility, with no jumps`
    : `prices repeat the ${r.coin}USDT perpetual's hourly closes, as percentage moves from today's price`;
  return el("p", { class: "sub" },
    `Assumes ${prices}; implied volatility stays at today's level; the perpetual moves with the option's forward price (no basis); `,
    `each hedge trade pays a ${r.fee_pct}% fee and funding of ${r.funding_pct}% changes hands every 8 hours, as entered`,
    r.mode === "replay" ? " (not the rates actually paid at the time)" : "",
    "; and the option is closed at its model value, without the bid-ask spread. Bybit's fees on buying and closing the options themselves are not included. ",
    r.mode === "simulated" ? "Made-up paths, not a forecast." : "Past moves, not a forecast.",
    r.source === "demo" ? " Demo data: made-up prices, not real history." : "");
}

function simulatedView(r) {
  const ref = r.forward;
  const m = (v) => money(v, ref, true);
  const share = (p) => pct(100 * p, 0, false);
  const hd = r.hedged, un = r.unhedged;
  const bins = finalsBins(r);
  return [
    el("p", { class: "sub" }, `${dayLabel(r.days)} from today's price, re-hedging ${hedgeRuleText(r)}, on ${r.paths} simulated paths at ${volText(r.vol)} volatility:`),
    el("p", { class: "readout" },
      `Hedged, the middle of ${r.paths} paths ends at `, el("b", {}, `${m(hd.median)} USDT`),
      `; 9 in 10 end between ${m(hd.p5)} and ${m(hd.p95)}. `,
      `Not hedged: middle ${m(un.median)}, 9 in 10 between ${m(un.p5)} and ${m(un.p95)}. `,
      `Hedged, ${share(hd.prob_profit)} of paths made money; not hedged, ${share(un.prob_profit)}.`),
    el("p", { class: `worst${r.worst_exceeds_premium ? " over" : ""}` },
      "Worst path, hedged: ", el("b", { class: hd.worst < 0 ? "neg" : "pos" }, `${m(hd.worst)} USDT`), ". ",
      r.worst_exceeds_premium ? premiumExceeded(r)
        : "No path here lost more than the premium, but that is not a limit: once you hedge, fees, funding and moves between re-hedges "
          + `can cost more than the ${money(r.premium, ref)} USDT premium you paid, and real prices can jump further than these paths.`),
    hedgeCosts(r, true),
    hedgeLegend(r, "bar"),
    el("div", {
      class: "chart finals", role: "img",
      "aria-label": `Final profit or loss of ${r.paths} simulated paths: hedged, the middle is ${m(hd.median)} USDT; not hedged, ${m(un.median)} USDT`,
    }, finalsChart(r, bins)),
    el("p", { class: "sub" }, "Each pair of bars is the share of paths that ended in that range of profit or loss.",
      bins.above ? ` Not hedged, ${bins.above} paths ended above ${m(bins.end)} USDT, the best at ${m(un.best)}: the right-most bar counts them too.` : ""),
    hedgeAssumptions(r),
  ];
}

function replayView(r) {
  const ref = r.forward;
  const m = (v) => money(v, ref, true);
  return [
    el("p", { class: "sub" }, `${dayLabel(r.days)}, re-hedging ${hedgeRuleText(r)}:`),
    el("p", { class: "readout" },
      `Replaying ${r.coin}'s hourly moves from ${utcHourLabel(r.window.start)} to ${utcHourLabel(r.window.end)} (UTC), applied to today's price: hedged `,
      el("b", {}, `${m(r.hedged)} USDT`), ", not hedged ", el("b", {}, `${m(r.unhedged)} USDT`), "."),
    el("p", { class: `worst${r.worst_exceeds_premium ? " over" : ""}` },
      ...(r.worst_exceeds_premium
        ? ["Hedged, this replay ends at ", el("b", { class: "neg" }, `${m(r.hedged)} USDT`), `. ${premiumExceeded(r)}`]
        : ["This is one past path, not a limit: once you hedge, fees, funding and moves between re-hedges "
          + `can cost more than the ${money(r.premium, ref)} USDT premium you paid.`])),
    hedgeCosts(r, false),
    hedgeLegend(r, "line"),
    el("div", {
      class: "chart replay", role: "img",
      "aria-label": `Profit or loss hour by hour through the replay: hedged it ends at ${m(r.hedged)} USDT, not hedged at ${m(r.unhedged)} USDT`,
    }, replayChart(r)),
    el("p", { class: "sub" }, "Profit or loss at each hour, with the option valued at its model price and the hedge's gains, fees and funding so far."),
    hedgeAssumptions(r),
  ];
}

// Replay hours are UTC, like the daily history. One formatter, reused: a 30-day replay labels 721
// hours on every render, and toLocaleString builds a new formatter each call (about 200 ms in all).
const UTC_HOUR = new Intl.DateTimeFormat("en-GB", {
  day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", hourCycle: "h23", timeZone: "UTC",
});
function utcHourLabel(when) {
  return UTC_HOUR.format(new Date(when));
}

// Shared bins for both series. The premium paid is always a bin edge, so a path that lost exactly
// the premium is drawn inside its line and one that lost more, beyond it. Zero is an edge too,
// with a whole number of bins between the two lines, unless the premium is under half a bin of
// the usual width. A bought option's best paths can end many times the premium up; above the top
// 5% of unhedged paths they are counted in the last bin, so the hedged spread is not squeezed into a sliver.
function finalsBins(r) {
  const { hedged, unhedged } = r.finals;
  const lo = Math.min(...hedged, ...unhedged, -r.premium);
  const top = Math.max(r.hedged.best, r.unhedged.p95, 0);
  const usual = (top - lo) / 24;
  const step = r.premium >= usual / 2 ? r.premium / Math.round(r.premium / usual) : niceStep(top - lo, 24);
  // counted from the premium line, so rounding never puts a path on the wrong side of it
  const below = Math.ceil((-r.premium - lo) / step);
  const start = -r.premium - below * step;
  const n = Math.max(1, Math.ceil((top - start) / step));
  const end = start + n * step;
  const count = (vals) => {
    const out = new Array(n).fill(0);
    for (const v of vals) out[Math.min(Math.max(below + Math.floor((v + r.premium) / step), 0), n - 1)] += 1;
    return out;
  };
  return { start, step, n, end, hedged: count(hedged), unhedged: count(unhedged), above: unhedged.filter((v) => v > end).length };
}

function finalsChart(r, b) {
  // the right margin leaves room for the last tick's label, which sits on the last bin's edge
  const W = 760, H = 250, m = { l: 52, r: 30, t: 26, b: 40 };
  const ref = r.forward;
  const hs = b.hedged.map((k) => 100 * k / r.paths), us = b.unhedged.map((k) => 100 * k / r.paths);
  const hi = Math.max(...hs, ...us, 1) * 1.12;
  const base = H - m.b, span = W - m.l - m.r;
  const x = (v) => m.l + (v - b.start) / (b.end - b.start) * span;
  const y = (v) => m.t + (hi - v) / hi * (base - m.t);
  const slot = span / b.n;
  // two bars to a bin, with 2px of surface between them
  const bw = Math.min((slot * 0.8 - 2) / 2, 12);
  const root = svg("svg", { viewBox: `0 0 ${W} ${H}` });

  for (const t of niceTicks(0, hi, 4)) {
    root.append(svg("line", { x1: m.l, x2: W - m.r, y1: y(t), y2: y(t), stroke: t === 0 ? C("chart-zero") : C("chart-grid") }));
    const lab = svg("text", { x: m.l - 8, y: y(t) + 4, "text-anchor": "end" }); lab.textContent = `${t}%`; root.append(lab);
  }
  // hedged wears the accent; holding alone is the recessive grey the quiet daily moves use
  const hedged = C("accent"), alone = C("chart-zero");
  for (let i = 0; i < b.n; i++) {
    const x0 = m.l + i * slot, mid = x0 + slot / 2;
    const from = b.start + i * b.step;
    const range = i === b.n - 1 && b.above ? `${money(from, ref, true)} USDT or more` : `${money(from, ref, true)} to ${money(from + b.step, ref, true)} USDT`;
    const bin = svg("g", { class: "bin" });
    const tip = svg("title");
    tip.textContent = `${range}: hedged ${b.hedged[i]} of ${r.paths} paths, not hedged ${b.unhedged[i]}`;
    // the whole column answers the pointer, not just the painted bars
    bin.append(tip, svg("rect", { class: "hit", x: x0, y: m.t, width: slot, height: base - m.t, fill: "transparent" }));
    if (us[i] > 0) bin.append(svg("path", { d: barPath(mid - 1 - bw, y(us[i]), bw, base), fill: alone }));
    if (hs[i] > 0) bin.append(svg("path", { d: barPath(mid + 1, y(hs[i]), bw, base), fill: hedged }));
    root.append(bin);
  }

  root.append(svg("line", { x1: x(0), x2: x(0), y1: m.t, y2: base, stroke: C("chart-zero"), "pointer-events": "none" }));
  const px = x(-r.premium);
  root.append(svg("line", { x1: px, x2: px, y1: m.t - 4, y2: base, stroke: C("ink"), "stroke-width": 1.5, "stroke-dasharray": "5 4", "pointer-events": "none" }));
  // the label reads away from the middle, so it never runs off the chart
  const right = px > m.l + span / 2;
  const pl = svg("text", { x: px + (right ? -5 : 5), y: m.t - 10, "text-anchor": right ? "end" : "start" }); pl.textContent = "premium paid"; root.append(pl);

  for (const t of niceTicks(b.start, b.end, 6)) {
    const lab = svg("text", { x: x(t), y: base + 18, "text-anchor": "middle" }); lab.textContent = money(t, ref, true); root.append(lab);
  }
  const xl = svg("text", { x: m.l + span / 2, y: H - 4, "text-anchor": "middle" }); xl.textContent = `Profit or loss after ${dayLabel(r.days)} (USDT)`; root.append(xl);
  return root;
}

function replayChart(r) {
  const W = 760, H = 250, m = { l: 70, r: 92, t: 14, b: 40 };
  const ref = r.forward;
  const p = r.path;
  const hours = p.hours.length - 1;
  let lo = Math.min(...p.hedged, ...p.unhedged, -r.premium, 0), hi = Math.max(...p.hedged, ...p.unhedged, 0);
  const pad = (hi - lo) * 0.08; lo -= pad; hi += pad;
  const base = H - m.b, span = W - m.l - m.r;
  const x = (k) => m.l + k / hours * span;
  const y = (v) => m.t + (hi - v) / (hi - lo) * (base - m.t);
  const root = svg("svg", { viewBox: `0 0 ${W} ${H}` });

  for (const t of niceTicks(lo, hi, 5)) {
    root.append(svg("line", { x1: m.l, x2: W - m.r, y1: y(t), y2: y(t), stroke: t === 0 ? C("chart-zero") : C("chart-grid") }));
    const lab = svg("text", { x: m.l - 8, y: y(t) + 4, "text-anchor": "end" }); lab.textContent = money(t, ref, true); root.append(lab);
  }
  // the steps are hours; the axis counts whole days
  for (const d of niceTicks(0, r.days, Math.min(r.days, 6)).filter(Number.isInteger)) {
    const lab = svg("text", { x: x(24 * d), y: base + 18, "text-anchor": "middle" }); lab.textContent = String(d); root.append(lab);
  }
  const xl = svg("text", { x: m.l + span / 2, y: H - 4, "text-anchor": "middle" }); xl.textContent = "Days into the replay"; root.append(xl);

  // one column per hour answers the pointer, so the reader aims at a time rather than at a line
  const start = new Date(r.window.start).getTime();
  const slot = span / hours;
  for (const k of p.hours) {
    const hour = svg("g", { class: "hour" });
    const tip = svg("title");
    tip.textContent = `${utcHourLabel(start + k * 3600000)} UTC: hedged ${money(p.hedged[k], ref, true)}, `
      + `not hedged ${money(p.unhedged[k], ref, true)} USDT, at a replayed ${price(p.price[k], ref)}`;
    hour.append(tip, svg("rect", { class: "hit", x: x(k) - slot / 2, y: m.t, width: slot, height: base - m.t, fill: "transparent" }));
    root.append(hour);
  }

  root.append(svg("line", { x1: m.l, x2: W - m.r, y1: y(-r.premium), y2: y(-r.premium), stroke: C("ink"), "stroke-width": 1.5, "stroke-dasharray": "5 4", "pointer-events": "none" }));
  const pl = svg("text", { x: W - m.r + 10, y: y(-r.premium) + 4 }); pl.textContent = "premium paid"; root.append(pl);

  const series = [[p.unhedged, C("chart-zero")], [p.hedged, C("accent")]];
  for (const [vals, color] of series) {
    const d = vals.map((v, k) => `${k ? "L" : "M"}${x(k).toFixed(1)},${y(v).toFixed(1)}`).join("");
    root.append(svg("path", { d, fill: "none", stroke: color, "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round", "pointer-events": "none" }));
  }
  for (const [vals, color] of series) {
    root.append(svg("circle", { cx: x(hours), cy: y(vals[hours]), r: 4, fill: color, stroke: C("dot-ring"), "stroke-width": 2, "pointer-events": "none" }));
  }
  return root;
}

/* ---------- your Bybit positions ---------- */

let accountTimer = null;
let accountSeq = 0;
// a refresh would replace an alert level while it is being typed: it waits until the box is left
let accountRenderWaiting = false;

function shortDate(date) {
  return date.toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric" });
}

function legsChanged() {
  // a held position changed in the builder is a new what-if, priced at today's market like any other
  if (!state.held) return;
  state.held = null;
  for (const l of state.legs) delete l.entry_price;
  renderAccount();   // its expiry is no longer the one on screen
}

function stopViewing() {
  state.held = null;
  state.legs = [];
  state.legExpiry = null;
  state.analysis = null;
  state.finder.open = true;
  forgetHedgeRun();
  resetLevers();
  renderExpiries();
  renderChain();
  renderPosition();
  renderAccount();
  renderFinder();
}

function isViewing(g) {
  return state.held?.coin === g.coin && state.held?.code === g.code;
}

function viewHeld(g) {
  if (state.legs.length && !isViewing(g) && !confirm("This replaces the position you are building. Continue?")) return;
  hideError();
  if (g.coin !== state.coin) switchCoin(g.coin);
  state.legs = g.legs.map((l) => ({ symbol: l.symbol, side: l.side, quantity: l.size, entry_price: l.avg_price }));
  state.legExpiry = state.expiry = g.code;
  state.held = { coin: g.coin, code: g.code, expiry: g.expiry, entry_fees: g.entry_fees };
  state.scrolledFor = null;
  forgetHedgeRun();
  resetLevers();
  if (state.chain?.coin === g.coin) { renderExpiries(); renderChain(); }
  renderPosition();
  renderAccount();
  // the server prices it from its own chain, so this need not wait for the page's chain of a new coin
  analyze({ reveal: true });
}

function renderHeldBox() {
  const box = $("held-box");
  const h = state.held;
  if (!h || !state.legs.length) { box.replaceChildren(); return; }
  box.replaceChildren(el("div", { class: "held-note" },
    el("p", {}, el("b", {}, `Your Bybit position in ${h.coin}, expiring ${shortDate(new Date(h.expiry))}`),
      ", at your average entry prices and the fees you paid. Changing the options here starts a new what-if at today's prices."),
    el("div", { class: "held-acts" },
      el("button", { type: "button", class: "toggle", onclick: stopViewing }, "Stop viewing"))));
}

async function loadAccount() {
  clearTimeout(accountTimer);
  const seq = ++accountSeq;
  try {
    const data = await api(`/api/account?fee_rate_pct=${encodeURIComponent(state.feeRate)}&outlook=true`);
    if (seq !== accountSeq) return;
    state.account = { data, error: null };
  } catch (e) {
    if (seq !== accountSeq) return;
    // the page is served fresh from disk, so it can be newer than a server started earlier
    const old = e.message === "Not Found";
    // the last numbers stay on screen, with the reason they are not updating
    state.account = { data: state.account.data,
      error: old ? "Restart Simple Options to see your Bybit positions: the server running now is older than this page." : e.message };
  }
  // prices move, so values do too; a missing or refused key is only checked again on restart
  if (state.account.error || state.account.data?.connected) accountTimer = setTimeout(loadAccount, REFRESH_MS);
  renderAccount();
}

function renderAccount() {
  const typing = document.activeElement?.matches?.("#book-body input[type=number]");
  if (typing) { accountRenderWaiting = true; return; }
  accountRenderWaiting = false;
  // a fault here stays in this section: the chain and the builder keep working
  try {
    drawAccount();
  } catch (e) {
    console.error(e);
    $("book").hidden = false;
    $("book-body").replaceChildren(el("p", { class: "error" }, `Your positions could not be shown: ${e.message}`));
  }
}

function drawAccount() {
  const { data, error } = state.account;
  $("book").hidden = !data && !error;
  if ($("book").hidden) return;
  const out = [];
  if (error) out.push(el("p", { class: "error" }, error));
  if (data && !data.connected) out.push(notConnected(data));
  else if (data) {
    const legs = data.groups.flatMap((g) => g.legs);
    if (legs.length) {
      out.push(accountTotals(data.totals, legs), el("div", { class: "book-scroll" }, holdingsTable(data.groups)));
      // a server started before the outlook was added sends no books: show nothing in their place
      for (const b of data.books || []) out.push(bookBlock(b));
    }
    else out.push(el("p", { class: "sub" }, "No open option positions on Bybit."));
    out.push(...ordersBlock(data));
    out.push(keyLine(data));
    if (data.alerts) out.push(alertsLine(data.alerts));
  }
  $("book-body").replaceChildren(...out);
}

function notConnected(data) {
  if (data.reason !== "no_key") {
    return el("div", { class: "book-empty" },
      el("p", { class: "error" }, data.message),
      el("p", { class: "sub" }, "Restart Simple Options once it is fixed."));
  }
  return el("div", { class: "book-empty" },
    el("p", {}, "Connect your Bybit account to see the options you hold, valued after fees, with the price and implied volatility when you opened each one."),
    el("ol", { class: "steps" },
      el("li", {}, "On Bybit, open API management and create a system-generated key with ", el("strong", {}, "Read-only"), " permission."),
      el("li", {}, "Put it in a file named ", el("code", {}, ".env"),
        " in the folder Simple Options starts from (for the desktop app and the simple-options command, the folder you cloned):",
        el("pre", {}, "BYBIT_API_KEY=your key\nBYBIT_API_SECRET=your secret")),
      el("li", {}, "Restart Simple Options. If it runs in the background as a desktop app: ",
        el("code", {}, "systemctl --user restart simple-options"))),
    el("p", { class: "foot" }, "The secret stays on this computer: each request carries a signature made from it, not the secret. ",
      "Simple Options only reads, and it refuses a key that is allowed to trade."));
}

function keyLine(data) {
  const fee = ` Value now is what closing at Bybit's marks would bring, less fees to close at ${data.fee_rate_pct}%.`;
  if (data.source === "demo") {
    return el("p", { class: "foot" }, "Sample positions. Start Simple Options without --demo, with a read-only key, to see your own.", fee);
  }
  const k = data.key;
  let expiry = " It does not expire.";
  if (k.days_left != null) {
    expiry = ` It expires on ${shortDate(new Date(k.expires))}, in ${dayLabel(Math.max(k.days_left, 0))}.`;
  }
  const soon = k.days_left != null && k.days_left < 14;
  return el("p", { class: "foot" }, `Read from Bybit with read-only key ${k.fingerprint}.`,
    el("span", { class: soon ? "expiring" : "" }, expiry, soon ? " Create a new one before then." : ""), fee);
}

function accountTotals(t, legs) {
  const ref = Math.max(...legs.map((l) => Math.abs(l.paid)), 1);
  const priced = legs.length - t.unpriced;
  return el("p", { class: "book-total" },
    `${priced} option${priced === 1 ? "" : "s"} held: you paid `, el("b", {}, `${money(t.paid, ref)} USDT`),
    `, now worth `, el("b", {}, money(t.value, ref)), `, so `,
    el("b", { class: t.pnl >= 0 ? "pos" : "neg" }, `${t.pnl >= 0 ? "up" : "down"} ${money(Math.abs(t.pnl), ref)}`),
    ` after fees to open and close. Time decay ${t.theta <= 0 ? "costs" : "earns"} about ${money(Math.abs(t.theta), ref)} a day.`,
    t.unpriced ? ` ${t.unpriced} could not be priced and ${t.unpriced === 1 ? "is" : "are"} left out of these totals.` : "");
}

function signedCell(n, ref, extra = "") {
  return el("td", { class: `num ${n >= 0 ? "pos" : "neg"}` }, money(n, ref, true), extra ? el("small", {}, extra) : null);
}

function headRow(heads) {
  // numbers are right-aligned; "#" marks a numeric column
  return el("tr", {}, ...heads.map((h) => el("th", h.startsWith("#") ? { scope: "col", class: "num" } : { scope: "col" }, h.replace(/^#/, ""))));
}

function holdingsTable(groups) {
  // the result comes first, so a phone shows it without scrolling the table
  const heads = ["Option", "#Profit or loss", "#Value now", "#You paid", "Opened", "#IV then → now", "#Delta", "#Decay a day"];
  const rows = [];
  for (const g of groups) {
    rows.push(groupRow(g, heads.length));
    for (const leg of g.legs) rows.push(legRow(leg, g));
    rows.push(outlookRow(g, heads.length));
  }
  return el("table", { class: "holdings" }, el("thead", {}, headRow(heads)), el("tbody", {}, ...rows));
}

function groupRow(g, span) {
  const when = g.expiry ? `${shortDate(new Date(g.expiry))}, ${dayLabel(g.days_to_expiry)} left` : "";
  const view = g.view.ok
    ? el("button", { type: "button", class: "toggle", onclick: () => viewHeld(g) }, isViewing(g) ? "Viewing" : "View in the what-if tools")
    : el("small", {}, g.view.reason);
  const result = g.pnl_pct == null ? null
    : el("b", { class: `group-pnl ${g.pnl >= 0 ? "pos" : "neg"}`, title: "The whole position after fees, against what you paid" },
      pct(g.pnl_pct, 0));
  return el("tr", { class: `group${isViewing(g) ? " viewing" : ""}` },
    el("th", { scope: "rowgroup", colspan: String(span) },
      g.coin ? el("span", { class: "coin-tag" }, g.coin) : null, " ", el("span", { class: "group-when" }, when), " ",
      result, " ", view, alertControls(g)));
}

/* ---------- your open orders ---------- */

function ordersBlock(data) {
  // a server started before open orders were added sends none: say nothing rather than "no orders"
  if (!("orders" in data)) return [];
  if (data.orders_problem) return [el("p", { class: "error" }, data.orders_problem)];
  const orders = data.orders;
  if (!orders.length) return [el("p", { class: "sub" }, "No open option orders on Bybit.")];
  const heads = ["Order", "#Price", "#Mark now", "#Pay or receive", "If it fills", "Placed"];
  const rows = [];
  let key;
  for (const o of orders) {
    if (o.key !== key || !o.key) rows.push(orderGroupRow(o, heads.length));
    key = o.key;
    rows.push(orderRow(o));
  }
  return [
    el("p", { class: "book-total" }, el("b", {}, `${orders.length} open order${orders.length === 1 ? "" : "s"}`),
      " waiting to fill on Bybit."),
    el("div", { class: "book-scroll" },
      el("table", { class: "holdings orders" }, el("thead", {}, headRow(heads)), el("tbody", {}, ...rows))),
  ];
}

function orderGroupRow(o, span) {
  const when = o.expiry ? `${shortDate(new Date(o.expiry))}, ${dayLabel(o.days_to_expiry)} left` : "";
  return el("tr", { class: "group" },
    el("th", { scope: "rowgroup", colspan: String(span) },
      o.coin ? el("span", { class: "coin-tag" }, o.coin) : null, " ", el("span", { class: "group-when" }, when)));
}

function contracts(n) {
  return num(n, n % 1 ? 2 : 0);
}

function orderEffect(o) {
  const held = o.held_size;
  switch (o.effect) {
    case "adds": return `Adds to the ${contracts(held)} you hold`;
    case "closes":
      return o.left >= held ? `Closes all ${contracts(held)} you hold` : `Closes ${contracts(o.left)} of the ${contracts(held)} you hold`;
    case "flips": return `Closes the ${contracts(held)} you hold and opens ${contracts(o.left - held)} the other way`;
    default: return o.side === "buy" ? "Opens a new position" : "Opens a new sold position";
  }
}

function orderRow(o) {
  const ref = o.forward ?? Math.max(Math.abs(o.price), 1);
  const kind = o.type === "C" ? "call" : o.type === "P" ? "put" : "";
  const filled = o.filled > 0 ? `, ${contracts(o.filled)} of ${contracts(o.qty)} filled` : "";
  const what = el("td", { class: "what" },
    `${o.side === "buy" ? "Buy" : "Sell"} ${contracts(o.left)} × ${o.strike != null ? price(o.strike, ref) : ""} ${kind}`,
    el("small", {}, `${o.symbol}${filled}`));
  const at = el("td", { class: "num" }, money(o.price, ref),
    el("small", {}, o.iv != null ? `placed at ${(100 * o.iv).toFixed(1)}% IV` : "each"));
  let mark = el("td", { class: "num muted" }, "–", el("small", {}, "not listed now"));
  if (o.mark != null && o.mark > 0) {
    const away = 100 * (o.price / o.mark - 1);
    const gap = Math.abs(away) < 0.5 ? "the order is at the mark"
      : `the order is ${pct(Math.abs(away), 0, false)} ${away > 0 ? "above" : "below"} it`;
    mark = el("td", { class: "num" }, money(o.mark, ref), el("small", {}, gap));
  }
  const total = el("td", { class: "num" }, money(o.left * o.price, ref),
    el("small", {}, `you ${o.side === "buy" ? "pay" : "receive"}, before fees`));
  const effect = el("td", { class: "effect" }, orderEffect(o), o.reduce_only ? el("small", {}, "reduce-only") : null);
  const created = o.created ? new Date(o.created) : null;
  const time = created?.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
  const placed = created
    ? el("td", { class: "day" }, shortDate(created), el("small", {}, time))
    : el("td", { class: "day muted" }, "–");
  return el("tr", {}, what, at, mark, total, effect, placed);
}

/* ---------- Discord alerts ---------- */

function alertControls(g) {
  if (!g.alerts || !state.account.data?.alerts) return null;
  if (g.pnl_pct == null) {
    const why = g.cost != null && g.cost <= 0 ? "not for a position that took in premium" : "once every option here can be valued";
    return el("small", { class: "alert-note" }, `Alerts: ${why}.`);
  }
  return el("span", { class: "alert-ctls" }, alertControl(g, "profit"), alertControl(g, "loss"));
}

function alertControl(g, kind) {
  const a = g.alerts;
  const profit = kind === "profit";
  const on = el("input", {
    type: "checkbox", checked: a[`${kind}_on`], "aria-label": `${profit ? "Profit" : "Loss"} alert on`,
    onchange: (e) => saveLevels(g, { [`${kind}_on`]: e.target.checked }),
  });
  const level = el("input", {
    type: "number", class: "alert-level", value: String(a[`${kind}_pct`]), step: "5",
    min: profit ? "1" : "-99", max: profit ? "10000" : "-1", disabled: !a[`${kind}_on`],
    "aria-label": `${profit ? "Profit" : "Loss"} alert level, in percent of what you paid`,
    onchange: (e) => {
      const v = Number(e.target.value);
      if (e.target.value !== "" && Number.isFinite(v)) saveLevels(g, { [`${kind}_pct`]: v });
    },
  });
  return el("label", { class: "alert-ctl", title: `Posts to Discord when the position is ${profit ? "up" : "down"} this much after fees` },
    on, profit ? " Profit alert at +" : " Loss alert at ", level, "%",
    a[`${kind}_fired`] ? el("small", {}, " sent") : null);
}

async function saveLevels(g, change) {
  Object.assign(g.alerts, change);     // shown at once, before the server answers
  try {
    g.alerts = await api(`/api/alerts/${encodeURIComponent(g.key)}`, change, "PUT");
    state.alertNote = null;
  } catch (e) {
    state.alertNote = { error: true, text: `Alert setting not saved: ${e.message}` };
    loadAccount();     // back to what the server holds
  }
  renderAccount();
}

function alertsLine(s) {
  const note = state.alertNote ? el("span", { class: state.alertNote.error ? "error" : "" }, " ", state.alertNote.text) : null;
  if (!s.sending) return el("p", { class: "foot alerts-line" }, "Discord alerts are not sent: ", s.problem || "they are not set up.", note);
  const what = !s.checking
    ? "This copy of Simple Options does not check for alerts: the background app does."
    : s.enabled
      ? `Discord alerts are on: positions are checked every ${num(s.every_minutes)} minutes, after fees, against what you paid.`
      : "Discord alerts are off.";
  return el("p", { class: "foot alerts-line" }, what, " ",
    el("button", { type: "button", class: "toggle", onclick: () => switchAlerts(!s.enabled) }, s.enabled ? "Turn off" : "Turn on"),
    el("button", { type: "button", class: "toggle", onclick: sendTestAlert }, "Send a test message"), note);
}

async function switchAlerts(on) {
  try {
    state.account.data.alerts = await api("/api/alerts", { enabled: on }, "PUT");
    state.alertNote = null;
  } catch (e) {
    state.alertNote = { error: true, text: `Not changed: ${e.message}` };
  }
  renderAccount();
}

async function sendTestAlert() {
  try {
    await api("/api/alerts/test", {});
    state.alertNote = { error: false, text: "Sent: check the channel in Discord." };
  } catch (e) {
    state.alertNote = { error: true, text: `Not sent: ${e.message}` };
  }
  renderAccount();
}

function legRow(l, g) {
  const ref = l.forward ?? Math.max(Math.abs(l.avg_price), 1);
  const kind = l.type === "C" ? "call" : l.type === "P" ? "put" : "";
  const what = el("td", { class: "what" },
    `${l.side === "buy" ? "Bought" : "Sold"} ${num(l.size, l.size % 1 ? 2 : 0)} × ${l.strike != null ? price(l.strike, ref) : ""} ${kind}`,
    el("small", {}, l.symbol));
  const fees = l.entry_fees == null ? "fees not found" : `+ ${money(l.entry_fees, ref)} fees`;
  const each = `${l.side === "sell" ? "received " : ""}${money(l.avg_price, ref)} each`;
  const paid = el("td", { class: "num" }, money(l.paid, ref), el("small", {}, `${each}, ${fees}`));
  const e = l.entry;
  const opened = e
    ? el("td", { class: "day" }, shortDate(new Date(e.opened)),
      el("small", {}, e.underlying_price ? `${l.coin} at ${price(e.underlying_price, ref)}` : "", e.complete ? "" : " (history incomplete)"))
    : el("td", { class: "day muted" }, "–", el("small", {}, l.entry_problem || "not in your trade history"));
  if (!l.priced) {
    return el("tr", { class: isViewing(g) ? "viewing" : "" }, what,
      el("td", { colspan: "2", class: "unpriced" }, l.reason), paid, opened, el("td", { colspan: "3" }));
  }
  const iv = e?.iv ? `${(100 * e.iv).toFixed(1)}% → ${(100 * l.iv_now).toFixed(1)}%` : `${(100 * l.iv_now).toFixed(1)}% now`;
  return el("tr", { class: isViewing(g) ? "viewing" : "" }, what,
    signedCell(l.pnl, ref, `${l.pnl_pct != null ? pct(l.pnl_pct, 0) + ", " : ""}Bybit shows ${money(l.bybit_pnl, ref, true)} before fees`),
    el("td", { class: "num" }, money(l.value, ref), el("small", {}, `mark ${money(l.mark, ref)}`)),
    paid, opened,
    el("td", { class: "num" }, iv),
    el("td", { class: "num" }, num(l.delta, 2)),
    el("td", { class: "num" }, money(l.theta, ref, true)));
}

/* ---------- what each position needs from the price ---------- */

function chanceText(c) {
  if (c == null) return "-";
  const p = 100 * c;
  return p > 0 && p < 1 ? "under 1%" : p > 99 && p < 100 ? "over 99%" : `${Math.round(p)}%`;
}

function pricesText(xs, ref) {
  return xs.length ? xs.map((x) => price(x, ref)).join(" or ") : "-";
}

function toggleOutlook(key) {
  if (state.outlookOpen.has(key)) state.outlookOpen.delete(key);
  else state.outlookOpen.add(key);
  renderAccount();
}

function outlookRow(g, span) {
  // a server started before the outlook was added sends none: no row
  if (!("outlook" in g) || !g.key) return null;
  const o = g.outlook;
  if (!o) {
    return g.outlook_problem
      ? el("tr", { class: "outlook" }, el("td", { colspan: String(span), class: "muted" }, `What it needs: ${g.outlook_problem}`))
      : null;
  }
  const open = state.outlookOpen.has(g.key);
  const toggle = el("button", { type: "button", class: "toggle", "aria-expanded": String(open),
    onclick: () => toggleOutlook(g.key) }, open ? "Hide the details" : "What it needs, day by day");
  return el("tr", { class: `outlook${isViewing(g) ? " viewing" : ""}` }, el("td", { colspan: String(span) },
    el("p", { class: "outlook-line" }, ...outlookSummary(g, o), " ", toggle),
    open ? outlookDetail(g, o) : null));
}

function outlookSummary(g, o) {
  const ref = o.forward, coin = g.coin;
  const when = shortDay(o.expiry);
  const bes = o.levels.filter((l) => l.kind === "breakeven");
  const out = [];
  const odds = (c) => c == null ? "." : [": option prices put the chance at ", el("b", {}, chanceText(c)), "."];
  if (bes.length === 1) {
    const b = bes[0];
    out.push(`To make money it needs ${coin} ${b.side} `, el("b", {}, price(b.price, ref)), ` on ${when} (${pct(b.move_pct)})`, odds(b.chance));
  } else if (bes.length === 2 && bes[0].side !== bes[1].side) {
    const [high, low] = bes;     // levels come highest price first
    // a straddle makes money outside its break-evens, a butterfly between them
    const outside = high.side === "above";
    out.push(`To make money it needs ${coin} ${outside ? "below" : "between"} `, el("b", {}, price(low.price, ref)),
      outside ? " or above " : " and ", el("b", {}, price(high.price, ref)), ` on ${when}`, odds(o.chance_of_profit));
  } else if (bes.length) {
    out.push(`It breaks even at ${pricesText(bes.map((b) => b.price), ref)} on ${when}`, odds(o.chance_of_profit));
  } else {
    out.push(`No price on ${when} gets back what you paid, after fees.`);
  }
  const last = o.decay[o.decay.length - 1];
  out.push(` If ${coin} stays at ${price(o.forward, ref)}, the result goes from `,
    el("b", { class: o.pnl_now >= 0 ? "pos" : "neg" }, money(o.pnl_now, ref, true)), " today to ",
    el("b", { class: last.pnl_unchanged >= 0 ? "pos" : "neg" }, money(last.pnl_unchanged, ref, true)), " at expiry.");
  return out;
}

function levelLabel(l, g) {
  const other = l.side === "below" ? "above" : "below";
  switch (l.kind) {
    case "breakeven": return "Break-even";
    case "today": return "The same result as today";
    case "profit_alert": return `Your profit alert (+${num(g.alerts?.profit_pct ?? 0)}%)`;
    case "most_gain": return `The most it can make, at or ${l.side} this`;
    case "most_loss": return `At or ${other} this, all you paid is lost`;
    default: return "";
  }
}

function outlookDetail(g, o) {
  const ref = o.forward, coin = g.coin;
  const when = shortDay(o.expiry);
  const parts = [];
  parts.push(el("p", {}, el("b", {}, `Prices that matter on ${when}`), `, when the options expire (results after fees):`));
  parts.push(readTable(["Price", "Change", "Result", "Chance, from option prices", ""],
    o.levels.map((l) => [price(l.price, ref), pct(l.move_pct), money(l.pnl, ref, true),
      l.chance == null ? null : `${chanceText(l.chance)} it ends ${l.side}`, levelLabel(l, g)])));
  if (o.market_range.length) {
    const q = (p) => o.market_range.find((x) => Math.abs(x.chance_below - p) < 1e-9)?.price;
    parts.push(el("p", {}, `Where option prices put ${coin} on ${when}: a 10% chance below ${price(q(0.1), ref)}, `
      + `25% below ${price(q(0.25), ref)}, the middle at ${price(q(0.5), ref)}, 75% below ${price(q(0.75), ref)} and `
      + `90% below ${price(q(0.9), ref)}. That makes 80% likely between ${price(q(0.1), ref)} and ${price(q(0.9), ref)}.`));
  }
  parts.push(el("p", {}, el("b", {}, "As time passes. "),
    `Time decay ${o.theta_now <= 0 ? "costs" : "earns"} about ${money(Math.abs(o.theta_now), ref)} a day at today's price`
    + (o.theta_now <= 0 ? ", and usually more each day as expiry nears." : ".")));
  parts.push(readTable(["Day", "Days left", "Break-even", "To keep today's result", `If ${coin} stays at ${price(o.forward, ref)}`],
    o.decay.map((r) => [
      r.at_expiry ? `${dateLabel(new Date(r.at))}, expiry` : dateLabel(new Date(r.at)),
      r.at_expiry ? "0" : num(r.days_left, 1), pricesText(r.breakevens, ref), pricesText(r.hold, ref),
      money(r.pnl_unchanged, ref, true)])));
  parts.push(el("p", { class: "read-note" }, "Read from option prices today: what the market charges for each outcome, not a "
    + "forecast. The chances come from the expiry's volatility skew. Before expiry, implied volatility is held at today's, "
    + "each strike following today's skew as the price moves, and a result is what closing would bring after fees."));
  return el("div", { class: "outlook-detail" }, ...parts);
}

function zoneText(z, ref) {
  if (z.low == null && z.high == null) return "at any price";
  if (z.low == null) return `below ${price(z.high, ref)}`;
  if (z.high == null) return `above ${price(z.low, ref)}`;
  return `between ${price(z.low, ref)} and ${price(z.high, ref)}`;
}

function bookRowLabel(r) {
  switch (r.kind) {
    case "quantile": return `${Math.round(r.chance_below * 100)}% chance it ends below`;
    case "forward": return "Today's price";
    case "edge": return "Break-even, all together";
    case "worst": return "The worst, within the likely range";
    default: return "";
  }
}

function bookBlock(b) {
  if (b.problem) return el("p", { class: "error" }, `All your ${b.coin} positions together: ${b.problem}`);
  const ref = b.forward, when = shortDay(b.horizon);
  const zones = b.zones.map((z) => zoneText(z, ref));
  const ahead = !zones.length ? "behind at every price"
    : `ahead only if ${b.coin} ends ${zones.length === 1 ? zones[0] : `${zones.slice(0, -1).join(", ")} or ${zones[zones.length - 1]}`}`;
  const line = el("p", { class: "book-total" }, el("b", {}, `All your ${b.coin} positions together on ${when}`),
    `, when the first of them expires, are ${ahead}`,
    b.chance_ahead != null && zones.length ? [": option prices put the chance at ", el("b", {}, chanceText(b.chance_ahead)), "."] : ".",
    b.worst_price != null ? [` The worst place to be is about ${price(b.worst_price, ref)}, at `,
      el("b", { class: b.worst_pnl >= 0 ? "pos" : "neg" }, money(b.worst_pnl, ref, true)), "."] : "");
  const table = readTable([`${b.coin} on ${when}`, "Change", ...b.keys, "Together", ""],
    b.rows.map((r) => [price(r.price, ref), pct(r.move_pct), ...r.pnls.map((x) => money(x, ref, true)),
      el("b", { class: r.total >= 0 ? "pos" : "neg" }, money(r.total, ref, true)), bookRowLabel(r)]));
  const note = el("p", { class: "read-note" }, `Each position's result after fees. Options expiring after ${when} are valued then at `
    + "today's implied volatility, following the skew, less the fees to close them. "
    + (b.left_out.length ? `Left out, as they cannot be valued right now: ${b.left_out.join(", ")}.` : ""));
  return el("div", { class: "book-all" }, line, el("div", { class: "book-scroll" }, table), note);
}

/* ---------- trade finder ---------- */

let finderSeq = 0;
const IDEA_KINDS = {
  call: ["Call", "calls"], put: ["Put", "puts"], call_spread: ["Call spread", "call spreads"],
  put_spread: ["Put spread", "put spreads"], straddle: ["Straddle", "straddles"], strangle: ["Strangle", "strangles"],
};

function forgetFinder() {
  // an answer still on its way, or on screen, is for the old coin, and so are the prices typed in
  finderSeq++;
  state.finder = { ...state.finder, expiry: null, result: null, key: null, error: null, running: false };
  $("finder-low").value = "";
  $("finder-high").value = "";
  $("finder-status").textContent = "";
}

function finderExpiry() {
  // the finder's own date follows the chain's tab until it is chosen here
  const codes = state.chain?.expiries.map((e) => e.code) || [];
  return codes.includes(state.finder.expiry) ? state.finder.expiry : state.expiry;
}

function finderNumber(id) {
  const text = $(id).value.trim();
  return text === "" ? NaN : Number(text);
}

function finderRequest() {
  return {
    coin: state.coin, expiry: finderExpiry(), low: finderNumber("finder-low"), high: finderNumber("finder-high"),
    price_at: state.priceAt, include_fees: state.feesOn, fee_rate_pct: state.feeRate,
  };
}

function finderProblem(body) {
  if (!(body.low > 0) || !(body.high > 0)) return "Enter a low and a high price, both above zero.";
  if (body.low > body.high) return "The low end of your range is above the high end.";
  return null;
}

async function runFinder() {
  if (state.finder.running || !state.chain) return;
  const body = finderRequest();
  const problem = finderProblem(body);
  if (problem) { state.finder.error = { message: problem, retry: false }; renderFinder(); return; }
  const key = JSON.stringify(body);
  const seq = ++finderSeq;
  state.finder = { ...state.finder, running: true, error: null };
  $("finder-status").textContent = "Finding trades…";
  renderFinder();
  try {
    const result = await api("/api/find-trades", body);
    if (seq !== finderSeq) return;
    state.finder = { ...state.finder, result, key, running: false };
    const good = result.ideas.filter((i) => i.expected_pnl > 0).length;
    $("finder-status").textContent = good ? `Found ${good} trade${good === 1 ? "" : "s"} that fit your view.` : "No trade fits your view.";
  } catch (e) {
    if (seq !== finderSeq) return;
    // the page is served fresh from disk, so it can be newer than a server started earlier
    const old = e.message === "Not Found";
    const message = old ? "Restart Simple Options to use the trade finder: the server running now is older than this page." : e.message;
    state.finder = { ...state.finder, running: false, error: { message, retry: !old } };
    $("finder-status").textContent = `The search did not run: ${message}`;
  }
  renderFinder();
}

function roundPrice(x, ref) {
  // to a step of about a hundredth of the price, so a filled-in range reads like one a person would type
  const decimals = Math.max(0, 2 - Math.floor(Math.log10(ref)));
  const step = 10 ** Math.floor(Math.log10(ref) - 2);
  return Number((Math.round(x / step) * step).toFixed(decimals));    // 2.55, not 2.5500000000000003
}

function quickRanges(fwd) {
  return [
    ["Rises 5 to 15%", 1.05, 1.15], ["Falls 5 to 15%", 0.85, 0.95], ["Stays within 3%", 0.97, 1.03],
  ].map(([label, lo, hi]) => el("button", {
    type: "button",
    onclick: () => {
      $("finder-low").value = String(roundPrice(fwd * lo, fwd));
      $("finder-high").value = String(roundPrice(fwd * hi, fwd));
      state.finder.error = null;
      runFinder();
    },
  }, label));
}

function renderFinder() {
  // a fault here stays in the finder: the chain and the position keep working
  try {
    drawFinder();
  } catch (e) {
    console.error(e);
    $("finder-out").replaceChildren(el("p", { class: "error" }, `The trade finder could not be shown: ${e.message}`));
  }
}

function drawFinder() {
  const sheet = $("finder-sheet");
  sheet.hidden = !state.chain?.expiries.length;
  if (sheet.hidden) return;
  const f = state.finder;
  const toggle = $("finder-toggle");
  toggle.setAttribute("aria-expanded", String(f.open));
  toggle.textContent = f.open ? "Hide" : "Show";
  $("finder-body").hidden = !f.open;
  if (!f.open) return;

  const code = finderExpiry();
  const select = $("finder-expiry");
  // redrawn only when the dates change, so an open dropdown is not replaced every refresh
  const codes = state.chain.expiries.map((e) => e.code).join();
  if (select.dataset.codes !== codes) {
    select.replaceChildren(...state.chain.expiries.map((e) => el("option", { value: e.code },
      `${new Date(e.expiry).toLocaleDateString("en-GB", { day: "numeric", month: "short" })} (${dayLabel(e.days)})`)));
    select.dataset.codes = codes;
  }
  select.value = code;

  const exp = state.chain.expiries.find((e) => e.code === code);
  const ref = exp?.forward ?? 1;
  for (const id of ["finder-low", "finder-high"]) {
    $(id).placeholder = exp ? price(roundPrice(exp.forward, ref), ref) : "";
  }
  $("finder-quick").replaceChildren(...(exp ? quickRanges(exp.forward) : []));
  const run = $("finder-run");
  run.disabled = f.running;
  run.textContent = f.running ? "Finding…" : "Find trades";
  $("finder-out").replaceChildren(...finderView());
}

function finderView() {
  const f = state.finder;
  const out = [];
  if (f.error) {
    out.push(el("p", { class: "error" }, f.error.retry ? `The search did not run: ${f.error.message} ` : f.error.message,
      f.error.retry ? el("button", { type: "button", class: "retry", onclick: () => runFinder() }, "Try again") : null));
  }
  const r = f.result;
  if (!r) return out;
  // the result stays for comparison, but never passes for the answer to inputs it was not run with
  const stale = f.key !== JSON.stringify(finderRequest());
  if (stale) out.push(el("p", { class: "stale-note" }, "Your range, date or pricing changed. Press Find trades to update."));
  out.push(el("div", { class: `finder-result${stale || f.running ? " dim" : ""}` }, ...finderResult(r)));
  return out;
}

function finderResult(r) {
  const ref = r.forward;
  const when = new Date(r.expiry).toLocaleDateString("en-GB", { day: "numeric", month: "short" });
  const share = (p) => `${Math.round(100 * p)}%`;
  const parts = [];
  const summary = [
    `You give 80% to ${r.coin} ending between `, el("b", {}, price(r.low, ref)), " and ", el("b", {}, price(r.high, ref)),
    ` on ${when}.`];
  if (r.market_chance_in_range != null) {
    summary.push(" The market gives that range ", el("b", {}, share(r.market_chance_in_range)),
      `, and its own 80% range is ${price(r.market_range[0], ref)} to ${price(r.market_range[1], ref)}.`);
  }
  parts.push(el("p", { class: "readout" }, ...summary));

  const fits = r.ideas.filter((i) => i.expected_pnl > 0);
  const misses = r.ideas.filter((i) => i.expected_pnl <= 0);
  if (!fits.length) {
    parts.push(el("p", {}, "Nothing here makes money on average even if you are right, once the bid to ask spread",
      r.fees_included ? " and fees are" : " is", " paid. Your range may be too close to what the market already expects."));
  } else {
    parts.push(el("div", { class: "ideas" }, ...fits.map((idea) => ideaCard(idea, r))));
  }
  if (misses.length && fits.length) {
    parts.push(el("p", { class: "sub" }, "Lose money on average even if you are right: ",
      misses.map((i) => IDEA_KINDS[i.kind][1]).join(", "), "."));
  }
  parts.push(el("p", { class: "foot" },
    "Ranked by average profit at expiry if your range is right, per dollar you could lose. One contract of each; set the quantity in the builder. ",
    r.price_at === "mark" ? "Priced at the mark" : "Priced at the ask to buy and the bid to sell",
    r.fees_included ? ", after Bybit's fees." : ", without fees."));
  return parts;
}

function ideaCard(idea, r) {
  const ref = r.forward;
  const share = (p) => `${Math.round(100 * p)}%`;
  const be = idea.breakevens.map((b) => price(b, ref)).join(" or ") || "none";
  return el("div", { class: "idea" },
    el("div", { class: "idea-head" },
      el("div", {}, el("span", { class: "idea-kind" }, IDEA_KINDS[idea.kind][0]), el("span", { class: "idea-title" }, idea.title)),
      el("button", { type: "button", class: "toggle", onclick: () => loadIdea(idea, r) }, "Load into the builder")),
    el("dl", { class: "idea-stats" },
      el("div", {}, el("dt", {}, "Most you can lose"), el("dd", {}, money(idea.max_loss, ref),
        el("small", {}, r.fees_included ? `premium ${money(idea.net_premium, ref)} plus fees` : "the premium"))),
      el("div", {}, el("dt", {}, "Average profit if you are right"), el("dd", { class: "pos" }, money(idea.expected_pnl, ref, true),
        el("small", {}, `${pct(100 * idea.expected_return, 0)} of what you can lose`))),
      el("div", {}, el("dt", {}, "Chance of profit"), el("dd", {}, `${share(idea.chance_view)} on your view`,
        el("small", {}, idea.chance_market == null ? "" : `${share(idea.chance_market)} as the market prices it`))),
      el("div", {}, el("dt", {}, "Break-even at expiry"), el("dd", {}, be)),
      el("div", {}, el("dt", {}, "Most you can gain"), el("dd", {}, idea.max_gain == null ? "No limit" : money(idea.max_gain, ref)))));
}

function loadIdea(idea, r) {
  if (r.coin !== state.coin) return;
  if (state.legs.length && !confirm("This replaces the position you are building. Continue?")) return;
  hideError();
  legsChanged();
  state.legs = idea.legs.map((l) => ({ symbol: l.symbol, side: l.side, quantity: l.quantity }));
  state.expiry = state.legExpiry = r.expiry_code;
  state.scrolledFor = null;
  state.finder.open = false;    // the idea is now the position above; the finder steps out of the way
  forgetHedgeRun();
  resetLevers();
  renderExpiries();
  renderChain();
  renderPosition();
  renderFinder();
  analyze({ reveal: true });
}

/* ---------- wiring ---------- */

for (const id of ["move", "days", "iv"]) {
  $(id).addEventListener("input", () => { updateLeverLabels(); analyze(); });
}
$("reset").addEventListener("click", () => { resetLevers(); analyze(); });
$("fees-on").checked = state.feesOn;
$("fee-rate").value = String(state.feeRate);
$("fee-rate").disabled = !state.feesOn;
$("fees-on").addEventListener("change", (ev) => {
  state.feesOn = ev.target.checked;
  $("fee-rate").disabled = !state.feesOn;
  safeSet("feesOn", String(state.feesOn));
  analyze();
  renderFinder();
});
$("fee-rate").addEventListener("change", (ev) => {
  const v = Number(ev.target.value);
  if (v >= 0 && v <= 1) { state.feeRate = v; safeSet("feeRate", String(v)); analyze(); loadAccount(); renderFinder(); }
  else ev.target.value = String(state.feeRate);
});
for (const r of document.querySelectorAll('input[name="price_at"]')) {
  r.addEventListener("change", () => { state.priceAt = r.value; analyze(); renderFinder(); });
}
for (const r of document.querySelectorAll('input[name="vol_rule"]')) {
  r.checked = r.value === state.volRule;
  r.addEventListener("change", () => { state.volRule = r.value; safeSet("volRule", r.value); analyze(); });
}
$("finder-toggle").addEventListener("click", () => { state.finder.open = !state.finder.open; renderFinder(); });
$("finder-form").addEventListener("submit", (ev) => { ev.preventDefault(); runFinder(); });
$("finder-expiry").addEventListener("change", (ev) => { state.finder.expiry = ev.target.value; renderFinder(); });
// every input can make a result out of date, so each change re-renders the block
$("finder-form").addEventListener("input", (ev) => {
  if (ev.target.id === "finder-expiry") return;     // handled by its change event
  if (state.finder.error && !state.finder.error.retry) state.finder.error = null;
  renderFinder();
});
$("gamma-toggle").addEventListener("click", () => {
  state.gammaOn = !state.gammaOn;
  safeSet("gamma", state.gammaOn ? "on" : "off");
  renderGamma();
});
$("hedge-form").addEventListener("submit", (ev) => { ev.preventDefault(); runHedge(); });
// every control can make a result out of date, so each change re-renders the block
$("hedge-form").addEventListener("input", (ev) => {
  if (ev.target.id === "hedge-days") hedgeTouched.days = true;
  if (ev.target.id === "hedge-vol") hedgeTouched.vol = true;
  // a message about a value the user is now changing no longer applies
  if (state.hedge.error && !state.hedge.error.retry) state.hedge.error = null;
  renderHedge();
});

/* light and dark mode */
const darkQuery = window.matchMedia("(prefers-color-scheme: dark)");
function isDark() {
  const forced = document.documentElement.dataset.theme;
  return forced ? forced === "dark" : darkQuery.matches;
}
function renderTheme() {
  const dark = isDark();
  const btn = $("theme-toggle");
  btn.textContent = dark ? "Light mode" : "Dark mode";
  btn.setAttribute("aria-label", dark ? "Switch to light mode" : "Switch to dark mode");
  const a = state.analysis;
  if (a) { renderPayoff(a); renderHeat(a); renderSens(a); renderGamma(); }
}
$("theme-toggle").addEventListener("click", () => {
  const next = isDark() ? "light" : "dark";
  document.documentElement.dataset.theme = next;
  safeSet("theme", next);
  renderTheme();
});
darkQuery.addEventListener("change", () => { if (!document.documentElement.dataset.theme) renderTheme(); });

renderTheme();
updateLeverLabels();
renderGamma();
renderPosition();
loadCoins();
$("book-body").addEventListener("focusout", () => { if (accountRenderWaiting) setTimeout(renderAccount, 0); });
loadAccount();
