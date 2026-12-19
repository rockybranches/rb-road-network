"use strict";

// The map layers, legend, pin, PNG export, colours and stat tiles come from
// rb-viz (vendor/rb-viz.js, loaded before this script as the global RBViz).
// To update it: worker/scripts/sync-rb-viz.sh.
const { addBasemaps, bandedArea, buttonControl, labeledPin, downloadMapPng, statTiles } = RBViz;
const { BAND_COLORS, TOKENS, esc, fixed: fmt, slug } = RBViz;

const $ = (selector) => document.querySelector(selector);

// Shown in the Rocky Branches platform's service window, a link to another
// site opens a tab of its own: the window doesn't let a framed page send the
// platform somewhere else, and most sites (sign-in among them) refuse to be
// shown in a frame.
if (window.top !== window) {
  document.addEventListener(
    "click",
    (event) => {
      const link = event.target instanceof Element ? event.target.closest("a[href]") : null;
      if (!link || link.target || new URL(link.href, location.href).origin === location.origin) return;
      link.target = "_blank";
      link.rel = "noopener";
    },
    true,
  );
}
const when = (iso) =>
  new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });

// Build an element. Text always goes in as text nodes, never as HTML, so
// names typed by users or read from a CSV cannot inject markup.
function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
}

// Saved analyses and batches are kept in a workspace that is private to
// this browser. The Worker makes one, and sets its cookie, when the page
// asks for its workspace, which it does before the first request that
// needs one. That request is sent alone, so that two requests starting
// together cannot each be given a workspace.
//
// The cookie is shared by every tab, so the same holds between tabs: two
// opened together would each be given a workspace, and the later answer
// would replace the cookie that the other tab had already saved work
// under. The request is therefore made under a lock that all tabs of this
// site share; the second tab waits, then finds the first one's cookie.
// Switching workspace takes the same lock, and the Worker sets the cookie
// for nothing else, so answers that set it always arrive one at a time.
let workspaceReady = null;
const WORKSPACE_LOCK = "rb-road-network-workspace";

// The cookie is also why a page can fall behind: when another tab switches
// workspace, this one still shows the old one, and what it saved next would
// land in the new one unseen. Two things prevent that. Every request names
// the workspace this page is showing, and the Worker refuses it if the
// browser has moved on (see `api`). And a tab that switches tells the
// others, so they start afresh at once instead of on their next request.
let workspaceId = null;
const workspaceNews =
  typeof BroadcastChannel === "function" ? new BroadcastChannel(WORKSPACE_LOCK) : null;

// Everything on screen belongs to the workspace just left: load the page
// again, without the link to an analysis or batch of that workspace.
function startAfresh() {
  history.replaceState(null, "", location.pathname);
  location.reload();
}

if (workspaceNews) workspaceNews.onmessage = startAfresh;

// Run one of the two requests that set the cookie (asking for the
// workspace, switching to another) while no other tab is running one.
const withWorkspaceLock = (request) =>
  navigator.locks ? navigator.locks.request(WORKSPACE_LOCK, request) : request();

function ensureWorkspace() {
  if (!workspaceReady) {
    const asked = withWorkspaceLock(() => api("/api/workspace"));
    workspaceReady = asked.then(showWorkspace, (error) => {
      workspaceReady = null;
      throw error;
    });
  }
  return workspaceReady;
}

const needsWorkspace = (path) =>
  path.startsWith("/api/analyses") ||
  path.startsWith("/api/batches") ||
  path.startsWith("/api/platform");

async function api(path, { method = "GET", body } = {}) {
  if (needsWorkspace(path)) await ensureWorkspace();
  const init = { method, headers: {} };
  if (workspaceId) init.headers["x-rb-workspace"] = workspaceId;
  if (body !== undefined) {
    init.body = JSON.stringify(body);
    init.headers["content-type"] = "application/json";
  }
  const res = await fetch(path, init);
  let data = null;
  try {
    data = await res.json();
  } catch {
    // Not JSON; fall through to the status check.
  }
  if (res.status === 409 && data && data.workspace_changed) startAfresh();
  if (!res.ok) {
    const error = new Error((data && data.error) || `Request failed (${res.status})`);
    error.status = res.status;
    throw error;
  }
  return data;
}

// A link to an analysis or batch opens only in the workspace that holds it.
const notHere = (what) =>
  `This ${what} is not in your workspace. Saved work is private to the workspace ` +
  "it was made in; to open it here, use that workspace's key (see Your workspace, below).";

const sampleTag = () => el("span", { className: "tag", title: "Copied from the sample data" }, "sample");

// The id a link to a saved analysis or batch carries. A copy of a sample is
// linked by the sample's id, which opens every visitor's own copy, so a
// link to a sample can be passed on. Anything else is private to its
// workspace, and its link opens only there.
const linkId = (saved) => saved.sample_id || saved.id;

function numberField(form, name, label) {
  const value = Number(form.elements[name].value.trim());
  if (form.elements[name].value.trim() === "" || !Number.isFinite(value)) {
    throw new Error(`${label} must be a number`);
  }
  return value;
}

function showError(node, message) {
  node.textContent = message || "";
  node.hidden = !message;
}

