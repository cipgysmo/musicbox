/* musicbox UI */
const $ = (s) => document.querySelector(s);
const $$ = (s) => Array.from(document.querySelectorAll(s));

let TOKEN = localStorage.getItem("musicbox.token") || "";
let INFO = null;
let DESTS = [];
let JOBS = [];
let activeView = "fetch";
let es = null;

/* ---------------- helpers ---------------- */
function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])
  );
}
function bytes(n) {
  if (!n) return "-";
  const u = ["B", "KiB", "MiB", "GiB", "TiB"];
  let v = Number(n);
  for (const x of u) {
    if (v < 1024) return `${v.toFixed(v < 10 ? 1 : 0)} ${x}`;
    v /= 1024;
  }
  return `${v.toFixed(1)} PiB`;
}
function dur(s) {
  if (!s && s !== 0) return "";
  s = Math.round(Number(s));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  return h ? `${h}:${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}` : `${m}:${String(sec).padStart(2, "0")}`;
}
function ago(ts) {
  if (!ts) return "never";
  const d = Date.now() / 1000 - Number(ts);
  if (d < 0) return `in ${fmtFuture(-d)}`;
  if (d < 90) return "just now";
  if (d < 7200) return `${Math.round(d / 60)} min ago`;
  if (d < 172800) return `${Math.round(d / 3600)} h ago`;
  return `${Math.round(d / 86400)} d ago`;
}
function fmtFuture(d) {
  if (d < 7200) return `${Math.round(d / 60)} min`;
  if (d < 172800) return `${Math.round(d / 3600)} h`;
  return `${Math.round(d / 86400)} d`;
}
function toast(msg, kind = "") {
  const el = $("#toast");
  el.textContent = msg;
  el.className = `toast ${kind}`;
  el.hidden = false;
  clearTimeout(el._t);
  el._t = setTimeout(() => (el.hidden = true), 4200);
}

async function api(path, opts = {}) {
  const headers = Object.assign({}, opts.headers || {});
  if (TOKEN) headers["X-Access-Token"] = TOKEN;
  if (opts.body && !headers["Content-Type"]) headers["Content-Type"] = "application/json";
  const res = await fetch(path, { ...opts, headers, body: opts.body ? JSON.stringify(opts.body) : undefined });
  if (res.status === 401) {
    showGate("Need the access token.");
    throw new Error("unauthorized");
  }
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    try {
      const j = await res.json();
      if (j.detail) detail = typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail);
    } catch (_) {}
    throw new Error(detail);
  }
  if (res.status === 204) return null;
  const ct = res.headers.get("content-type") || "";
  return ct.includes("json") ? res.json() : res.text();
}

/* ---------------- auth gate ---------------- */
function showGate(msg) {
  $("#gate").hidden = false;
  $("#main").hidden = true;
  if (msg) $("#tokenErr").textContent = msg;
  $("#tokenInput").focus();
}
function hideGate() {
  $("#gate").hidden = true;
  $("#main").hidden = false;
}
$("#tokenGo").addEventListener("click", async () => {
  TOKEN = $("#tokenInput").value.trim();
  localStorage.setItem("musicbox.token", TOKEN);
  try {
    await boot();
    hideGate();
  } catch (e) {
    showGate(e.message === "unauthorized" ? "Wrong token." : e.message);
  }
});
$("#tokenInput").addEventListener("keydown", (e) => e.key === "Enter" && $("#tokenGo").click());

/* ---------------- tabs ---------------- */
$("#tabs").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-view]");
  if (!btn) return;
  activeView = btn.dataset.view;
  $$("#tabs button").forEach((b) => b.classList.toggle("active", b === btn));
  $$(".view").forEach((v) => v.classList.toggle("active", v.id === `view-${activeView}`));
  if (activeView === "library") loadLibrary();
  if (activeView === "subs") loadSubs();
  if (activeView === "settings") { loadDestinations(); loadStats(); }
});

