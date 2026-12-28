(function () {
  "use strict";

  const THEMES = ["dark", "oled", "light"];
  const THEME_LABELS = { dark: "Тёмная", oled: "OLED", light: "Светлая" };
  const THEME_META_COLORS = { dark: "#0D1117", oled: "#000000", light: "#EEF2F6" };
  const TAB_TITLES = {
    overview: "Обзор",
    spaces: "Пространства",
    logs: "Логи",
    cache: "Кэш и очередь",
    whitelist: "Вайтлист",
    settings: "Настройки",
    terminal: "Терминал"
  };

  const RE_ERR = /\b(error|exception|traceback|critical|fatal|failed|fail)\b|ошибк|исключени/i;
  const RE_WARN = /\b(warn|warning|retry|timeout|flood|429)\b|предупрежд|таймаут/i;
  const RE_OK = /\b(started|ready|listening|success|updated|ok)\b|запущен|обновлен|готов/i;

  const state = {
    authRequired: false,
    authenticated: false,
    activeTab: "overview",
    logSource: "bot",
    logLevel: "all",
    logSearch: "",
    logLines: 300,
    logSig: "",
    lastLogs: "",
    lastLogBytes: 0,
    svcFilter: "all",
    lastSvc: null,
    lastSshCmd: "",
    spaces: [],
    activeLogSpaceId: "",
    editDeleteEnvKeys: [],
    statusTimer: null,
    logTimer: null,
    statusCtrl: null,
    logCtrl: null,
    paletteIdx: 0,
    paletteItems: [],
    theme: "dark"
  };

  const $ = (id) => document.getElementById(id);

  function showToast(msg, isError) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.toggle("error", Boolean(isError));
    el.classList.add("show");
    clearTimeout(showToast._timer);
    showToast._timer = setTimeout(() => el.classList.remove("show"), 3000);
  }

  function applyTheme(theme) {
    const t = THEMES.includes(theme) ? theme : "dark";
    state.theme = t;
    document.documentElement.setAttribute("data-theme", t);
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute("content", THEME_META_COLORS[t]);
    const label = $("theme-label");
    if (label) label.textContent = THEME_LABELS[t];
    try { localStorage.setItem("panel_theme", t); } catch (_) {}
  }

  function cycleTheme() {
    const next = THEMES[(THEMES.indexOf(state.theme) + 1) % THEMES.length];
    applyTheme(next);
    showToast(`Тема: ${THEME_LABELS[next]}`, false);
  }

  function formatBytes(n) {
    if (!n || n <= 0) return "0 Б";
    const units = ["Б", "КБ", "МБ", "ГБ", "ТБ"];
    let val = Number(n);
    let idx = 0;
    while (val >= 1024 && idx < units.length - 1) {
      val /= 1024;
      idx += 1;
    }
    return (idx === 0 ? val.toFixed(0) : val.toFixed(1)) + " " + units[idx];
  }

  function formatUptime(sec) {
    if (sec === null || sec === undefined) return "--";
    let s = Math.floor(Number(sec));
    const d = Math.floor(s / 86400);
    s %= 86400;
    const h = Math.floor(s / 3600);
    s %= 3600;
    const m = Math.floor(s / 60);
    if (d > 0) return `${d}д ${h}ч`;
    if (h > 0) return `${h}ч ${m}м`;
    return `${m}м`;
  }

  function setMeter(el, pct) {
    const clamped = Math.max(0, Math.min(100, Number(pct) || 0));
    el.style.width = clamped + "%";
    el.classList.remove("ok", "warn", "danger");
    if (clamped >= 90) el.classList.add("danger");
    else if (clamped >= 75) el.classList.add("warn");
  }

  function setBadge(el, active, pausedLabel) {
    el.classList.remove("on", "warn", "off");
    if (active) {
      el.textContent = "работает";
      el.classList.add("on");
    } else if (pausedLabel) {
      el.textContent = pausedLabel;
      el.classList.add("warn");
    } else {
      el.textContent = "остановлен";
      el.classList.add("off");
    }
  }

  /* Lightweight inline SVG sparkline */
  function renderSparkline(svgId, values, color, opts) {
    const svg = $(svgId);
    if (!svg) return;
    const nums = (values || []).filter((v) => v !== null && v !== undefined && Number.isFinite(Number(v))).map(Number);
    const minmaxEl = opts && opts.minmaxId ? $(opts.minmaxId) : null;
    if (!nums.length) {
      svg.innerHTML = "";
      if (minmaxEl) minmaxEl.textContent = "";
      return;
    }

    const w = 160;
    const h = 38;
    const pad = 4;
    let min = Math.min(...nums);
    let max = Math.max(...nums);
    if (minmaxEl) {
      const unit = opts && opts.unit ? opts.unit : "";
      minmaxEl.textContent = min === max ? `${min}${unit}` : `${min}–${max}${unit}`;
    }

    if (opts && opts.fixedMin !== undefined) min = Math.min(min, opts.fixedMin);
    if (opts && opts.fixedMax !== undefined) max = Math.max(max, opts.fixedMax);
    const span = max - min || 1;
    const step = nums.length > 1 ? w / (nums.length - 1) : 0;

    let lineD = "";
    const pts = nums.map((v, i) => {
      const x = nums.length === 1 ? w : i * step;
      const y = h - pad - ((v - min) / span) * (h - pad * 2);
      return [x.toFixed(1), y.toFixed(1)];
    });
    if (pts.length === 1) {
      lineD = `M0,${pts[0][1]} L${w},${pts[0][1]}`;
    } else {
      lineD = "M" + pts.map((p) => p[0] + "," + p[1]).join(" L");
    }
    const last = pts[pts.length - 1];
    const firstX = pts.length === 1 ? 0 : pts[0][0];
    const areaD = `${lineD} L${last[0]},${h} L${firstX},${h} Z`;

    svg.innerHTML =
      `<path d="${areaD}" fill="${color}" fill-opacity="0.14"/>` +
      `<path d="${lineD}" fill="none" stroke="${color}" stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round"/>` +
      `<circle cx="${last[0]}" cy="${last[1]}" r="2.6" fill="${color}"/>`;
  }

  async function api(url, opts) {
    const res = await fetch(url, {
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      ...opts
    });
    let data = {};
    try { data = await res.json(); } catch (_) { data = {}; }
    if (res.status === 401 && url !== "/api/login") {
      showLogin();
      throw new Error("unauthorized");
    }
    return { status: res.status, ok: res.ok, data };
  }

  function showLogin() {
    stopPolling();
    $("app-view").classList.add("hidden");
    $("login-view").classList.remove("hidden");
    $("pin-input").value = "";
    $("login-error").classList.add("hidden");
    setTimeout(() => $("pin-input").focus(), 50);
  }

  function showApp() {
    $("login-view").classList.add("hidden");
    $("app-view").classList.remove("hidden");
    $("btn-logout-sb").classList.toggle("hidden", !state.authRequired);
    startPolling();
    loadStatus(false);
    loadLogs(true);
    if (state.activeTab === "settings") loadEnv();
    if (state.activeTab === "whitelist") loadWhitelist();
    if (state.activeTab === "cache") { loadQueue(); loadCache(); }
    if (state.activeTab === "spaces") loadSpaces();
  }

  function startPolling() {
    stopPolling();
    state.statusTimer = setInterval(() => {
      if (document.visibilityState === "visible") loadStatus(false);
    }, 5000);
    state.logTimer = setInterval(() => {
      if (
        document.visibilityState === "visible" &&
        (state.activeTab === "overview" || state.activeTab === "logs") &&
        $("log-auto").checked
      ) {
        loadLogs(false);
      }
    }, 4000);
  }

  function stopPolling() {
    clearInterval(state.statusTimer);
    clearInterval(state.logTimer);
    state.statusTimer = null;
    state.logTimer = null;
    if (state.statusCtrl) { state.statusCtrl.abort(); state.statusCtrl = null; }
    if (state.logCtrl) { state.logCtrl.abort(); state.logCtrl = null; }
  }

  function switchTab(name) {
    state.activeTab = name;
    $("view-title").textContent = TAB_TITLES[name] || "Обзор";
    document.querySelectorAll("[data-tab]").forEach((btn) => {
      const active = btn.dataset.tab === name;
      btn.classList.toggle("active", active);
      if (btn.getAttribute("role") === "tab") {
        btn.setAttribute("aria-selected", active ? "true" : "false");
      }
    });
    document.querySelectorAll(".tab-panel").forEach((panel) => {
      panel.classList.toggle("active", panel.id === "tab-" + name);
    });
    if (name === "settings") loadEnv();
    if (name === "whitelist") loadWhitelist();
    if (name === "cache") { loadQueue(); loadCache(); }
    if (name === "spaces") loadSpaces();
    if (name === "logs") loadLogs(false);
    if (name === "overview") {
      loadStatus(false);
      renderLogViews();
    }
  }

  function applyServiceFilter() {
    const svc = state.lastSvc || {};
    document.querySelectorAll("#svc-grid .svc-card").forEach((card) => {
      const key = card.dataset.svcKey;
      const on = Boolean(svc[key]);
      let show = true;
      if (state.svcFilter === "on") show = on;
      else if (state.svcFilter === "off") show = !on;
      card.classList.toggle("hidden", !show);
    });
  }

  async function loadStatus(force) {
    if (state.statusCtrl) state.statusCtrl.abort();
    const ctrl = new AbortController();
    state.statusCtrl = ctrl;
    try {
      const url = force ? "/api/status?force=1" : "/api/status";
      const { ok, data } = await api(url, { signal: ctrl.signal });
      if (!ok) return;

      const dev = data.device || {};
      const bat = data.battery || {};
      const mem = data.memory || {};
      const disk = data.disk || {};
      const sys = data.system || {};
      const net = data.network || {};
      const git = data.git || {};
      const svc = data.services || {};
      const bot = data.bot || {};
      const hist = data.history || {};

      $("sb-device-model").textContent = dev.model || "Redmi 9A";
      $("sb-device-os").textContent = dev.os || "Android";
      $("git-commit").textContent = git.commit || "unknown";

      const pill = $("bot-pill");
      const pillText = $("bot-pill-text");
      pill.classList.remove("state-on", "state-warn", "state-off");
      if (!svc.bot_token_configured) {
        pill.classList.add("state-warn");
        pillText.textContent = "Нет токена";
      } else if (svc.bot) {
        pill.classList.add("state-on");
        pillText.textContent = "Работает";
      } else if (svc.bot_paused) {
        pill.classList.add("state-warn");
        pillText.textContent = "Пауза";
      } else {
        pill.classList.add("state-off");
        pillText.textContent = "Остановлен";
      }

      $("token-banner").classList.toggle("hidden", Boolean(svc.bot_token_configured));

      // Overheat / low battery badge
      const warnPill = $("warn-pill");
      const warnings = [];
      if (bat.available && bat.temperature !== null && bat.temperature >= 42) {
        warnings.push(`${bat.temperature}°C`);
      }
      if (bat.available && bat.percentage !== null && bat.percentage <= 20 && bat.status === "DISCHARGING") {
        warnings.push(`Заряд ${bat.percentage}%`);
      }
      if (warnings.length) {
        warnPill.textContent = "⚠ " + warnings.join(" · ");
        warnPill.classList.remove("hidden");
      } else {
        warnPill.classList.add("hidden");
      }

      // RAM
      if (mem.available) {
        $("ram-pct").textContent = `${mem.percent}%`;
        $("ram-val").textContent = `${formatBytes(mem.used_bytes)} / ${formatBytes(mem.total_bytes)}`;
        $("ram-foot").textContent = `Свободно ${formatBytes(mem.free_bytes)}`;
      } else {
        $("ram-pct").textContent = "--";
        $("ram-val").textContent = "Недоступно";
        $("ram-foot").textContent = "Только Linux / Termux";
      }
      renderSparkline("spark-ram", hist.ram, mem.percent >= 85 ? "#EF4444" : "#3B82F6", {
        minmaxId: "ram-minmax",
        unit: "%",
        fixedMin: 0,
        fixedMax: 100
      });

      // Battery
      const statusMap = {
        CHARGING: "Заряжается",
        FULL: "Заряжен",
        DISCHARGING: "От батареи",
        NOT_CHARGING: "Не заряжается"
      };
      if (bat.available && bat.percentage !== null && bat.percentage !== undefined) {
        $("bat-pct").textContent = `${bat.percentage}%`;
        $("bat-state").textContent = statusMap[bat.status] || bat.status || "--";
        $("bat-foot").textContent = bat.source === "termux-api" ? "Termux API" : "sysfs";
      } else {
        $("bat-pct").textContent = "--";
        $("bat-state").textContent = "Нет данных";
        $("bat-foot").textContent = "Установи termux-api";
      }
      const batColor = bat.percentage <= 20 ? "#EF4444" : (bat.percentage <= 40 ? "#F59E0B" : "#22C55E");
      renderSparkline("spark-bat", hist.bat, batColor, {
        minmaxId: "bat-minmax",
        unit: "%",
        fixedMin: 0,
        fixedMax: 100
      });

      // Temp
      if (bat.available && bat.temperature !== null && bat.temperature !== undefined) {
        $("temp-val").textContent = `${bat.temperature} °C`;
        $("temp-state").textContent = bat.temperature >= 42 ? "Горячо" : (bat.temperature >= 37 ? "Тепло" : "Норма");
      } else {
        $("temp-val").textContent = "-- °C";
        $("temp-state").textContent = "--";
      }
      const tColor = bat.temperature >= 42 ? "#EF4444" : (bat.temperature >= 37 ? "#F59E0B" : "#38BDF8");
      renderSparkline("spark-temp", hist.temp, tColor, {
        minmaxId: "temp-minmax",
        unit: "°"
      });

      // Disk
      $("disk-pct").textContent = `${disk.percent || 0}%`;
      $("disk-val").textContent = `${formatBytes(disk.used_bytes)} / ${formatBytes(disk.total_bytes)}`;
      setMeter($("disk-bar"), disk.percent || 0);
      $("disk-foot").textContent = `Свободно ${formatBytes(disk.free_bytes)}`;

      // Network & uptime
      const up = sys.uptime_sec !== null ? formatUptime(sys.uptime_sec) : "--";
      $("uptime-val").textContent = up;
      $("uptime-mini").textContent = up;
      $("ip-val").textContent = net.ip || "--";
      state.lastSshCmd = net.ssh_cmd || "";
      $("copy-ssh").textContent = state.lastSshCmd || "ssh --";
      if (net.wifi && (net.wifi.ssid || net.wifi.rssi !== null)) {
        const parts = [];
        if (net.wifi.ssid) parts.push(net.wifi.ssid);
        if (net.wifi.rssi !== null && net.wifi.rssi !== undefined) parts.push(`${net.wifi.rssi} dBm`);
        $("wifi-foot").textContent = parts.join(" · ") || "Подключён";
      } else {
        $("wifi-foot").textContent = net.panel_url || "--";
      }

      // Services
      state.lastSvc = svc;
      setBadge($("svc-bot"), svc.bot, svc.bot_paused ? "пауза" : null);
      setBadge($("svc-deploy"), svc.deploy);
      setBadge($("svc-panel"), svc.panel);
      setBadge($("svc-sshd"), svc.sshd);
      applyServiceFilter();

      $("git-subject").textContent = git.subject || "--";
      $("git-running").textContent = git.running_commit ? `код: ${git.running_commit}` : "";

      // Bot stats
      $("st-cached").textContent = bot.total_cached || 0;
      $("st-dbsize").textContent = formatBytes(bot.db_size || 0);
      $("st-users").textContent = bot.total_users || 0;
      $("st-dlok").textContent = bot.downloads_ok || 0;
      $("st-hits").textContent = bot.cache_hits || 0;
      $("st-dlerr").textContent = bot.downloads_err || 0;
      $("st-clips").textContent = bot.clips_ok || 0;
    } catch (e) {
      if (e.name !== "AbortError" && e.message !== "unauthorized") {
        // Ignore transient network blips
      }
    } finally {
      if (state.statusCtrl === ctrl) state.statusCtrl = null;
    }
  }

  /* Fast highlighted log renderer */
  function classifyLine(line) {
    if (RE_ERR.test(line)) return "lvl-err";
    if (RE_WARN.test(line)) return "lvl-warn";
    if (RE_OK.test(line)) return "lvl-ok";
    return "";
  }

  function renderHighlightedLines(container, lines, limit) {
    const atBottom = container.scrollHeight - container.scrollTop - container.clientHeight < 60;
    const frag = document.createDocumentFragment();
    const slice = limit && lines.length > limit ? lines.slice(-limit) : lines;
    if (!slice.length) {
      const empty = document.createElement("div");
      empty.className = "log-empty";
      empty.textContent = "Нет строк по фильтру.";
      frag.appendChild(empty);
    } else {
      for (let i = 0; i < slice.length; i += 1) {
        const line = slice[i];
        const div = document.createElement("div");
        const cls = classifyLine(line);
        div.className = cls ? `log-line ${cls}` : "log-line";
        div.textContent = line;
        frag.appendChild(div);
      }
    }
    container.textContent = "";
    container.appendChild(frag);
    if (atBottom) container.scrollTop = container.scrollHeight;
  }

  function getFilteredLines() {
    const raw = state.lastLogs ? state.lastLogs.split("\n") : [];
    const q = state.logSearch.trim().toLowerCase();
    const lvl = state.logLevel;
    if (!q && lvl === "all") return raw;
    return raw.filter((line) => {
      if (q && !line.toLowerCase().includes(q)) return false;
      if (lvl === "err") return RE_ERR.test(line);
      if (lvl === "warn") return RE_WARN.test(line) || RE_ERR.test(line);
      return true;
    });
  }

  function renderLogViews() {
    const rawLines = state.lastLogs ? state.lastLogs.split("\n") : [];
    const filtered = getFilteredLines();
    if (state.activeTab === "overview") {
      renderHighlightedLines($("log-preview"), rawLines, 40);
      $("mini-log-meta").textContent = `${rawLines.length} строк · ${formatBytes(state.lastLogBytes)}`;
    } else if (state.activeTab === "logs") {
      renderHighlightedLines($("log-output"), filtered, state.logLines);
      const errCount = rawLines.reduce((acc, l) => acc + (RE_ERR.test(l) ? 1 : 0), 0);
      $("log-stats").textContent =
        `Показано ${filtered.length} из ${rawLines.length} строк · Ошибок: ${errCount} · ${formatBytes(state.lastLogBytes)}`;
    }
  }

  async function loadLogs(resetSig) {
    if (resetSig) state.logSig = "";
    if (state.logCtrl) state.logCtrl.abort();
    const ctrl = new AbortController();
    state.logCtrl = ctrl;
    try {
      const qs = new URLSearchParams({
        source: state.logSource,
        lines: String(state.activeTab === "logs" ? state.logLines : 120),
        since: state.logSig
      });
      const { ok, data } = await api(`/api/logs?${qs.toString()}`, { signal: ctrl.signal });
      if (!ok) return;
      state.lastLogBytes = data.size_bytes || state.lastLogBytes;
      if (data.unchanged) return;
      state.logSig = data.sig || "";
      state.lastLogs = data.text || "";
      renderLogViews();
    } catch (e) {
      if (e.name !== "AbortError") { /* ignore */ }
    } finally {
      if (state.logCtrl === ctrl) state.logCtrl = null;
    }
  }

  async function runAction(action, btn) {
    if (btn) btn.disabled = true;
    try {
      const { ok, data } = await api("/api/action", {
        method: "POST",
        body: JSON.stringify({ action })
      });
      if (ok) showToast(data.message || "Готово", false);
      else showToast(data.error || "Ошибка выполнения", true);
      setTimeout(() => {
        loadStatus(true);
        loadLogs(true);
      }, action === "restart_bot" || action === "restart_panel" ? 1800 : 400);
    } catch (e) {
      if (e.message !== "unauthorized") showToast("Нет связи с сервером", true);
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function loadEnv() {
    try {
      const { ok, data } = await api("/api/env");
      if (!ok || !data.env) return;
      const env = data.env;
      $("env-admin").value = env.ADMIN_ID || "";
      $("env-port").value = env.PANEL_PORT || "8080";
      $("env-token").value = "";
      $("env-pin").value = "";
      $("hint-token").textContent = env.BOT_TOKEN.configured
        ? `Текущий: ${env.BOT_TOKEN.preview}`
        : "Не задан";
      $("hint-pin").textContent = env.PANEL_PIN.configured
        ? `Установлен (${env.PANEL_PIN.preview})`
        : "Не задан (вход без пароля)";
    } catch (_) {}
  }

  async function saveEnv(e) {
    e.preventDefault();
    const payload = {
      BOT_TOKEN: $("env-token").value.trim(),
      ADMIN_ID: $("env-admin").value.trim(),
      PANEL_PIN: $("env-pin").value.trim(),
      PANEL_PORT: $("env-port").value.trim()
    };
    try {
      const { ok, data } = await api("/api/env", {
        method: "POST",
        body: JSON.stringify(payload)
      });
      if (!ok) { showToast(data.error || "Ошибка сохранения", true); return; }
      showToast(data.message || "Настройки сохранены", false);
      loadEnv();
      loadStatus(true);
      if (payload.PANEL_PIN) {
        state.authRequired = true;
        $("btn-logout-sb").classList.remove("hidden");
      }
    } catch (err) {
      if (err.message !== "unauthorized") showToast("Ошибка связи", true);
    }
  }

  function renderWhitelist(data) {
    const toggle = $("btn-wl-toggle");
    toggle.textContent = data.enabled ? "Выключить вайтлист" : "Включить вайтлист";
    toggle.classList.toggle("btn-ok", !data.enabled);
    toggle.classList.toggle("btn-danger", Boolean(data.enabled));

    const container = $("wl-list");
    container.textContent = "";
    const items = data.items || [];
    if (!items.length) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent = "Список пуст. Админ всегда имеет доступ.";
      container.appendChild(empty);
      return;
    }

    const frag = document.createDocumentFragment();
    items.forEach((item) => {
      const row = document.createElement("div");
      row.className = "wl-row";

      const info = document.createElement("div");
      const title = document.createElement("div");
      title.className = "wl-title mono";
      const extra = item.username ? ` @${item.username}` : (item.first_name ? ` ${item.first_name}` : "");
      title.textContent = `${item.user_id}${extra}`;
      const meta = document.createElement("div");
      meta.className = "wl-meta";
      meta.textContent = item.note || "Без заметки";
      info.appendChild(title);
      info.appendChild(meta);

      const del = document.createElement("button");
      del.type = "button";
      del.className = "btn btn-sm btn-danger";
      del.textContent = "Удалить";
      del.addEventListener("click", async () => {
        const res = await api("/api/whitelist", {
          method: "POST",
          body: JSON.stringify({ action: "remove", user_id: item.user_id })
        });
        if (res.ok) { showToast(res.data.message || "Удалено", false); renderWhitelist(res.data); }
        else showToast(res.data.error || "Ошибка", true);
      });

      row.appendChild(info);
      row.appendChild(del);
      frag.appendChild(row);
    });
    container.appendChild(frag);
  }

  async function loadWhitelist() {
    try {
      const { ok, data } = await api("/api/whitelist");
      if (ok) renderWhitelist(data);
    } catch (_) {}
  }

  async function copyText(text, label) {
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      showToast(label || "Скопировано", false);
    } catch (_) {
      showToast("Не удалось скопировать", true);
    }
  }

  /* Command Palette (Ctrl+K) */
  const PALETTE_COMMANDS = [
    { label: "Перейти: Обзор", hint: "раздел", run: () => switchTab("overview") },
    { label: "Перейти: Пространства (боты)", hint: "раздел", run: () => switchTab("spaces") },
    { label: "Перейти: Логи", hint: "раздел", run: () => switchTab("logs") },
    { label: "Перейти: Вайтлист", hint: "раздел", run: () => switchTab("whitelist") },
    { label: "Перейти: Настройки (.env)", hint: "раздел", run: () => switchTab("settings") },
    { label: "Перейти: Терминал", hint: "раздел", run: () => switchTab("terminal") },
    { label: "Бот: Перезапустить", hint: "действие", run: () => runAction("restart_bot") },
    { label: "Бот: Запустить", hint: "действие", run: () => runAction("start_bot") },
    { label: "Бот: Остановить", hint: "действие", run: () => runAction("stop_bot") },
    { label: "Сервер: Обновить с GitHub", hint: "действие", run: () => runAction("force_update") },
    { label: "Сервер: Обновить yt-dlp", hint: "действие", run: () => runAction("update_ytdlp") },
    { label: "Сервер: Wake-Lock", hint: "действие", run: () => runAction("wakelock") },
    { label: "Сервер: Запустить SSH", hint: "действие", run: () => runAction("start_sshd") },
    { label: "Панель: Перезапустить", hint: "действие", run: () => runAction("restart_panel") },
    { label: "Тема: Переключить (Dark/OLED/Light)", hint: "вид", run: () => cycleTheme() }
  ];

  function renderPaletteList() {
    const q = $("palette-input").value.trim().toLowerCase();
    state.paletteItems = PALETTE_COMMANDS.filter((c) => !q || c.label.toLowerCase().includes(q));
    if (state.paletteIdx >= state.paletteItems.length) state.paletteIdx = 0;
    const list = $("palette-list");
    list.textContent = "";
    if (!state.paletteItems.length) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent = "Ничего не найдено";
      list.appendChild(empty);
      return;
    }
    state.paletteItems.forEach((item, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = idx === state.paletteIdx ? "palette-item selected" : "palette-item";
      const lbl = document.createElement("span");
      lbl.textContent = item.label;
      const hint = document.createElement("span");
      hint.className = "muted";
      hint.textContent = item.hint;
      btn.appendChild(lbl);
      btn.appendChild(hint);
      btn.addEventListener("click", () => {
        closePalette();
        item.run();
      });
      list.appendChild(btn);
    });
  }

  function openPalette() {
    $("palette-backdrop").classList.remove("hidden");
    $("palette-input").value = "";
    state.paletteIdx = 0;
    renderPaletteList();
    setTimeout(() => $("palette-input").focus(), 20);
  }

  function closePalette() {
    $("palette-backdrop").classList.add("hidden");
  }

  function debounce(fn, ms) {
    let t = null;
    return (...args) => {
      clearTimeout(t);
      t = setTimeout(() => fn(...args), ms);
    };
  }

  function bindEvents() {
    $("login-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const pin = $("pin-input").value.trim();
      const errBox = $("login-error");
      errBox.classList.add("hidden");
      try {
        const { ok, data } = await api("/api/login", {
          method: "POST",
          body: JSON.stringify({ pin })
        });
        if (!ok) {
          errBox.textContent = data.error || "Неверный PIN";
          errBox.classList.remove("hidden");
          return;
        }
        state.authenticated = true;
        showApp();
      } catch (_) {
        errBox.textContent = "Нет связи с панелью";
        errBox.classList.remove("hidden");
      }
    });

    $("btn-logout-sb").addEventListener("click", async () => {
      try { await api("/api/logout", { method: "POST" }); } catch (_) {}
      showLogin();
    });

    $("btn-refresh").addEventListener("click", () => {
      loadStatus(true);
      loadLogs(true);
      showToast("Обновлено", false);
    });

    $("btn-theme").addEventListener("click", cycleTheme);
    $("btn-theme-top").addEventListener("click", cycleTheme);

    $("btn-rail").addEventListener("click", () => {
      const rail = $("sidebar").classList.toggle("rail");
      try { localStorage.setItem("panel_rail", rail ? "1" : "0"); } catch (_) {}
    });

    document.querySelectorAll("[data-tab]").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });
    document.querySelectorAll("[data-goto]").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.goto));
    });

    document.querySelectorAll("[data-action]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const confirmMsg = btn.dataset.confirm;
        if (confirmMsg && !window.confirm(confirmMsg)) return;
        runAction(btn.dataset.action, btn);
      });
    });

    // Service filter
    document.querySelectorAll("[data-svc-filter]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.svcFilter = btn.dataset.svcFilter;
        document.querySelectorAll("[data-svc-filter]").forEach((b) => b.classList.toggle("active", b === btn));
        applyServiceFilter();
      });
    });

    // Log source sync across Overview & Logs tabs
    document.querySelectorAll("[data-log]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.logSource = btn.dataset.log;
        document.querySelectorAll("[data-log]").forEach((b) => {
          b.classList.toggle("active", b.dataset.log === state.logSource);
        });
        loadLogs(true);
      });
    });

    // Log level filter
    document.querySelectorAll("[data-level]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.logLevel = btn.dataset.level;
        document.querySelectorAll("[data-level]").forEach((b) => b.classList.toggle("active", b === btn));
        renderLogViews();
      });
    });

    $("log-lines").addEventListener("change", (e) => {
      state.logLines = Number(e.target.value) || 300;
      loadLogs(true);
    });

    const onSearch = debounce(() => {
      state.logSearch = $("log-search").value;
      $("log-search-clear").classList.toggle("hidden", !state.logSearch);
      renderLogViews();
    }, 120);
    $("log-search").addEventListener("input", onSearch);
    $("log-search-clear").addEventListener("click", () => {
      $("log-search").value = "";
      state.logSearch = "";
      $("log-search-clear").classList.add("hidden");
      renderLogViews();
    });

    const logOut = $("log-output");
    logOut.addEventListener("scroll", () => {
      const far = logOut.scrollHeight - logOut.scrollTop - logOut.clientHeight > 80;
      $("btn-scroll-bottom").classList.toggle("hidden", !far);
    });
    $("btn-scroll-bottom").addEventListener("click", () => {
      logOut.scrollTop = logOut.scrollHeight;
      $("btn-scroll-bottom").classList.add("hidden");
    });

    $("btn-copy-logs").addEventListener("click", () => {
      const filtered = getFilteredLines().join("\n");
      copyText(filtered || state.lastLogs, "Логи скопированы");
    });
    $("btn-dl-logs").addEventListener("click", () => {
      window.location.href = `/api/logs?source=${encodeURIComponent(state.logSource)}&download=1`;
    });
    $("copy-ssh").addEventListener("click", () => copyText(state.lastSshCmd, "SSH команда скопирована"));

    // Password visibility toggles
    document.querySelectorAll("[data-toggle-pass]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const input = $(btn.dataset.togglePass);
        if (!input) return;
        input.type = input.type === "password" ? "text" : "password";
      });
    });

    $("env-form").addEventListener("submit", saveEnv);

    $("btn-wl-toggle").addEventListener("click", async () => {
      const res = await api("/api/whitelist", {
        method: "POST",
        body: JSON.stringify({ action: "toggle" })
      });
      if (res.ok) { showToast(res.data.message || "Обновлено", false); renderWhitelist(res.data); }
      else showToast(res.data.error || "Ошибка", true);
    });

    $("wl-add-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const uid = $("wl-uid").value.trim();
      const note = $("wl-note").value.trim();
      if (!uid) return;
      const res = await api("/api/whitelist", {
        method: "POST",
        body: JSON.stringify({ action: "add", user_id: Number(uid), note })
      });
      if (res.ok) {
        $("wl-uid").value = "";
        $("wl-note").value = "";
        showToast(res.data.message || "Добавлено", false);
        renderWhitelist(res.data);
      } else {
        showToast(res.data.error || "Ошибка", true);
      }
    });

    document.querySelectorAll("[data-cmd]").forEach((btn) => {
      btn.addEventListener("click", () => {
        $("exec-input").value = btn.dataset.cmd;
        $("exec-form").dispatchEvent(new Event("submit", { cancelable: true }));
      });
    });

    $("exec-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const cmd = $("exec-input").value.trim();
      if (!cmd) return;
      const out = $("exec-output");
      out.textContent = `$ ${cmd}\nВыполняется...`;
      try {
        const { data } = await api("/api/exec", {
          method: "POST",
          body: JSON.stringify({ cmd })
        });
        out.textContent = `$ ${cmd}\n\n${data.output || ""}\n\n[код выхода: ${data.returncode}]`;
      } catch (err) {
        if (err.message !== "unauthorized") out.textContent = "Ошибка связи с панелью.";
      }
    });

    // Command palette events
    $("btn-palette").addEventListener("click", openPalette);
    $("palette-backdrop").addEventListener("click", (e) => {
      if (e.target === $("palette-backdrop")) closePalette();
    });
    $("palette-input").addEventListener("input", () => {
      state.paletteIdx = 0;
      renderPaletteList();
    });
    $("palette-input").addEventListener("keydown", (e) => {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        if (state.paletteItems.length) {
          state.paletteIdx = (state.paletteIdx + 1) % state.paletteItems.length;
          renderPaletteList();
        }
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        if (state.paletteItems.length) {
          state.paletteIdx = (state.paletteIdx - 1 + state.paletteItems.length) % state.paletteItems.length;
          renderPaletteList();
        }
      } else if (e.key === "Enter") {
        e.preventDefault();
        const item = state.paletteItems[state.paletteIdx];
        if (item) { closePalette(); item.run(); }
      } else if (e.key === "Escape") {
        closePalette();
      }
    });

    document.addEventListener("keydown", (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        if ($("app-view").classList.contains("hidden")) return;
        e.preventDefault();
        if ($("palette-backdrop").classList.contains("hidden")) openPalette();
        else closePalette();
      }
    });

    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible" && !$("app-view").classList.contains("hidden")) {
        loadStatus(false);
        if ((state.activeTab === "overview" || state.activeTab === "logs") && $("log-auto").checked) {
          loadLogs(false);
        }
      }
    });
  }

  async function loadQueue() {
    const view = $("queue-view");
    const meta = $("queue-meta");
    if (!view || !meta) return;
    try {
      const { ok, data } = await api("/api/queue");
      if (!ok || !data.ok) {
        meta.textContent = "Ошибка загрузки очереди";
        return;
      }
      if (!data.available) {
        meta.textContent = "Бот ещё не записывал состояние очереди.";
        view.innerHTML = '<div class="empty-state">Очередь свободна.</div>';
        return;
      }
      const act = data.active;
      const wait = Array.isArray(data.waiting) ? data.waiting : [];
      meta.textContent = (act ? "Активна • " : "Свободна • ") + `В ожидании: ${data.waiting_count || 0}`;
      view.innerHTML = "";
      if (!act && wait.length === 0) {
        view.innerHTML = '<div class="empty-state">Очередь свободна.</div>';
        return;
      }
      const addRow = (badge, item) => {
        const row = document.createElement("div");
        row.className = "wl-row";
        const info = document.createElement("div");
        info.className = "wl-info";
        const idEl = document.createElement("div");
        idEl.className = "wl-id";
        idEl.textContent = `${badge} ${item.kind || "Задача"} #${item.id || ""}`;
        const noteEl = document.createElement("div");
        noteEl.className = "wl-note";
        noteEl.textContent = item.target ? item.target : (item.user_id ? `user ${item.user_id}` : "");
        info.appendChild(idEl);
        if (noteEl.textContent) info.appendChild(noteEl);
        row.appendChild(info);
        view.appendChild(row);
      };
      if (act) addRow("[Активна]", act);
      wait.forEach((it, idx) => addRow(`[#${idx + 1}]`, it));
    } catch (_) {
      meta.textContent = "Не удалось загрузить очередь";
    }
  }

  async function loadCache(query) {
    const list = $("cache-list");
    const meta = $("cache-meta");
    if (!list || !meta) return;
    const q = typeof query === "string" ? query : ($("cache-search") ? $("cache-search").value.trim() : "");
    try {
      const url = "/api/cache?limit=60" + (q ? "&q=" + encodeURIComponent(q) : "");
      const { ok, data } = await api(url);
      if (!ok || !data.ok) {
        meta.textContent = "Ошибка чтения кэша";
        return;
      }
      meta.textContent = `Записей: ${data.total || 0} • Размер БД: ${formatBytes(data.db_size || 0)}`;
      const items = Array.isArray(data.items) ? data.items : [];
      list.innerHTML = "";
      if (!items.length) {
        list.innerHTML = '<div class="empty-state">Ничего не найдено.</div>';
        return;
      }
      const kindLabels = { audio: "Аудио", video: "Видео", animation: "GIF", video_note: "Кружочек", voice: "Голосовое" };
      items.forEach((it) => {
        const row = document.createElement("div");
        row.className = "wl-row";
        const info = document.createElement("div");
        info.className = "wl-info";
        const titleEl = document.createElement("div");
        titleEl.className = "wl-id";
        titleEl.textContent = (it.title || it.cache_key).slice(0, 80);
        const subEl = document.createElement("div");
        subEl.className = "wl-note mono";
        const kl = kindLabels[it.kind] || it.kind;
        subEl.textContent = [kl, it.performer, it.cache_key.slice(0, 64)].filter(Boolean).join(" • ");
        info.appendChild(titleEl);
        info.appendChild(subEl);

        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "btn btn-sm";
        delBtn.textContent = "Удалить";
        delBtn.addEventListener("click", async () => {
          delBtn.disabled = true;
          try {
            const res = await api("/api/cache", {
              method: "POST",
              body: JSON.stringify({ action: "delete", cache_key: it.cache_key })
            });
            if (res.ok && res.data.ok) {
              showToast("Запись удалена из кэша");
              loadCache();
            } else {
              showToast(res.data.error || "Ошибка удаления", true);
            }
          } catch (_) {
            showToast("Ошибка сети", true);
          } finally {
            delBtn.disabled = false;
          }
        });

        row.appendChild(info);
        row.appendChild(delBtn);
        list.appendChild(row);
      });
    } catch (_) {
      meta.textContent = "Не удалось загрузить кэш";
    }
  }

  function bindCacheEvents() {
    const qBtn = $("btn-queue-refresh");
    if (qBtn) qBtn.addEventListener("click", () => loadQueue());
    const sForm = $("cache-search-form");
    if (sForm) {
      sForm.addEventListener("submit", (e) => {
        e.preventDefault();
        loadCache();
      });
    }
    const cBtn = $("btn-cache-clear");
    if (cBtn) {
      cBtn.addEventListener("click", async () => {
        if (!window.confirm("Очистить весь кэш file_id?")) return;
        try {
          const res = await api("/api/cache", {
            method: "POST",
            body: JSON.stringify({ action: "clear" })
          });
          if (res.ok && res.data.ok) {
            showToast(res.data.message || "Кэш очищен");
            loadCache();
          } else {
            showToast(res.data.error || "Ошибка очистки", true);
          }
        } catch (_) {
          showToast("Ошибка сети", true);
        }
      });
    }
  }

  function parseExtraEnvText(raw) {
    const out = {};
    if (!raw) return out;
    raw.split(/\r?\n/).forEach((line) => {
      const s = line.trim();
      if (!s || s.startsWith("#") || !s.includes("=")) return;
      const idx = s.indexOf("=");
      const k = s.slice(0, idx).trim();
      const v = s.slice(idx + 1).trim();
      if (k) out[k] = v;
    });
    return out;
  }

  async function loadSpaces() {
    const meta = $("spaces-meta");
    if (!meta) return;
    try {
      const { ok, data } = await api("/api/spaces");
      if (!ok || !data.ok) {
        meta.textContent = "Ошибка загрузки пространств";
        return;
      }
      renderSpaces(Array.isArray(data.spaces) ? data.spaces : []);
    } catch (_) {
      meta.textContent = "Не удалось загрузить пространства";
    }
  }

  function renderSpaces(spaces) {
    state.spaces = spaces;
    const list = $("spaces-list");
    const meta = $("spaces-meta");
    if (!list || !meta) return;
    const runningCount = spaces.filter((s) => s.running).length;
    meta.textContent = `Всего: ${spaces.length} • Запущено: ${runningCount}`;
    list.innerHTML = "";
    if (!spaces.length) {
      list.innerHTML = '<div class="empty-state">Пространств пока нет.</div>';
      return;
    }

    spaces.forEach((sp) => {
      const card = document.createElement("div");
      card.className = "space-card" + (sp.running ? " is-running" : "");

      const top = document.createElement("div");
      top.className = "space-top";

      const titleWrap = document.createElement("div");
      titleWrap.className = "space-title-wrap";
      const nameEl = document.createElement("div");
      nameEl.className = "space-name";
      nameEl.textContent = sp.name || sp.id;
      const subEl = document.createElement("div");
      subEl.className = "space-sub";
      const kindEl = document.createElement("span");
      kindEl.className = "space-kind" + (sp.kind === "custom" ? " custom" : "");
      kindEl.textContent = sp.kind === "custom" ? "Свой бот" : "tg-media-bot";
      const idEl = document.createElement("span");
      idEl.className = "mono";
      idEl.textContent = sp.id;
      subEl.appendChild(kindEl);
      subEl.appendChild(idEl);
      titleWrap.appendChild(nameEl);
      titleWrap.appendChild(subEl);

      const badge = document.createElement("span");
      badge.className = "badge";
      setBadge(badge, sp.running, sp.paused ? "на паузе" : "");

      top.appendChild(titleWrap);
      top.appendChild(badge);
      card.appendChild(top);

      const metaList = document.createElement("div");
      metaList.className = "space-meta-list";
      const addRow = (k, v, isCode) => {
        const r = document.createElement("div");
        r.className = "space-meta-row";
        const kl = document.createElement("span");
        kl.textContent = k;
        const vl = document.createElement(isCode ? "code" : "span");
        vl.textContent = v;
        r.appendChild(kl);
        r.appendChild(vl);
        metaList.appendChild(r);
      };
      addRow("tmux", sp.tmux_session, true);
      if (sp.kind === "custom") {
        addRow("Команда", sp.command || "python -u main.py", true);
        if (sp.has_app_repo || sp.git_url) {
          const repoLabel = sp.git_slug || sp.git_url || "git";
          const brPart = sp.git_branch ? ` (${sp.git_branch})` : "";
          const auPart = sp.auto_update ? " • авто" : "";
          addRow("GitHub", `${repoLabel}${brPart}${auPart}`, true);
        }
        if (sp.git_commit) {
          const commitText = sp.git_commit_msg
            ? `${sp.git_commit} — ${sp.git_commit_msg.slice(0, 32)}`
            : sp.git_commit;
          addRow("Коммит", commitText, false);
        }
        addRow(".env", `${sp.env_count || 0} перем.`, false);
      } else {
        addRow("Токен", sp.token_configured ? (sp.token_preview || "задан") : "не задан", sp.token_configured);
        addRow("Кэш БД", formatBytes(sp.db_size || 0), false);
      }
      card.appendChild(metaList);

      const actions = document.createElement("div");
      actions.className = "space-actions";
      const makeBtn = (label, cls, onClick) => {
        const b = document.createElement("button");
        b.type = "button";
        b.className = "btn btn-sm " + cls;
        b.textContent = label;
        b.addEventListener("click", onClick);
        return b;
      };

      if (sp.running) {
        actions.appendChild(makeBtn("Рестарт", "btn-primary", () => runSpaceAction(sp.id, "restart")));
        actions.appendChild(makeBtn("Стоп", "btn-danger", () => runSpaceAction(sp.id, "stop")));
      } else {
        actions.appendChild(makeBtn("Старт", "btn-ok", () => runSpaceAction(sp.id, "start")));
      }

      actions.appendChild(makeBtn("Логи", "", () => openSpaceLogs(sp)));

      if (sp.is_default) {
        actions.appendChild(makeBtn("Настройки", "", () => switchTab("settings")));
      } else {
        actions.appendChild(makeBtn("Настроить", "", () => openSpaceEditor(sp)));
        if (sp.has_app_repo) {
          actions.appendChild(makeBtn("Проверить", "", () => runSpaceAction(sp.id, "git_check")));
          actions.appendChild(makeBtn("git pull", "", () => runSpaceAction(sp.id, "git_pull")));
        }
        if (sp.has_requirements) {
          actions.appendChild(makeBtn("pip", "", () => runSpaceAction(sp.id, "pip_install")));
        }
        actions.appendChild(makeBtn("Удалить", "btn-ghost", () => {
          if (!window.confirm(`Удалить пространство «${sp.name}» (${sp.id}) вместе с данными?`)) return;
          runSpaceAction(sp.id, "delete");
        }));
      }

      card.appendChild(actions);
      list.appendChild(card);
    });
  }

  async function runSpaceAction(spaceId, action) {
    try {
      const { ok, data } = await api("/api/spaces/action", {
        method: "POST",
        body: JSON.stringify({ id: spaceId, action })
      });
      if (ok && data.ok) {
        showToast(data.message || "Готово", false);
        if (Array.isArray(data.spaces)) renderSpaces(data.spaces);
        else loadSpaces();
        if (action === "delete" && state.activeLogSpaceId === spaceId) {
          state.activeLogSpaceId = "";
          $("space-logs-card").classList.add("hidden");
        }
      } else {
        showToast(data.error || "Ошибка действия", true);
      }
    } catch (_) {
      showToast("Ошибка связи с панелью", true);
    }
  }

  function renderEditEnvChips(envItems) {
    const wrap = $("sp-edit-env-list");
    if (!wrap) return;
    wrap.innerHTML = "";
    const list = (envItems || []).filter((it) => !state.editDeleteEnvKeys.includes(it.key));
    if (!list.length) {
      const empty = document.createElement("span");
      empty.className = "muted small";
      empty.textContent = "Переменных пока нет.";
      wrap.appendChild(empty);
      return;
    }
    list.forEach((it) => {
      const chip = document.createElement("span");
      chip.className = "env-chip";
      const txt = document.createElement("span");
      txt.textContent = `${it.key}=${it.is_secret ? (it.preview || "***") : it.value}`;
      const del = document.createElement("button");
      del.type = "button";
      del.title = `Удалить ${it.key}`;
      del.textContent = "×";
      del.addEventListener("click", () => {
        if (!state.editDeleteEnvKeys.includes(it.key)) state.editDeleteEnvKeys.push(it.key);
        renderEditEnvChips(envItems);
      });
      chip.appendChild(txt);
      chip.appendChild(del);
      wrap.appendChild(chip);
    });
  }

  function openSpaceEditor(sp) {
    state.editDeleteEnvKeys = [];
    $("sp-edit-id").value = sp.id;
    $("sp-edit-title").textContent = `Настройки: ${sp.name}`;
    $("sp-edit-sub").textContent = `${sp.id} • tmux: ${sp.tmux_session}`;
    $("sp-edit-name").value = sp.name || "";
    $("sp-edit-admin").value = sp.admin_id || "";
    $("sp-edit-token").value = "";
    $("sp-edit-token-hint").textContent = sp.token_configured
      ? `(сейчас: ${sp.token_preview}; оставь пустым, чтобы не менять)`
      : "(не задан)";
    $("sp-edit-extra-env").value = "";
    const cmdWrap = $("sp-edit-cmd-wrap");
    if (sp.kind === "custom") {
      cmdWrap.classList.remove("hidden");
      $("sp-edit-cmd").value = sp.command || "python -u main.py";
      $("sp-edit-git-url").value = sp.git_slug || sp.git_url || "";
      $("sp-edit-git-branch").value = sp.git_branch || "";
      $("sp-edit-git-token").value = "";
      $("sp-edit-git-token-hint").textContent = sp.git_token_configured
        ? "(задан; оставь пустым, чтобы не менять)"
        : "(не задан)";
      $("sp-edit-git-autoupdate").checked = Boolean(sp.auto_update);
    } else {
      cmdWrap.classList.add("hidden");
    }
    renderEditEnvChips(sp.env_items || []);
    $("space-edit-card").classList.remove("hidden");
    $("space-edit-card").scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  async function openSpaceLogs(sp) {
    state.activeLogSpaceId = sp.id;
    $("sp-logs-title").textContent = `Логи: ${sp.name}`;
    $("sp-logs-sub").textContent = `tmux: ${sp.tmux_session}`;
    $("space-logs-card").classList.remove("hidden");
    $("space-logs-card").scrollIntoView({ behavior: "smooth", block: "nearest" });
    await loadSpaceLogs();
  }

  async function loadSpaceLogs() {
    if (!state.activeLogSpaceId) return;
    const out = $("sp-logs-output");
    if (!out) return;
    out.textContent = "Загрузка логов...";
    try {
      const { ok, data } = await api(
        `/api/spaces/logs?id=${encodeURIComponent(state.activeLogSpaceId)}&lines=250`
      );
      if (ok && data.ok) {
        out.textContent = data.text || "(пустой вывод)";
        out.scrollTop = out.scrollHeight;
      } else {
        out.textContent = data.text || data.error || "Не удалось загрузить логи";
      }
    } catch (_) {
      out.textContent = "Ошибка связи с панелью.";
    }
  }

  function bindSpaceEvents() {
    const refreshBtn = $("btn-spaces-refresh");
    if (refreshBtn) refreshBtn.addEventListener("click", () => loadSpaces());

    const createCard = $("space-create-card");
    const toggleBtn = $("btn-space-toggle-form");
    if (toggleBtn && createCard) {
      toggleBtn.addEventListener("click", () => {
        createCard.classList.toggle("hidden");
        if (!createCard.classList.contains("hidden")) {
          createCard.scrollIntoView({ behavior: "smooth", block: "nearest" });
        }
      });
    }
    const cancelCreate = $("btn-space-create-cancel");
    if (cancelCreate && createCard) {
      cancelCreate.addEventListener("click", () => createCard.classList.add("hidden"));
    }

    const kindSel = $("sp-kind");
    const customWrap = $("sp-custom-fields");
    if (kindSel && customWrap) {
      kindSel.addEventListener("change", () => {
        customWrap.classList.toggle("hidden", kindSel.value !== "custom");
      });
    }

    const createForm = $("space-create-form");
    if (createForm) {
      createForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        const btn = $("btn-sp-create-submit");
        const status = $("sp-create-status");
        const payload = {
          kind: $("sp-kind").value,
          name: $("sp-name").value.trim(),
          id: $("sp-id").value.trim(),
          admin_id: $("sp-admin").value.trim(),
          bot_token: $("sp-token").value.trim(),
          command: $("sp-cmd").value.trim(),
          git_url: $("sp-git").value.trim(),
          git_branch: $("sp-git-branch").value.trim(),
          git_token: $("sp-git-token").value.trim(),
          auto_update: $("sp-git-autoupdate").checked,
          extra_env: parseExtraEnvText($("sp-extra-env").value),
          auto_start: $("sp-autostart").checked
        };
        btn.disabled = true;
        status.textContent = payload.git_url ? "Клонирование и установка..." : "Создание...";
        try {
          const { ok, data } = await api("/api/spaces/create", {
            method: "POST",
            body: JSON.stringify(payload)
          });
          if (ok && data.ok) {
            showToast(data.message || "Пространство создано", false);
            createForm.reset();
            customWrap.classList.add("hidden");
            createCard.classList.add("hidden");
            if (Array.isArray(data.spaces)) renderSpaces(data.spaces);
            else loadSpaces();
          } else {
            showToast(data.error || "Ошибка создания", true);
          }
        } catch (_) {
          showToast("Ошибка связи с панелью", true);
        } finally {
          btn.disabled = false;
          status.textContent = "";
        }
      });
    }

    const editCard = $("space-edit-card");
    const cancelEdit = $("btn-space-edit-cancel");
    if (cancelEdit && editCard) {
      cancelEdit.addEventListener("click", () => editCard.classList.add("hidden"));
    }

    const editForm = $("space-edit-form");
    if (editForm) {
      editForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        const payload = {
          id: $("sp-edit-id").value,
          name: $("sp-edit-name").value.trim(),
          admin_id: $("sp-edit-admin").value.trim(),
          bot_token: $("sp-edit-token").value.trim(),
          extra_env: parseExtraEnvText($("sp-edit-extra-env").value),
          delete_env_keys: state.editDeleteEnvKeys,
          restart_if_running: $("sp-edit-restart").checked
        };
        if (!$("sp-edit-cmd-wrap").classList.contains("hidden")) {
          payload.command = $("sp-edit-cmd").value.trim();
          payload.git_url = $("sp-edit-git-url").value.trim();
          payload.git_branch = $("sp-edit-git-branch").value.trim();
          payload.git_token = $("sp-edit-git-token").value.trim();
          payload.auto_update = $("sp-edit-git-autoupdate").checked;
        }
        try {
          const { ok, data } = await api("/api/spaces/update", {
            method: "POST",
            body: JSON.stringify(payload)
          });
          if (ok && data.ok) {
            showToast(data.message || "Сохранено", false);
            editCard.classList.add("hidden");
            if (Array.isArray(data.spaces)) renderSpaces(data.spaces);
            else loadSpaces();
          } else {
            showToast(data.error || "Ошибка сохранения", true);
          }
        } catch (_) {
          showToast("Ошибка связи с панелью", true);
        }
      });
    }

    const spLogsRefresh = $("btn-sp-logs-refresh");
    if (spLogsRefresh) spLogsRefresh.addEventListener("click", () => loadSpaceLogs());
    const spLogsClose = $("btn-sp-logs-close");
    if (spLogsClose) {
      spLogsClose.addEventListener("click", () => {
        state.activeLogSpaceId = "";
        $("space-logs-card").classList.add("hidden");
      });
    }
  }

  async function init() {
    try {
      const savedTheme = localStorage.getItem("panel_theme");
      if (savedTheme) applyTheme(savedTheme);
      else applyTheme("dark");
      if (localStorage.getItem("panel_rail") === "1") {
        $("sidebar").classList.add("rail");
      }
    } catch (_) {
      applyTheme("dark");
    }

    bindEvents();
    bindCacheEvents();
    bindSpaceEvents();
    if ("serviceWorker" in navigator) {
      navigator.serviceWorker.register("/sw.js").catch(() => {});
    }
    try {
      const { data } = await api("/api/auth/status");
      state.authRequired = Boolean(data.auth_required);
      state.authenticated = Boolean(data.authenticated);
      if (state.authRequired && !state.authenticated) showLogin();
      else showApp();
    } catch (_) {
      showApp();
    }
  }

  init();
})();