const siteName = (request) =>
  request.label || `${request.lat.toFixed(4)}, ${request.lon.toFixed(4)}`;

// ---------------------------------------------------------------- map

const map = L.map("map", { preferCanvas: true }).setView([33.75, -84.39], 8);
// exportable: lets the tiles be copied into the downloadable PNG of the map.
addBasemaps(map, ["osm"], { exportable: true, scale: false });

// What an analysis or a batch draws; cleared when another one is shown.
const overlay = L.layerGroup().addTo(map);
const pin = labeledPin(map);
let legend = null;
let areaBounds = null; // what "Zoom to area" shows; null when no area is drawn

const zoomToArea = buttonControl(
  "Zoom to area",
  () => {
    if (areaBounds) map.fitBounds(areaBounds, { padding: [20, 20] });
  },
  { map, title: "Fit the map to the market area" },
);
zoomToArea.getContainer().hidden = true;

function setAreaBounds(bounds) {
  areaBounds = bounds && bounds.isValid() ? bounds : null;
  zoomToArea.getContainer().hidden = !areaBounds;
}

function clearOverlay() {
  overlay.clearLayers();
  pin.setLabel("");
  setAreaBounds(null);
  if (legend) {
    legend.remove();
    legend = null;
  }
}

map.on("click", (event) => {
  const form = $("#analysis-form");
  form.elements.lat.value = event.latlng.lat.toFixed(5);
  form.elements.lon.value = event.latlng.lng.toFixed(5);
  pin.setLatLng(event.latlng.lat, event.latlng.lng);
  // The marker now shows a new start point, not the analysis on screen.
  pin.setLabel("");
  selectTab("analyze");
});

function drawArea(geojson, start) {
  const area = bandedArea(map, geojson);
  overlay.addLayer(area.layer); // so that clearOverlay() removes it
  legend = area.legend;
  // Fit to what was actually reached, which is usually well inside the
  // reference circle. An empty area keeps the circle's bounds.
  if (area.bounds.isValid()) setAreaBounds(area.bounds.extend(start));
}

$("#dl-map-png").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  showError($("#map-png-error"), "");
  button.disabled = true;
  button.textContent = "Rendering…";
  try {
    await downloadMapPng(map, current ? siteName(current.request) : "map");
  } catch (error) {
    console.error(error);
    showError(
      $("#map-png-error"),
      "The map image could not be made. Wait for the map to finish loading, then try again.",
    );
  } finally {
    button.disabled = false;
    button.textContent = "Map image (PNG)";
  }
});

// --------------------------------------------------------------- tabs

function selectTab(name) {
  for (const tab of document.querySelectorAll(".tabs button")) {
    const selected = tab.dataset.tab === name;
    tab.setAttribute("aria-selected", String(selected));
    $(`#tab-${tab.dataset.tab}`).hidden = !selected;
  }
  if (name === "saved") refreshSaved();
  if (name === "batches") refreshBatches();
}

for (const tab of document.querySelectorAll(".tabs button")) {
  tab.addEventListener("click", () => selectTab(tab.dataset.tab));
}

// ----------------------------------------------------------- analysis

let current = null; // the analysis record on screen

function renderReport(report) {
  const table = $("#result-table");
  table.replaceChildren();
  const head = el("tr", {}, el("th", {}, "County"));
  for (const year of report.years) head.append(el("th", {}, String(year)));
  head.append(el("th", {}, "km²"));
  table.append(el("thead", {}, head));

  const body = el("tbody");
  for (const county of report.counties) {
    const row = el("tr", {}, el("td", {}, `${county.name}, ${county.state}`));
    for (const people of county.population) row.append(el("td", {}, fmt(people)));
    row.append(el("td", {}, fmt(county.reached_km2, 1)));
    body.append(row);
  }
  table.append(body);

  const totals = el("tr", {}, el("td", {}, "Total"));
  for (const total of report.totals) totals.append(el("td", {}, fmt(total)));
  totals.append(el("td"));
  table.append(el("tfoot", {}, totals));

  const missing = report.missing_population.map((c) => `${c.name} (${c.state})`);
  $("#result-missing").textContent = missing.length
    ? `Reached but not counted, because no population figures are loaded: ${missing.join(", ")}.`
    : "";
}

// The detailed result (every reached 250 m road cell, in the layout of the
// earlier C++ program) is built by the Worker in the background, so the page
// asks for it and then checks back until it is ready.
const DETAIL_POLL_MS = 5000;
let detailTimer = null;
// The download address of an unsaved result's area, made on the page.
let areaBlobUrl = null;

function renderDetail(record, detail) {
  clearTimeout(detailTimer);
  const build = $("#detail-build");
  const link = $("#dl-detail");
  const status = $("#detail-status");
  const state = detail ? detail.status : null;
  link.hidden = state !== "done";
  build.hidden = state === "done";
  build.disabled = state === "queued" || state === "running";
  build.textContent = build.disabled ? "Building detailed GeoJSON…" : "Build detailed GeoJSON";
  status.hidden = !state;
  if (state === "done") {
    const name = slug(siteName(record.request));
    Object.assign(link, {
      href: `/api/analyses/${record.id}/detail.geojson`,
      download: `${name}-detail.geojson`,
    });
    status.textContent = `${fmt(detail.points)} points, ${fmt(detail.bytes / 1e6, 1)} MB`;
  } else if (state === "failed") {
    status.textContent = `The detailed result failed: ${detail.error}`;
  } else if (state) {
    status.textContent = "Being built in the background; this can take a few minutes.";
    detailTimer = setTimeout(() => pollDetail(record), DETAIL_POLL_MS);
  }
}

