(function () {
  "use strict";

  const state = {
    authRequired: false,
    authenticated: false,
    logSource: "bot",
    statusTimer: null,
    logTimer: null,
    activeTab: "overview",
    lastSshCmd: "",
    lastLogs: ""
  };

  const $ = (id) => document.getElementById(id);

  function showToast(msg, isError) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.toggle("error", Boolean(isError));
    el.classList.add("show");
    clearTimeout(showToast._timer);
    showToast._timer = setTimeout(() => el.classList.remove("show"), 3200);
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

  function setMeter(el, pct, invertLowWarn) {
    const clamped = Math.max(0, Math.min(100, Number(pct) || 0));
    el.style.width = clamped + "%";
    el.classList.remove("ok", "warn", "danger");
    if (invertLowWarn) {
      if (clamped <= 20) el.classList.add("danger");
      else if (clamped <= 40) el.classList.add("warn");
      else el.classList.add("ok");
    } else {
      if (clamped >= 90) el.classList.add("danger");
      else if (clamped >= 75) el.classList.add("warn");
    }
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

  async function api(url, opts) {
    const res = await fetch(url, {
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      ...opts
    });
    let data = {};
    try {
      data = await res.json();
    } catch (_) {
      data = {};
    }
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
    $("btn-logout").classList.toggle("hidden", !state.authRequired);
    startPolling();
    loadStatus();
    loadLogs();
    if (state.activeTab === "settings") loadEnv();
    if (state.activeTab === "whitelist") loadWhitelist();
  }

  function startPolling() {
    stopPolling();
    state.statusTimer = setInterval(() => {
      if (document.visibilityState === "visible") loadStatus();
    }, 5000);
    state.logTimer = setInterval(() => {
      if (document.visibilityState === "visible" && state.activeTab === "overview" && $("log-auto").checked) {
        loadLogs();
      }
    }, 4000);
  }

  function stopPolling() {
    clearInterval(state.statusTimer);
    clearInterval(state.logTimer);
    state.statusTimer = null;
    state.logTimer = null;
  }

  function switchTab(name) {
    state.activeTab = name;
    document.querySelectorAll(".tab").forEach((btn) => {
      const active = btn.dataset.tab === name;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
    document.querySelectorAll(".tab-panel").forEach((panel) => {
      panel.classList.toggle("active", panel.id === "tab-" + name);
    });
    if (name === "settings") loadEnv();
    if (name === "whitelist") loadWhitelist();
    if (name === "overview") {
      loadStatus();
      loadLogs();
    }
  }

  async function loadStatus() {
    try {
      const { ok, data } = await api("/api/status");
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

      $("device-model").textContent = dev.model || "Redmi 9A";
      $("device-os").textContent = dev.os || "Android";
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
        pillText.textContent = "На паузе";
      } else {
        pill.classList.add("state-off");
        pillText.textContent = "Остановлен";
      }

      $("token-banner").classList.toggle("hidden", Boolean(svc.bot_token_configured));

      // Battery
      if (bat.available && bat.percentage !== null && bat.percentage !== undefined) {
        $("bat-pct").textContent = `${bat.percentage}%`;
        const statusMap = {
          CHARGING: "Заряжается",
          FULL: "Заряжен",
          DISCHARGING: "От батареи",
          NOT_CHARGING: "Не заряжается"
        };
        $("bat-state").textContent = statusMap[bat.status] || bat.status || "--";
        setMeter($("bat-bar"), bat.percentage, true);
        $("bat-foot").textContent =
          bat.temperature !== null && bat.temperature !== undefined
            ? `Температура ${bat.temperature} °C`
            : "Температура недоступна";
      } else {
        $("bat-pct").textContent = "--";
        $("bat-state").textContent = "Нет данных";
        setMeter($("bat-bar"), 0, false);
        $("bat-foot").textContent = "Установи termux-api на телефоне";
      }

      // RAM
      if (mem.available) {
        $("ram-pct").textContent = `${mem.percent}%`;
        $("ram-val").textContent = `${formatBytes(mem.used_bytes)} / ${formatBytes(mem.total_bytes)}`;
        setMeter($("ram-bar"), mem.percent, false);
        $("ram-foot").textContent = `Свободно ${formatBytes(mem.free_bytes)}`;
      } else {
        $("ram-pct").textContent = "--";
        $("ram-val").textContent = "Недоступно";
        setMeter($("ram-bar"), 0, false);
        $("ram-foot").textContent = "Только Linux / Termux";
      }

      // Disk
      $("disk-pct").textContent = `${disk.percent || 0}%`;
      $("disk-val").textContent = `${formatBytes(disk.used_bytes)} / ${formatBytes(disk.total_bytes)}`;
      setMeter($("disk-bar"), disk.percent || 0, false);
      $("disk-foot").textContent = `Свободно ${formatBytes(disk.free_bytes)}`;

      // Network & uptime
      $("uptime-val").textContent = sys.uptime_sec !== null ? `Аптайм ${formatUptime(sys.uptime_sec)}` : "--";
      $("ip-val").textContent = net.ip || "--";
      state.lastSshCmd = net.ssh_cmd || "";
      $("copy-ssh").textContent = state.lastSshCmd || "ssh --";
      if (net.wifi && (net.wifi.ssid || net.wifi.rssi !== null)) {
        const parts = [];
        if (net.wifi.ssid) parts.push(net.wifi.ssid);
        if (net.wifi.rssi !== null && net.wifi.rssi !== undefined) parts.push(`${net.wifi.rssi} dBm`);
        $("wifi-foot").textContent = parts.join(" / ") || "Wi-Fi подключён";
      } else {
        $("wifi-foot").textContent = net.panel_url || "";
      }

      // Services
      setBadge($("svc-bot"), svc.bot, svc.bot_paused ? "пауза" : null);
      setBadge($("svc-deploy"), svc.deploy);
      setBadge($("svc-panel"), svc.panel);
      setBadge($("svc-sshd"), svc.sshd);

      $("git-subject").textContent = git.subject || "--";
      $("git-running").textContent = git.running_commit || "--";

      // Bot stats
      $("st-cached").textContent = bot.total_cached || 0;
      $("st-dbsize").textContent = formatBytes(bot.db_size || 0);
      $("st-users").textContent = bot.total_users || 0;
      $("st-dlok").textContent = bot.downloads_ok || 0;
      $("st-hits").textContent = bot.cache_hits || 0;
      $("st-dlerr").textContent = bot.downloads_err || 0;
    } catch (e) {
      if (e.message !== "unauthorized") {
        // Ignore transient network blips
      }
    }
  }

  async function loadLogs() {
    try {
      const { ok, data } = await api(`/api/logs?source=${encodeURIComponent(state.logSource)}&lines=150`);
      if (!ok) return;
      const box = $("log-output");
      const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
      state.lastLogs = data.text || "";
      box.textContent = state.lastLogs || "(пусто)";
      if (atBottom) box.scrollTop = box.scrollHeight;
    } catch (_) {
      // ignore
    }
  }

  async function runAction(action, btn) {
    if (btn) btn.disabled = true;
    try {
      const { ok, data } = await api("/api/action", {
        method: "POST",
        body: JSON.stringify({ action })
      });
      if (ok) {
        showToast(data.message || "Готово", false);
      } else {
        showToast(data.error || "Ошибка выполнения", true);
      }
      setTimeout(() => {
        loadStatus();
        loadLogs();
      }, action === "restart_bot" || action === "restart_panel" ? 1800 : 400);
    } catch (e) {
      if (e.message !== "unauthorized") {
        showToast("Нет связи с сервером", true);
      }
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
      if (!ok) {
        showToast(data.error || "Ошибка сохранения", true);
        return;
      }
      showToast(data.message || "Настройки сохранены", false);
      loadEnv();
      loadStatus();
      if (payload.PANEL_PIN) {
        state.authRequired = true;
        $("btn-logout").classList.remove("hidden");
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

    items.forEach((item) => {
      const row = document.createElement("div");
      row.className = "wl-row";

      const info = document.createElement("div");
      info.className = "wl-info";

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
        if (res.ok) {
          showToast(res.data.message || "Удалено", false);
          renderWhitelist(res.data);
        } else {
          showToast(res.data.error || "Ошибка", true);
        }
      });

      row.appendChild(info);
      row.appendChild(del);
      container.appendChild(row);
    });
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

    $("btn-logout").addEventListener("click", async () => {
      try {
        await api("/api/logout", { method: "POST" });
      } catch (_) {}
      showLogin();
    });

    $("btn-refresh").addEventListener("click", () => {
      loadStatus();
      loadLogs();
      showToast("Обновлено", false);
    });

    document.querySelectorAll(".tab").forEach((btn) => {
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

    document.querySelectorAll("[data-log]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.logSource = btn.dataset.log;
        document.querySelectorAll("[data-log]").forEach((b) => b.classList.toggle("active", b === btn));
        loadLogs();
      });
    });

    $("btn-copy-logs").addEventListener("click", () => copyText(state.lastLogs, "Логи скопированы"));
    $("copy-ssh").addEventListener("click", () => copyText(state.lastSshCmd, "SSH команда скопирована"));

    $("env-form").addEventListener("submit", saveEnv);

    $("btn-wl-toggle").addEventListener("click", async () => {
      const res = await api("/api/whitelist", {
        method: "POST",
        body: JSON.stringify({ action: "toggle" })
      });
      if (res.ok) {
        showToast(res.data.message || "Обновлено", false);
        renderWhitelist(res.data);
      } else {
        showToast(res.data.error || "Ошибка", true);
      }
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
  }

  async function init() {
    bindEvents();
    if ("serviceWorker" in navigator) {
      navigator.serviceWorker.register("/sw.js").catch(() => {});
    }
    try {
      const { data } = await api("/api/auth/status");
      state.authRequired = Boolean(data.auth_required);
      state.authenticated = Boolean(data.authenticated);
      if (state.authRequired && !state.authenticated) {
        showLogin();
      } else {
        showApp();
      }
    } catch (_) {
      showApp();
    }
  }

  init();
})();
