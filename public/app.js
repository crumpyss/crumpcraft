(() => {
  "use strict";

  const DEMO_STORAGE_KEY = "crumpcraft_demo_requests_v1";

  const state = {
    previewMode: false,
    forcePreview: new URLSearchParams(window.location.search).get("demo") === "1",
    statusData: null,
    requests: [],
    uptimeBaseSeconds: null,
    uptimeFetchedAtMs: 0,
    activeJobId: null,
    jobPollTimer: null,
    refreshTimer: null,
    demoState: createInitialDemoState(),
  };

  function createInitialDemoState() {
    return {
      server: {
        online: true,
        host: "mc.example.lan",
        port: 25565,
        flavor: "Spigot",
        version: "1.21.3",
        latest_version: "1.21.4",
        update_available: true,
        build_method: "BuildTools.jar",
        server_jar: "spigot-1.21.3.jar",
        mc_dir: "/opt/minecraft/buildtools",
        buildtools_present: true,
        buildtools_updated_at: "2026-12-01T18:20:00Z",
        motd: "CrumpCraft Survival — Welcome, friends!",
        latency_ms: 4,
        uptime_seconds: 192845,
        started_at: new Date(Date.now() - 192845 * 1000).toISOString(),
        players: {
          online: 2,
          max: 20,
          list: ["SteveBuilds", "AlexBuilder"],
        },
        memory: {
          jvm_mb: 2450,
          host_used_mb: 5120,
          host_total_mb: 16384,
        },
        disk: {
          free_gb: 142.6,
          total_gb: 250.0,
        },
      },
      plugins: [
        {
          name: "EssentialsX",
          filename: "EssentialsX-2.20.1.jar",
          version: "2.20.1",
          latest_version: "2.21.0",
          update_available: true,
          auto_updatable: true,
          source: "modrinth",
          description: "Essential commands (/home, /spawn, /tpa, kits).",
          download_url: "https://modrinth.com/plugin/essentialsx",
        },
        {
          name: "LuckPerms",
          filename: "LuckPerms-Bukkit-5.4.141.jar",
          version: "5.4.141",
          latest_version: "5.4.150",
          update_available: true,
          auto_updatable: true,
          source: "modrinth",
          description: "Permissions and player rank management.",
          download_url: "https://modrinth.com/plugin/luckperms",
        },
        {
          name: "WorldEdit",
          filename: "worldedit-bukkit-7.3.9.jar",
          version: "7.3.9",
          latest_version: "7.3.9",
          update_available: false,
          auto_updatable: true,
          source: "modrinth",
          description: "In-game map editor and building wand.",
          download_url: "https://modrinth.com/plugin/worldedit",
        },
        {
          name: "GriefPrevention",
          filename: "GriefPrevention-16.18.4.jar",
          version: "16.18.4",
          latest_version: "16.18.4",
          update_available: false,
          auto_updatable: true,
          source: "spiget",
          description: "Golden shovel land claims to protect builds.",
          download_url: "https://www.spigotmc.org/resources/1884/",
        },
      ],
    };
  }

  // ---------- Helpers ----------
  function escapeHtml(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function safeHttpUrl(raw) {
    if (!raw) return "";
    try {
      const parsed = new URL(String(raw));
      if (parsed.protocol === "http:" || parsed.protocol === "https:") {
        return parsed.href;
      }
    } catch (_) {
      return "";
    }
    return "";
  }

  function formatDuration(totalSeconds) {
    if (totalSeconds === null || totalSeconds === undefined || Number.isNaN(totalSeconds)) {
      return "—";
    }
    const sec = Math.max(0, Math.floor(totalSeconds));
    const days = Math.floor(sec / 86400);
    const hours = Math.floor((sec % 86400) / 3600);
    const mins = Math.floor((sec % 3600) / 60);
    const rem = sec % 60;
    const parts = [];
    if (days > 0) parts.push(`${days}d`);
    parts.push(`${String(hours).padStart(2, "0")}h`);
    parts.push(`${String(mins).padStart(2, "0")}m`);
    parts.push(`${String(rem).padStart(2, "0")}s`);
    return parts.join(" ");
  }

  function formatShortDate(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    return d.toLocaleString();
  }

  function $(id) {
    return document.getElementById(id);
  }

  // ---------- API Layer ----------
  async function apiFetch(path, options = {}) {
    if (window.location.protocol === "file:" || state.forcePreview) {
      throw new Error("PREVIEW_ONLY");
    }
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 45000);
    try {
      const res = await fetch(path, {
        ...options,
        signal: controller.signal,
        headers: {
          "Content-Type": "application/json",
          ...(options.headers || {}),
        },
      });
      const text = await res.text();
      let json = null;
      try {
        json = text ? JSON.parse(text) : {};
      } catch (_) {
        throw new Error(`Invalid JSON from ${path}`);
      }
      if (!res.ok) {
        const msg = json && json.error ? json.error : `HTTP ${res.status}`;
        throw new Error(msg);
      }
      return json;
    } finally {
      clearTimeout(timeout);
    }
  }

  function loadDemoRequests() {
    try {
      const raw = localStorage.getItem(DEMO_STORAGE_KEY);
      if (raw) {
        const parsed = JSON.parse(raw);
        if (Array.isArray(parsed)) return parsed;
      }
    } catch (_) {
      // ignore storage errors
    }
    return [
      {
        id: "demo-1",
        title: "Player Graves / Tombstones",
        category: "plugin",
        description: "When someone dies, put their loot in a chest/grave at their death spot so it doesn't despawn after 5 minutes.",
        reference_url: "https://modrinth.com/plugin/graves",
        author: "Player",
        status: "submitted_to_agents",
        created_at: new Date(Date.now() - 86400 * 1000).toISOString(),
        forgejo_issue_number: null,
        forgejo_issue_url: "",
      },
    ];
  }

  function saveDemoRequests(items) {
    try {
      localStorage.setItem(DEMO_STORAGE_KEY, JSON.stringify(items));
    } catch (_) {
      // ignore storage errors
    }
  }

  // ---------- Data Loading ----------
  async function loadAllData() {
    try {
      const data = await apiFetch("/api/status");
      state.previewMode = false;
      state.statusData = data;
      $("preview-banner").classList.add("hidden");
      $("btn-toggle-demo").textContent = "Switch to Preview Mode";
      const reqRes = await apiFetch("/api/requests");
      state.requests = Array.isArray(reqRes.requests) ? reqRes.requests : [];
      // Someone else (or the auto-restart) started a job: follow it so buttons stay greyed out.
      const running = data.server && data.server.active_job;
      if (running && running.job_id && !state.activeJobId) {
        state.activeJobId = running.job_id;
        showJobConsole(running.title, "RUNNING", "badge-gold", ["Already running..."]);
        pollJob(running.job_id, running.title);
      }
    } catch (_) {
      state.previewMode = true;
      state.statusData = {
        ...state.demoState,
        checked_at: new Date().toISOString(),
      };
      $("preview-banner").classList.remove("hidden");
      $("btn-toggle-demo").textContent = state.forcePreview ? "Exit Preview Mode" : "Retry Live Mode";
      state.requests = loadDemoRequests();
    }

    syncUptimeAnchor();
    renderAll();
  }

  function syncUptimeAnchor() {
    const srv = state.statusData && state.statusData.server;
    if (srv && srv.online && typeof srv.uptime_seconds === "number") {
      state.uptimeBaseSeconds = srv.uptime_seconds;
      state.uptimeFetchedAtMs = Date.now();
    } else {
      state.uptimeBaseSeconds = null;
    }
  }

  // ---------- Rendering ----------
  function isBusy() {
    const srv = (state.statusData && state.statusData.server) || {};
    return Boolean(state.activeJobId || srv.active_job);
  }

  function serverVersionLabel() {
    const srv = (state.statusData && state.statusData.server) || {};
    return srv.version && srv.version !== "Unknown" ? `Minecraft ${srv.version}` : "this Minecraft version";
  }

  function pluginState(p) {
    if (p.pending_restart) return "pending";
    if (p.state) return p.state;
    if (p.update_available && p.auto_updatable) return "update";
    if (p.latest_version) return "uptodate";
    return "unchecked";
  }

  function devTeamRequestOpen(target) {
    const title = `Update the server to ${target}`;
    return state.requests.some((r) => r.title === title && !["completed", "done", "closed", "rejected"].includes(String(r.status || "").toLowerCase()));
  }

  function renderAll() {
    if (!state.statusData) return;
    renderHeaderAndStats();
    renderUpdatesTab();
    renderRequestsTab();
  }

  function renderHeaderAndStats() {
    const srv = state.statusData.server || {};
    const plugins = Array.isArray(state.statusData.plugins) ? state.statusData.plugins : [];

    const addr = `${srv.host || "mc.example.lan"}:${srv.port || 25565}`;
    $("server-addr-label").textContent = addr;
    $("info-host").textContent = addr;

    const pill = $("header-status-pill");
    const pillText = $("header-status-text");
    pill.classList.remove("status-online", "status-offline", "status-checking");
    if (srv.online) {
      pill.classList.add("status-online");
      pillText.textContent = "Online";
      $("stat-status").textContent = "Online";
      $("stat-status").style.color = "#86efac";
    } else {
      pill.classList.add("status-offline");
      pillText.textContent = "Offline";
      $("stat-status").textContent = "Offline";
      $("stat-status").style.color = "#fca5a5";
    }

    $("stat-flavor-badge").textContent = srv.flavor || "Spigot";
    $("stat-version-line").textContent = `Minecraft ${srv.version || "Unknown"}${srv.update_available && srv.latest_version ? ` (Latest: ${srv.latest_version})` : ""}`;

    updateLiveUptimeDisplay();
    $("stat-uptime-since").textContent = srv.started_at ? `Started: ${formatShortDate(srv.started_at)}` : "Process uptime unavailable";

    const players = srv.players || { online: 0, max: 20, list: [] };
    const pOnline = players.online || 0;
    const pMax = players.max || 20;
    $("stat-players").textContent = `${pOnline} / ${pMax}`;
    $("stat-ping").textContent = srv.latency_ms !== null && srv.latency_ms !== undefined ? `Ping ${srv.latency_ms} ms` : "Ping — ms";
    const pctPlayers = pMax > 0 ? Math.min(100, Math.round((pOnline / pMax) * 100)) : 0;
    $("players-xp-fill").style.width = `${pctPlayers}%`;

    const mem = srv.memory || {};
    if (mem.jvm_mb && mem.host_total_mb) {
      $("stat-memory").textContent = `${mem.jvm_mb} MB JVM`;
      const memPct = Math.min(100, Math.round((mem.jvm_mb / mem.host_total_mb) * 100));
      $("memory-xp-fill").style.width = `${memPct}%`;
    } else if (mem.host_used_mb && mem.host_total_mb) {
      $("stat-memory").textContent = `${mem.host_used_mb} / ${mem.host_total_mb} MB`;
      const memPct = Math.min(100, Math.round((mem.host_used_mb / mem.host_total_mb) * 100));
      $("memory-xp-fill").style.width = `${memPct}%`;
    } else {
      $("stat-memory").textContent = "—";
      $("memory-xp-fill").style.width = "0%";
    }

    const disk = srv.disk || {};
    $("stat-disk-free").textContent = disk.free_gb !== undefined && disk.free_gb !== null ? `Disk: ${disk.free_gb} GB free` : "Disk: —";

    $("info-motd").textContent = srv.motd || "—";
    const canEditMotd = !state.previewMode && typeof srv.motd_config === "string";
    $("btn-motd-edit").classList.toggle("hidden", !canEditMotd || !$("motd-form").classList.contains("hidden"));
    $("btn-restart-server").classList.toggle("hidden", state.previewMode || !srv.restart_available);
    $("btn-restart-server").disabled = isBusy();
    $("btn-motd-save").disabled = isBusy();
    $("btn-motd-save-restart").disabled = isBusy();
    $("info-mc-dir").textContent = srv.mc_dir || "—";
    $("info-server-jar").textContent = srv.server_jar || "Not detected";
    $("info-buildtools").textContent = srv.buildtools_present
      ? `Present${srv.buildtools_updated_at ? ` (updated ${formatShortDate(srv.buildtools_updated_at)})` : ""}`
      : "Not found in MC_DIR";

    const pluginUpdatesCount = plugins.filter((p) => pluginState(p) === "update").length;
    const totalUpdates = pluginUpdatesCount + (srv.update_available ? 1 : 0);
    $("info-plugins-summary").textContent = `${plugins.length} installed (${pluginUpdatesCount} update${pluginUpdatesCount === 1 ? "" : "s"} available)`;
    $("last-checked-label").textContent = `Updated: ${formatShortDate(state.statusData.checked_at)}`;

    const tabBadge = $("tab-updates-badge");
    const alertBanner = $("updates-alert-banner");
    if (totalUpdates > 0) {
      tabBadge.textContent = String(totalUpdates);
      tabBadge.classList.remove("hidden");
      alertBanner.classList.remove("hidden");
      $("updates-alert-text").textContent =
        `${srv.update_available ? "Server core + " : ""}${pluginUpdatesCount} plugin${pluginUpdatesCount === 1 ? "" : "s"} ha${totalUpdates === 1 ? "s" : "ve"} updates ready.`;
    } else {
      tabBadge.classList.add("hidden");
      alertBanner.classList.add("hidden");
    }

    // Online players list
    const list = Array.isArray(players.list) ? players.list : [];
    $("online-count-chip").textContent = `${pOnline} online`;
    const playersContainer = $("players-list");
    if (!srv.online) {
      playersContainer.innerHTML = `<p class="empty-hint">Server is offline.</p>`;
    } else if (list.length === 0) {
      playersContainer.innerHTML = pOnline > 0
        ? `<p class="empty-hint">${pOnline} player(s) online (names hidden by server settings).</p>`
        : `<p class="empty-hint">No players online right now.</p>`;
    } else {
      playersContainer.innerHTML = list
        .map((name) => {
          const initial = escapeHtml(String(name).slice(0, 1).toUpperCase() || "?");
          return `<div class="player-chip"><span class="player-head" aria-hidden="true">${initial}</span><span>${escapeHtml(name)}</span></div>`;
        })
        .join("");
    }
  }

  function updateLiveUptimeDisplay() {
    if (state.uptimeBaseSeconds === null) {
      $("stat-uptime").textContent = "—";
      return;
    }
    const elapsed = (Date.now() - state.uptimeFetchedAtMs) / 1000;
    $("stat-uptime").textContent = formatDuration(state.uptimeBaseSeconds + elapsed);
  }

  function renderUpdatesTab() {
    const srv = state.statusData.server || {};
    const plugins = Array.isArray(state.statusData.plugins) ? state.statusData.plugins : [];

    $("core-name").textContent = `${srv.flavor || "Spigot"} (${srv.build_method || "BuildTools"})`;
    $("core-installed").textContent = srv.version || "Unknown";
    $("core-latest").textContent = srv.latest_version || "Click Check for Updates";
    $("core-method").textContent = srv.build_method || "BuildTools.jar";

    const coreBadge = $("core-status-badge");
    const updateServerBtn = $("btn-update-server");
    // Server core updates are off unless the backend enables them (MC_SERVER_UPDATES=on).
    const coreReady = srv.server_updates_enabled && !srv.server_update_blocker;
    const askSent = !coreReady && devTeamRequestOpen(srv.latest_version || "the latest version");
    updateServerBtn.textContent = coreReady ? "1-Click Update Server" : askSent ? "Sent to Dev Team ✓" : "Ask Dev Team";
    const note = srv.server_updates_enabled && srv.server_update_blocker ? srv.server_update_blocker : srv.update_check_note || "";
    $("core-note").textContent = note;
    $("core-note").classList.toggle("hidden", !note);
    coreBadge.classList.remove("tag-ok", "tag-update", "tag-neutral");
    if (srv.update_available) {
      coreBadge.classList.add("tag-update");
      coreBadge.textContent = "Update Available";
      updateServerBtn.disabled = false;
    } else if (srv.latest_version) {
      coreBadge.classList.add("tag-ok");
      coreBadge.textContent = "Up to Date";
      updateServerBtn.disabled = true;
    } else {
      coreBadge.classList.add("tag-neutral");
      coreBadge.textContent = "Not Checked";
      updateServerBtn.disabled = true;
    }
    if (isBusy() || askSent || state.askingDevTeam) updateServerBtn.disabled = true;

    const query = ($("plugin-search").value || "").trim().toLowerCase();
    const filter = $("plugin-filter").value;

    const filtered = plugins.filter((p) => {
      const matchesQuery =
        !query ||
        (p.name || "").toLowerCase().includes(query) ||
        (p.filename || "").toLowerCase().includes(query) ||
        (p.description || "").toLowerCase().includes(query);
      if (!matchesQuery) return false;
      if (filter === "updates") return ["update", "duplicate", "pending"].includes(pluginState(p));
      if (filter === "uptodate") return pluginState(p) === "uptodate";
      return true;
    });

    $("plugins-count").textContent = String(plugins.length);
    const anyAutoUpdate = plugins.some((p) => {
      const st = pluginState(p);
      return st === "update" || st === "duplicate";
    });
    const busy = isBusy();
    for (const id of ["btn-update-all", "btn-banner-update-all"]) {
      $(id).disabled = !anyAutoUpdate || busy;
      $(id).textContent = busy ? "Working…" : "Update All Plugins";
    }

    const container = $("plugins-list");
    if (filtered.length === 0) {
      container.innerHTML = `<p class="empty-hint">No plugins match your current filter.</p>`;
      return;
    }

    container.innerHTML = filtered
      .map((plugin) => {
        const hasUpdate = Boolean(plugin.update_available);
        const pending = Boolean(plugin.pending_restart);
        const st = pluginState(plugin);
        const safeUrl = safeHttpUrl(plugin.download_url);
        const autoRestart = Boolean((state.statusData && state.statusData.server && state.statusData.server.auto_restart_when_empty));
        const latest = plugin.latest_version ? ` (v${escapeHtml(plugin.latest_version)})` : "";
        const TAGS = {
          pending: `<span class="status-tag tag-pending">⏳ Installs ${autoRestart ? "automatically when nobody's online" : "on next restart"}${plugin.pending_version ? ` (v${escapeHtml(plugin.pending_version)})` : ""}</span>`,
          update: `<span class="status-tag tag-update">Update Ready${latest}</span>`,
          uptodate: `<span class="status-tag tag-ok">Up to Date</span>`,
          duplicate: `<span class="status-tag tag-pending">Extra copy, Update All fixes it</span>`,
          waiting: `<span class="status-tag tag-neutral">Waiting for a ${escapeHtml(serverVersionLabel())} build</span>`,
          paid: `<span class="status-tag tag-neutral">Paid plugin: new version${latest}</span>`,
          nosource: `<span class="status-tag tag-neutral">Not listed online</span>`,
          broken: `<span class="status-tag tag-manual">Doesn't load</span>`,
          error: `<span class="status-tag tag-neutral">Will retry check</span>`,
          unchecked: `<span class="status-tag tag-neutral">Checking…</span>`,
        };
        const statusTag = TAGS[st] || TAGS.unchecked;

        // No "check manually" buttons: every state is handled automatically, except a paid
        // plugin's new version, which only the buyer's SpigotMC account can download.
        let actionHtml = "";
        if (st === "update" && !pending) {
          actionHtml = `<button class="mc-btn mc-btn-emerald mc-btn-small js-update-plugin" data-filename="${escapeHtml(plugin.filename)}" data-name="${escapeHtml(plugin.name)}" data-version="${escapeHtml(plugin.latest_version || "")}" type="button" ${isBusy() ? "disabled" : ""}>1-Click Update</button>`;
        } else if (st === "paid" && safeUrl) {
          actionHtml = `<a class="mc-btn mc-btn-stone mc-btn-small" href="${escapeHtml(safeUrl)}" target="_blank" rel="noopener noreferrer">Get it on SpigotMC</a>`;
        }

        return `
          <article class="plugin-card ${st === "update" || st === "duplicate" ? "has-update" : ""}">
            <div>
              <div class="plugin-top">
                <div>
                  <div class="plugin-name">${escapeHtml(plugin.name)}</div>
                  <div class="plugin-file mono">${escapeHtml(plugin.filename)}</div>
                </div>
                ${statusTag}
              </div>
              <p class="plugin-desc" style="margin-top:0.5rem;">${escapeHtml(plugin.description || "Installed Bukkit/Spigot/Paper plugin.")}</p>
              ${plugin.note ? `<p class="plugin-desc plugin-note">${escapeHtml(plugin.note)}</p>` : ""}
            </div>
            <div class="plugin-footer">
              <div class="plugin-versions mono">
                <span>v${escapeHtml(plugin.version || "?")}</span>
                ${hasUpdate && plugin.latest_version ? `<span>&rarr;</span><strong>v${escapeHtml(plugin.latest_version)}</strong>` : ""}
              </div>
              ${actionHtml}
            </div>
          </article>
        `;
      })
      .join("");
  }

  function renderRequestsTab() {
    const reqs = state.requests || [];
    $("requests-count-badge").textContent = `${reqs.length} total`;
    const tabBadge = $("tab-requests-badge");
    const openCount = reqs.filter((r) => r.status !== "completed").length;
    if (openCount > 0) {
      tabBadge.textContent = String(openCount);
      tabBadge.classList.remove("hidden");
    } else {
      tabBadge.classList.add("hidden");
    }

    const container = $("requests-list");
    if (reqs.length === 0) {
      container.innerHTML = `<p class="empty-hint">No requests yet. Use the form to send your first idea!</p>`;
      return;
    }

    const statusBadgeClass = {
      queued: "badge-gold",
      submitted_to_agents: "badge-diamond",
      in_progress: "badge-diamond",
      completed: "badge-emerald",
    };

    const statusLabel = {
      queued: "Queued",
      submitted_to_agents: "Sent to AI Team",
      in_progress: "In Progress",
      completed: "Done",
    };

    container.innerHTML = reqs
      .map((req) => {
        const badgeCls = statusBadgeClass[req.status] || "badge-stone";
        const label = statusLabel[req.status] || req.status || "Queued";
        const refUrl = safeHttpUrl(req.reference_url);
        const issueUrl = safeHttpUrl(req.forgejo_issue_url);
        return `
          <article class="request-item">
            <div class="request-item-top">
              <span class="request-title">${escapeHtml(req.title)}</span>
              <span class="pixel-badge ${badgeCls}">${escapeHtml(label)}</span>
            </div>
            <p class="request-desc">${escapeHtml(req.description)}</p>
            <div class="request-meta">
              <span>Type: <strong>${escapeHtml(req.category || "plugin")}</strong></span>
              <span>By: <strong>${escapeHtml(req.author || "Player")}</strong></span>
              <span>${escapeHtml(formatShortDate(req.created_at))}</span>
              ${refUrl ? `<a href="${escapeHtml(refUrl)}" target="_blank" rel="noopener noreferrer">Plugin Link</a>` : ""}
              ${issueUrl ? `<a href="${escapeHtml(issueUrl)}" target="_blank" rel="noopener noreferrer">Issue #${escapeHtml(req.forgejo_issue_number)}</a>` : ""}
            </div>
          </article>
        `;
      })
      .join("");
  }

  // ---------- Actions ----------
  function showJobConsole(title, statusText, badgeClass, lines) {
    $("job-console-panel").classList.remove("hidden");
    $("job-title").textContent = title;
    const badge = $("job-status-badge");
    badge.className = `pixel-badge ${badgeClass}`;
    badge.textContent = statusText;
    const out = $("job-log-output");
    out.textContent = Array.isArray(lines) ? lines.join("\n") : String(lines || "");
    out.scrollTop = out.scrollHeight;
  }

  async function runCheckUpdates() {
    const btn = $("btn-check-updates");
    btn.disabled = true;
    btn.textContent = "Checking...";
    try {
      if (state.previewMode) {
        await new Promise((r) => setTimeout(r, 350));
        state.statusData = { ...state.demoState, checked_at: new Date().toISOString() };
        renderAll();
      } else {
        const res = await apiFetch("/api/plugins/check-updates", { method: "POST", body: JSON.stringify({ force: true }) });
        state.statusData = res;
        syncUptimeAnchor();
        renderAll();
      }
    } catch (err) {
      showJobConsole("Update Check Error", "FAILED", "badge-redstone", [err.message]);
    } finally {
      btn.disabled = false;
      btn.textContent = "Check for Updates";
    }
  }

  async function runDemoUpdate(kind, targetName, filename) {
    const steps = [];
    if (kind === "plugin") {
      steps.push(`[anvil] Starting 1-click plugin update for ${targetName} (${filename})...`);
      steps.push(`[backup] Backing up plugins/${filename} -> backups/2026-12-04/${filename}`);
      steps.push(`[download] Fetching latest JAR from Modrinth/Spiget...`);
      steps.push(`[verify] plugin.yml name matches and the version is newer.`);
      steps.push(`[staged] Saved to plugins/update/${filename}. Installs on next restart.`);
    } else if (kind === "server") {
      steps.push(`[anvil] Starting BuildTools 1-click server update...`);
      steps.push(`[backup] Backing up ${state.demoState.server.server_jar} -> backups/2026-12-04/`);
      steps.push(`[buildtools] Running: java -jar BuildTools.jar --rev ${state.demoState.server.latest_version}`);
      steps.push(`[buildtools] Success! Built spigot-${state.demoState.server.latest_version}.jar`);
      steps.push(`[restart] Server updated and restarted cleanly.`);
    } else {
      steps.push(`[anvil] Starting 1-click Update All...`);
      steps.push(`[backup] Created backup snapshot backups/2026-12-04/`);
      steps.push(`[plugins] Staged all outdated plugins in plugins/update/. Nothing was restarted.`);
    }

    showJobConsole("Preview Update Simulation", "RUNNING", "badge-gold", [steps[0]]);
    for (let i = 1; i < steps.length; i += 1) {
      await new Promise((r) => setTimeout(r, 300));
      showJobConsole("Preview Update Simulation", "RUNNING", "badge-gold", steps.slice(0, i + 1));
    }

    if (kind === "plugin" || kind === "all") {
      state.demoState.plugins.forEach((p) => {
        if (kind === "all" || p.filename === filename) {
          if (p.update_available && p.auto_updatable) {
            p.pending_restart = true;
            p.pending_version = p.latest_version;
            p.auto_updatable = false;
          }
        }
      });
    }
    if (kind === "server") {
      state.demoState.server.version = state.demoState.server.latest_version;
      state.demoState.server.server_jar = `spigot-${state.demoState.server.latest_version}.jar`;
      state.demoState.server.update_available = false;
    }

    state.statusData = { ...state.demoState, checked_at: new Date().toISOString() };
    showJobConsole("Preview Update Simulation", "DONE", "badge-emerald", [...steps, "[done] Complete (Preview Mode)."]);
    renderAll();
  }

  async function startUpdateJob(endpoint, payload, title) {
    if (isBusy()) return;
    // Grey everything out right away so nobody can click twice while the request is in flight.
    state.activeJobId = "starting";
    renderAll();
    showJobConsole(title, "STARTING", "badge-gold", ["Starting..."]);
    try {
      const res = await apiFetch(endpoint, {
        method: "POST",
        body: JSON.stringify(payload || {}),
      });
      state.activeJobId = res.job_id;
      showJobConsole(title, "RUNNING", "badge-gold", res.logs || ["Job queued..."]);
      pollJob(res.job_id, title);
    } catch (err) {
      state.activeJobId = null;
      showJobConsole(title, "FAILED", "badge-redstone", [err.message]);
      renderAll();
    }
  }

  function pollJob(jobId, title) {
    if (state.jobPollTimer) clearTimeout(state.jobPollTimer);
    const tick = async () => {
      try {
        const job = await apiFetch(`/api/jobs/${encodeURIComponent(jobId)}`);
        const badgeClass =
          job.status === "succeeded" ? "badge-emerald" : job.status === "failed" ? "badge-redstone" : "badge-gold";
        showJobConsole(title, (job.status || "running").toUpperCase(), badgeClass, job.logs || []);
        if (job.status === "running" || job.status === "queued") {
          state.jobPollTimer = setTimeout(tick, 1200);
        } else {
          state.activeJobId = null;
          await loadAllData();
        }
      } catch (err) {
        showJobConsole(title, "ERROR", "badge-redstone", [err.message]);
      }
    };
    state.jobPollTimer = setTimeout(tick, 900);
  }

  async function askDevTeamForCoreUpdate(srv) {
    const target = srv.latest_version || "the latest version";
    if (state.askingDevTeam || isBusy() || devTeamRequestOpen(target)) return;
    const ok = window.confirm(
      `Ask the Dev Team to update the server from ${srv.version || "?"} to ${target}?\n\n` +
        "A server update changes the worlds, so the team plans it with a world backup first."
    );
    if (!ok) return;
    state.askingDevTeam = true;
    renderUpdatesTab();
    const payload = {
      category: "feature",
      title: `Update the server to ${target}`,
      description:
        `The dashboard says ${srv.flavor || "the server"} ${srv.version || "?"} can be updated to ${target}. ` +
        "Please plan it with a world backup.",
      reference_url: "",
      author: "Player",
    };
    try {
      if (state.previewMode) {
        const item = { id: `demo-${Date.now()}`, ...payload, status: "queued", created_at: new Date().toISOString() };
        state.requests = [item, ...state.requests];
        saveDemoRequests(state.requests);
        showJobConsole("Ask Dev Team", "SENT", "badge-emerald", ["Request saved (Preview Mode)."]);
      } else {
        const res = await apiFetch("/api/requests", { method: "POST", body: JSON.stringify(payload) });
        state.requests = [res.request, ...state.requests];
        showJobConsole("Ask Dev Team", "SENT", "badge-emerald", [
          res.request.forgejo_issue_number
            ? `Sent! The Dev Team got issue #${res.request.forgejo_issue_number}.`
            : "Request saved for the Dev Team!",
        ]);
      }
      renderRequestsTab();
    } catch (err) {
      showJobConsole("Ask Dev Team", "FAILED", "badge-redstone", [err.message]);
    } finally {
      // Stays greyed out ("Sent to Dev Team") while the request is open; re-enabled if sending failed.
      state.askingDevTeam = false;
      renderUpdatesTab();
    }
  }

  async function handleRequestSubmit(event) {
    event.preventDefault();
    const btn = $("btn-submit-request");
    const feedback = $("request-feedback");
    const payload = {
      category: $("req-category").value,
      title: $("req-title").value.trim(),
      description: $("req-description").value.trim(),
      reference_url: $("req-url").value.trim(),
      author: $("req-author").value.trim() || "Player",
    };

    if (!payload.title || !payload.description) {
      feedback.textContent = "Please fill out both a title and description.";
      feedback.style.color = "#fca5a5";
      return;
    }

    btn.disabled = true;
    feedback.textContent = "Sending...";
    feedback.style.color = "#fde68a";

    try {
      if (state.previewMode) {
        const item = {
          id: `demo-${Date.now()}`,
          ...payload,
          status: "queued",
          created_at: new Date().toISOString(),
          forgejo_issue_number: null,
          forgejo_issue_url: "",
        };
        const updated = [item, ...state.requests];
        state.requests = updated;
        saveDemoRequests(updated);
        feedback.textContent = "Saved in Preview Mode! When the dashboard is live, this also files an issue for the Dev Team.";
        feedback.style.color = "#86efac";
      } else {
        const res = await apiFetch("/api/requests", {
          method: "POST",
          body: JSON.stringify(payload),
        });
        state.requests = [res.request, ...state.requests];
        feedback.textContent = res.request.forgejo_issue_number
          ? `Sent! Created Forgejo issue #${res.request.forgejo_issue_number} for the Dev Team.`
          : "Request saved for the Dev Team!";
        feedback.style.color = "#86efac";
      }

      $("request-form").reset();
      $("req-author").value = "Player";
      $("req-category").value = "plugin";
      document.querySelectorAll(".chip").forEach((c) => c.classList.toggle("active", c.dataset.category === "plugin"));
      renderRequestsTab();
    } catch (err) {
      feedback.textContent = `Could not submit: ${err.message}`;
      feedback.style.color = "#fca5a5";
    } finally {
      btn.disabled = false;
    }
  }

  // ---------- Event Wiring ----------
  function switchTab(tabName) {
    document.querySelectorAll(".mc-tab").forEach((t) => {
      t.classList.toggle("active", t.dataset.tab === tabName);
    });
    document.querySelectorAll(".tab-panel").forEach((p) => {
      p.classList.toggle("active", p.id === `tab-${tabName}`);
    });
  }

  function setupEvents() {
    document.querySelectorAll(".mc-tab").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    $("btn-go-updates").addEventListener("click", () => switchTab("updates"));
    $("btn-refresh-all").addEventListener("click", loadAllData);
    $("btn-retry-live").addEventListener("click", () => {
      state.forcePreview = false;
      loadAllData();
    });

    $("btn-toggle-demo").addEventListener("click", () => {
      state.forcePreview = !state.previewMode;
      loadAllData();
    });

    $("btn-copy-ip").addEventListener("click", async () => {
      const addr = $("server-addr-label").textContent;
      const hint = $("copy-hint");
      try {
        await navigator.clipboard.writeText(addr);
        hint.textContent = "Copied!";
      } catch (_) {
        hint.textContent = addr;
      }
      setTimeout(() => {
        hint.textContent = "Copy";
      }, 1800);
    });

    $("btn-check-updates").addEventListener("click", runCheckUpdates);

    $("btn-update-server").addEventListener("click", () => {
      const srv = (state.statusData && state.statusData.server) || {};
      if (!srv.server_updates_enabled || srv.server_update_blocker) {
        askDevTeamForCoreUpdate(srv);
        return;
      }
      const ok = window.confirm(
        `Update the server from ${srv.version || "?"} to ${srv.latest_version || "the latest version"}?\n\n` +
          "• Building the new version takes about 5 to 15 minutes. The server stays up meanwhile.\n" +
          "• The worlds are backed up first.\n" +
          "• Then the server RESTARTS and everyone playing is kicked for about a minute.\n" +
          "• Some plugins may need updating for the new version.\n" +
          "If the new version doesn't start, it switches back automatically."
      );
      if (!ok) return;
      if (state.previewMode) {
        runDemoUpdate("server");
      } else {
        startUpdateJob("/api/update/server", {}, "Server Core Update");
      }
    });

    const restartServer = (prompt) => {
      if (!window.confirm(prompt)) return false;
      switchTab("updates");
      startUpdateJob("/api/server/restart", {}, "Restart Server");
      return true;
    };
    $("btn-restart-server").addEventListener("click", () => {
      restartServer("Restart the Minecraft server?\n\nPlayers get a 15-second warning, then everyone is kicked for about a minute.");
    });

    const motdToCodes = (text) => String(text || "").replace(/§([0-9a-fk-or])/gi, "&$1");
    $("btn-motd-edit").addEventListener("click", () => {
      const srv = (state.statusData && state.statusData.server) || {};
      $("motd-input").value = motdToCodes(srv.motd_config);
      $("motd-feedback").textContent = "";
      $("motd-form").classList.remove("hidden");
      $("btn-motd-edit").classList.add("hidden");
      $("motd-input").focus();
    });
    const saveMotd = async (restart) => {
      const motd = $("motd-input").value.trim();
      if (!motd) {
        $("motd-feedback").textContent = "Type a message first.";
        return;
      }
      if (restart && !window.confirm("Save the new MOTD and restart the server now?\n\nEveryone playing is kicked for about a minute.")) return;
      try {
        const res = await apiFetch("/api/motd", { method: "POST", body: JSON.stringify({ motd, restart }) });
        $("motd-form").classList.add("hidden");
        if (state.statusData && state.statusData.server) state.statusData.server.motd_config = res.motd;
        renderAll();
        if (res.job) {
          switchTab("updates");
          state.activeJobId = res.job.job_id;
          showJobConsole("Restart Server", "RUNNING", "badge-gold", res.job.logs || []);
          pollJob(res.job.job_id, "Restart Server");
        } else {
          $("info-motd").textContent = `${$("info-motd").textContent} (new MOTD saved; shows after the next restart)`;
        }
      } catch (err) {
        $("motd-feedback").textContent = err.message;
      }
    };
    $("motd-form").addEventListener("submit", (e) => {
      e.preventDefault();
      saveMotd(false);
    });
    $("btn-motd-save-restart").addEventListener("click", () => saveMotd(true));
    $("btn-motd-cancel").addEventListener("click", () => {
      $("motd-form").classList.add("hidden");
      renderAll();
    });

    const triggerUpdateAll = () => {
      switchTab("updates");
      const plugins = (state.statusData && state.statusData.plugins) || [];
      if (isBusy()) return;
      const ready = plugins.filter((p) => pluginState(p) === "update");
      const dupes = new Set(plugins.filter((p) => pluginState(p) === "duplicate").map((p) => p.name));
      if (ready.length === 0 && dupes.size === 0) return;
      const auto = Boolean(state.statusData.server && state.statusData.server.auto_restart_when_empty);
      const lines = ready.map((p) => `• ${p.name} ${p.latest_version}`);
      if (dupes.size) lines.push(`• Remove extra copies of ${[...dupes].join(", ")}`);
      const ok = window.confirm(
        `Update ${ready.length} plugin${ready.length === 1 ? "" : "s"}${dupes.size ? " and tidy up duplicates" : ""}?\n\n` +
          lines.join("\n") +
          "\n\nOld versions are backed up. Nobody gets kicked: " +
          (auto
            ? "the server restarts by itself to install them once nobody is online, and puts back any plugin that fails to load."
            : "they install next time the server restarts.")
      );
      if (!ok) return;
      if (state.previewMode) {
        runDemoUpdate("all");
      } else {
        startUpdateJob("/api/update/all", {}, "Update All Plugins");
      }
    };
    $("btn-update-all").addEventListener("click", triggerUpdateAll);
    $("btn-banner-update-all").addEventListener("click", triggerUpdateAll);

    $("plugins-list").addEventListener("click", (event) => {
      const btn = event.target.closest(".js-update-plugin");
      if (!btn) return;
      const filename = btn.dataset.filename;
      const name = btn.dataset.name || filename;
      const version = btn.dataset.version || "";
      const ok = window.confirm(
        `Download ${name}${version ? ` ${version}` : ""}?\n\n` +
          "The old one is backed up. It installs next time the server restarts. Nobody gets kicked."
      );
      if (!ok) return;
      if (state.previewMode) {
        runDemoUpdate("plugin", name, filename);
      } else {
        startUpdateJob("/api/update/plugin", { filename }, `Update Plugin: ${name}`);
      }
    });

    $("plugin-search").addEventListener("input", renderUpdatesTab);
    $("plugin-filter").addEventListener("change", renderUpdatesTab);
    $("btn-close-console").addEventListener("click", () => $("job-console-panel").classList.add("hidden"));

    document.querySelectorAll(".chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        document.querySelectorAll(".chip").forEach((c) => c.classList.remove("active"));
        chip.classList.add("active");
        $("req-category").value = chip.dataset.category;
      });
    });

    $("request-form").addEventListener("submit", handleRequestSubmit);

    $("auto-refresh-toggle").addEventListener("change", setupAutoRefresh);
  }

  function setupAutoRefresh() {
    if (state.refreshTimer) clearInterval(state.refreshTimer);
    if ($("auto-refresh-toggle").checked) {
      state.refreshTimer = setInterval(() => {
        if (!state.previewMode && !state.activeJobId) {
          loadAllData();
        }
      }, 15000);
    }
  }

  // ---------- Boot ----------
  setupEvents();
  setupAutoRefresh();
  setInterval(updateLiveUptimeDisplay, 1000);
  loadAllData();
})();