async function pollDetail(record) {
  if (current !== record) return;
  try {
    const { detail } = await api(`/api/analyses/${record.id}/detail`);
    if (current === record) renderDetail(record, detail);
  } catch (err) {
    if (current === record) {
      // Keep checking: one failed request is not the end of the job.
      $("#detail-status").textContent = `Could not check progress (${err.message}); retrying.`;
      detailTimer = setTimeout(() => pollDetail(record), DETAIL_POLL_MS);
    }
  }
}

$("#detail-build").addEventListener("click", async () => {
  const record = current;
  if (!record) return;
  $("#detail-build").disabled = true;
  try {
    const { analyses } = await api(`/api/analyses/${record.id}/detail`, { method: "POST" });
    if (current === record) renderDetail(record, analyses[0].detail);
  } catch (err) {
    $("#detail-build").disabled = false;
    showError($("#form-error"), err.message);
  }
});

async function showAnalysis(record) {
  current = record;
  const { request, result } = record;
  const report = result.report;
  const form = $("#analysis-form");
  form.elements.label.value = request.label;
  form.elements.lat.value = request.lat;
  form.elements.lon.value = request.lon;
  form.elements.radius_km.value = request.radius_m / 1000;
  form.elements.tons_per_person.value = request.tons_per_person;
  form.elements.min_km2.value = request.min_km2;

  $("#result-title").textContent = siteName(request);
  $("#result-meta").textContent =
    `${fmt(request.radius_m / 1000, 1)} km by road · ` +
    (record.unsaved ? "not saved: sign in to save" : `saved ${when(record.created_at)}`) +
    (result.start.moved_to_nearest_road ? " · start moved to the nearest road" : "");
  $("#result-warnings").replaceChildren(...result.warnings.map((w) => el("li", { className: "notice" }, w)));

  const pct = report.percent_increase;
  const tile = (label, value) => ({ label, value });
  statTiles($("#result-stats"), [
    tile("Counties", fmt(report.counties.length)),
    tile(`Population ${report.base_year}`, fmt(report.totals[report.years.indexOf(report.base_year)])),
    tile(`Population ${report.target_year}`, fmt(report.totals[report.years.indexOf(report.target_year)])),
    tile("Growth", pct === null ? "n/a" : `${pct >= 0 ? "+" : ""}${pct.toFixed(1)}%`),
    tile(`Tons needed ${report.target_year}`, fmt(report.tons_target)),
    tile("Reachable area", `${fmt(result.reachable.km2)} km²`),
  ]);
  renderReport(report);

  const name = slug(siteName(request));
  if (areaBlobUrl) URL.revokeObjectURL(areaBlobUrl);
  areaBlobUrl = null;
  // An unsaved result has no address of its own: its area downloads from
  // the page, and the LaTeX table, detailed result and link need it saved.
  $("#dl-tex").hidden = Boolean(record.unsaved);
  $("#copy-link").hidden = Boolean(record.unsaved);
  $("#delete-analysis").hidden = Boolean(record.unsaved) || readOnly;
  if (record.unsaved) {
    areaBlobUrl = URL.createObjectURL(
      new Blob([JSON.stringify(record.area)], { type: "application/geo+json" }),
    );
    Object.assign($("#dl-geojson"), { href: areaBlobUrl, download: `${name}.geojson` });
  } else {
    Object.assign($("#dl-tex"), { href: `/api/analyses/${record.id}/report.tex`, download: `${name}.tex` });
    Object.assign($("#dl-geojson"), {
      href: `/api/analyses/${record.id}/area.geojson`,
      download: `${name}.geojson`,
    });
  }
  renderDetail(record, record.detail);
  // Building a detailed result saves it, so a visitor can only download one
  // that is already built.
  if (readOnly || record.unsaved) {
    $("#detail-build").hidden = true;
    if (!record.detail || record.detail.status !== "done") $("#detail-status").hidden = true;
  }
  $("#copy-link").title = record.sample_id
    ? "A link to this sample. It opens each visitor's own copy."
    : "A link for you. It opens only in your workspace.";
  $("#result").hidden = false;
  showError($("#form-error"), "");
  selectTab("analyze");
  if (record.unsaved) {
    if (location.hash) history.replaceState(null, "", location.pathname);
  } else if (location.hash !== `#a/${linkId(record)}`) {
    history.replaceState(null, "", `#a/${linkId(record)}`);
  }

  clearOverlay();
  pin.setLatLng(result.start.lat, result.start.lon).setLabel(siteName(request));
  const reference = L.circle([result.start.lat, result.start.lon], {
    radius: request.radius_m,
    color: "#444", // fixed: map tiles are light in both colour schemes
    weight: 1,
    dashArray: "4 4",
    fill: false,
    interactive: false,
  }).addTo(overlay);
  map.fitBounds(reference.getBounds(), { padding: [10, 10] });
  setAreaBounds(reference.getBounds());

  const geojson = record.unsaved ? record.area : await api(`/api/analyses/${record.id}/area.geojson`);
  if (current === record) {
    drawArea(geojson, [result.start.lat, result.start.lon]);
    pin.marker.bringToFront();
  }
}

