"use strict";

const main = document.getElementById("main");
const STORE = "agam-token";
let shown = "";
let visit = 0;

// Memory text comes from transcripts, so it only ever becomes text nodes.
function h(tag, attributes, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attributes || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
    else node.setAttribute(name, value === true ? "" : value);
  }
  node.append(...children.flat(Infinity).filter((child) => child !== null && child !== undefined && child !== false));
  return node;
}

const count = (number, one, many = one + "s") => `${number.toLocaleString()} ${number === 1 ? one : many}`;

function when(seconds) {
  if (!seconds) return null;
  const date = new Date(seconds * 1000);
  const minutes = Math.round((Date.now() - date) / 60000);
  let text;
  if (minutes < 1) text = "just now";
  else if (minutes < 60) text = `${minutes} min ago`;
  else if (minutes < 1440) text = `${Math.round(minutes / 60)} h ago`;
  else text = date.toLocaleDateString(undefined, { day: "numeric", month: "short", year: date.getFullYear() === new Date().getFullYear() ? undefined : "numeric" });
  return h("time", { datetime: date.toISOString(), title: date.toLocaleString() }, text);
}

function command(text) {
  const button = h("button", { type: "button", "aria-label": `Copy ${text}`, onclick: async () => {
    try {
      await navigator.clipboard.writeText(text);
      button.textContent = "Copied";
    } catch {
      button.textContent = "Copy failed";
    }
    setTimeout(() => { button.textContent = "Copy"; }, 2000);
  } }, "Copy");
  return h("div", { class: "command" }, h("code", {}, text), button);
}

const section = (title, ...children) => h("section", {}, h("h2", {}, title), children);
const rows = (items) => h("ul", { class: "rows" }, items.map((item) => h("li", {}, item)));
const line = (left, right) => h("div", { class: "line" }, left, right && h("span", {}, right));

class Failure extends Error {}

async function get(name, parameters = {}) {
  const query = new URLSearchParams(Object.entries(parameters).filter(([, value]) => value));
  let reply;
  try {
    reply = await fetch(`/api/${name}?${query}`, { headers: { Authorization: `Bearer ${localStorage.getItem(STORE) || ""}` } });
  } catch {
    throw new Failure("offline");
  }
  const body = await reply.json().catch(() => null);
  if (!reply.ok) throw new Failure((body && body.error) || "not_found");
  return body;
}

// -- pages ------------------------------------------------------------------

function headline(data) {
  const { memory, sync, agents } = data.health;
  const needs = [];
  if (memory.state !== "ok") needs.push([memory.state === "graph_missing" ? "Agam has no memory file yet" : "Agam cannot read its memory file", "/health"]);
  if (sync.running === false) needs.push(["Background sync is not running", "/health"]);
  if (sync.blocked) needs.push(["Background sync cannot find an agent command", "/health"]);
  if (!agents.some((agent) => agent.connected)) needs.push(["No agent is connected", "/health"]);
  if (data.failed) needs.push([`${count(data.failed, "session")} could not be saved`, "/sessions"]);
  if (data.reviews) needs.push([`${count(data.reviews, "memory", "memories")} ${data.reviews === 1 ? "needs" : "need"} a vault`, "/vaults"]);
  if (data.reviews === null) needs.push(["Agam cannot read the vault reviews", "/vaults"]);
  return needs;
}

