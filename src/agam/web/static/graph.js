"use strict";

// Memories are words, connections are curves, and sparks travel between them.
// Words are real links; the canvas below them draws everything that moves.
const drawGraph = (() => {
  const TONES = ["#74d3b3", "#f2b544", "#f28a72", "#b3a4f5", "#ece7db", "#8fb8e6"];
  const FRAME = 1000 / 30;
  const still = matchMedia("(prefers-reduced-motion: reduce)");
  const scene = { key: "", nodes: null, clock: 0, sparks: [], view: { x: 0, y: 0, k: 1 } };
  const measure = document.createElement("canvas").getContext("2d");
  let playing = null;

  const short = (name) => name.length > 28 ? name.slice(0, 27) + "\u2026" : name;
  const clamp = (value, low, high) => Math.max(low, Math.min(high, value));

  const glows = TONES.map((tone) => {
    const sprite = document.createElement("canvas");
    sprite.width = sprite.height = 64;
    const pen = sprite.getContext("2d");
    const light = pen.createRadialGradient(32, 32, 0, 32, 32, 32);
    light.addColorStop(0, tone + "ff");
    light.addColorStop(0.25, tone + "66");
    light.addColorStop(1, tone + "00");
    pen.fillStyle = light;
    pen.fillRect(0, 0, 64, 64);
    return sprite;
  });

  // Pull connected memories together and push the rest apart.
  function settle(nodes, links) {
    nodes.forEach((node, index) => {
      const reach = 26 * Math.sqrt(index + 0.5);
      Object.assign(node, { x: Math.cos(index * 2.399963) * reach, y: Math.sin(index * 2.399963) * reach, dx: 0, dy: 0 });
    });
    const steps = 240;
    for (let step = 0; step < steps; step++) {
      const heat = 1 - step / steps;
      for (let i = 0; i < nodes.length; i++) {
        const a = nodes[i];
        for (let j = i + 1; j < nodes.length; j++) {
          const b = nodes[j];
          const x = a.x - b.x || 0.01;
          const y = a.y - b.y || 0.01;
          const square = x * x + y * y;
          if (square > 90000) continue;
          const push = heat * 450 / Math.max(square, 60);
          a.dx += x * push; a.dy += y * push;
          b.dx -= x * push; b.dy -= y * push;
        }
      }
      for (const { a, b } of links) {
        const x = b.x - a.x;
        const y = b.y - a.y;
        const distance = Math.hypot(x, y) || 1;
        const pull = heat * (0.08 + 0.25 / Math.min(a.degree, b.degree)) * (distance - 70) / distance;
        a.dx += x * pull; a.dy += y * pull;
        b.dx -= x * pull; b.dy -= y * pull;
      }
      for (const node of nodes) {
        node.dx -= node.x * 0.015 * heat;
        node.dy -= node.y * 0.015 * heat;
        const speed = Math.hypot(node.dx, node.dy);
        const scale = Math.min(1, (30 * heat + 1) / (speed || 1));
        node.x += node.dx * scale; node.y += node.dy * scale;
        node.dx *= 0.4; node.dy *= 0.4;
      }
    }
  }

  // Stretch the drawing over the stage, then make room around every word.
  function fit(nodes, width, height) {
    const top = Math.max(...nodes.map((node) => node.degree));
    const room = clamp(Math.round(width * height / 21000), 8, 48);
    [...nodes].sort((a, b) => b.degree - a.degree || a.id - b.id).forEach((node, index) => {
      node.word = index < room;
      node.size = top > 1 ? 14 + (width < 700 ? 9 : 20) * ((node.degree - 1) / (top - 1)) ** 0.7 : 17;
      node.r = 2.5 + Math.min(3, node.degree * 0.4);
      measure.font = `600 ${node.size}px Anek`;
      node.w = node.word ? measure.measureText(short(node.name)).width / 2 + 7 : node.r + 3;
      node.h = node.word ? node.size * 0.62 : node.r + 3;
    });
    const area = { left: 16, right: width - 16, top: width < 700 ? 84 : 72, bottom: height - (width < 700 ? 120 : 76) };
    for (const [axis, low, high] of [["x", area.left + 50, area.right - 50], ["y", area.top + 10, area.bottom - 10]]) {
      const values = nodes.map((node) => node[axis]);
      const least = Math.min(...values);
      const span = Math.max(...values) - least;
      for (const node of nodes) node[axis] = span ? low + (node[axis] - least) / span * (high - low) : (low + high) / 2;
    }
    for (let round = 0; round < 160; round++) {
      for (let i = 0; i < nodes.length; i++) {
        const a = nodes[i];
        for (let j = i + 1; j < nodes.length; j++) {
          const b = nodes[j];
          const x = a.w + b.w + 6 - Math.abs(a.x - b.x);
          const y = a.h + b.h + 4 - Math.abs(a.y - b.y);
          if (x <= 0 || y <= 0) continue;
          const axis = x < y * 1.5 ? "x" : "y";
          const shift = Math.min(x, y) * 0.5 * (a[axis] < b[axis] ? -1 : 1);
          const share = a.word === b.word ? 0.5 : a.word ? 0.1 : 0.9;
          a[axis] += shift * share; b[axis] -= shift * (1 - share);
        }
        a.x = clamp(a.x, area.left + a.w, area.right - a.w);
        a.y = clamp(a.y, area.top + a.h, area.bottom - a.h);
      }
    }
  }

  function prepare(data, width, height) {
    const key = JSON.stringify([data.nodes.map((node) => [node.id, node.name, node.degree]), data.edges, Math.round(width / 40), Math.round(height / 40)]);
    if (scene.key === key) return;
    const amounts = new Map();
    for (const node of data.nodes) amounts.set(node.type, (amounts.get(node.type) || 0) + 1);
    const types = [...amounts].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0])).map(([type]) => type);
    const nodes = data.nodes.map((node) => ({ ...node, tone: Math.min(5, types.indexOf(node.type)), phase: node.id * 2.4 % 6.283, glow: 0, ox: 0, oy: 0, links: [] }));
    const at = new Map(nodes.map((node) => [node.id, node]));
    const links = data.edges.map(([a, b], index) => ({ a: at.get(a), b: at.get(b), bend: (index % 2 ? 1 : -1) * (0.08 + index % 5 * 0.02) }));
    for (const link of links) { link.a.links.push(link); link.b.links.push(link); }
    settle(nodes, links);
    fit(nodes, width, height);
    Object.assign(scene, { key, nodes, links, sparks: [], view: { x: 0, y: 0, k: 1 }, next: 0 });
  }

  return function draw(data, chosen, open) {
    if (playing === null) playing = !still.matches && localStorage.getItem("agam-graph") !== "paused";
    const canvas = h("canvas", { "aria-hidden": "true" });
    const layer = h("div", { class: "words" });
    const stage = h("div", { class: "stage-view", role: "group", "aria-label": "Memory graph" }, canvas, layer);
    const pen = canvas.getContext("2d");
    let width = 0, height = 0, pick = null, over = null, drag = null, moved = false, last = 0, queued = 0, aim = null;
    let words = new Map();

    const place = (node) => {
      const { x, y, k } = scene.view;
      return [(node.x + node.ox + Math.sin(scene.clock * 0.5 + node.phase) * (node.word ? 5 : 3) - x) * k,
        (node.y + node.oy + Math.cos(scene.clock * 0.4 + node.phase * 1.7) * (node.word ? 4 : 3) - y) * k];
    };
    const beside = (node, focus) => node === focus || node.links.some((link) => link.a === focus || link.b === focus);

    // Stop a curve at the edge of a word, not under it.
    function trim(node, x, y, toX, toY) {
      const dx = toX - x, dy = toY - y;
      const far = Math.min(Math.abs((node.word ? node.w : node.r + 1) / (dx || 0.01)), Math.abs((node.word ? node.h + 2 : node.r + 1) / (dy || 0.01)), 0.45);
      return [x + dx * far, y + dy * far];
    }

    function curve(link) {
      const [ax, ay] = link.a.at, [bx, by] = link.b.at;
      const cx = (ax + bx) / 2 - (by - ay) * link.bend, cy = (ay + by) / 2 + (bx - ax) * link.bend;
      const [x1, y1] = trim(link.a, ax, ay, cx, cy), [x2, y2] = trim(link.b, bx, by, cx, cy);
      return [x1, y1, cx, cy, x2, y2];
    }

    function shine(tone, x, y, across, down, strength) {
      pen.globalAlpha = strength;
      pen.drawImage(glows[tone], x - across, y - down, across * 2, down * 2);
    }

    function send(node, depth, from) {
      const choices = node.links.filter((link) => link !== from);
      for (let sent = 0; choices.length && sent < (depth ? 1 + (Math.random() < 0.35) : 3) && scene.sparks.length < 24; sent++) {
        const [link] = choices.splice(Math.floor(Math.random() * choices.length), 1);
        scene.sparks.push({ link, forward: link.a === node, t: 0, depth });
      }
    }

    function advance(seconds) {
      scene.clock += seconds;
      if (scene.clock > scene.next) {
        const starts = scene.nodes.filter((node) => node.word && node.links.length);
        const start = pick || starts[Math.floor(Math.random() * starts.length)];
        if (start) send(start, pick ? 2 : 0);
        scene.next = scene.clock + 0.7 + Math.random() * 0.8;
      }
      const arrived = [];
      for (const spark of scene.sparks) {
        const [x1, y1, , , x2, y2] = curve(spark.link);
        spark.t += seconds * clamp(170 / (Math.hypot(x2 - x1, y2 - y1) || 1), 0.45, 2.2);
        if (spark.t >= 1) arrived.push(spark);
      }
      scene.sparks = scene.sparks.filter((spark) => spark.t < 1);
      for (const { link, forward, depth } of arrived) {
        const node = forward ? link.b : link.a;
        node.glow = 1;
        if (depth < 3 && Math.random() < 0.75) send(node, depth + 1, link);
      }
      for (const node of scene.nodes) node.glow = node.glow > 0.01 ? node.glow * Math.exp(-seconds * 1.3) : 0;
    }

    function paint() {
      const ratio = Math.min(2, devicePixelRatio || 1);
      pen.setTransform(ratio, 0, 0, ratio, 0, 0);
      pen.clearRect(0, 0, width, height);
      for (const node of scene.nodes) node.at = place(node);
      const focus = over || pick;
      const lit = (node) => !focus || beside(node, focus);
      pen.lineWidth = 1;
      for (const link of scene.links) {
        const [x1, y1, cx, cy, x2, y2] = curve(link);
        const near = focus && (link.a === focus || link.b === focus);
        pen.globalAlpha = near ? 0.85 : focus ? 0.08 : 0.3;
        pen.strokeStyle = TONES[(link.a.degree > link.b.degree ? link.a : link.b).tone];
        pen.beginPath();
        pen.moveTo(x1, y1);
        pen.quadraticCurveTo(cx, cy, x2, y2);
        pen.stroke();
      }
      pen.globalCompositeOperation = "lighter";
      for (const node of scene.nodes) {
        const glow = Math.max(node.glow, node === focus ? 0.8 : 0);
        if (glow > 0.02) shine(node.tone, ...node.at, node.word ? node.w * 1.5 : 22, node.word ? node.h * 3 : 22, glow * 0.42);
      }
      for (const { link, forward, t } of scene.sparks) {
        const [x1, y1, cx, cy, x2, y2] = curve(link);
        const tone = (forward ? link.a : link.b).tone;
        for (let tail = 0; tail < 7; tail++) {
          const part = t - tail * 0.022;
          if (part < 0) break;
          const u = forward ? part : 1 - part;
          const x = (1 - u) ** 2 * x1 + 2 * u * (1 - u) * cx + u * u * x2;
          const y = (1 - u) ** 2 * y1 + 2 * u * (1 - u) * cy + u * u * y2;
          shine(tone, x, y, 11 - tail * 1.3, 11 - tail * 1.3, 1 - tail * 0.14);
        }
      }
      pen.globalCompositeOperation = "source-over";
      pen.font = "500 13px Anek, sans-serif";
      pen.textAlign = "center";
      const boxes = [];
      for (const node of scene.nodes) {
        if (node.word) continue;
        const [x, y] = node.at;
        if (x < -20 || y < -20 || x > width + 20 || y > height + 20) continue;
        const bright = lit(node);
        pen.globalAlpha = bright ? 0.75 + node.glow * 0.25 : 0.2;
        pen.fillStyle = TONES[node.tone];
        pen.beginPath();
        pen.arc(x, y, node.r * Math.min(1.6, Math.sqrt(scene.view.k)) + node.glow * 1.5, 0, 7);
        pen.fill();
        if (!(node === focus || (bright && (focus || scene.view.k > 1.7)))) continue;
        const half = node.name.length * 3.3;
        if (node !== focus && boxes.some(([bx, by, bh]) => Math.abs(bx - x) < bh + half && Math.abs(by - y) < 15)) continue;
        boxes.push([x, y, half]);
        pen.globalAlpha = 0.95;
        pen.fillText(short(node.name), x, y + 18);
      }
      pen.globalAlpha = 1;
      for (const [node, word] of words) {
        word.style.transform = `translate(${node.at[0].toFixed(1)}px, ${node.at[1].toFixed(1)}px) translate(-50%, -50%)`;
        word.style.opacity = lit(node) ? (node === focus ? 1 : 0.86 + node.glow * 0.14) : 0.2;
      }
    }

    function frame(now) {
      queued = 0;
      if (!stage.isConnected) { watcher.disconnect(); return; }
      const due = now - last >= FRAME - 2;
      if (due) {
        const seconds = Math.min(0.1, (now - last) / 1000);
        last = now;
        if (aim !== null) {
          scene.view.x += (aim - scene.view.x) * (playing ? 0.16 : 1);
          if (Math.abs(aim - scene.view.x) < 0.5) aim = null;
        }
        let returning = false;
        for (const node of scene.nodes) {
          if (node === (drag && drag.node) || (!node.ox && !node.oy)) continue;
          const keep = playing ? Math.exp(-seconds * 5) : 0;
          node.ox = Math.abs(node.ox) < 0.3 ? 0 : node.ox * keep;
          node.oy = Math.abs(node.oy) < 0.3 ? 0 : node.oy * keep;
          returning = true;
        }
        for (const node of scene.nodes) node.at = place(node);
        if (playing) advance(seconds);
        paint();
        if (!playing && !returning && aim === null) return;
      }
      wake();
    }
    // The browser stops animation frames in a hidden tab, so nothing runs there.
    function wake() { if (!queued) queued = requestAnimationFrame(frame); }

    function build() {
      prepare(data, width, height);
      pick = scene.nodes.find((node) => String(node.id) === chosen) || null;
      words = new Map(scene.nodes.filter((node) => node.word).map((node) => {
        const word = h("a", { href: `/graph?item=${node.id}`, id: `node-${node.id}`, class: `word t${node.tone}`, draggable: "false", "aria-current": node === pick ? "true" : null, "aria-label": `${node.name}, ${node.type}, ${node.degree} ${node.degree === 1 ? "connection" : "connections"}` }, short(node.name));
        word.style.fontSize = `${node.size}px`;
        const enter = () => { if (!drag && over !== node) { over = node; if (playing) send(node, 2); wake(); } };
        const leave = () => { if (over === node) { over = null; wake(); } };
        word.addEventListener("pointerenter", enter);
        word.addEventListener("pointerleave", leave);
        word.addEventListener("focus", enter);
        word.addEventListener("blur", leave);
        return [node, word];
      }));
      layer.replaceChildren(...words.values());
      if (pick && width > 900) {
        const x = (pick.x - scene.view.x) * scene.view.k;
        const edge = width - 420 - pick.w;
        if (x > edge) aim = scene.view.x + (x - edge) / scene.view.k;
      }
      wake();
    }

    const watcher = new ResizeObserver(async () => {
      await document.fonts.load("600 20px Anek").catch(() => {});
      const area = stage.getBoundingClientRect();
      if (!area.width || (area.width === width && area.height === height)) return;
      width = area.width; height = area.height;
      const ratio = Math.min(2, devicePixelRatio || 1);
      canvas.width = width * ratio; canvas.height = height * ratio;
      build();
    });
    watcher.observe(stage);

    function zoom(factor, x, y) {
      const { view } = scene;
      if (x === undefined) [x, y] = pick && pick.at ? pick.at : [width / 2, height / 2];
      const k = clamp(view.k * factor, 0.6, 6);
      view.x += x / view.k - x / k; view.y += y / view.k - y / k;
      view.k = k;
      aim = null;
      wake();
    }

    const local = (event) => { const area = stage.getBoundingClientRect(); return [event.clientX - area.left, event.clientY - area.top]; };
    const dotAt = ([x, y]) => scene.nodes && scene.nodes.find((node) => !node.word && node.at && Math.hypot(node.at[0] - x, node.at[1] - y) < 11);
    stage.addEventListener("pointerdown", (event) => {
      moved = false;
      if (event.button || !scene.nodes) return;
      const word = event.target.closest(".word");
      drag = { x: event.clientX, y: event.clientY, node: word ? [...words].find(([, item]) => item === word)[0] : null };
    });
    stage.addEventListener("pointermove", (event) => {
      if (drag && !event.buttons) drag = null;
      if (!drag) {
        if (event.target.closest(".word")) return;
        const dot = dotAt(local(event)) || null;
        stage.classList.toggle("on-dot", Boolean(dot));
        if (dot !== over) { over = dot; if (dot && playing) send(dot, 2); wake(); }
        return;
      }
      const x = event.clientX - drag.x, y = event.clientY - drag.y;
      if (!moved && Math.hypot(x, y) < 5) return;
      if (!moved) stage.setPointerCapture(event.pointerId);
      moved = true;
      aim = null;
      drag.x = event.clientX; drag.y = event.clientY;
      if (drag.node) { drag.node.ox += x / scene.view.k; drag.node.oy += y / scene.view.k; }
      else { scene.view.x -= x / scene.view.k; scene.view.y -= y / scene.view.k; }
      wake();
    });
    for (const name of ["pointerup", "pointercancel"]) stage.addEventListener(name, () => { drag = null; wake(); });
    stage.addEventListener("pointerleave", () => { if (over && !drag) { over = null; wake(); } });
    // A drag ends in a click event, which must not open the word under it.
    stage.addEventListener("click", (event) => {
      if (moved) { event.preventDefault(); event.stopPropagation(); moved = false; return; }
      if (event.target.closest(".word")) return;
      const dot = dotAt(local(event));
      if (dot) open(dot.id);
      else if (pick) open(null);
    }, true);
    // A plain wheel scrolls the page. Pinch and Ctrl or Command + wheel zoom.
    stage.addEventListener("wheel", (event) => {
      if (!event.ctrlKey && !event.metaKey) return;
      event.preventDefault();
      zoom(Math.exp(event.deltaY * -0.006), ...local(event));
    }, { passive: false });

    const button = (label, text, act) => h("button", { type: "button", "aria-label": label, onclick: act }, text);
    const motion = h("button", { type: "button", onclick: () => {
      playing = !playing;
      localStorage.setItem("agam-graph", playing ? "playing" : "paused");
      motion.textContent = playing ? "Pause" : "Play";
      wake();
    } }, playing ? "Pause" : "Play");
    const amounts = new Map();
    for (const node of data.nodes) amounts.set(node.type, (amounts.get(node.type) || 0) + 1);
    const types = [...amounts].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0])).map(([type]) => type);
    const legend = h("ul", { class: "key", "aria-label": "Colors" },
      [...types.slice(0, 5), ...(types.length > 5 ? ["other types"] : [])].map((type, index) => h("li", { class: `t${index}` }, h("span", {}, type))));
    return [stage, h("div", { class: "stage-foot" }, legend, h("div", { class: "zoom" },
      button("Zoom in", "+", () => zoom(1.4)), button("Zoom out", "\u2212", () => zoom(1 / 1.4)),
      button("Show the whole graph", "Fit", () => { Object.assign(scene.view, { x: 0, y: 0, k: 1 }); aim = null; wake(); }), motion))];
  };
})();