// Ids deleted from this page, so that one still on its way from the Worker
// when it was deleted is not shown after all.
const deletedAnalyses = new Set();

async function loadAnalysis(id) {
  try {
    const record = await api(`/api/analyses/${id}`);
    if (deletedAnalyses.has(record.id)) return;
    if (record.status !== "done") throw new Error("This analysis has not finished.");
    await showAnalysis(record);
  } catch (error) {
    selectTab("analyze");
    showError($("#form-error"), error.status === 404 ? notHere("analysis") : error.message);
  }
}

$("#analysis-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const button = form.querySelector("button[type=submit]");
  showError($("#form-error"), "");
  button.disabled = true;
  button.textContent = "Running…";
  try {
    const body = {
      label: form.elements.label.value.trim(),
      lat: numberField(form, "lat", "Latitude"),
      lon: numberField(form, "lon", "Longitude"),
      radius_m: numberField(form, "radius_km", "Road distance") * 1000,
      tons_per_person: numberField(form, "tons_per_person", "Tons per person"),
      min_km2: numberField(form, "min_km2", "Minimum county area"),
    };
    await ensureWorkspace();
    if (readOnly) {
      // Not signed in: run it without saving, and show it all the same.
      const { area, ...result } = await api("/api/analysis", { method: "POST", body });
      await showAnalysis({
        id: null,
        unsaved: true,
        request: result.request,
        result,
        area,
        detail: null,
        sample_id: null,
        created_at: new Date().toISOString(),
      });
    } else {
      await showAnalysis(await api("/api/analyses", { method: "POST", body }));
    }
  } catch (error) {
    showError($("#form-error"), error.message);
  } finally {
    button.disabled = false;
    button.textContent = "Run analysis";
  }
});

$("#copy-link").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  try {
    await navigator.clipboard.writeText(location.href);
    button.textContent = "Copied";
  } catch {
    button.textContent = "Copy the address bar";
  }
  setTimeout(() => (button.textContent = "Copy link"), 1500);
});

// Take a deleted analysis off the screen, if it is the one shown. The map
// and the address are its own only while the address still names it: a
// batch opened since then has drawn its sites there instead.
function closeAnalysis(id) {
  deletedAnalyses.add(id);
  if (!current || current.id !== id) return;
  const onMap = location.hash === `#a/${linkId(current)}`;
  current = null;
  $("#result").hidden = true;
  if (!onMap) return;
  clearOverlay();
  history.replaceState(null, "", location.pathname);
}

$("#delete-analysis").addEventListener("click", async () => {
  const record = current;
  if (!record || !confirm(`Delete the saved analysis "${siteName(record.request)}"?`)) return;
  try {
    await api(`/api/analyses/${record.id}`, { method: "DELETE" });
  } catch (error) {
    showError($("#form-error"), error.message);
    return;
  }
  closeAnalysis(record.id);
});

// -------------------------------------------------------------- saved

const nothingSaved = () => el("li", { className: "muted" }, "Nothing saved yet.");

// One saved analysis in the list: a button that shows it and, for whoever
// can save, a Delete button. Delete asks first, in the row itself. The
// question opens on a line of its own with Cancel in focus, and the Delete
// button stays where it was, switched off, so that a second press of the
// same key or the same spot neither deletes nor lands on something else.
function savedRow(a) {
  const name = siteName(a.request);
  const open = el(
    "button",
    { type: "button", className: "open" },
    el("strong", {}, name, ...(a.sample_id ? [" ", sampleTag()] : [])),
    el(
      "small",
      {},
      `${when(a.created_at)} · ${fmt(a.request.radius_m / 1000, 1)} km · ` +
        `${fmt(a.summary.counties)} counties · ${fmt(a.summary.population_target)} people`,
    ),
  );
  open.addEventListener("click", () => loadAnalysis(a.id));
  const row = el("li", { className: "saved-row" }, open);
  // A visitor who is not signed in only looks; the Worker would refuse.
  if (readOnly) return row;

  const ask = el("button", { type: "button", className: "danger row-delete" }, "Delete");
  ask.setAttribute("aria-label", `Delete ${name}`);
  const problem = el("p", { className: "error", hidden: true });
  problem.setAttribute("role", "alert");
  const yes = el("button", { type: "button", className: "danger" }, "Delete");
  const no = el("button", { type: "button" }, "Cancel");
  const question = el(
    "div",
    { className: "row-confirm", hidden: true },
    el("span", {}, `Delete “${name}”? This can’t be undone.`),
    yes,
    no,
  );
  question.setAttribute("role", "group");
  question.setAttribute("aria-label", `Delete ${name}?`);
  row.append(ask, question, problem);

  const asking = (on) => {
    ask.disabled = on;
    question.hidden = !on;
    (on ? no : ask).focus();
  };
  ask.addEventListener("click", () => {
    showError(problem, "");
    asking(true);
  });
  no.addEventListener("click", () => asking(false));
  question.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !yes.disabled) asking(false);
  });
  yes.addEventListener("click", async () => {
    // It can no longer be opened either: showing it would race the delete.
    yes.disabled = no.disabled = open.disabled = true;
    yes.textContent = "Deleting…";
    try {
      await api(`/api/analyses/${a.id}`, { method: "DELETE" });
    } catch (error) {
      // Not found means it is already gone (deleted in another tab, say),
      // which is what was asked for.
      if (error.status !== 404) {
        yes.disabled = no.disabled = open.disabled = false;
        yes.textContent = "Delete";
        asking(false);
        showError(problem, `Not deleted: ${error.message}`);
        return;
      }
    }
    closeAnalysis(a.id);
    const list = row.parentNode;
    if (!list) {
      // The list was drawn again meanwhile, perhaps with this one still in
      // it: draw it once more, now without.
      if (!$("#tab-saved").hidden) refreshSaved();
      return;
    }
    // Keep the keyboard's place in the list: the next row, or the one
    // before, or the tab itself when this was the last one.
    const neighbour = row.nextElementSibling || row.previousElementSibling;
    row.remove();
    if (!list.children.length) list.append(nothingSaved());
    const next = neighbour && neighbour.querySelector("button.open");
    (next || $('.tabs [data-tab="saved"]')).focus();
  });
  return row;
}

