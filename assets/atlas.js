// Atlas passive tree viewer: draws one sub-tree as SVG, with pan, zoom, tooltips and
// a highlighted allocation. No dependencies; reads data/atlas.json.
"use strict";

const Atlas = (() => {
  let dataPromise = null;
  const load = () => (dataPromise ||= fetch("data/atlas.json", { cache: "no-cache" }).then(r => {
    if (!r.ok) throw new Error(`atlas ${r.status}`);
    return r.json();
  }).then(d => {
    d.adj = {};
    for (const [a, b] of d.edges) { (d.adj[a] ||= []).push(b); (d.adj[b] ||= []).push(a); }
    d.byName = {};
    for (const [id, n] of Object.entries(d.nodes)) (d.byName[n.tree + "|" + n.name.toLowerCase()] ||= []).push(id);
    return d;
  }));
  const norm = s => String(s || "").toLowerCase().replace(/[’']/g, "'").trim();

  // Resolve a strategy's picks to node ids. A pick is "Name" or {node, choice};
  // a name shared by several small nodes (e.g. "Hiveblood Quantity") selects all of them.
  function resolve(d, picks) {
    const ids = new Set(), choices = {}, missing = [];
    for (const p of picks || []) {
      const name = norm(typeof p === "string" ? p : p.node);
      const hits = Object.entries(d.byName).filter(([k]) => k.split("|")[1] === name).flatMap(([, v]) => v);
      if (!hits.length) { missing.push(typeof p === "string" ? p : p.node); continue; }
      hits.forEach(h => ids.add(h));
      if (p.choice) hits.forEach(h => { choices[h] = p.choice; });
    }
    return { ids, choices, missing };
  }

  // Smallest connected allocation (greedy): from the tree's start, repeatedly walk the
  // shortest path to the nearest picked node that isn't connected yet.
  function allocate(d, treeKey, targets) {
    const tree = d.trees.find(t => t.key === treeKey);
    const want = [...targets].filter(id => d.nodes[id] && d.nodes[id].tree === treeKey);
    const have = new Set([tree.start]);
    let left = new Set(want.filter(id => !have.has(id)));
    while (left.size) {
      const prev = {}, queue = [...have], seen = new Set(have);
      let hit = null;
      while (queue.length && !hit) {
        const u = queue.shift();
        for (const v of d.adj[u] || []) {
          if (seen.has(v) || d.nodes[v].tree !== treeKey) continue;
          seen.add(v); prev[v] = u; queue.push(v);
          if (left.has(v)) { hit = v; break; }
        }
      }
      if (!hit) break;   // unreachable pick: leave it out rather than loop
      for (let v = hit; v && !have.has(v); v = prev[v]) have.add(v);
      left = new Set([...left].filter(id => !have.has(id)));
    }
    return have;
  }

  const R = { small: 26, notable: 44, keystone: 58, start: 40 };
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  function edgePath(d, [a, b, r]) {
    const A = d.nodes[a], B = d.nodes[b];
    const chord = Math.hypot(B.x - A.x, B.y - A.y);
    if (!r || chord > 2 * Math.abs(r)) return `M${A.x},${A.y}L${B.x},${B.y}`;
    return `M${A.x},${A.y}A${Math.abs(r)},${Math.abs(r)} 0 0 ${r > 0 ? 1 : 0} ${B.x},${B.y}`;
  }

  // mount(el, {tree, picks, allocated, compact, onSelect}) -> controller
  async function mount(el, opts) {
    const d = await load();
    const tree = d.trees.find(t => t.key === opts.tree) || d.trees[0];
    const { ids: picked, choices } = resolve(d, opts.picks);
    const alloc = opts.picks && opts.picks.length ? allocate(d, tree.key, picked) : new Set();
    const members = Object.entries(d.nodes).filter(([, n]) => n.tree === tree.key);
    const pad = 140;
    const full = [tree.box[0] - pad, tree.box[1] - pad, tree.box[2] - tree.box[0] + 2 * pad, tree.box[3] - tree.box[1] + 2 * pad];
    let vb = full.slice();
    const edges = d.edges.filter(([a, b]) => d.nodes[a].tree === tree.key && d.nodes[b].tree === tree.key);
    el.classList.add("atlas-view");
    el.innerHTML = `<svg class="atlas-svg" role="img" aria-label="${esc(tree.label)} Atlas tree${alloc.size ? `, ${alloc.size - 1} points allocated` : ""}">
        <g class="edges">${edges.map(e => `<path d="${edgePath(d, e)}" class="${alloc.has(e[0]) && alloc.has(e[1]) ? "on" : ""}"/>`).join("")}</g>
        <g class="nodes">${members.map(([id, n]) => `<circle data-id="${id}" cx="${n.x}" cy="${n.y}" r="${R[n.kind]}"
          class="n ${n.kind}${alloc.has(id) ? " on" : ""}${picked.has(id) ? " pick" : ""}" tabindex="-1"/>`).join("")}</g>
        <g class="labels">${members.filter(([id, n]) => n.kind === "keystone" || (picked.has(id) && n.kind !== "small")).map(([id, n]) =>
          `<text x="${n.x}" y="${n.y + R[n.kind] + 46}" text-anchor="middle">${esc(n.name)}</text>`).join("")}</g>
      </svg>
      <div class="atlas-tools">
        <button type="button" data-z="in" aria-label="Zoom in">+</button><button type="button" data-z="out" aria-label="Zoom out">−</button><button type="button" data-z="fit">Fit</button>
      </div>
      <div class="atlas-tip" hidden></div>`;
    const svg = el.querySelector("svg"), tip = el.querySelector(".atlas-tip");
    const apply = () => svg.setAttribute("viewBox", vb.map(v => v.toFixed(1)).join(" "));
    apply();

    // ----- zoom and pan (wheel, buttons, drag, pinch) -----
    const zoom = (f, cx = vb[0] + vb[2] / 2, cy = vb[1] + vb[3] / 2) => {
      const w = Math.min(full[2] * 1.5, Math.max(full[2] / 8, vb[2] * f));
      const k = w / vb[2];
      vb = [cx - (cx - vb[0]) * k, cy - (cy - vb[1]) * k, vb[2] * k, vb[3] * k];
      apply();
    };
    const toTree = (cx, cy) => {
      const r = svg.getBoundingClientRect();
      const s = Math.max(vb[2] / r.width, vb[3] / r.height);
      const ox = (r.width * s - vb[2]) / 2, oy = (r.height * s - vb[3]) / 2;
      return [vb[0] - ox + (cx - r.left) * s, vb[1] - oy + (cy - r.top) * s, s];
    };
    svg.addEventListener("wheel", e => {
      if (opts.compact && !e.ctrlKey && !el.matches(":focus-within, .engaged")) return;  // let the page scroll
      e.preventDefault();
      const [x, y] = toTree(e.clientX, e.clientY);
      zoom(e.deltaY > 0 ? 1.15 : 1 / 1.15, x, y);
    }, { passive: false });
    el.querySelector(".atlas-tools").addEventListener("click", e => {
      const z = e.target.dataset.z;
      if (z === "in") zoom(1 / 1.3); else if (z === "out") zoom(1.3); else if (z === "fit") { vb = full.slice(); apply(); }
    });
    const pointers = new Map();
    let drag = null, pinch = null;
    svg.addEventListener("pointerdown", e => {
      pointers.set(e.pointerId, [e.clientX, e.clientY]);
      el.classList.add("engaged");
      if (pointers.size === 1) drag = { x: e.clientX, y: e.clientY, vb: vb.slice(), moved: false };
      if (pointers.size === 2) { const [p, q] = [...pointers.values()]; pinch = { dist: Math.hypot(p[0] - q[0], p[1] - q[1]), vb: vb.slice() }; drag = null; }
    });
    svg.addEventListener("pointermove", e => {
      if (!pointers.has(e.pointerId)) return;
      pointers.set(e.pointerId, [e.clientX, e.clientY]);
      if (pinch && pointers.size === 2) {
        const [p, q] = [...pointers.values()];
        const f = pinch.dist / Math.max(20, Math.hypot(p[0] - q[0], p[1] - q[1]));
        vb = pinch.vb.slice(); zoom(f);
      } else if (drag) {
        const [, , s] = toTree(0, 0);
        const dx = (e.clientX - drag.x) * s, dy = (e.clientY - drag.y) * s;
        if (Math.abs(e.clientX - drag.x) + Math.abs(e.clientY - drag.y) > 4) { drag.moved = true; svg.setPointerCapture(e.pointerId); }
        vb = [drag.vb[0] - dx, drag.vb[1] - dy, vb[2], vb[3]]; apply();
      }
    });
    const up = e => { pointers.delete(e.pointerId); if (pointers.size < 2) pinch = null; if (!pointers.size) setTimeout(() => { drag = null; }, 0); };
    svg.addEventListener("pointerup", up); svg.addEventListener("pointercancel", up);

    // ----- tooltip -----
    const show = (id, cx, cy) => {
      const n = d.nodes[id];
      const kind = { small: "", notable: "Notable", keystone: "Choose one", start: "Start" }[n.kind];
      const pick = choices[id];
      tip.innerHTML = `<div class="tip-title">${esc(n.name)}</div>${kind ? `<div class="tip-kind">${kind}${alloc.has(id) ? ", allocated" : ""}</div>` : alloc.has(id) ? `<div class="tip-kind">Allocated</div>` : ""}
        ${n.stats.map(s => `<div class="tip-stat">${esc(s)}</div>`).join("")}
        ${n.choices ? `<ul class="tip-choices">${n.choices.map(c => `<li class="${pick && norm(c).includes(norm(pick)) ? "chosen" : ""}">${esc(c)}</li>`).join("")}</ul>` : ""}
        ${pick ? `<div class="tip-kind">This strategy picks: ${esc(pick)}</div>` : ""}`;
      tip.hidden = false;
      const r = el.getBoundingClientRect();
      const left = Math.min(Math.max(cx - r.left + 14, 4), r.width - tip.offsetWidth - 4);
      const top = cy - r.top + 14 + tip.offsetHeight > r.height ? cy - r.top - tip.offsetHeight - 10 : cy - r.top + 14;
      tip.style.left = left + "px"; tip.style.top = Math.max(4, top) + "px";
    };
    svg.addEventListener("pointerover", e => { const c = e.target.closest("circle"); if (c && e.pointerType === "mouse") show(c.dataset.id, e.clientX, e.clientY); });
    svg.addEventListener("pointerout", e => { if (e.target.closest("circle") && e.pointerType === "mouse") tip.hidden = true; });
    svg.addEventListener("click", e => {
      const c = e.target.closest("circle");
      if (!c) { tip.hidden = true; return; }
      if (drag && drag.moved) return;
      show(c.dataset.id, e.clientX, e.clientY);
      if (opts.onSelect) opts.onSelect(c.dataset.id);
    });

    const points = Math.max(0, alloc.size - 1);
    return { tree, points, total: tree.points, alloc, picked, data: d,
             highlight(ids) { svg.querySelectorAll("circle.hl").forEach(c => c.classList.remove("hl"));
                              ids.forEach(id => { const c = svg.querySelector(`circle[data-id="${id}"]`); if (c) c.classList.add("hl"); }); } };
  }

  return { load, resolve, allocate, mount };
})();