function evaluationSummary(items) {
  if (!items?.length) return null;
  const labels = { handoff: "Cross-agent handoff", preference: "Preference correction", budget: "Budget-limited recall" };
  const value = (n) => n == null ? "—" : n.toLocaleString();
  return section("Synthetic task evaluations",
    h("p", { class: "soft" }, "Without memory → with memory. Totals cover matched pairs. A dash means unmeasured. Scripted fixtures check behavior and cannot establish model gains."),
    items.map((item) => {
      const compare = (key) => value(item["baseline_" + key]) + " → " + value(item["memory_" + key]);
      const completed = (arm) => item.pairs
        ? item[arm + "_passed"] + "/" + item.pairs + " (" + Math.round(item[arm + "_rate"] * 100) + "%)" : "—";
      const mode = item.origin === "model" ? "Local model" : "Scripted fixture";
      return h("section", {},
        h("h3", {}, labels[item.scenario] + " · " + mode),
        h("div", { class: "columns" },
          rows([
            line("Completed", completed("baseline") + " → " + completed("memory")),
            line("Stale claims", compare("stale_claims")),
            line("Clarification requests", compare("clarifications")),
          ]),
          rows([
            line("Tokens", compare("tokens")),
            line("Response time (ms)", compare("elapsed_ms")),
            line("Wins / regressions", item.wins + " / " + item.regressions),
          ])),
        item.scenario === "budget" && item.memory_wide_injections != null
          ? h("p", { class: "soft" }, "Separate 1,400-byte control · unrelated fact injected in " +
              item.memory_wide_injections + " of " + item.pairs + " replays.") : null);
    }));
}

function trialSummary(trials) {
  if (!trials) return null;
  if (trials.status !== "ok") return section("Memory trials", h("p", { class: "soft" }, "Trial data is unavailable."));
  if (trials.evaluations?.length && !trials.runs && !trials.baseline_runs && !trials.outdated) return null;
  const delta = (number, pairs, unit) => pairs
    ? `${number.toLocaleString(undefined, { signDisplay: "exceptZero" })} ${unit} across ${count(pairs, "pair")}`
    : "No paired measurements";
  const passed = trials.known_pairs
    ? `${trials.memory_passed} with memory vs ${trials.baseline_passed} without, out of ${count(trials.known_pairs, "pair")}`
    : "No pairs with both results";
  return section("Memory trials",
    h("p", { class: "soft" }, `${count(trials.pairs, "matched task")} · ${count(trials.unpaired, "unpaired run")} · ${count(trials.pairs - trials.known_pairs, "pair")} awaiting results`),
    h("div", { class: "columns" },
      rows([
        line("Passed", passed),
        line("Outcomes", `${count(trials.wins, "win")} · ${count(trials.regressions, "regression")}`),
        line("Token change", delta(trials.token_delta, trials.token_pairs, "tokens")),
        line("Time change", delta(trials.elapsed_ms_delta, trials.time_pairs, "ms")),
      ]),
      rows([
        line("Successful handoffs", trials.handoffs.toLocaleString()),
        line("Retries avoided", trials.avoided_retries.toLocaleString()),
        line("Repeated explanations avoided", trials.avoided_repeats.toLocaleString()),
        line("Outdated feedback", count(trials.outdated, "rating")),
      ])),
    h("p", { class: "soft" }, `Negative changes mean fewer tokens or less time with memory. Each total uses only pairs measured in both runs. Handoffs and avoided work were reported across ${count(trials.runs, "memory run")}. Ratings cover this reader and project.`));
}

async function homePage() {
  const data = await get("home");
  const needs = headline(data);
  const { memory, sync } = data.health;
  const waiting = data.waiting ? `${count(data.waiting, "session")} waiting to be saved.` : "Every finished session is saved.";
  return [
    h("h1", {}, needs.length ? `${count(needs.length, "thing needs", "things need")} your attention` : "Memory is up to date"),
    h("p", { class: "lede" },
      memory.count === null ? null : `${count(memory.count, "memory", "memories")}. `,
      needs.length && !data.waiting ? null : waiting + " ",
      sync.last_run ? ["Last sync ", when(sync.last_run), "."] : null),
    needs.length ? h("section", {}, rows(needs.map(([text, href]) => h("a", { href }, text)))) : null,
    evaluationSummary(data.effectiveness?.evaluations),
    trialSummary(data.effectiveness),
    h("div", { class: "columns" },
      section("Recently learned", data.recent.length
        ? rows(data.recent.map((item) => [line(h("a", { href: `/memory?item=${item.id}` }, item.name), when(item.updated)), item.description ? h("p", { class: "clip" }, item.description) : null]))
        : h("p", { class: "soft" }, "Nothing yet. Agam learns when an agent session ends.")),
      section("Recent work", data.log.length
        ? rows(data.log.map((entry) => [line(h("h3", {}, entry.project), day(entry.day)), h("p", { class: "clip" }, plain(entry.text))]))
        : h("p", { class: "soft" }, "No work is logged yet."))),
  ];
}