/* ---------------- selects ---------------- */
function fillDestSelect(sel, value) {
  sel.innerHTML = DESTS.map(
    (d) => `<option value="${esc(d.id)}">${esc(d.name)} — ${esc(d.check?.path || d.path)}</option>`
  ).join("");
  if (value) sel.value = value;
}

/* ---------------- fetch view ---------------- */
function targetList() {
  const raw = $("#targets").value.trim();
  if (!raw) return [];
  if ($("#searchMode").checked) return [raw.split("\n")[0]];
  return raw.split("\n").map((l) => l.trim()).filter(Boolean);
}
function currentOptions() {
  return {
    destination: $("#dlDest").value,
    format: $("#dlFormat").value,
    quality: $("#dlQuality").value,
    normalize: $("#dlNormalize").checked,
    smart_tags: $("#dlSmartTags").checked,
    split_chapters: $("#dlSplit").checked,
    skip_existing: !$("#dlForce").checked,
  };
}
$("#probeBtn").addEventListener("click", async () => {
  const targets = targetList();
  if (!targets.length) return toast("Paste a URL or search term first", "err");
  $("#probeBtn").disabled = true;
  try {
    const found = await api("/api/probe", { method: "POST", body: { target: targets[0] } });
    renderPreview(found);
  } catch (e) {
    toast(`Lookup failed: ${e.message}`, "err");
  } finally {
    $("#probeBtn").disabled = false;
  }
});
function renderPreview(p) {
  $("#preview").hidden = false;
  $("#previewTitle").textContent = p.title;
  $("#previewMeta").textContent =
    `${p.is_playlist ? "playlist" : p.is_search ? "search results" : "single track"} · ${p.count} item${p.count === 1 ? "" : "s"} · ${dur(p.duration_total)}` +
    (p.uploader ? ` · ${p.uploader}` : "");
  $("#previewList").innerHTML = p.entries
    .slice(0, 300)
    .map(
      (e) => `<div class="row item"><span class="idx">${e.index}</span>
        <span class="grow">${esc(e.title)}</span>
        <span class="muted">${dur(e.duration)}</span></div>`
    )
    .join("");
}
$("#addBtn").addEventListener("click", async () => {
  const targets = targetList();
  if (!targets.length) return toast("Paste a URL or search term first", "err");
  $("#addBtn").disabled = true;
  try {
    const res = await api("/api/download", { method: "POST", body: { targets, ...currentOptions() } });
    toast(`Queued ${res.jobs.length} job${res.jobs.length === 1 ? "" : "s"}`);
    $("#targets").value = "";
    switchToQueue();
  } catch (e) {
    toast(`Could not queue: ${e.message}`, "err");
  } finally {
    $("#addBtn").disabled = false;
  }
});
function switchToQueue() {
  const btn = $('#tabs button[data-view="queue"]');
  btn && btn.click();
}