async function refreshSaved() {
  const list = $("#saved-list");
  try {
    const { analyses } = await api("/api/analyses");
    list.replaceChildren(...analyses.map(savedRow));
    if (!analyses.length) list.append(nothingSaved());
  } catch (error) {
    list.replaceChildren(el("li", { className: "error" }, error.message));
  }
}

// ------------------------------------------------------------ batches

let batch = null; // the batch on screen
let running = false;
let stopRequested = false;

async function refreshBatches() {
  const list = $("#batch-list");
  try {
    const { batches } = await api("/api/batches");
    list.replaceChildren(
      ...batches.map((b) => {
        const failed = b.failed ? `, ${b.failed} failed` : "";
        const button = el(
          "button",
          { type: "button" },
          el("strong", {}, b.label, ...(b.sample_id ? [" ", sampleTag()] : [])),
          el("small", {}, `${when(b.created_at)} · ${b.done} of ${b.sites} done${failed}`),
        );
        button.addEventListener("click", () => openBatch(b.id));
        return el("li", {}, button);
      }),
    );
    if (!batches.length) list.append(el("li", { className: "muted" }, "No batches yet."));
  } catch (error) {
    list.replaceChildren(el("li", { className: "error" }, error.message));
  }
}

function renderBatch(message = "") {
  const rows = batch.analyses;
  const count = (status) => rows.filter((a) => a.status === status).length;
  const pending = count("pending") + count("running");
  const failed = count("failed");
  $("#batch-title").textContent = batch.label;
  $("#batch-progress").textContent =
    message ||
    `${count("done")} of ${rows.length} done` +
      (failed ? `, ${failed} failed` : "") +
      (pending ? `, ${pending} to run` : "");

  const runButton = $("#batch-run");
  runButton.hidden = !running && !pending && !failed;
  runButton.textContent = running
    ? "Stop"
    : pending
      ? `Run remaining (${pending})`
      : `Retry failed (${failed})`;
  Object.assign($("#batch-csv"), {
    href: `/api/batches/${batch.id}/summary.csv`,
    download: `${slug(batch.label)}.csv`,
  });

  const table = $("#batch-table");
  table.replaceChildren(
    el(
      "thead",
      {},
      el(
        "tr",
        {},
        el("th", {}, "Site"),
        el("th", { className: "text" }, "Status"),
        el("th", {}, "Counties"),
        el("th", {}, "People, 2030"),
      ),
    ),
  );
  const body = el("tbody");
  for (const a of rows) {
    const status = a.status === "failed" ? `failed: ${a.error}` : a.status;
    const row = el(
      "tr",
      {},
      el("td", {}, siteName(a.request)),
      el("td", { className: `text status-${a.status}` }, status),
      el("td", {}, a.summary ? fmt(a.summary.counties) : ""),
      el("td", {}, a.summary ? fmt(a.summary.population_target) : ""),
    );
    if (a.status === "done") {
      row.className = "clickable";
      row.title = "Show on the map";
      row.addEventListener("click", () => loadAnalysis(a.id));
    }
    body.append(row);
  }
  table.append(body);
}

// Mark every site of the batch on the map; finished ones open on click.
function drawBatchSites() {
  clearOverlay();
  pin.remove();
  // Fixed, not from the page theme: map tiles are light in both colour schemes.
  const unfinished = TOKENS.light.axis;
  const points = [];
  for (const a of batch.analyses) {
    const done = a.status === "done";
    const point = [a.request.lat, a.request.lon];
    points.push(point);
    const marker = L.circleMarker(point, {
      radius: 6,
      color: "#111",
      weight: 1.5,
      fillColor: done ? BAND_COLORS[1] : unfinished,
      fillOpacity: 1,
      bubblingMouseEvents: false,
    }).bindTooltip(esc(siteName(a.request))); // Leaflet treats tooltip text as HTML
    if (done) marker.on("click", () => loadAnalysis(a.id));
    marker.addTo(overlay);
  }
  if (points.length) map.fitBounds(L.latLngBounds(points).pad(0.2), { maxZoom: 10 });
}