const plain = (text) => text.replace(/[*`#]+/g, "").replace(/^\s*[-+]\s+/gm, "").replace(/\s+/g, " ").trim();

function day(text) {
  const date = new Date(`${text}T12:00:00`);
  return h("time", { datetime: text }, date.toLocaleDateString(undefined, { weekday: "short", day: "numeric", month: "short" }));
}

// Opening a memory must not fold a list that "Show more" made longer.
let loaded = { key: "", count: 0 };

const chosenItem = (id) => get("memory/item", { id }).catch((error) => {
  if (error.message === "not_found") return null;
  throw error;
});

async function memoryPage(parameters, number) {
  const filters = { q: parameters.get("q") || "", type: parameters.get("type") || "" };
  const chosen = parameters.get("item");
  const key = JSON.stringify(filters);
  const [data, item] = await Promise.all([
    get("memory", { ...filters, limit: loaded.key === key ? loaded.count : "" }),
    chosen ? chosenItem(chosen) : undefined,
  ]);
  const link = (id) => "/memory?" + new URLSearchParams(Object.entries({ ...filters, item: id }).filter(([, value]) => value));
  const search = (delay) => {
    clearTimeout(search.timer);
    search.timer = setTimeout(() => {
      if (number !== visit) return;
      const next = new URLSearchParams(Object.entries({ q: input.value.trim(), type: select.value }).filter(([, value]) => value));
      go(`/memory${next.size ? "?" + next : ""}`, { replace: true, keep: true });
    }, delay);
  };
  const input = h("input", { id: "search", type: "search", placeholder: "Search names and descriptions", "aria-label": "Search memory", value: filters.q, autocomplete: "off", oninput: () => search(200) });
  const select = h("select", { id: "type", "aria-label": "Type", onchange: () => search(0) },
    h("option", { value: "" }, "All types"),
    data.types.map((type) => h("option", { value: type.name, selected: type.name === filters.type }, `${type.name} (${type.count})`)));
  const result = (entry) => h("li", {}, h("a", { href: link(entry.id), "aria-current": String(entry.id) === chosen ? "true" : null },
    line(h("h3", {}, entry.name), entry.retired ? "Retired" : entry.type),
    entry.description ? h("p", { class: "clip" }, entry.description) : null));
  const list = h("ul", { class: "results" }, data.items.map(result));
  const more = h("button", { type: "button", class: "more", onclick: async () => {
    more.disabled = true;
    try {
      const next = await get("memory", { ...filters, offset: list.children.length });
      list.append(...next.items.map(result));
      loaded = { key, count: list.children.length };
      more.hidden = !next.items.length || list.children.length >= next.total;
    } catch (error) {
      if (number === visit) main.replaceChildren(...problem(error.message));
    }
    more.disabled = false;
  } }, "Show more");
  more.hidden = data.items.length >= data.total;
  const filtered = filters.q || filters.type;
  return [
    h("h1", {}, "Memory"),
    h("div", { class: "filters" }, input, select),
    h("div", { class: "split" },
      h("div", {},
        h("p", { class: "soft", role: "status" }, data.total ? count(data.total, filtered ? "match" : "memory", filtered ? "matches" : "memories") : filtered ? "Nothing matches. Try fewer words or another type." : "Nothing yet. Agam learns when an agent session ends."),
        list, more),
      item === undefined ? null : detail(item)),
  ];
}

async function graphPage(parameters) {
  const chosen = parameters.get("item");
  const [data, item] = await Promise.all([get("graph", { item: chosen }), chosen ? chosenItem(chosen) : undefined]);
  if (!data.nodes.length) return [h("h1", {}, "Graph"), h("p", { class: "lede" }, "No memories are connected yet. Connections appear as agents learn how things relate.")];
  return [h("div", { class: "stage" },
    h("h1", {}, "Graph"),
    h("p", { class: "lede" }, data.total > data.nodes.length ? `The ${data.nodes.length} most connected of ${data.total.toLocaleString()} connected memories` : count(data.total, "connected memory", "connected memories")),
    drawGraph(data, chosen, (id) => go(id === null ? "/graph" : `/graph?item=${id}`)),
    item === undefined ? null : detail(item, "/graph"))];
}

function detail(item, base = "/memory") {
  if (item === null) return h("article", { class: "detail" }, h("h2", {}, "This memory no longer exists"));
  const facts = [["Type", item.type], ["Learned from", item.agent], ["Added", when(item.created)], ["Changed", when(item.updated)], ...item.properties.map((entry) => [entry.key.replace(/[-_]/g, " "), entry.value])];
  return h("article", { class: "detail", "aria-label": item.name },
    base === "/graph" ? h("a", { class: "close", href: "/graph" }, "Close") : null,
    h("h2", {}, item.name),
    item.retired ? h("p", { class: "warn" }, "Retired. Agents no longer receive this.") : null,
    item.description ? h("p", { class: "prose" }, item.description) : null,
    h("dl", {}, facts.filter(([, value]) => value).flatMap(([name, value]) => [h("dt", {}, name), h("dd", {}, value)])),
    item.links.length ? [h("h3", {}, "Connections"), h("ul", {}, item.links.map((link) => {
      const other = h("a", { href: `${base}?item=${link.id}` }, link.name);
      const relation = ` ${link.relation.replace(/[-_]/g, " ")} `;
      return h("li", {}, link.outgoing ? ["This", relation, other] : [other, relation, "this"]);
    })), h("p", { class: "more" }, base === "/graph" ? h("a", { href: `/memory?item=${item.id}` }, "Open in Memory") : h("a", { href: `/graph?item=${item.id}` }, "Show in graph"))] : null);
}

async function sessionsPage() {
  const data = await get("sessions");
  const entry = (item) => [
    line(h("h3", {}, item.folder ? item.folder.split("/").filter(Boolean).pop() || item.folder : item.id), when(item.at)),
    h("p", { class: "soft" }, item.agent ? `${item.agent}, ` : null, h("code", {}, item.id)),
  ];
  const days = new Map();
  for (const item of data.log) days.set(item.day, [...(days.get(item.day) || []), item]);
  return [
    h("h1", {}, "Sessions"),
    data.failed.length ? section(`${count(data.failed.length, "session")} could not be saved`,
      h("p", { class: "soft" }, "The log shows why each one failed:"), command("grep dead-letter ~/.agam/logs/watchdog.log"), rows(data.failed.map(entry))) : null,
    data.waiting.length ? section(`${count(data.waiting.length, "session")} waiting to be saved`, rows(data.waiting.map(entry))) : null,
    days.size ? [...days].map(([name, items]) => section("", rows(items.map((item) => [line(h("h3", {}, item.project), item.time), h("p", { class: "prose" }, item.text.replace(/\*\*/g, "").replace(/^(\s*)[-*] /gm, "$1\u2022 "))])))).map((node, index) => {
      node.querySelector("h2").append(day([...days.keys()][index]));
      return node;
    }) : h("p", { class: "lede" }, "No work is logged yet. Entries appear after an agent session ends."),
  ];
}

async function vaultsPage() {
  const data = await get("vaults");
  if (!data.vaults.length) {
    return [h("h1", {}, "Vaults"), h("p", { class: "lede" }, "Vaults limit which memories Codex can read. You have none yet."), command('uv run agam vault setup --guidance-name "How I Build" --solutions-name "Things That Worked"')];
  }
  return [
    h("h1", {}, "Vaults"),
    h("p", { class: "lede" }, data.published ? "Vaults limit what Codex can read. Claude Code and Cursor read all of memory." : "No vault is published yet, so Codex cannot read any memory. Claude Code and Cursor read all of it."),
    h("section", { class: "scroll" }, h("table", {},
      h("thead", {}, h("tr", {}, h("th", { scope: "col" }, "Vault"), h("th", { scope: "col", class: "number" }, "Memories"), h("th", { scope: "col" }, "Codex"))),
      h("tbody", {}, data.vaults.map((vault) => h("tr", {},
        h("th", { scope: "row" }, vault.name, vault.archived ? h("span", { class: "soft" }, " (archived)") : null),
        h("td", { class: "number" }, vault.entities === null ? "" : vault.entities.toLocaleString()),
        h("td", { class: vault.readable ? null : "soft" }, vault.readable ? "Can read" : "No access")))))),
    data.reviews_readable ? null : section("Reviews", h("p", { class: "bad" }, "Agam cannot read the review file. Run this to find the cause:"), command("uv run agam doctor")),
    data.reviews.length ? section(`${count(data.reviews.length, "memory", "memories")} ${data.reviews.length === 1 ? "needs" : "need"} a vault`,
      h("p", { class: "soft" }, "Choose a vault for each one in the terminal, under Reviews:"), command("uv run agam tui"), h("br"),
      rows(data.reviews.map((item) => line(h("code", {}, item.id), item.failed ? "Sorting failed" : item.reason)))) : null,
  ];
}

async function healthPage() {
  const { memory, sync, agents } = await get("health");
  const good = memory.state === "ok" && sync.running !== false && !sync.blocked && agents.some((agent) => agent.connected);
  const check = (name, state, tone, extra) => [line(h("h3", {}, name), h("span", { class: tone }, state)), extra];
  return [
    h("h1", {}, good ? "Agam is working" : "Agam needs a fix"),
    section("Memory", rows([check("File", memory.state === "ok" ? count(memory.count, "memory", "memories") : memory.state === "graph_missing" ? "Missing" : "Cannot be read", memory.state === "ok" ? null : "bad",
      [h("code", { class: "soft" }, memory.path), memory.state === "ok" ? null : command(memory.state === "graph_missing" ? "uv run agam init" : "uv run agam doctor")]),
      check("Background sync", sync.blocked ? "Cannot find an agent command" : sync.running === null ? "Unknown" : sync.running ? "Running" : "Not running", sync.blocked || sync.running === false ? "bad" : null, sync.running === false && sync.fix ? command(sync.fix) : sync.blocked ? command("uv run agam doctor") : null),
      check("Last sync", when(sync.last_run) || "Never")])),
    section("Agents", rows(agents.map((agent) => check(agent.name, agent.connected ? "Connected" : "Not connected", null, agent.connected ? null : command(agent.fix))))),
  ];
}

const pages = { "/": ["Home", homePage], "/memory": ["Memory", memoryPage], "/graph": ["Graph", graphPage], "/sessions": ["Sessions", sessionsPage], "/vaults": ["Vaults", vaultsPage], "/health": ["Health", healthPage] };

function problem(code) {
  const retry = h("button", { type: "button", class: "more", onclick: () => render() }, "Try again");
  if (code === "locked") return signIn();
  if (code === "offline") return [h("h1", {}, "Agam is not running"), h("p", { class: "lede" }, "The page cannot reach Agam on this computer. Run this in your Agam folder to find the cause."), command("uv run agam doctor"), retry];
  if (code === "graph_missing") return [h("h1", {}, "Agam has no memory file yet"), h("p", { class: "lede" }, "Run the installer to create it."), command("uv run agam init"), retry];
  return [h("h1", {}, "Agam cannot read this data"), h("p", { class: "lede" }, "Run this in your Agam folder to find the cause."), command("uv run agam doctor"), retry];
}

// -- navigation -------------------------------------------------------------

async function render({ keep = false, refresh = false } = {}) {
  const number = refresh ? visit : ++visit;
  const [title, page] = pages[location.pathname] || pages["/"];
  document.title = title === "Home" ? "Agam" : `${title} - Agam`;
  for (const link of document.querySelectorAll("nav a")) {
    if (link.getAttribute("href") === location.pathname) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  let nodes;
  try {
    nodes = await page(new URLSearchParams(location.search), number);
  } catch (error) {
    nodes = problem(error instanceof Failure ? error.message : "read_failed");
  }
  if (number !== visit) return;
  const next = h("div", {}, nodes);
  if (refresh && next.innerHTML === shown) return;
  shown = next.innerHTML;
  const active = keep && document.activeElement && document.activeElement.id;
  const typed = active === "search" ? document.activeElement : null;
  main.replaceChildren(...next.childNodes);
  if (!active) return;
  const target = document.getElementById(active);
  if (!target) return;
  if (typed) target.value = typed.value;
  target.focus({ preventScroll: true });
  // Text typed while the results loaded still needs its own search.
  if (typed && typed.value.trim() !== (new URLSearchParams(location.search).get("q") || "")) target.dispatchEvent(new Event("input"));
  if (typed) target.setSelectionRange(typed.selectionStart ?? typed.value.length, typed.selectionEnd ?? typed.value.length);
}

async function go(href, { replace = false, keep = false } = {}) {
  const moved = new URL(href, location.href).pathname !== location.pathname;
  history[replace ? "replaceState" : "pushState"](null, "", href);
  await render({ keep });
  if (moved) {
    scrollTo(0, 0);
    main.focus({ preventScroll: true });
  }
}

document.addEventListener("click", (event) => {
  const link = event.target.closest("a[href^='/']");
  if (!link || event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  go(link.getAttribute("href"));
});
addEventListener("popstate", () => render());

// Memory and Graph keep their place while you read; the status pages stay current.
const refresh = () => { if (!document.hidden && !["/memory", "/graph"].includes(location.pathname) && (document.activeElement === main || !main.contains(document.activeElement))) render({ refresh: true }); };
setInterval(refresh, 30000);
document.addEventListener("visibilitychange", refresh);

function signIn() {
  const input = h("input", {
    type: "password", id: "code", autocomplete: "one-time-code", required: true,
    autocapitalize: "none", spellcheck: "false"
  });
  const submit = h("button", { type: "submit" }, "Sign in");
  const status = h("p", { role: "alert", class: "bad" });
  async function redeem(event) {
    event.preventDefault();
    const code = input.value.trim();
    input.value = "";
    submit.disabled = true;
    try {
      const reply = await fetch("/api/session", { headers: { "X-Agam-Ticket": code } });
      if (!reply.ok) {
        status.textContent = "Invalid or expired code. Run agam ui again for a new code.";
        input.focus();
        return;
      }
      localStorage.setItem(STORE, (await reply.json()).token);
      await render();
    } catch {
      status.textContent = "Sign-in failed. Check that Agam is running and browser storage is enabled.";
    } finally {
      submit.disabled = false;
    }
  }
  return [
    h("h1", {}, "Sign in to Agam"),
    h("p", { class: "lede" }, "Run this in your terminal. Paste the code here within two minutes."),
    command("uv run agam ui"),
    h("form", { onsubmit: redeem }, h("label", { for: "code" }, "One-use code "), input, " ", submit, status)
  ];
}

render();