/* ---------------- queue ---------------- */
const STATUS_CLASS = {
  queued: "badge-queued", running: "badge-running", done: "badge-done",
  partial: "badge-warn", error: "badge-err", cancelled: "badge-muted", interrupted: "badge-warn",
};
function jobProgress(j) {
  if (j.status === "queued") return 0;
  if (j.total_items > 0) return Math.min(100, ((j.done_items + j.failed_items) / j.total_items) * 100);
  if (j.current?.percent) return j.current.percent;
  return j.status === "done" ? 100 : 0;
}
function renderJobs() {
  const active = JOBS.filter((j) => j.status === "running" || j.status === "queued").length;
  $("#queueCount").textContent = active;
  $("#queueSummary").textContent = `${JOBS.length} recent · ${active} active`;
  $("#jobList").innerHTML =
    JOBS.map((j) => {
      const pct = jobProgress(j);
      const cur = j.current || {};
      const line = j.status === "running"
        ? `${cur.title ? esc(cur.title) : "working…"}${cur.count ? ` · ${cur.index}/${cur.count}` : ""}` +
          `${cur.speed ? ` · ${bytes(cur.speed)}/s` : ""}${cur.eta ? ` · eta ${dur(cur.eta)}` : ""}`
        : j.error ? `<span class="err">${esc(j.error)}</span>` : j.files?.length ? `${j.files.length} file${j.files.length === 1 ? "" : "s"}` : "";
      return `<div class="job">
        <div class="row space">
          <div class="row"><span class="badge ${STATUS_CLASS[j.status] || ""}">${j.status}</span>
            <strong>${esc(j.title)}</strong>
            ${j.subscription ? '<span class="tag">playlist</span>' : ""}
            ${j.source === "shortcut" ? '<span class="tag">share sheet</span>' : ""}</div>
          <span class="muted">${esc(j.options.format)} · ${esc(j.destination)} · ${ago(j.created_at)}</span>
        </div>
        <div class="bar"><div class="fill ${j.status}" style="width:${pct}%"></div></div>
        <div class="row space small">
          <span class="muted truncate">${line}</span>
          <span class="row gap">
            <span class="muted">${j.done_items} done${j.failed_items ? ` · ${j.failed_items} failed` : ""}${j.total_items ? ` / ${j.total_items}` : ""}</span>
            ${j.status === "running" || j.status === "queued" ? `<button data-act="cancel" data-id="${j.id}">Cancel</button>` : ""}
            ${["error", "partial", "cancelled", "interrupted"].includes(j.status) ? `<button data-act="retry" data-id="${j.id}">Retry</button>` : ""}
            <button data-act="forget" data-id="${j.id}">Dismiss</button>
          </span>
        </div>
        ${j.log?.length ? `<details class="log"><summary>${j.log.length} log lines</summary><pre>${j.log.slice(-40).map((l) => esc(l.message)).join("\n")}</pre></details>` : ""}
      </div>`;
    }).join("") || `<p class="muted">Nothing queued.</p>`;
}
$("#jobList").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-act]");
  if (!btn) return;
  const { act, id } = btn.dataset;
  try {
    if (act === "cancel") await api(`/api/jobs/${id}/cancel`, { method: "POST" });
    if (act === "retry") await api(`/api/jobs/${id}/retry`, { method: "POST" });
    if (act === "forget") await api(`/api/jobs/${id}`, { method: "DELETE" });
  } catch (err) {
    toast(err.message, "err");
  }
});

/* ---------------- library ---------------- */
async function loadLibrary() {
  const dest = $("#libDest").value;
  const q = $("#libSearch").value.trim();
  try {
    const data = await api(`/api/library?destination=${encodeURIComponent(dest)}&q=${encodeURIComponent(q)}`);
    $("#libSummary").textContent = `${data.count} files · ${bytes(data.total_bytes)}`;
    $("#libList").innerHTML =
      data.files
        .map(
          (f) => `<div class="row item" data-path="${esc(f.path)}">
            <button class="play" data-act="play" title="Play">▶</button>
            <span class="grow truncate">${esc(f.name)}</span>
            <span class="muted truncate dir">${esc(f.dir === "." ? "" : f.dir)}</span>
            <span class="muted">${bytes(f.size)}</span>
            <span class="muted hide-sm">${ago(f.modified)}</span>
            <a class="btnlink" href="/api/file?destination=${encodeURIComponent(data.destination)}&path=${encodeURIComponent(f.path)}&dl=1&token=${encodeURIComponent(TOKEN)}">Save</a>
            <button data-act="del" title="Delete">✕</button>
          </div>`
        )
        .join("") || `<p class="muted">No files yet in this destination.</p>`;
  } catch (e) {
    toast(e.message, "err");
  }
}
$("#libSearch").addEventListener("input", () => {
  clearTimeout(window._lt);
  window._lt = setTimeout(loadLibrary, 400);
});
$("#libSearch").addEventListener("change", loadLibrary);
$("#libRefresh").addEventListener("click", loadLibrary);
$("#libDest").addEventListener("change", loadLibrary);
$("#libList").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-act]");
  if (!btn) return;
  const row = btn.closest("[data-path]");
  const path = row?.dataset.path;
  const dest = $("#libDest").value;
  if (btn.dataset.act === "play") {
    const player = $("#player");
    player.src = `/api/file?destination=${encodeURIComponent(dest)}&path=${encodeURIComponent(path)}&token=${encodeURIComponent(TOKEN)}`;
    player.play();
    row.classList.add("playing");
  } else if (btn.dataset.act === "del") {
    if (!confirm(`Delete ${path}?`)) return;
    try {
      await api(`/api/file?destination=${encodeURIComponent(dest)}&path=${encodeURIComponent(path)}`, { method: "DELETE" });
      toast("Deleted");
      loadLibrary();
    } catch (err) {
      toast(err.message, "err");
    }
  }
});

