// PoE2 Strat Tool: shared helpers for every page (no build step, no dependencies).
"use strict";

const App = (() => {
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const norm = s => String(s || "").toLowerCase().split(/\s+/).filter(Boolean).join(" ");
  let snapPromise = null, histPromise = null, itemsPromise = null;
  let snap = null;
  const lookup = {};   // normalized name -> display name

  // ---------- data ----------
  function loadSnapshot() {
    snapPromise ||= fetch("data/snapshot.json", { cache: "no-cache" })
      .then(r => { if (!r.ok) throw new Error(`snapshot ${r.status}`); return r.json(); })
      .then(d => {
        snap = d;
        for (const n of Object.keys(d.prices || {})) if (!d.prices[n].stale) lookup[norm(n)] = n;
        return d;
      });
    return snapPromise;
  }
  const loadHistory = () => (histPromise ||= fetch("data/history.json", { cache: "no-cache" }).then(r => r.ok ? r.json() : {}).catch(() => ({})));
  const loadItems = () => (itemsPromise ||= fetch("data/items.json", { cache: "no-cache" }).then(r => r.ok ? r.json() : {}).catch(() => ({})));
  const priceOf = name => { const n = lookup[norm(name)]; return n ? snap.prices[n] : null; };
  const canonical = name => lookup[norm(name)] || null;

  // ---------- formatting ----------
  function num(v, digits) {
    if (v == null || !isFinite(v)) return "–";
    const a = Math.abs(v);
    const d = digits ?? (a >= 1000 ? 0 : a >= 100 ? 0 : a >= 10 ? 1 : a >= 1 ? 2 : 3);
    return v.toLocaleString(undefined, { minimumFractionDigits: d, maximumFractionDigits: d });
  }
  const curImg = name => { const p = priceOf(name); return p && p.img ? `<img src="${esc(p.img)}" alt="" width="20" height="20" loading="lazy">` : ""; };

  // Values are in the primary currency (divine). Under 1 divine, show exalts like poe.ninja does.
  function price(v, { forceDivine = false } = {}) {
    if (v == null || !isFinite(v)) return `<span class="price">–</span>`;
    const ex = priceOf("Exalted Orb");
    if (!forceDivine && ex && ex.value > 0 && Math.abs(v) < 1) {
      const n = v / ex.value;
      return `<span class="price" title="${num(v, 4)} divine">${num(n, Math.abs(n) >= 10 ? 0 : 1)} ${curImg("Exalted Orb") || '<span class="cur">ex</span>'}</span>`;
    }
    return `<span class="price">${num(v)} ${curImg("Divine Orb") || '<span class="cur">div</span>'}</span>`;
  }
  // invert: for costs, a rise is bad news, so it's coloured as a loss.
  function change(pct, invert = false) {
    if (pct == null || !isFinite(pct)) return `<span class="chg flat">–</span>`;
    const good = invert ? pct < -0.05 : pct > 0.05, bad = invert ? pct > 0.05 : pct < -0.05;
    const cls = good ? "up" : bad ? "down" : "flat";
    const sign = pct > 0 ? "+" : pct < 0 ? "−" : "";
    return `<span class="chg ${cls}">${sign}${num(Math.abs(pct), Math.abs(pct) >= 100 ? 0 : 1)}%</span>`;
  }
  function ago(ts) {
    const m = Math.max(0, Math.round((Date.now() / 1000 - ts) / 60));
    return m < 1 ? "just now" : m < 60 ? `${m} min ago` : m < 48 * 60 ? `${Math.round(m / 60)} h ago` : `${Math.round(m / 1440)} days ago`;
  }
  function icon(name, size = "") {
    const p = priceOf(name);
    const cls = `item-icon ${size}`;
    if (p && p.img) return `<img class="${cls}" src="${esc(p.img)}" alt="" loading="lazy">`;
    return `<span class="${cls} mono-icon" aria-hidden="true"></span>`;
  }
  const isUnique = p => p && p.kind === "item";

  // Friendly names for poe.ninja's category ids.
  const LABELS = {
    Currency: "Currency", Fragments: "Fragments", Abyss: "Abyss", UncutGems: "Uncut gems", LineageSupportGems: "Lineage gems",
    Essences: "Essences", SoulCores: "Soul cores", Idols: "Idols", Runes: "Runes", Ritual: "Ritual & omens", Expedition: "Expedition",
    Delirium: "Delirium", Breach: "Breach", Verisium: "Verisium", Forgemarks: "Forgemarks",
    UniqueWeapons: "Unique weapons", UniqueArmours: "Unique armour", UniqueAccessories: "Unique accessories", UniqueFlasks: "Unique flasks",
    UniqueCharms: "Unique charms", UniqueJewels: "Unique jewels", UniqueSanctumRelics: "Relics", UniqueTablets: "Unique tablets",
    PrecursorTablets: "Precursor tablets",
  };
  const label = c => LABELS[c] || String(c || "").replace(/([a-z])([A-Z])/g, "$1 $2");

  // 7-day sparkline from poe.ninja's % change samples. One series: neutral line, end dot by direction.
  function spark(sp, w = 84, h = 26) {
    const data = (sp && sp.data || []).map(v => (v == null ? null : +v));
    const pts = data.map((v, i) => [i, v]).filter(p => p[1] != null && isFinite(p[1]));
    if (pts.length < 2) return `<svg class="spark" width="${w}" height="${h}" aria-hidden="true"></svg>`;
    const vals = pts.map(p => p[1]);
    let lo = Math.min(...vals, 0), hi = Math.max(...vals, 0);
    if (hi - lo < 1e-9) { hi += 1; lo -= 1; }
    const x = i => 2 + (i / (data.length - 1)) * (w - 6);
    const y = v => 3 + (1 - (v - lo) / (hi - lo)) * (h - 6);
    const d = pts.map((p, k) => `${k ? "L" : "M"}${x(p[0]).toFixed(1)},${y(p[1]).toFixed(1)}`).join("");
    const last = pts[pts.length - 1];
    const col = last[1] > 0.05 ? "var(--good)" : last[1] < -0.05 ? "var(--bad)" : "var(--faint)";
    return `<svg class="spark" width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" aria-hidden="true">
      <line x1="2" x2="${w - 4}" y1="${y(0).toFixed(1)}" y2="${y(0).toFixed(1)}" stroke="var(--line)" stroke-width="1"/>
      <path d="${d}" fill="none" stroke="var(--muted)" stroke-width="1.6" stroke-linejoin="round" stroke-linecap="round"/>
      <circle cx="${x(last[0]).toFixed(1)}" cy="${y(last[1]).toFixed(1)}" r="2.6" fill="${col}"/></svg>`;
  }
  const sparkChange = sp => (sp && typeof sp.totalChange === "number" ? sp.totalChange : null);

  // ---------- shell ----------
  function header(active) {
    const el = document.getElementById("topbar");
    const link = (href, label, key) => `<a href="${href}"${active === key ? ' aria-current="page"' : ""}>${label}</a>`;
    el.innerHTML = `<div class="topbar-inner">
      <a class="brand" href="./">PoE2 Strat Tool</a>
      <nav class="nav" aria-label="Main">${link("./", "Strategies", "strategies")}${link("trends.html", "Trends", "trends")}${link("atlas.html", "Atlas", "atlas")}${link("market.html", "Market", "market")}${link("calc.html", "Calculator", "calc")}</nav>
      <div class="status" id="status">Loading prices…</div></div>`;
  }
  function status(d) {
    const el = document.getElementById("status");
    if (!el) return;
    const age = Date.now() / 1000 - d.generated_at;
    const failed = Object.entries(d.sources || {}).filter(([, v]) => !v.ok).map(([k]) => k.replace("_", " "));
    const late = d.stale || age > 3 * 3600;
    el.innerHTML = `${esc(d.league || "")}, prices updated <span class="${late ? "warn" : ""}">${ago(d.generated_at)}</span>`
      + (failed.length ? `. <span class="warn">${esc(failed.join(" and "))} failed last update</span>` : "");
  }
  function staleBanner(d) {
    const age = Date.now() / 1000 - d.generated_at;
    if (d.stale) return `<div class="banner" role="status">The last update couldn't reach poe.ninja. Prices shown are from ${ago(d.generated_at)}.</div>`;
    if (age > 3 * 3600) return `<div class="banner" role="status">Prices haven't updated for ${ago(d.generated_at).replace(" ago", "")}. Check the hourly job on GitHub.</div>`;
    return "";
  }
  function footer() {
    const el = document.getElementById("foot");
    if (el) el.innerHTML = `Prices from <a href="https://poe.ninja/poe2/economy">poe.ninja</a> and the official PoE Currency Exchange, refreshed hourly. Item art © Grinding Gear Games.
      This product isn't affiliated with or endorsed by Grinding Gear Games in any way.`;
  }

  // ---------- item tooltip drawer ----------
  let lastFocus = null;
  function ensureDrawer() {
    if (document.getElementById("drawer")) return;
    document.body.insertAdjacentHTML("beforeend", `<div class="scrim" id="scrim" hidden></div>
      <aside class="drawer" id="drawer" role="dialog" aria-modal="true" aria-labelledby="tip-name" hidden>
        <button class="drawer-close" id="drawer-close" aria-label="Close">✕</button><div id="drawer-body"></div></aside>`);
    document.getElementById("scrim").onclick = closeItem;
    document.getElementById("drawer-close").onclick = closeItem;
    document.addEventListener("keydown", e => { if (e.key === "Escape") closeItem(); });
  }
  function closeItem() {
    const d = document.getElementById("drawer");
    if (!d || d.hidden) return;
    d.hidden = true; document.getElementById("scrim").hidden = true;
    if (lastFocus) lastFocus.focus();
  }
  async function openItem(name) {
    ensureDrawer();
    const display = canonical(name) || name;
    const p = priceOf(display);
    lastFocus = document.activeElement;
    const items = await loadItems();
    const det = (items.items || {})[display];
    const unique = isUnique(p);
    const art = p && p.img ? `<div class="tip-art"><img src="${esc(p.img)}" alt="${esc(display)}"></div>` : "";
    let body = art;
    if (det) {
      const req = det.level ? `<div class="tip-req">Requires: Level <b>${esc(det.level)}</b></div>` : "";
      const imp = (det.implicit || []).map(t => `<div class="tip-mod">${esc(t)}</div>`).join("");
      const exp = (det.explicit || []).map(t => `<div class="tip-mod">${esc(t)}</div>`).join("");
      body += [req, imp, exp].filter(Boolean).join('<div class="tip-sep"></div>');
      if (det.corrupted) body += `<div class="tip-sep"></div><div class="tip-corrupt">Corrupted</div>`;
      if (det.flavour) body += `<div class="tip-sep"></div><div class="tip-flavour">${esc(det.flavour)}</div>`;
    } else if (p) {
      body += `<div class="tip-req">${esc(label(p.category))}</div>`;
    }
    const base = det && det.base ? `<div class="tip-base">${esc(det.base)}</div>` : "";
    const vol = p ? (p.kind === "item"
      ? `<div class="stat"><div class="stat-k">Listings</div><div class="stat-v">${num(p.listings, 0)}</div></div>`
      : `<div class="stat"><div class="stat-k">Volume</div><div class="stat-v">${price(p.volume, { forceDivine: true })}</div></div>`) : "";
    document.getElementById("drawer-body").innerHTML = `
      <div class="tip ${unique ? "" : "currency"}"><div class="tip-head"><div class="tip-name" id="tip-name">${esc(display)}</div>${base}</div>
        <div class="tip-body">${body || '<div class="tip-req">No details for this item.</div>'}</div></div>
      <div class="market-block">
        ${p ? `<div class="stats">
          <div class="stat"><div class="stat-k">Price</div><div class="stat-v">${price(p.value)}</div></div>
          <div class="stat"><div class="stat-k">7 days</div><div class="stat-v">${change(sparkChange(p.spark))}</div></div>${vol}</div>` : `<p class="note">No live price for this item.</p>`}
        <div class="chart-box"><div class="chart-title">Price over the last 14 days, in divine</div><div id="chart"><div class="chart-empty">Loading history…</div></div></div>
        ${p && p.id ? `<p class="note" style="margin-top:12px">Category: ${esc(label(p.category))}${p.stale ? ". Last known price; the source didn't update this hour." : ""}</p>` : ""}
      </div>`;
    document.getElementById("scrim").hidden = false;
    const dr = document.getElementById("drawer");
    dr.hidden = false; dr.scrollTop = 0;
    document.getElementById("drawer-close").focus();
    const hist = await loadHistory();
    lineChart(document.getElementById("chart"), ((hist.series || {})[display]) || []);
  }

  // 14-day hourly line chart with crosshair tooltip. One series, so no legend.
  function lineChart(el, points, unit = "div", digits = 3) {
    if (!el) return;
    const pts = points.filter(p => p && p[1] != null);
    if (pts.length < 2) { el.innerHTML = `<div class="chart-empty">History builds up hourly. Check back after a few updates.</div>`; return; }
    const W = 400, H = 170, L = 44, R = 10, T = 8, B = 24;
    const xs = pts.map(p => p[0]), ys = pts.map(p => p[1]);
    const x0 = Math.min(...xs), x1 = Math.max(...xs);
    let lo = Math.min(...ys), hi = Math.max(...ys);
    const pad = (hi - lo) * 0.12 || hi * 0.05 || 1; lo = Math.max(0, lo - pad); hi += pad;
    const X = t => L + (x1 === x0 ? 0.5 : (t - x0) / (x1 - x0)) * (W - L - R);
    const Y = v => T + (1 - (v - lo) / (hi - lo)) * (H - T - B);
    const ticks = [lo, (lo + hi) / 2, hi];
    const d = pts.map((p, i) => `${i ? "L" : "M"}${X(p[0]).toFixed(1)},${Y(p[1]).toFixed(1)}`).join("");
    const day = t => new Date(t * 1000).toLocaleDateString(undefined, { month: "short", day: "numeric" });
    if (unit !== "div") lo = Math.min(lo, 100), hi = Math.max(hi, 100);
    el.innerHTML = `<svg viewBox="0 0 ${W} ${H}" width="100%" role="img" aria-label="${unit === "div" ? "Price history" : "Index"} line chart">
      ${ticks.map(v => `<line x1="${L}" x2="${W - R}" y1="${Y(v).toFixed(1)}" y2="${Y(v).toFixed(1)}" stroke="var(--line-soft)"/>
        <text x="${L - 6}" y="${(Y(v) + 4).toFixed(1)}" text-anchor="end" font-size="11" fill="var(--faint)">${num(v)}</text>`).join("")}
      <text x="${L}" y="${H - 6}" font-size="11" fill="var(--faint)">${day(x0)}</text>
      <text x="${W - R}" y="${H - 6}" font-size="11" fill="var(--faint)" text-anchor="end">${day(x1)}</text>
      <path d="${d}" fill="none" stroke="var(--ink)" stroke-width="1.6" stroke-linejoin="round"/>
      <line id="cx" y1="${T}" y2="${H - B}" stroke="var(--faint)" stroke-dasharray="3 3" visibility="hidden"/>
      <circle id="cd" r="3.5" fill="var(--ink)" stroke="var(--bg)" stroke-width="2" visibility="hidden"/>
      <rect x="${L}" y="${T}" width="${W - L - R}" height="${H - T - B}" fill="transparent" id="hit"/></svg>
      <div class="chart-tip" id="ctip" hidden></div>`;
    const svg = el.querySelector("svg"), cx = el.querySelector("#cx"), cd = el.querySelector("#cd"), tip = el.querySelector("#ctip");
    const show = evt => {
      const r = svg.getBoundingClientRect();
      const sx = (evt.clientX - r.left) * (W / r.width);
      let best = pts[0];
      for (const p of pts) if (Math.abs(X(p[0]) - sx) < Math.abs(X(best[0]) - sx)) best = p;
      const px = X(best[0]), py = Y(best[1]);
      cx.setAttribute("x1", px); cx.setAttribute("x2", px); cx.setAttribute("visibility", "visible");
      cd.setAttribute("cx", px); cd.setAttribute("cy", py); cd.setAttribute("visibility", "visible");
      tip.hidden = false;
      tip.innerHTML = `${new Date(best[0] * 1000).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric" })}: <b>${num(best[1], digits)}${unit ? " " + esc(unit) : ""}</b>`;
      const left = (px / W) * r.width;
      tip.style.left = `${Math.min(Math.max(left - tip.offsetWidth / 2, 4), r.width - tip.offsetWidth + 8)}px`;
      tip.style.top = `${(py / H) * r.height - 22}px`;
    };
    const hide = () => { cx.setAttribute("visibility", "hidden"); cd.setAttribute("visibility", "hidden"); tip.hidden = true; };
    svg.addEventListener("pointermove", show);
    svg.addEventListener("pointerleave", hide);
  }

  // Delegate clicks on any [data-item] to the drawer.
  document.addEventListener("click", e => {
    const t = e.target.closest("[data-item]");
    if (t) { e.preventDefault(); openItem(t.dataset.item); }
  });

  function itemButton(name, sub = "") {
    const p = priceOf(name);
    return `<div class="item-cell">${icon(name)}<div><button type="button" class="item-name ${isUnique(p) ? "unique" : ""}" data-item="${esc(name)}">${esc(name)}</button>${sub ? `<span class="item-sub">${esc(sub)}</span>` : ""}</div></div>`;
  }

  return { esc, norm, num, price, change, ago, icon, spark, sparkChange, header, status, staleBanner, footer,
           loadSnapshot, loadHistory, loadItems, priceOf, canonical, openItem, itemButton, isUnique, label, lineChart,
           get snap() { return snap; } };
})();