function showBatch(data) {
  batch = data;
  // Where the sites came from, when that was the customer's storage.
  const note = $("#batch-saved");
  note.textContent = data.saved
    ? savedNote(data.saved)
    : data.source
      ? `Sites from "${data.source.name}" in your Rocky Branches storage.`
      : "";
  note.hidden = !note.textContent;
  $("#batch-index").hidden = true;
  $("#batch-view").hidden = false;
  selectTabQuietly("batches");
  if (location.hash !== `#b/${linkId(batch)}`) history.replaceState(null, "", `#b/${linkId(batch)}`);
  renderBatch();
  drawBatchSites();
}

// Show the batches tab without reloading the batch list behind the view.
function selectTabQuietly(name) {
  for (const tab of document.querySelectorAll(".tabs button")) {
    const selected = tab.dataset.tab === name;
    tab.setAttribute("aria-selected", String(selected));
    $(`#tab-${tab.dataset.tab}`).hidden = !selected;
  }
}

async function openBatch(id) {
  try {
    showBatch(await api(`/api/batches/${id}`));
  } catch (error) {
    selectTab("batches");
    showError($("#batch-error"), error.status === 404 ? notHere("batch") : error.message);
  }
}

async function runBatch() {
  if (running) {
    stopRequested = true;
    return;
  }
  const mine = batch;
  const pending = mine.analyses.filter((a) => a.status === "pending");
  const targets = pending.length ? pending : mine.analyses.filter((a) => a.status === "failed");
  running = true;
  stopRequested = false;
  let problem = "";
  for (const row of targets) {
    if (stopRequested || batch !== mine) break;
    const before = row.status;
    row.status = "running";
    renderBatch();
    try {
      const updated = await api(`/api/analyses/${row.id}/run`, { method: "POST" });
      delete updated.result;
      Object.assign(row, updated);
    } catch (error) {
      // The request itself failed (network or server), which would hit
      // every remaining site too: stop and let the user resume.
      row.status = before;
      problem = `Stopped: ${error.message}`;
      break;
    }
  }
  running = false;
  if (batch === mine) renderBatch(problem);
}

$("#batch-run").addEventListener("click", runBatch);

$("#batch-back").addEventListener("click", () => {
  stopRequested = true;
  batch = null;
  $("#batch-view").hidden = true;
  $("#batch-index").hidden = false;
  history.replaceState(null, "", location.pathname);
  refreshBatches();
});

$("#batch-delete").addEventListener("click", async () => {
  if (!confirm(`Delete the batch "${batch.label}" and all ${batch.analyses.length} of its sites?`)) return;
  stopRequested = true;
  try {
    await api(`/api/batches/${batch.id}`, { method: "DELETE" });
  } catch (error) {
    renderBatch(error.message);
    return;
  }
  $("#batch-back").click();
});

// ------------------------------------------------- where sites come from

// A batch's sites come from a CSV file on this computer, a CSV in the
// customer's Rocky Branches storage (their Datasets on the platform), or a
// new CSV written here, which can be saved to that storage too. Storage
// belongs to an account, so its choices work only in an account's workspace.
const batchForm = $("#batch-form");
let storageSources = null; // the last list read from storage, or null
let storageLoading = null;

const sourceChoice = () => batchForm.elements.source.value;
const canUseStorage = () => tenantWorkspace && !readOnly;

function showSourceChoice() {
  const choice = sourceChoice();
  for (const panel of batchForm.querySelectorAll("[data-source]")) {
    panel.hidden = panel.dataset.source !== choice;
  }
  if (choice === "storage") loadStorage();
}

function updateStorageAvailability() {
  const usable = canUseStorage();
  for (const node of batchForm.querySelectorAll("[data-needs-account]")) node.disabled = !usable;
  const storageRadio = batchForm.querySelector('input[name=source][value="storage"]');
  storageRadio.disabled = !usable;
  if (!usable && storageRadio.checked) {
    batchForm.querySelector('input[name=source][value="file"]').checked = true;
  }
  $("#storage-sign-in").hidden = usable;
  showSourceChoice();
}

for (const radio of batchForm.elements.source) radio.addEventListener("change", showSourceChoice);

function sourceLabel(source) {
  const named = source.name === source.filename.replace(/\.csv$/i, "") ? source.filename : `${source.name} · ${source.filename}`;
  return `${named} (${new Date(source.createdAt).toLocaleDateString()})`;
}