/* ---------------- subscriptions ---------------- */
async function loadSubs() {
  try {
    const { subscriptions } = await api("/api/subscriptions");
    $("#subList").innerHTML =
      subscriptions
        .map(
          (s) => `<div class="job">
            <div class="row space">
              <div class="row"><strong>${esc(s.title)}</strong>
                <span class="badge ${s.enabled ? "badge-done" : "badge-muted"}">${s.enabled ? "on" : "paused"}</span></div>
              <span class="muted">${esc(s.destination)} · every ${Math.round(s.interval_minutes / 60)} h</span>
            </div>
            <div class="row space small">
              <span class="muted truncate">${esc(s.url)}</span>
              <span class="muted">last run ${ago(s.last_run)} · ${s.last_status || "-"} · ${s.last_new_items || 0} new · next ${s.next_run ? fmtFuture(s.next_run - Date.now() / 1000) : "-"}</span>
            </div>
            <div class="row gap small">
              <button data-act="run" data-id="${s.id}">Check now</button>
              <button data-act="toggle" data-id="${s.id}">${s.enabled ? "Pause" : "Resume"}</button>
              <button data-act="del" data-id="${s.id}">Remove</button>
            </div>
          </div>`
        )
        .join("") || `<p class="muted">No playlists followed yet. Paste a playlist URL above and hit Follow.</p>`;
  } catch (e) {
    toast(e.message, "err");
  }
}
$("#subAdd").addEventListener("click", async () => {
  const url = $("#subUrl").value.trim();
  if (!url) return toast("Paste a playlist URL", "err");
  try {
    await api("/api/subscriptions", {
      method: "POST",
      body: { url, destination: $("#subDest").value, interval_minutes: Number($("#subInterval").value) },
    });
    $("#subUrl").value = "";
    toast("Following playlist");
    loadSubs();
  } catch (e) {
    toast(e.message, "err");
  }
});
$("#subList").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-act]");
  if (!btn) return;
  const { act, id } = btn.dataset;
  try {
    if (act === "run") await api(`/api/subscriptions/${id}/run`, { method: "POST" });
    if (act === "toggle") {
      const cur = (await api("/api/subscriptions")).subscriptions.find((s) => s.id === id);
      await api(`/api/subscriptions/${id}`, { method: "PUT", body: { enabled: !cur.enabled } });
    }
    if (act === "del") await api(`/api/subscriptions/${id}`, { method: "DELETE" });
    loadSubs();
  } catch (err) {
    toast(err.message, "err");
  }
});

