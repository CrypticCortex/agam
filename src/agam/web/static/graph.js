"use strict";

// A still drawing: the layout runs once, then nothing uses the processor.
const drawGraph = (() => {
  let layout = { key: "", points: null, box: null, view: null };

  function s(tag, attributes, ...children) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
    node.append(...children);
    return node;
  }

  const radius = (node) => 5 + Math.min(11, Math.sqrt(node.degree) * 2);

  function place(nodes, edges) {
    const points = nodes.map((node, index) => {
      const angle = index * 2.399963;
      const reach = 26 * Math.sqrt(index + 0.5);
      return { x: Math.cos(angle) * reach, y: Math.sin(angle) * reach, dx: 0, dy: 0, r: radius(node) };
    });
    const at = new Map(nodes.map((node, index) => [node.id, index]));
    const links = edges.map(([a, b]) => [points[at.get(a)], points[at.get(b)], 1 / Math.min(nodes[at.get(a)].degree, nodes[at.get(b)].degree)]);
    const steps = 260;
    for (let step = 0; step < steps; step++) {
      const heat = 1 - step / steps;
      for (let i = 0; i < points.length; i++) {
        const a = points[i];
        for (let j = i + 1; j < points.length; j++) {
          const b = points[j];
          const x = a.x - b.x || 0.01;
          const y = a.y - b.y || 0.01;
          const square = x * x + y * y;
          if (square > 90000) continue;
          const near = a.r + b.r + 14;
          const push = heat * 900 / Math.max(square, 60) + (square < near * near ? 0.12 : 0);
          a.dx += x * push * 0.5; a.dy += y * push * 0.5;
          b.dx -= x * push * 0.5; b.dy -= y * push * 0.5;
        }
      }
      for (const [a, b, weight] of links) {
        const x = b.x - a.x;
        const y = b.y - a.y;
        const distance = Math.hypot(x, y) || 1;
        const pull = heat * (0.15 + 0.5 * weight) * (distance - 70) / distance;
        a.dx += x * pull * 0.5; a.dy += y * pull * 0.5;
        b.dx -= x * pull * 0.5; b.dy -= y * pull * 0.5;
      }
      for (const point of points) {
        // A wider drawing fits the screen better than a round one.
        point.dx -= point.x * 0.012 * heat;
        point.dy -= point.y * 0.022 * heat;
        const speed = Math.hypot(point.dx, point.dy);
        const limit = 30 * heat + 1;
        const scale = speed > limit ? limit / speed : 1;
        point.x += point.dx * scale; point.y += point.dy * scale;
        point.dx *= 0.4; point.dy *= 0.4;
      }
    }
    return points;
  }

  const label = (node) => node.name.length > 28 ? node.name.slice(0, 27) + "\u2026" : node.name;

  // Name memories in order of importance, and only where the name fits.
  // The chosen memory is always named; faded dots may sit under a name.
  // `unit` is the size of one screen pixel in the drawing.
  function named(nodes, points, rank, unit) {
    const boxes = [];
    const names = new Set();
    for (const index of nodes.map((_, i) => i).sort((a, b) => rank(nodes[b]) - rank(nodes[a]))) {
      const half = label(nodes[index]).length * 3.4 * unit;
      const { x, y, r } = points[index];
      const box = [x - half, y + r + 2 * unit, x + half, y + r + 17 * unit];
      const hit = boxes.some((other) => box[0] < other[2] && box[2] > other[0] && box[1] < other[3] && box[3] > other[1])
        || points.some((point, i) => i !== index && (rank(nodes[index]) < 1e6 || rank(nodes[i]) >= 1e6) && point.x + point.r > box[0] && point.x - point.r < box[2] && point.y + point.r > box[1] && point.y - point.r < box[3]);
      if (hit && rank(nodes[index]) < 2e6) continue;
      boxes.push(box);
      names.add(index);
      if (names.size === 60) break;
    }
    return names;
  }

  return function draw(data, chosen, open) {
    const { nodes, edges } = data;
    const key = JSON.stringify([nodes.map((node) => [node.id, node.degree]), edges]);
    if (layout.key !== key) {
      const points = place(nodes, edges);
      const xs = points.map((point) => point.x);
      const ys = points.map((point) => point.y);
      const left = Math.min(...xs) - 80, top = Math.min(...ys) - 40;
      const box = [left, top, Math.max(...xs) + 80 - left, Math.max(...ys) + 50 - top];
      layout = { key, points, box, view: [...box] };
    }
    const { points, box, view } = layout;
    const at = new Map(nodes.map((node, index) => [node.id, index]));
    const amounts = new Map();
    for (const node of nodes) amounts.set(node.type, (amounts.get(node.type) || 0) + 1);
    const types = [...amounts].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0])).map(([type]) => type);
    const tone = (type) => `t${Math.min(5, types.indexOf(type))}`;
    const pick = nodes.find((node) => String(node.id) === chosen);
    const near = new Set();
    if (pick) for (const [a, b] of edges) { if (a === pick.id) near.add(b); if (b === pick.id) near.add(a); }

    const svg = s("svg", { class: pick ? "picked" : "", role: "group", "aria-label": "Memory graph" });
    for (const [a, b] of edges) {
      const from = points[at.get(a)], to = points[at.get(b)];
      svg.append(s("line", { class: pick && (a === pick.id || b === pick.id) ? "edge near" : "edge", x1: from.x.toFixed(1), y1: from.y.toFixed(1), x2: to.x.toFixed(1), y2: to.y.toFixed(1) }));
    }
    const groups = nodes.map((node, index) => {
      const point = points[index];
      const state = [node === pick ? "chosen" : "", near.has(node.id) ? "near" : ""].join(" ");
      const group = s("g", { class: `node ${state}`, id: `node-${node.id}`, tabindex: "0", role: "link", "aria-label": `${node.name}, ${node.type}, ${node.degree} connections`, transform: `translate(${point.x.toFixed(1)} ${point.y.toFixed(1)})` },
        s("circle", { r: point.r.toFixed(1), class: tone(node.type) }), s("text", {}, label(node)));
      group.addEventListener("click", () => { if (!moved) open(node.id); });
      group.addEventListener("keydown", (event) => { if (event.key === "Enter") open(node.id); });
      svg.append(group);
      return group;
    });

    const scale = () => { const area = svg.getBoundingClientRect(); return area.width ? Math.max(view[2] / area.width, view[3] / area.height) : 1; };
    const rank = (node) => node.degree + (node === pick ? 2e6 : near.has(node.id) ? 1e6 : 0);
    let lettered = 0;
    function show() {
      svg.setAttribute("viewBox", view.map((value) => value.toFixed(1)).join(" "));
      const unit = scale();
      if (unit === lettered) return;
      lettered = unit;
      // Names keep their screen size, so zooming in makes room for more.
      svg.style.fontSize = `${13 * unit}px`;
      const names = named(nodes, points, rank, unit);
      groups.forEach((group, index) => {
        group.classList.toggle("named", names.has(index));
        group.lastChild.setAttribute("y", (points[index].r + 13 * unit).toFixed(1));
      });
    }
    function zoom(factor, x = 0.5, y = 0.5) {
      const width = Math.min(box[2] * 1.5, Math.max(120, view[2] * factor));
      const height = view[3] * width / view[2];
      view[0] += (view[2] - width) * x; view[1] += (view[3] - height) * y;
      view[2] = width; view[3] = height;
      show();
    }
    new ResizeObserver(show).observe(svg);

    let drag = null;
    let moved = false;
    svg.addEventListener("pointerdown", (event) => { if (event.button === 0) { drag = [event.clientX, event.clientY]; moved = false; } });
    svg.addEventListener("pointermove", (event) => {
      if (!drag) return;
      if (!event.buttons) { drag = null; return; }
      const x = event.clientX - drag[0], y = event.clientY - drag[1];
      if (!moved && Math.hypot(x, y) < 4) return;
      if (!moved) svg.setPointerCapture(event.pointerId);
      moved = true;
      const unit = scale();
      view[0] -= x * unit; view[1] -= y * unit;
      drag = [event.clientX, event.clientY];
      show();
    });
    svg.addEventListener("pointerup", () => { drag = null; });
    svg.addEventListener("pointercancel", () => { drag = null; });
    // A plain wheel scrolls the page. Pinch and Ctrl or Command + wheel zoom.
    svg.addEventListener("wheel", (event) => {
      if (!event.ctrlKey && !event.metaKey) return;
      event.preventDefault();
      const area = svg.getBoundingClientRect();
      zoom(Math.exp(event.deltaY * 0.004), (event.clientX - area.left) / area.width, (event.clientY - area.top) / area.height);
    }, { passive: false });

    const button = (label, text, act) => h("button", { type: "button", "aria-label": label, onclick: act }, text);
    const shown = types.slice(0, 5);
    const legend = h("ul", { class: "key", "aria-label": "Colors" },
      [...shown, ...(types.length > 5 ? ["other types"] : [])].map((type, index) => h("li", {}, s("svg", { viewBox: "0 0 12 12", "aria-hidden": "true" }, s("circle", { cx: 6, cy: 6, r: 6, class: `t${index}` })), type)));
    return h("div", {}, h("div", { class: "drawing" }, svg,
      h("div", { class: "zoom" }, button("Zoom in", "+", () => zoom(0.7)), button("Zoom out", "\u2212", () => zoom(1.4)), button("Show the whole graph", "Fit", () => { view.splice(0, 4, ...box); show(); }))), legend);
  };
})();