async function loadStorage(force = false) {
  if (!canUseStorage()) return;
  if (storageLoading) return storageLoading;
  if (storageSources && !force) return;
  const select = batchForm.elements.stored;
  const status = $("#storage-status");
  status.textContent = "Reading your storage…";
  storageLoading = (async () => {
    try {
      const listed = await api("/api/platform/datasets");
      storageSources = listed.sources;
      if (listed.datasets_url) $("#storage-link").href = listed.datasets_url;
      const kept = select.value;
      select.replaceChildren(
        ...storageSources.map((s) =>
          el("option", { value: `${s.datasetId}|${s.fileId}` }, sourceLabel(s)),
        ),
      );
      if (kept && storageSources.some((s) => `${s.datasetId}|${s.fileId}` === kept)) select.value = kept;
      select.disabled = storageSources.length === 0;
      status.textContent = storageSources.length
        ? `${storageSources.length} CSV file${storageSources.length === 1 ? "" : "s"} in your storage${listed.truncated ? " (the newest shown)" : ""}.`
        : "No CSV files in your storage yet. Upload one on the platform, or write one here.";
    } catch (error) {
      storageSources = null;
      select.replaceChildren();
      select.disabled = true;
      status.textContent = error.message;
    } finally {
      storageLoading = null;
    }
  })();
  return storageLoading;
}

$("#storage-refresh").addEventListener("click", () => loadStorage(true));

function newCsvText() {
  const text = batchForm.elements.csv_text.value;
  if (text.trim().split(/\r?\n/).filter((line) => line.trim()).length < 2) {
    throw new Error("Add at least one site under the header line (site,lat,lon).");
  }
  return text.endsWith("\n") ? text : `${text}\n`;
}

// What to send for the sites, by the choice made above.
async function sitesPayload() {
  const choice = sourceChoice();
  if (choice === "storage") {
    const value = batchForm.elements.stored.value;
    if (!value) throw new Error("Choose a CSV from your storage.");
    const [dataset_id, file_id] = value.split("|");
    return { dataset_id, file_id };
  }
  if (choice === "new") {
    const body = { csv: newCsvText() };
    if (batchForm.elements.save_new.checked && canUseStorage()) {
      body.save_to_platform = true;
      body.dataset_name = batchForm.elements.dataset_name.value.trim();
    }
    return body;
  }
  const file = batchForm.elements.file.files[0];
  if (!file) throw new Error("Choose a CSV file to upload.");
  const body = { csv: await file.text() };
  if (batchForm.elements.save_upload.checked && canUseStorage()) {
    body.save_to_platform = true;
    body.dataset_name = file.name.replace(/\.csv$/i, "");
  }
  return body;
}

function savedNote(saved) {
  storageSources = null; // read the list afresh next time
  return `Saved to your Rocky Branches storage as "${saved.name}".`;
}

$("#storage-save-only").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  const note = $("#storage-saved");
  showError($("#batch-error"), "");
  note.hidden = true;
  button.disabled = true;
  try {
    const { saved } = await api("/api/platform/datasets", {
      method: "POST",
      body: {
        csv: newCsvText(),
        name: batchForm.elements.dataset_name.value.trim(),
        radius_m: numberField(batchForm, "radius_km", "Road distance") * 1000,
        tons_per_person: numberField(batchForm, "tons_per_person", "Tons per person"),
      },
    });
    note.textContent = savedNote(saved);
    note.hidden = false;
  } catch (error) {
    showError($("#batch-error"), error.message);
  } finally {
    button.disabled = !canUseStorage();
  }
});

batchForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const button = form.querySelector("button[type=submit]");
  showError($("#batch-error"), "");
  $("#storage-saved").hidden = true;
  button.disabled = true;
  try {
    const created = await api("/api/batches", {
      method: "POST",
      body: {
        label: form.elements.label.value.trim(),
        ...(await sitesPayload()),
        radius_m: numberField(form, "radius_km", "Road distance") * 1000,
        tons_per_person: numberField(form, "tons_per_person", "Tons per person"),
      },
    });
    const choice = sourceChoice();
    form.reset();
    // Keep the source the customer was using; reset() puts the first back.
    form.querySelector(`input[name=source][value="${choice}"]`).checked = true;
    updateStorageAvailability();
    showBatch(created);
    runBatch();
  } catch (error) {
    showError($("#batch-error"), error.message);
  } finally {
    button.disabled = false;
  }
});

// ---------------------------------------------------------- workspace

// Whether this page's workspace belongs to a Rocky Branches account (a
// tenant's), which changes what its key buttons do.
let tenantWorkspace = false;
// Whether this page can only look: a visitor who is not signed in sees the
// sample data and can run analyses, but saving needs an account.
let readOnly = false;

function showWorkspace(workspace) {
  workspaceId = workspace ? workspace.id : null;
  $("#workspace-id").textContent = workspace
    ? workspace.sample
      ? "the sample data"
      : workspace.tenant
        ? "your account's"
        : workspace.id
    : "not started yet";
  $("#workspace-sample").hidden = !(workspace && workspace.sample);
  tenantWorkspace = Boolean(workspace && workspace.tenant && !workspace.sample);
  readOnly = Boolean(workspace && workspace.read_only);
  if (workspace && workspace.read_only) $("#workspace-id").textContent = "the sample data, to look at";
  $("#workspace-copy-key").hidden = readOnly && !workspace.tenant;
  $("#workspace-hint-guest").hidden = tenantWorkspace;
  $("#workspace-hint-tenant").hidden = !tenantWorkspace;
  $("#workspace-form-guest").hidden = tenantWorkspace;
  $("#workspace-form-tenant").hidden = !tenantWorkspace;
  $("#workspace-copy-key").textContent = copyKeyLabel();
  updateStorageAvailability();
  if (workspace) {
    showAccount({
      email: workspace.account && workspace.account.email,
      loginUrl: workspace.login_url,
      platformUrl: workspace.platform_url,
    });
  }
}