/* ---------------- destinations ---------------- */
async function loadDestinations() {
  const { destinations, default: def } = await api("/api/destinations");
  DESTS = destinations;
  fillDestSelect($("#dlDest"), def);
  fillDestSelect($("#libDest"), $("#libDest").value || def);
  fillDestSelect($("#subDest"), def);
  fillDestSelect($("#setDest"), def);
  $("#destList").innerHTML =
    destinations
      .map((d) => {
        const c = d.check || {};
        const flags = [
          c.writable ? '<span class="ok">writable</span>' : '<span class="err">not writable</span>',
          c.mounted ? '<span class="ok">mounted</span>' : '<span class="muted">not a mount</span>',
          c.free ? `${bytes(c.free)} free` : "",
          d.retention_days ? `keeps ${d.retention_days} d` : "keeps forever",
        ].filter(Boolean);
        return `<div class="job">
          <div class="row space">
            <div class="row"><strong>${esc(d.name)}</strong><span class="tag">${esc(d.id)}</span>
              ${d.id === def ? '<span class="badge badge-done">default</span>' : ""}</div>
            <span class="muted">${esc(c.path || d.path)}</span>
          </div>
          <div class="row space small">
            <span class="muted">${flags.join(" · ")}</span>
            <span class="row gap">
              ${c.managed_mount ? `<button data-act="mount" data-id="${d.id}">Mount</button>` : ""}
              ${d.id !== def ? `<button data-act="default" data-id="${d.id}">Make default</button>` : ""}
              <button data-act="del" data-id="${d.id}">Remove</button>
            </span>
          </div>
          ${c.error ? `<p class="err small">${esc(c.error)}</p>` : ""}
        </div>`;
      })
      .join("") || `<p class="muted">No destinations configured.</p>`;
}
$("#destList").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-act]");
  if (!btn) return;
  const { act, id } = btn.dataset;
  try {
    if (act === "mount") {
      const r = await api(`/api/destinations/${id}/mount`, { method: "POST" });
      toast(r.mounted ? "Mounted" : "Not mounted");
    }
    if (act === "default") await api("/api/settings", { method: "PUT", body: { destination: id } });
    if (act === "del") {
      if (!confirm(`Remove destination ${id}? Files stay where they are.`)) return;
      await api(`/api/destinations/${id}`, { method: "DELETE" });
    }
    loadDestinations();
  } catch (err) {
    toast(err.message, "err");
  }
});
$("#destAdd").addEventListener("click", async () => {
  try {
    await api("/api/destinations", {
      method: "POST",
      body: {
        id: $("#newDestId").value.trim(),
        name: $("#newDestName").value.trim(),
        path: $("#newDestPath").value.trim(),
        retention_days: Number($("#newDestRetention").value || 0),
        smb_url: $("#newDestSmb").value.trim(),
        smb_user: $("#newDestUser").value.trim(),
        smb_password: $("#newDestPass").value,
      },
    });
    toast("Destination added");
    loadDestinations();
  } catch (e) {
    toast(e.message, "err");
  }
});

