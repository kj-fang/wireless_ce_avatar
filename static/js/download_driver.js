(() => {
  const cfg = JSON.parse(document.getElementById("page-config").textContent);
  const token = document.querySelector('meta[name="dd-token"]').content;
  const $ = (id) => document.getElementById(id);
  let pollTimer = null;

  async function api(path, options = {}) {
    let response;
    try {
      response = await fetch(cfg.base_url + path, {
        ...options,
        headers: { "X-DD-Token": token, "Content-Type": "application/json" },
      });
    } catch (e) {
      // Network-level failure: callers get the same shape as an HTTP error, so they restore their controls.
      return { ok: false, status: 0, body: {
        title: "Connection Error", message: "Cannot reach Avatar. Check that it is still running.", severity: "error" } };
    }
    let body = null;
    try { body = await response.json(); } catch (e) { /* non-JSON error body */ }
    return { ok: response.ok, status: response.status, body };
  }

  function fillSelect(select, values) {
    for (const value of values) select.add(new Option(value, value));
  }

  // Mirrors the Tkinter archive row: offered for Free/DDD only, and never without a usable inbox.
  function updateArchiveState() {
    const driver = $("driver").value;
    const allowed = cfg.archive_types.includes(driver) && cfg.inbox_ok;
    let label = driver === "DDD" ? "Archive DDDPlayer" : "Archive PDBs";
    if (!cfg.inbox_ok) {
      label += " (inbox unreachable)";
      $("archive").checked = false;
    }
    $("archive-label").textContent = label;
    $("archive").disabled = !allowed;
    const inputsOn = allowed && $("archive").checked;
    for (const id of ["customer", "ticket", "note"]) $(id).disabled = !inputsOn;
    $("archive-help").style.display = cfg.inbox_ok ? "none" : "flex";
  }

  // Explorer asks Windows for credentials; the page re-reads the shared config when the user comes back.
  let awaitingSignIn = false;

  async function onArchiveConnect() {
    const { ok, body } = await api("api/archive/connect", { method: "POST", body: "{}" });
    if (ok) {
      awaitingSignIn = true;
      $("archive-help-text").textContent = "Sign in in the Explorer window, then come back here.";
    } else if (body) {
      $("archive-help-text").textContent = body.message || "Cannot open the share.";
    }
  }

  async function onArchiveRetry() {
    awaitingSignIn = false;
    $("archive-retry").disabled = true;
    $("archive-help-text").textContent = "Checking...";
    const { ok, body } = await api("api/archive/recheck", { method: "POST", body: "{}" });
    $("archive-retry").disabled = false;
    cfg.inbox_ok = ok && !!body && body.inbox_ok === true;
    $("archive-help-text").textContent = "Still cannot reach the Anubis share.";
    updateArchiveState();
  }

  async function onOpenFolder() {
    const { ok, body } = await api("api/open-folder", { method: "POST", body: "{}" });
    if (!ok && body) $("status").textContent = body.message || "Cannot open the folder";
  }

  function showResult(severity, title, body, canOpenFolder) {
    const box = $("result");
    box.className = severity;
    box.style.display = "block";
    $("result-title").textContent = title;
    $("result-body").textContent = body;
    for (const old of box.querySelectorAll("button")) old.remove();
    if (canOpenFolder) {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = "Open folder";
      button.addEventListener("click", onOpenFolder);
      box.appendChild(button);
    }
  }

  let lastP = 0;
  let stageName = "idle";
  let soulTimer = null;

  // Floats a wisp out of the mummy's head to Anubis's hand, or into the coffin for the final soul.
  function spawnSoul(target) {
    const stage = $("stage");
    const toCoffin = target === "coffin";
    const sr = stage.getBoundingClientRect();
    const from = stage.querySelector(".mummy").getBoundingClientRect();
    const anubis = stage.querySelector(".anubis");
    const dest = (toCoffin ? stage.querySelector(".coffin") : anubis).getBoundingClientRect();
    const startX = from.left - sr.left + 20, startY = 83; // wisp centre, above the mummy's head
    const dx = (toCoffin ? dest.left - sr.left + dest.width / 2 : dest.left - sr.left + 8) - startX;
    const dy = startY - (toCoffin ? 50 : 42);

    const wisp = stage.querySelector(".soul-tpl").cloneNode(true);
    wisp.setAttribute("class", "wisp");
    wisp.style.left = (startX - 11) + "px";
    wisp.style.bottom = (startY - 13) + "px";
    stage.appendChild(wisp);

    // Leaning forward (clockwise) makes the tail trail behind, so the wisp reads as flying right.
    const move = (x, y, scale, opacity, offset, tilt) => ({
      transform: `translate(${x}px, ${y}px) rotate(${tilt}deg) scale(${scale})`, opacity, offset,
    });
    const duration = toCoffin ? 1600 : 1400;
    const run = wisp.animate([
      move(0, 4, 0.3, 0, 0, 0),
      move(dx * 0.08, -16, 1, 1, 0.2, 22),
      move(dx * (toCoffin ? 1 : 0.6), -22, 1.05, 1, 0.6, 26),
      move(dx, dy, toCoffin ? 0.25 : 0.3, 0, 1, toCoffin ? 0 : 38),
    ], { duration, easing: "ease-in-out", fill: "forwards" });
    run.onfinish = () => wisp.remove();

    if (!toCoffin) {
      setTimeout(() => anubis.animate(
        [{ filter: "none" }, { filter: "drop-shadow(0 0 8px rgba(232,184,74,1)) brightness(1.25)" }, { filter: "none" }],
        { duration: 450 }), duration * 0.8);
    }
  }

  function syncSouls(stage) {
    const active = stage === "running" || stage === "scanning";
    if (active && !soulTimer) {
      spawnSoul("anubis");
      soulTimer = setInterval(() => spawnSoul("anubis"), 3000);
    } else if (!active && soulTimer) {
      clearInterval(soulTimer);
      soulTimer = null;
    }
    if (stage === "done" && stageName !== "done") setTimeout(() => spawnSoul("coffin"), 550);
  }

  function setStage(stage, p) {
    lastP = p;
    const el = $("stage");
    el.className = "soul-stage " + stage;
    el.style.setProperty("--p", p);
    syncSouls(stage);
    stageName = stage;
  }

  // Upuaut leads the mummy, which stops short of Anubis until the job is really done.
  function setBar(progress) {
    const bar = $("bar");
    if (progress.stage === "zip" && progress.total > 0) {
      bar.max = progress.total;
      bar.value = progress.current;
      setStage("running", 0.9 * progress.current / progress.total);
    } else if (progress.stage === "archive") {
      bar.value = bar.max;
      setStage("running", 0.93);
    } else {
      bar.removeAttribute("value"); // indeterminate while scanning
      setStage("scanning", 0);
    }
  }

  function setRunning(running) {
    $("start").disabled = running;
    $("browse").disabled = running;
  }

  async function poll() {
    const { ok, body } = await api("api/status");
    if (!ok || !body) return;
    if (body.status === "running") {
      setRunning(true);
      $("status").textContent = body.message || "";
      setBar(body.progress || {});
      return;
    }
    clearInterval(pollTimer);
    pollTimer = null;
    setRunning(false);
    $("bar").value = 0;
    $("bar").max = 100;
    if (body.status === "done" || body.status === "failed") {
      $("status").textContent = body.message || "";
      showResult(body.severity, body.title, body.report, body.has_zip);
      if (body.status === "done" && body.severity !== "error") setStage("done", 1);
      else setStage("failed", lastP);
    } else {
      setStage("idle", 0);
    }
  }

  function startPolling() {
    setRunning(true);
    if (!pollTimer) pollTimer = setInterval(poll, 500);
    poll();
  }

  async function onBrowse() {
    $("browse").disabled = true;
    const { ok, body } = await api("api/browse", { method: "POST", body: "{}" });
    $("browse").disabled = false;
    if (ok && body && body.path) $("path").value = body.path;
    else if (!ok && body) showResult(body.severity || "error", body.title || "Error", body.message || "");
  }

  async function onStart() {
    $("result").style.display = "none";
    const payload = {
      base_path: $("path").value,
      driver_type: $("driver").value,
      win_type: $("win").value,
      archive: $("archive").checked && !$("archive").disabled,
      customer: $("customer").value,
      ticket: $("ticket").value,
      note: $("note").value,
    };
    const { ok, body } = await api("api/start", { method: "POST", body: JSON.stringify(payload) });
    if (!ok) {
      showResult((body && body.severity) || "error", (body && body.title) || "Error",
                 (body && body.message) || "Request failed");
      if (body && (body.code === "inbox_unreachable" || body.code === "inbox_unknown")) {
        // The path is known but the share does not answer: offer Connect/Retry instead of only the error.
        cfg.inbox_ok = false;
        $("archive-help-text").textContent = "Archiving needs access to the Anubis share.";
        updateArchiveState();
      }
      return;
    }
    $("status").textContent = "Starting...";
    setStage("scanning", 0);
    startPolling();
  }

  fillSelect($("driver"), cfg.driver_types);
  fillSelect($("win"), cfg.win_types);
  for (const name of cfg.customers) $("customers").appendChild(new Option(name, name));
  for (const [text, href] of cfg.links) {
    const link = document.createElement("a");
    link.href = href;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = text;
    $("links").appendChild(link);
  }
  $("output-dir").textContent = cfg.output_dir;

  // Saved choice wins, otherwise follow the OS setting.
  function applyTheme(theme) {
    document.documentElement.dataset.theme = theme;
    $("theme").setAttribute("aria-checked", String(theme === "light"));
  }
  let savedTheme = null;
  try { savedTheme = localStorage.getItem("dd-theme"); } catch (e) { /* storage blocked */ }
  applyTheme(savedTheme === "light" || savedTheme === "dark" ? savedTheme
    : (matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark"));
  $("theme").addEventListener("click", () => {
    const next = document.documentElement.dataset.theme === "light" ? "dark" : "light";
    applyTheme(next);
    try { localStorage.setItem("dd-theme", next); } catch (e) { /* storage blocked */ }
  });

  $("driver").addEventListener("change", updateArchiveState);
  $("archive").addEventListener("change", updateArchiveState);
  $("browse").addEventListener("click", onBrowse);
  $("archive-connect").addEventListener("click", onArchiveConnect);
  $("archive-retry").addEventListener("click", onArchiveRetry);
  window.addEventListener("focus", () => { if (awaitingSignIn && !cfg.inbox_ok) onArchiveRetry(); });
  $("start").addEventListener("click", onStart);
  updateArchiveState();
  api("api/status").then(({ body }) => {
    if (body && body.status === "running") startPolling();
  });
})();