const copyKeyLabel = () => (tenantWorkspace ? "Copy a new command-line key" : "Copy workspace key");

// rockybranches-auth only sends people back to https pages of
// rockybranches.com; anywhere else (a local copy) the link just signs in.
function signInUrl(loginUrl) {
  const ours =
    location.protocol === "https:" &&
    (location.hostname === "rockybranches.com" || location.hostname.endsWith(".rockybranches.com"));
  return ours ? `${loginUrl}/?redirect=${encodeURIComponent(location.href)}` : `${loginUrl}/`;
}

// Who is signed in, from the status or the workspace. `access` is the
// platform's word on this service, when the status gives it.
function showAccount({ email, access, loginUrl, platformUrl, problem }) {
  const signedIn = Boolean(email);
  $("#account-signed-in").hidden = !signedIn;
  $("#account-signed-out").hidden = signedIn || Boolean(problem);
  $("#account-sign-in-row").hidden = signedIn || Boolean(problem);
  if (signedIn) $("#account-email").textContent = email;
  if (platformUrl) $("#account-link").href = platformUrl;
  if (loginUrl) $("#account-sign-in").href = signInUrl(loginUrl);
  let warning = problem || "";
  if (signedIn && access && access !== "active") {
    warning =
      access === "revoked"
        ? "Your access to rb-road-network was removed on the Rocky Branches platform, so nothing can be saved here. Your saved work is kept."
        : "Your Rocky Branches account doesn't have rb-road-network yet, so nothing can be saved here. You can ask for it on the platform's Services page.";
  }
  showError($("#account-problem"), warning);
}

// Copy text that is still on its way (a promise). Safari lets a page write to
// the clipboard only while it is handling the click, so the write is started
// at once and given the text when it comes. Browsers that do not take a
// promise there allow a write a few seconds after the click instead.
async function copyWhenReady(text) {
  if (navigator.clipboard && window.ClipboardItem) {
    const blob = text.then((value) => new Blob([value], { type: "text/plain" }));
    blob.catch(() => {}); // a failure is reported from `text` below
    try {
      await navigator.clipboard.write([new ClipboardItem({ "text/plain": blob })]);
      return;
    } catch {
      // Not written: try the plain way, once the text is here.
    }
  }
  const value = await text;
  await navigator.clipboard.writeText(value);
}

$("#workspace-copy-key").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  const shown = $("#workspace-key-shown");
  const field = $("#workspace-key-text");
  showError($("#workspace-error"), "");
  shown.hidden = true;
  field.value = "";
  const key = (async () => {
    await ensureWorkspace();
    // A tenant's workspace has no browser key: each press makes a new
    // command-line key, and the one before stops working.
    const made = tenantWorkspace
      ? await api("/api/workspace/key", { method: "POST" })
      : await api("/api/workspace/key");
    return made.key;
  })();
  try {
    await copyWhenReady(key);
    button.textContent = "Copied. Keep it private";
    setTimeout(() => (button.textContent = copyKeyLabel()), 2500);
  } catch (error) {
    // Either there is no key to copy, or the browser would not copy it. In
    // the second case the key is shown, so that it can still be taken along.
    const value = await key.catch(() => null);
    if (value) {
      field.value = value;
      shown.hidden = false;
      field.focus();
      field.select();
    } else {
      showError($("#workspace-error"), `The key could not be copied: ${error.message}`);
    }
  }
});

$("#workspace-switch").addEventListener("click", () => {
  $("#workspace-form").hidden = false;
  $("#workspace-form").elements.key.focus();
});

$("#workspace-cancel").addEventListener("click", () => {
  $("#workspace-form").reset();
  $("#workspace-form").hidden = true;
  showError($("#workspace-error"), "");
});

$("#workspace-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  showError($("#workspace-error"), "");
  const key = form.elements.key.value.trim();
  try {
    await withWorkspaceLock(() =>
      api("/api/workspace/switch", { method: "POST", body: { key } }),
    );
  } catch (error) {
    showError($("#workspace-error"), error.message);
    return;
  }
  if (workspaceNews) workspaceNews.postMessage("switched");
  startAfresh();
});

// -------------------------------------------------------------- start

function followHash() {
  const [kind, id] = location.hash.slice(1).split("/");
  if (kind === "a" && id) loadAnalysis(id);
  else if (kind === "b" && id) openBatch(id);
}

window.addEventListener("hashchange", followHash);
followHash();

api("/api/status")
  .then((status) => {
    $("#datasets").textContent =
      `Roads ${status.active.roads} · counties ${status.active.counties}`;
    // Shown if this browser already has a workspace; looking makes none.
    if (!workspaceReady) showWorkspace(status.workspace);
    showAccount({
      email: status.account && status.account.email,
      access: status.account && status.account.access,
      loginUrl: status.login_url,
      platformUrl: status.platform_url,
      problem: status.account_problem,
    });
  })
  .catch(() => {
    $("#datasets").textContent = "The data service is not responding.";
  });