/* ---------------- settings ---------------- */
function fillSettings() {
  const d = INFO.defaults;
  $("#setFormat").value = d.format;
  $("#setQuality").value = d.quality;
  $("#setNaming").value = d.naming;
  $("#setNormalize").checked = !!d.normalize;
  $("#setSmartTags").checked = !!d.smart_tags;
  $("#setThumb").checked = !!d.embed_thumbnail;
  $("#setSkip").checked = !!d.skip_existing;
  $("#setSplit").checked = !!d.split_chapters;
  $("#setConcurrency").value = INFO.concurrency;
  $("#setToken").value = "";
  $("#setToken").placeholder = INFO.auth_required
    ? "token is set - saving blank DISABLES auth"
    : "not set - auth disabled";
  $("#dlFormat").value = d.format;
  $("#dlQuality").value = d.quality;
  $("#dlNormalize").checked = !!d.normalize;
  $("#dlSmartTags").checked = !!d.smart_tags;
  $("#dlSplit").checked = !!d.split_chapters;
  $("#sysInfo").textContent =
    `musicbox ${INFO.version} · yt-dlp ${INFO.ytdlp} · ffmpeg ${INFO.ffmpeg} · python ${INFO.python} · data ${INFO.data_dir}`;
  const host = location.origin;
  $("#davUrl").value = `${host}/dav`;
  $("#shortcutUrl").value = `${host}/api/fetch?url=<link>&token=${TOKEN || "<token>"}`;
  $("#smbHint").value = DESTS.map((d) => d.check?.path || d.path).join("  |  ");
  $("#updateStatus").textContent = INFO.update?.detail ? `last update: ${INFO.update.detail}` : "";
}
$("#setSave").addEventListener("click", async () => {
  try {
    await api("/api/settings", {
      method: "PUT",
      body: {
        format: $("#setFormat").value,
        quality: String($("#setQuality").value),
        naming: $("#setNaming").value,
        normalize: $("#setNormalize").checked,
        smart_tags: $("#setSmartTags").checked,
        embed_thumbnail: $("#setThumb").checked,
        skip_existing: $("#setSkip").checked,
        split_chapters: $("#setSplit").checked,
        destination: $("#setDest").value,
        concurrency: Number($("#setConcurrency").value),
      },
    });
    toast("Defaults saved");
    await refreshInfo();
  } catch (e) {
    toast(e.message, "err");
  }
});
$("#tokenSave").addEventListener("click", async () => {
  const t = $("#setToken").value.trim();
  if (!t && INFO.auth_required && !confirm("Save a blank token? This disables authentication for the whole library.")) {
    return;
  }
  try {
    await api("/api/settings", { method: "PUT", body: { token: t } });
    localStorage.setItem("musicbox.token", t);
    TOKEN = t;
    toast(t ? "Token saved" : "Auth disabled");
    await refreshInfo();
  } catch (e) {
    toast(e.message, "err");
  }
});
$("#updateBtn").addEventListener("click", async () => {
  $("#updateBtn").disabled = true;
  $("#updateStatus").textContent = "updating yt-dlp…";
  try {
    await api("/api/selfupdate", { method: "POST" });
    setTimeout(async () => {
      await refreshInfo();
      $("#updateStatus").textContent = `${INFO.update?.detail || "done"} — restart the app to load it`;
      $("#updateBtn").disabled = false;
    }, 15000);
  } catch (e) {
    $("#updateStatus").textContent = e.message;
    $("#updateBtn").disabled = false;
  }
});
async function loadStats() {
  try {
    const s = await api("/api/stats");
    $("#hstatus").textContent = s.destinations
      .map((d) => `${d.name}: ${d.files} files`)
      .join(" · ");
  } catch (_) {}
}
async function refreshInfo() {
  INFO = await api("/api/info");
  fillSettings();
}

/* ---------------- live feed ---------------- */
function connect() {
  if (es) es.close();
  es = new EventSource(`/api/events?token=${encodeURIComponent(TOKEN)}`);
  es.addEventListener("queue", (ev) => {
    const data = JSON.parse(ev.data);
    JOBS = data.jobs;
    renderJobs();
  });
  es.onerror = () => {
    if (es.readyState === EventSource.CLOSED) setTimeout(connect, 5000);
  };
}

/* ---------------- boot ---------------- */
async function boot() {
  INFO = await api("/api/info");
  const { destinations, default: def } = await api("/api/destinations");
  DESTS = destinations;
  fillDestSelect($("#dlDest"), def);
  fillDestSelect($("#libDest"), def);
  fillDestSelect($("#subDest"), def);
  fillDestSelect($("#setDest"), def);
  fillSettings();
  connect();
  const snap = await api("/api/jobs");
  JOBS = snap.jobs;
  renderJobs();
  loadStats();
}

const params = new URLSearchParams(location.search);
if (params.get("url")) {
  $("#targets").value = params.get("url");
}
boot().catch((e) => {
  if (e.message !== "unauthorized") {
    showGate(`Could not reach the server: ${e.message}`);
  }
});
