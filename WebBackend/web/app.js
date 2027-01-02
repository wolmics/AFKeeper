/* SPDX-FileCopyrightText: 2026 AFKeeper contributors
   SPDX-License-Identifier: GPL-3.0-only */

/* AFKeeper - plain JS client. No build step, no framework. */

const $ = (id) => document.getElementById(id);

const state = {
  health: null,
  me: null,
  accounts: [],
  bots: [],
  source: null,
  view: null,
  accountId: null,
  botId: null, // instance from the URL, "new", or null for the first one
  keepForm: false,
  formFor: null,
  busy: false,
  chat: new Map(),
  flow: null,
  flowTimer: null,
  admin: null,
  bannerTimer: null,
  inviteToken: null,
  invitePurpose: "invite",
  msFlowId: null,
  msAuthError: null,
};

const CHAT_LIMIT = 500;
const DEFAULT_LOW_HEALTH = 6;
const DEMO_LINK = "https://www.microsoft.com/link";

function show(id) { $(id).classList.remove("hidden"); }
function hide(id) { $(id).classList.add("hidden"); }
function text(id, value) { $(id).textContent = value; }

function clearBanner() {
  $("banner").classList.add("hidden");
  clearTimeout(state.bannerTimer);
}

function banner(message, kind = "error", autoHide = false) {
  const element = $("banner");
  element.textContent = message;
  element.className = "banner " + kind;
  clearTimeout(state.bannerTimer);
  if (autoHide) {
    state.bannerTimer = setTimeout(() => element.classList.add("hidden"), 5000);
  }
}

async function api(path, options = {}) {
  const response = await fetch("/api" + path, {
    credentials: "same-origin",
    ...options,
    headers: {
      ...(options.body ? { "Content-Type": "application/json" } : {}),
      ...(options.headers || {}),
    },
  });

  if (response.status === 204) return null;

  const raw = await response.text();
  let body = null;
  try { body = raw ? JSON.parse(raw) : null; } catch { body = { message: raw }; }

  if (!response.ok) {
    let message = body?.message || body?.error || `HTTP ${response.status}`;
    if (Array.isArray(message)) {
      message = message.map((item) => item.msg || JSON.stringify(item)).join("; ");
    } else if (message && typeof message === "object") {
      message = JSON.stringify(message);
    }
    const error = new Error(message);
    error.status = response.status;
    error.body = body;
    throw error;
  }
  return body;
}

/* ---------- views ---------- */

function showAuth() {
  hide("app-view");
  show("auth-view");
  stopEvents();
  stopFlowTimer();
  state.flow = null;
  hide("modal");
  state.me = null;
  state.accounts = [];
  state.bots = [];
  state.admin = null;
  state.accountId = null;
  state.botId = null;
  state.formFor = null;
  state.chat.clear();
  $("account-list").replaceChildren();
  $("chat-log").replaceChildren();
  $("chat-input").value = "";
  applyAuthMode();
}

function showForm(name) {
  $("login-form").classList.toggle("hidden", name !== "login");
  $("register-form").classList.toggle("hidden", name !== "register");
}

/* Views live in the URL hash, so every account panel has its own link:
   #/account/<id>, #/account/<id>/<instance or "new">, #/add, #/settings, #/admin. */
function route() {
  if (!state.me) return;
  const [, page, id, botId] = location.hash.split("/");
  let view = ["add", "settings", "admin"].includes(page) ? page : "account";
  if (view === "admin" && !state.me.is_admin) view = "account";
  if (view === "account") {
    const wanted = state.accounts.find((account) => account.id === id)
      || state.accounts.find((account) => account.id === state.accountId)
      || state.accounts[0];
    if (wanted) state.accountId = wanted.id;
    if (wanted) state.botId = wanted.id === id ? botId || null : null;
    else view = "add";
  }
  const changed = state.view !== view;
  state.view = view;

  const inAccounts = view === "account" || view === "add";
  $("view-account").classList.toggle("hidden", !inAccounts);
  $("add-panel").classList.toggle("hidden", view !== "add");
  $("account-panel").classList.toggle("hidden", view !== "account");
  $("view-settings").classList.toggle("hidden", view !== "settings");
  $("view-admin").classList.toggle("hidden", view !== "admin");
  document.querySelectorAll("[data-nav]").forEach((link) => {
    if (link.dataset.nav === (inAccounts ? "account" : view)) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  });

  renderSidebar();
  if (view === "account") renderAccountPanel();
  if (view === "admin" && changed) loadAdmin().catch((error) => banner(error.message));
}

/* ---------- signed-out forms ---------- */

// The three limits an admin chooses, from the number fields "<prefix>-accounts",
// "<prefix>-bots" and "<prefix>-smart".
function readLimits(prefix) {
  return {
    max_accounts: Number($(`${prefix}-accounts`).value),
    max_bots: Number($(`${prefix}-bots`).value),
    max_smart_bots: Number($(`${prefix}-smart`).value),
  };
}

function passwordMin() {
  return (state.health && state.health.password_min_length) || 10;
}

function applyHealthUi() {
  const health = state.health || {};
  $("demo-login-form").classList.toggle("hidden", !health.demo_mode);
  $("to-register").classList.toggle("hidden", !health.registration);
  if (!health.registration) showForm("login");
  for (const id of [
    "setup-password", "token-password", "token-confirm", "register-password",
    "password-new", "password-confirm",
  ]) {
    $(id).minLength = passwordMin();
    $(id).placeholder = `At least ${passwordMin()} characters`;
  }
}

function applyAuthMode() {
  const setupRequired = Boolean(state.health && state.health.setup_required);
  hide("setup-card");
  hide("token-card");
  hide("auth-card");
  if (state.inviteToken) {
    show("token-card");
    return;
  }
  if (setupRequired) {
    show("setup-card");
    return;
  }
  show("auth-card");
}

async function loadTokenInfo() {
  const form = $("token-form");
  const button = form.querySelector("button[type=submit]");
  form.classList.add("hidden");
  text("token-title", state.invitePurpose === "reset" ? "Choose a new password" : "Set your password");
  text("token-desc", "Checking this link…");
  try {
    const info = await api(`/auth/invites/${encodeURIComponent(state.inviteToken)}`);
    state.invitePurpose = info.purpose;
    text("token-title", info.purpose === "reset" ? "Choose a new password" : "Create your login");
    $("token-username-row").classList.toggle("hidden", Boolean(info.username));
    $("token-username").required = !info.username;
    const who = info.username || info.display_name || "your account";
    text("token-desc", info.purpose === "reset"
      ? `Set a new password for ${who}. Your other sessions are signed out and your linked `
        + "Minecraft accounts are removed, so nobody else can reach them. Link them again afterwards."
      : info.purpose === "admin"
        ? `Choose the login for ${who}. This user becomes an admin and keeps its Minecraft accounts.`
        : `Choose the login for ${who}. You will be signed in right away.`);
    form.classList.remove("hidden");
    button.disabled = false;
  } catch (error) {
    text("token-desc", error.message || "This link is invalid or has expired.");
    banner(error.message || "This link is invalid or has expired.");
  }
}

async function submitTokenForm(event) {
  event.preventDefault();
  clearBanner();
  const password = $("token-password").value;
  if (password !== $("token-confirm").value) {
    banner("The two passwords do not match.");
    return;
  }
  const min = (state.health && state.health.password_min_length) || 10;
  if (password.length < min) {
    banner(`The password must be at least ${min} characters.`);
    return;
  }
  const button = event.target.querySelector("button[type=submit]");
  button.disabled = true;
  try {
    await api(`/auth/invites/${encodeURIComponent(state.inviteToken)}`, {
      method: "POST",
      body: JSON.stringify({ password, username: $("token-username").value.trim() || null }),
    });
    state.inviteToken = null;
    history.replaceState(null, "", "/");
    banner(state.invitePurpose === "reset" ? "Password updated." : "Account ready.", "ok", true);
    await enterApp();
  } catch (error) {
    banner(error.message);
    button.disabled = false;
  }
}

/* ---------- user ---------- */

function renderUser() {
  const me = state.me;
  const plan = me.plan;
  const demo = Boolean(state.health && state.health.demo_mode);

  text("top-name", me.display_name);
  $("admin-link").classList.toggle("hidden", !me.is_admin);

  text("settings-name", me.display_name);
  text("settings-auth", me.has_password ? "User name and password" : demo ? "Demo" : "None");
  text("limit-accounts", `${me.usage.accounts} of ${plan.max_accounts}`);
  text("limit-bots", `${me.usage.bots} of ${plan.max_bots}`);
  text("limit-smart", `${me.usage.smart_bots || 0} of ${plan.max_smart_bots}`);

  $("password-form").classList.toggle("hidden", !me.has_password);
  $("password-unavailable").classList.toggle("hidden", me.has_password);
  text("password-unavailable", demo
    ? "Demo users have no password."
    : "This user has no password yet. Ask an admin for an invite link.");
}

async function loadMe() {
  state.me = await api("/me");
  state.accounts = state.me.accounts || [];
  for (const key of state.chat.keys()) {
    if (!state.accounts.some((account) => key.startsWith(account.id + "|"))) state.chat.delete(key);
  }
  renderUser();
  renderAddPanel();
  route();
}

/* ---------- account list ---------- */

const NAME_COLORS = ["#7db6ff", "#6fdc88", "#ffc857", "#ff9f6e", "#c3a6ff", "#ff94c2", "#5fd9d3", "#c9dd6a"];

function hashText(value) {
  let hash = 2166136261;
  for (const char of value) hash = Math.imul(hash ^ char.codePointAt(0), 16777619);
  hash = Math.imul(hash ^ (hash >>> 15), 2246822507);
  return (hash ^ (hash >>> 13)) >>> 0;
}

function nameColor(name) {
  return NAME_COLORS[hashText(name) % NAME_COLORS.length];
}

/* A small mirrored pixel pattern made from the name. Drawn here because real
   skins would mean asking another website for every account. */
function avatar(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 8 8");
  svg.setAttribute("shape-rendering", "crispEdges");
  svg.setAttribute("class", "avatar");
  svg.setAttribute("aria-hidden", "true");
  const draw = (fill, d, opacity = 1) => {
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    path.setAttribute("fill", fill);
    path.setAttribute("fill-opacity", opacity);
    path.setAttribute("d", d);
    svg.append(path);
  };
  draw(nameColor(name), "M0 0h8v8h-8z");
  const bits = hashText(name + "#");
  let cells = "";
  for (let index = 0; index < 18; index += 1) {
    if (!((bits >>> index) & 1)) continue;
    const x = 1 + (index % 3);
    const y = 1 + Math.floor(index / 3);
    cells += `M${x} ${y}h1v1h-1zM${7 - x} ${y}h1v1h-1z`;
  }
  draw("#10131d", cells, 0.72);
  return svg;
}

function kindLabel(kind) {
  if (kind === "CONNECTION" || kind === "AFK") return "Connection";
  if (kind === "SMART" || kind === "ACTIVE") return "Smart";
  return kind || "?";
}

function botsFor(accountId) {
  // By server, so an instance keeps its place when it is replaced.
  return state.bots.filter((bot) => bot.account_id === accountId)
    .sort((a, b) => serverOf(a).localeCompare(serverOf(b)));
}

/* The instance the account panel shows, or null for a new one. */
function currentBot() {
  if (state.botId === "new") return null;
  const bots = botsFor(state.accountId);
  return bots.find((bot) => bot.bot_id === state.botId) || bots[0] || null;
}

function openInstance(accountId, botId) {
  history.replaceState(null, "", `#/account/${accountId}/${botId}`);
  route();
}

function serverOf(settings) {
  return `${settings.host}:${settings.port}`;
}

function isRunning(bot) {
  return Boolean(bot) && bot.state !== "stopped";
}

const STATE_LABELS = {
  starting: "Starting",
  connecting: "Connecting",
  connected: "Online",
  reconnecting: "Reconnecting",
};

/* A bot that left at low health stays in the list as "stopped" with a reason. */
function describeState(account, bot) {
  if (isRunning(bot)) return { label: STATE_LABELS[bot.state] || bot.state, css: "state-" + bot.state };
  if (account.reauth_required) return { label: "Sign-in expired", css: "state-problem" };
  if (bot && bot.error) return { label: "Stopped", css: "state-problem" };
  return { label: "Offline", css: "" };
}

function describeAccount(account) {
  const bots = botsFor(account.id);
  if (bots.length < 2 || account.reauth_required) return describeState(account, bots[0] || null);
  const online = bots.filter((bot) => bot.state === "connected").length;
  return {
    label: `${online} of ${bots.length} online`,
    css: online === bots.length ? "state-connected" : bots.some(isRunning) ? "state-connecting" : "state-problem",
  };
}

function renderSidebar() {
  const plan = state.me.plan;
  text("account-usage", `${state.accounts.length}/${plan.max_accounts}`);
  if (state.view === "add") $("add-link").setAttribute("aria-current", "page");
  else $("add-link").removeAttribute("aria-current");

  const rows = state.accounts.map((account) => ({
    id: account.id,
    name: account.mc_name,
    selected: state.view === "account" && account.id === state.accountId,
    ...describeAccount(account),
  }));
  // Status arrives every second; rebuilding would drop focus and clicks.
  const list = $("account-list");
  const signature = JSON.stringify(rows);
  if (list.dataset.signature === signature && list.children.length === rows.length) return;
  list.dataset.signature = signature;
  const focused = document.activeElement && document.activeElement.dataset.account;
  list.replaceChildren(...rows.map((row) => {
    const link = document.createElement("a");
    link.href = `#/account/${row.id}`;
    link.dataset.account = row.id;
    if (row.selected) link.setAttribute("aria-current", "page");
    const name = document.createElement("b");
    name.textContent = row.name;
    const status = document.createElement("small");
    status.className = "state " + row.css;
    status.textContent = row.label;
    const label = document.createElement("span");
    label.append(name, status);
    link.append(avatar(row.name), label);
    return link;
  }));
  if (focused) list.querySelector(`[data-account="${focused}"]`)?.focus();
  // On a phone the list scrolls sideways; keep the open account in view.
  const current = list.querySelector("[aria-current]");
  if (current) list.scrollLeft = current.offsetLeft - list.offsetLeft;
}

function renderAddPanel() {
  const health = state.health || {};
  const full = state.accounts.length >= state.me.plan.max_accounts;
  $("demo-account-form").classList.toggle("hidden", !health.demo_mode);
  $("demo-account-form").querySelector("button").disabled = full;
  $("add-account").classList.toggle("hidden", Boolean(health.demo_mode));
  $("add-account").disabled = full || !health.microsoft_auth;

  let note = "Sign in with the Microsoft account that owns Minecraft: Java Edition.";
  if (full) {
    note = `You have reached your limit of ${state.me.plan.max_accounts} accounts. An admin can raise it.`;
  } else if (health.demo_mode) {
    note = "Demo mode: the account and its instances are simulated.";
  } else if (!health.microsoft_auth) {
    note = "Microsoft sign-in is not set up on this server. The operator has to set MS_CLIENT_ID "
      + "and MS_REDIRECT_URI, or MS_ALLOW_BOTCRAFT_CLIENT_ID=true for private use.";
  } else if (health.microsoft_legacy) {
    note += " You get a code to enter on Microsoft's page.";
  }
  text("account-note", note);
}

/* ---------- account panel ---------- */

function currentAccount() {
  return state.accounts.find((account) => account.id === state.accountId) || null;
}

function renderAccountPanel() {
  const account = currentAccount();
  if (!account) return;
  const bot = currentBot();
  const key = `${account.id}/${bot ? bot.bot_id : "new"}`;
  // While settings are being applied the instance is replaced; keep the form.
  if (state.formFor !== key && !state.busy) {
    state.formFor = key;
    if (!state.keepForm) fillBotForm(account, bot);
    $("chat-input").value = "";
    renderChat();
    loadChat(account.id);
  }
  if (!state.busy) state.keepForm = false;
  renderInstances(account, bot);
  renderStatus(account);
  updateFormState();
}

function renderInstances(account, selected) {
  const bots = botsFor(account.id);
  const list = $("instance-list");
  list.classList.toggle("hidden", bots.length === 0);
  const rows = bots.map((bot) => ({
    id: bot.bot_id,
    name: bot.port === 25565 ? bot.host : serverOf(bot),
    ...describeState(account, bot),
  }));
  rows.push({ id: "new", name: "New instance", label: "", css: "" });
  const current = selected ? selected.bot_id : "new";
  const signature = JSON.stringify([account.id, current, rows]);
  if (list.dataset.signature === signature) return;
  list.dataset.signature = signature;
  const focused = document.activeElement && document.activeElement.dataset.instance;
  list.replaceChildren(...rows.map((row) => {
    const link = document.createElement("a");
    link.href = `#/account/${account.id}/${row.id}`;
    link.dataset.instance = row.id;
    if (row.id === current) link.setAttribute("aria-current", "page");
    link.append(row.name);
    if (row.label) {
      const status = document.createElement("small");
      status.className = "state " + row.css;
      status.textContent = row.label;
      link.append(status);
    }
    return link;
  }));
  if (focused) list.querySelector(`[data-instance="${focused}"]`)?.focus();
}

function renderStatus(account) {
  const bot = currentBot();
  const running = isRunning(bot);
  const { label, css } = !bot && botsFor(account.id).length > 0
    ? { label: "New instance", css: "" }
    : describeState(account, bot);
  if ($("account-name").textContent !== account.mc_name || !$("account-avatar").firstChild) {
    $("account-avatar").replaceChildren(avatar(account.mc_name));
  }
  text("account-name", account.mc_name);
  text("bot-state", label);
  $("bot-state").className = "pill " + css;

  const stop = $("stop-button");
  stop.classList.toggle("hidden", !bot);
  stop.textContent = running ? "Stop" : "Dismiss";
  stop.disabled = state.busy;

  const lastRun = botsFor(account.id).length === 0 ? account.last_run : null;
  let problem = "";
  if (account.reauth_required) {
    problem = "Microsoft sign-in for this account has expired. Sign in again below.";
  } else if (bot && bot.error) {
    problem = bot.error;
  } else if (!bot && lastRun && lastRun.error) {
    problem = lastRun.error;
  }
  $("bot-error").classList.toggle("hidden", !problem);
  text("bot-error", problem ? problem[0].toUpperCase() + problem.slice(1) : "");

  const settings = bot || lastRun;
  const hasHealth = running && bot.health !== null && bot.health !== undefined;
  const health = hasHealth ? Number(bot.health) : 0;
  const low = settings ? settings.low_health_disconnect : 0;
  $("fact-health-row").classList.toggle("hidden", !hasHealth);
  text("fact-health", `${health.toFixed(1)} / 20`);
  const meter = $("health-meter");
  meter.classList.toggle("low", low > 0 && health <= low + 2);
  meter.firstElementChild.style.width = `${Math.max(0, Math.min(100, health * 5))}%`;
  text("fact-low", !settings ? "Not set" : low > 0 ? `${low} health` : "Off");
  text("fact-server", settings ? `${settings.host}:${settings.port}` : "None yet");
  const pos = running && bot.pos;
  $("fact-pos-row").classList.toggle("hidden", !pos);
  if (pos) {
    text("fact-pos", pos.map((value) => Math.round(value * 10) / 10).join(", ")
      + (bot.following ? " (following)" : ""));
  }
  text("fact-kind", settings
    ? kindLabel(settings.kind) + (settings.mc_version ? `, ${settings.mc_version}` : "")
    : "None yet");

  renderChatInput(bot);

  const demo = account.auth_source === "demo";
  text("account-link-state", demo
    ? "Simulated account."
    : account.auth_source === "botcraft"
      ? "Linked with an old sign-in method."
      : `Linked ${new Date(account.created_at * 1000).toLocaleDateString()}. Removing it deletes its stored sign-in.`);
  const anyRunning = botsFor(account.id).some(isRunning);
  $("relink-account").classList.toggle("hidden", !account.reauth_required);
  $("remove-account").disabled = anyRunning || state.busy;
  $("remove-account").title = anyRunning ? "Stop its instances first" : "";
}

function renderChatInput(bot) {
  const smart = isRunning(bot) && bot.kind === "SMART";
  const allowed = state.me.plan.can_send_commands;
  const ready = smart && allowed && bot.state === "connected";
  $("chat-input").disabled = !ready;
  $("chat-send").disabled = !ready;
  $("actions").classList.toggle("hidden", !(smart && allowed));
  for (const button of $("actions").querySelectorAll("button")) button.disabled = !ready;

  let note = "Start with / to run a server command, for example /home.";
  if (!isRunning(bot)) note = "Start the instance to use chat.";
  else if (!allowed) note = "Read-only: an admin has to allow you Smart instances before you can write.";
  else if (!smart) note = "Read-only: Connection instances cannot write. Change the type to Smart.";
  else if (!ready) note = "You can write as soon as the instance is online.";
  text("chat-note", note);
}

/* ---------- bot settings ---------- */

function versionInfo(version) {
  const list = (state.health && state.health.bot_server.version_support) || [];
  return list.find((entry) => entry.version === version);
}

const VERSION_LABELS = {
  tested: "Tested",
  untested: "Built but untested",
  unsupported: "Not supported",
};

function renderVersions() {
  const server = state.health.bot_server;
  const select = $("start-version");
  // Rebuilding closes an open list, so only do it when something changed.
  const signature = JSON.stringify([server.mc_version, server.version_support]);
  if (select.dataset.signature === signature) return;
  select.dataset.signature = signature;
  const previous = select.value || select.dataset.wanted;
  const groups = { tested: [], untested: [], unsupported: [] };
  for (const entry of server.version_support) groups[entry.status].push(entry);

  select.replaceChildren();
  for (const [status, entries] of Object.entries(groups)) {
    if (entries.length === 0) continue;
    const group = document.createElement("optgroup");
    group.label = VERSION_LABELS[status];
    group.disabled = status === "unsupported";
    for (const entry of entries) {
      const option = document.createElement("option");
      option.value = entry.version;
      option.textContent = entry.version;
      group.append(option);
    }
    select.append(group);
  }
  selectVersion(previous);
}

function selectVersion(version) {
  const server = state.health ? state.health.bot_server : { mc_versions: [] };
  const select = $("start-version");
  select.dataset.wanted = version || "";
  select.value = server.mc_versions.includes(version) ? version : server.mc_version || "";
  updateVersionNote();
}

function updateVersionNote() {
  if (!state.health) return;
  const info = versionInfo($("start-version").value);
  let note = "";
  if (!info) note = "No version is available while the bot server is offline.";
  else if (state.health.demo_mode) note = "";
  else if (info.status === "untested") note = "Untested: it may not connect or may behave wrongly.";
  text("version-note", note);
}

function fillBotForm(account, bot) {
  const saved = bot || account.last_run;
  // An account can be on a server only once, so do not suggest a used one.
  const used = !bot && saved && botsFor(account.id).some((item) => serverOf(item) === serverOf(saved));
  $("start-host").value = saved && !used ? saved.host : "";
  $("start-port").value = saved && !used ? saved.port : 25565;
  $("start-low-health").value = saved ? saved.low_health_disconnect : DEFAULT_LOW_HEALTH;
  fillKinds(saved ? saved.kind : "CONNECTION");
  selectVersion(saved ? saved.mc_version : null);
}

function fillKinds(selected) {
  const select = $("start-kind");
  if (!select.options.length) {
    for (const kind of ["CONNECTION", "SMART"]) {
      const option = document.createElement("option");
      option.value = kind;
      option.textContent = kindLabel(kind);
      select.append(option);
    }
  }
  select.value = selected === "SMART" && state.me.plan.max_smart_bots > 0 ? "SMART" : "CONNECTION";
}

function formSettings() {
  return {
    host: $("start-host").value.trim().replace(/\.$/, "").toLowerCase(),
    port: Number($("start-port").value),
    kind: $("start-kind").value,
    mc_version: $("start-version").value || null,
    low_health_disconnect: Number($("start-low-health").value) || 0,
  };
}

function updateFormState() {
  const account = currentAccount();
  if (!account) return;
  const plan = state.me.plan;
  const bot = currentBot();
  const running = isRunning(bot);
  const others = state.bots.filter((item) => item !== bot);
  const smartFree = plan.max_smart_bots - others.filter((item) => item.kind === "SMART").length;

  const kind = $("start-kind").value;
  const smartOption = $("start-kind").querySelector('option[value="SMART"]');
  smartOption.disabled = smartFree <= 0 && kind !== "SMART";
  let kindNote = kind === "SMART"
    ? "Can write in chat, follow players and walk."
    : "Stays online and reads chat. Uses less memory.";
  if (plan.max_smart_bots === 0) kindNote += " An admin has to allow you Smart instances.";
  else if (smartFree <= 0) kindNote += ` All ${plan.max_smart_bots} of your Smart instances are in use.`;
  text("kind-note", kindNote);

  const settings = formSettings();
  const changed = !running || Object.keys(settings).some((key) => settings[key] !== bot[key]);
  let blocked = "";
  if (account.reauth_required) blocked = "Sign in again before you start this account.";
  else if (others.length >= plan.max_bots) blocked = `You already run ${others.length} instances. Your limit is ${plan.max_bots}.`;
  else if (kind === "SMART" && smartFree <= 0) blocked = "No Smart instance is free.";
  else if (others.some((item) => item.account_id === account.id && serverOf(item) === serverOf(settings))) {
    blocked = "This account already has an instance on that server.";
  }

  const button = $("start-button");
  button.textContent = state.busy ? "Working…" : running ? "Save and reconnect" : "Start";
  button.disabled = state.busy || Boolean(blocked) || !changed;
  // Next to the field, so nobody has to look for the button further down.
  const lowSave = $("low-save");
  lowSave.classList.toggle("hidden",
    !running || settings.low_health_disconnect === bot.low_health_disconnect);
  lowSave.disabled = button.disabled;
  text("start-note", blocked || (running && changed ? "The instance leaves the server for a moment and joins again." : ""));
}

async function withBusy(action) {
  if (state.busy) return;
  state.busy = true;
  clearBanner();
  route();
  try {
    await action();
  } catch (error) {
    if (error.status === 401) {
      showAuth();
      banner("Sign in again.");
    } else {
      banner(error.message);
    }
  } finally {
    state.busy = false;
    if (state.me) {
      await Promise.allSettled([loadBots(), loadMe()]);
      route();
    }
  }
}

function startBot(event) {
  event.preventDefault();
  const account = currentAccount();
  if (!account) return;
  const settings = formSettings();
  const old = currentBot();
  withBusy(async () => {
    // A bot keeps the settings it was started with, so changing them means
    // replacing it. A bot that left at low health also has to go first.
    if (old) await api(`/bots/${old.bot_id}`, { method: "DELETE" });
    try {
      const bot = await api("/bots", {
        method: "POST",
        body: JSON.stringify({ account_id: account.id, ...settings }),
      });
      await loadBots();
      if (state.accountId === account.id) openInstance(account.id, bot.bot_id);
    } catch (error) {
      // Nothing runs with these settings now; leave them in the form.
      if (state.accountId === account.id) {
        state.keepForm = true;
        openInstance(account.id, "new");
      }
      throw error;
    }
  });
}

function stopBot() {
  const bot = currentBot();
  if (!bot) return;
  withBusy(() => api(`/bots/${bot.bot_id}`, { method: "DELETE" }));
}

function removeAccount() {
  const account = currentAccount();
  if (!account || !confirm(`Remove ${account.mc_name}? Its stored sign-in is deleted.`)) return;
  withBusy(async () => {
    for (const bot of botsFor(account.id)) await api(`/bots/${bot.bot_id}`, { method: "DELETE" });
    await api(`/accounts/${account.id}`, { method: "DELETE" });
    state.accountId = null;
    banner(`${account.mc_name} removed.`, "ok", true);
  });
}

async function loadBots() {
  try {
    state.bots = await api("/bots");
    if (state.me) route();
  } catch (error) {
    if (error.status === 401) showAuth();
    else banner(error.message);
  }
}

/* ---------- chat and commands ---------- */

/* Chat is kept per account and server, so it survives a reconnect. */
function chatKey(accountId, server) {
  return `${accountId}|${server}`;
}

function currentChatKey() {
  const account = currentAccount();
  if (!account) return "";
  const settings = currentBot() || (botsFor(account.id).length === 0 ? account.last_run : null);
  return settings ? chatKey(account.id, serverOf(settings)) : "";
}

function chatLines(key) {
  if (!state.chat.has(key)) state.chat.set(key, []);
  return state.chat.get(key);
}

function chatRow(line) {
  const row = document.createElement("p");
  if (line.system) row.className = "system";
  const time = document.createElement("time");
  time.textContent = new Date(line.at * 1000)
    .toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }) + " ";
  row.append(time);
  if (!line.system) {
    const sender = document.createElement("b");
    sender.textContent = `${line.sender || "?"}: `;
    sender.style.color = nameColor(line.sender || "?");
    row.append(sender);
  }
  row.append(line.message);
  return row;
}

function renderChat() {
  const log = $("chat-log");
  const key = currentChatKey();
  const lines = key ? chatLines(key) : [];
  if (lines.length === 0) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent = "No chat yet.";
    log.replaceChildren(empty);
    return;
  }
  log.replaceChildren(...lines.map(chatRow));
  log.scrollTop = log.scrollHeight;
}

function addChat(key, line) {
  const lines = chatLines(key);
  if (line.id && lines.some((item) => item.id === line.id)) return;
  lines.push(line);
  if (lines.length > CHAT_LIMIT) lines.shift();
  if (key !== currentChatKey()) return;

  const log = $("chat-log");
  if (lines.length === 1) {
    renderChat();
    return;
  }
  // Keep the place of someone who scrolled up to read.
  const atEnd = log.scrollHeight - log.scrollTop - log.clientHeight < 40;
  log.append(chatRow(line));
  while (log.children.length > lines.length) log.firstChild.remove();
  if (atEnd) log.scrollTop = log.scrollHeight;
}

async function loadChat(accountId) {
  let history;
  try {
    history = await api(`/accounts/${accountId}/chat`);
  } catch {
    return; // live chat still works without the history
  }
  for (const server of new Set(history.map((line) => line.server))) {
    const key = chatKey(accountId, server);
    const lines = chatLines(key);
    const known = new Set(lines.map((line) => line.id));
    const missing = history.filter((line) => line.server === server && !known.has(line.id));
    if (missing.length === 0) continue;
    const merged = [...lines, ...missing].sort((a, b) => (a.id || 0) - (b.id || 0)).slice(-CHAT_LIMIT);
    state.chat.set(key, merged);
    if (key === currentChatKey()) renderChat();
  }
}

async function sendCommand(payload) {
  const bot = currentBot();
  if (!bot) return false;
  try {
    await api(`/bots/${bot.bot_id}/commands`, { method: "POST", body: JSON.stringify(payload) });
    clearBanner();
    return true;
  } catch (error) {
    banner(error.message);
    return false;
  }
}

async function sendChat(event) {
  event.preventDefault();
  const input = $("chat-input");
  const message = input.value.trim();
  if (!message) return;
  input.value = "";
  if (!await sendCommand({ action: "say", message }) && !input.value) input.value = message;
}

/* ---------- Microsoft sign-in flows (browser PKCE or legacy device code) ---------- */

const FLOW_BASE = "/auth/microsoft/";

async function startMicrosoftFlow() {
  clearBanner();
  try {
    const flow = await api("/auth/microsoft/start", {
      method: "POST",
      body: JSON.stringify({ mode: "link" }),
    });
    if (flow.authorization_url) {
      window.location.assign(flow.authorization_url);
      return;
    }
    openFlow(flow);
  } catch (error) {
    banner(error.message);
  }
}

function openFlow(flow) {
  state.flow = { ...flow, id: flow.flow_id };
  stopFlowTimer();
  text("modal-title", "Link a Minecraft account");
  show("modal");
  renderFlow(state.flow);
  if (flow.status === "starting" || flow.status === "pending") {
    state.flowTimer = setInterval(pollFlow, 2000);
  }
}

function stopFlowTimer() {
  if (state.flowTimer) clearInterval(state.flowTimer);
  state.flowTimer = null;
}

function renderFlow(flow) {
  const status = flow.status;
  if (status === "complete") {
    text("flow-status", "Account linked.");
  } else if (status === "error") {
    text("flow-status", "Sign-in failed.");
  } else if (status === "expired") {
    text("flow-status", "This code expired. Start again.");
  } else if (status === "cancelled") {
    text("flow-status", "Sign-in cancelled.");
  } else if (flow.user_code) {
    text("flow-status", "Waiting for Microsoft sign-in…");
  } else if (flow.auth_mode === "pkce") {
    text("flow-status", "Waiting for Microsoft sign-in in the browser…");
  } else {
    text("flow-status", "Starting the Microsoft sign-in…");
  }

  $("flow-code-box").classList.toggle("hidden", !flow.user_code);
  if (flow.user_code) {
    text("flow-code", flow.user_code);
    const link = $("flow-link");
    link.href = flow.verification_uri || DEMO_LINK;
    link.textContent = flow.verification_uri || DEMO_LINK;
  }
  text("flow-message", flow.message || "");
  const error = $("flow-error");
  error.classList.toggle("hidden", !flow.error);
  error.textContent = flow.error || "";
  $("flow-cancel").textContent = status === "complete" ? "Close" : "Cancel";
}

async function finishFlow(flow) {
  closeFlow(false);
  await loadMe();
  if (flow.account_id) location.hash = `#/account/${flow.account_id}`;
}

async function pollFlow() {
  const current = state.flow;
  if (!current) return;
  try {
    const result = await api(FLOW_BASE + current.id);
    const merged = {
      ...current,
      mode: result.mode || current.mode,
      auth_mode: result.auth_mode || current.auth_mode,
      status: result.status,
      error: result.error,
      account_id: result.account_id,
    };
    state.flow = merged;
    renderFlow(merged);
    if (result.status === "complete") {
      stopFlowTimer();
      await finishFlow(merged);
    } else if (["error", "expired", "cancelled"].includes(result.status)) {
      stopFlowTimer();
    }
  } catch (error) {
    stopFlowTimer();
    text("flow-status", "Could not check the sign-in.");
    const box = $("flow-error");
    box.classList.remove("hidden");
    box.textContent = error.message;
  }
}

async function closeFlow(cancel) {
  stopFlowTimer();
  const flow = state.flow;
  state.flow = null;
  hide("modal");
  if (cancel && flow && ["starting", "pending"].includes(flow.status)) {
    try { await api(FLOW_BASE + flow.id, { method: "DELETE" }); } catch { /* ignore */ }
  }
}

/* ---------- admin ---------- */

async function loadAdmin() {
  if (!state.me || !state.me.is_admin) return;
  state.admin = await api("/admin/overview");
  renderAdmin();
}

function auditDetailText(detail) {
  if (!detail || typeof detail !== "object") return "";
  return Object.entries(detail).map(([key, value]) => {
    if (value && typeof value === "object" && "from" in value && "to" in value) {
      return `${key}: ${value.from} → ${value.to}`;
    }
    if (Array.isArray(value)) return `${key}: ${value.join(", ")}`;
    if (value && typeof value === "object") return `${key}: ${JSON.stringify(value)}`;
    return `${key}: ${value}`;
  }).join(" · ");
}

function showAdminLink(purpose, url, expiresAt, who) {
  $("admin-link-box").classList.remove("hidden");
  $("admin-link-input").value = url;
  const when = new Date(expiresAt * 1000).toLocaleString();
  const what = purpose === "reset" ? "Password reset link" : "Invite link";
  text("admin-link-note", `${what} for ${who}. It works once and expires ${when}. Send it to the user directly; it is shown only now.`);
}

function adminFact(label, value) {
  const item = document.createElement("div");
  const term = document.createElement("dt");
  term.textContent = label;
  const detail = document.createElement("dd");
  detail.textContent = value;
  item.append(term, detail);
  return item;
}

function renderAdmin() {
  const data = state.admin;
  if (!data) return;
  const users = data.stats.users;
  $("admin-stats").replaceChildren(
    adminFact("Users", `${users.active} active, ${users.invited} invited, ${users.disabled} disabled`),
    adminFact("Minecraft accounts", data.stats.accounts),
    adminFact("Running instances", data.stats.bots.running),
    adminFact("Bot server", data.bot_server.connected ? "Connected" : "Offline"),
    adminFact("Minecraft versions", (data.bot_server.mc_versions || []).join(", ") || "None"),
    adminFact("Uptime", `${Math.floor(data.uptime_s / 3600)} h ${Math.floor((data.uptime_s % 3600) / 60)} min`),
  );

  const registration = data.registration;
  $("registration-enabled").checked = registration.enabled;
  $("registration-accounts").value = registration.max_accounts;
  $("registration-bots").value = registration.max_bots;
  $("registration-smart").value = registration.max_smart_bots;

  const usersBody = $("admin-users-body");
  usersBody.replaceChildren();
  for (const user of data.users) {
    const row = document.createElement("tr");
    const status = user.status || "active";

    const identity = document.createElement("td");
    const strong = document.createElement("strong");
    strong.textContent = user.display_name;
    const seen = document.createElement("div");
    seen.className = "muted small";
    const createdText = new Date(user.created_at * 1000).toLocaleDateString();
    const loginText = user.last_login_at
      ? new Date(user.last_login_at * 1000).toLocaleString()
      : "never";
    seen.textContent = `joined ${createdText} · last login ${loginText}`;
    identity.append(strong, seen);

    const statusCell = document.createElement("td");
    const chip = document.createElement("span");
    chip.className = "status-" + status;
    let statusLabel = status;
    if (status === "active" && user.invite_pending) statusLabel = "active · invite sent";
    if (user.reset_pending) statusLabel += " · reset sent";
    chip.textContent = statusLabel;
    statusCell.append(chip);

    const limitsCell = document.createElement("td");
    const limits = document.createElement("div");
    limits.className = "limit-inputs";
    const limitInputs = {};
    for (const [key, label, value] of [
      ["max_accounts", "Accounts", user.max_accounts],
      ["max_bots", "Instances", user.max_bots],
      ["max_smart_bots", "Smart", user.max_smart_bots],
    ]) {
      const input = document.createElement("input");
      input.type = "number";
      input.min = "0";
      input.max = "1000";
      input.value = String(value);
      input.title = label;
      input.setAttribute("aria-label", `${label} limit for ${user.display_name}`);
      limitInputs[key] = input;
      limits.append(input);
    }
    limitsCell.append(limits);

    const adminCell = document.createElement("td");
    const adminBox = document.createElement("input");
    adminBox.type = "checkbox";
    adminBox.checked = user.is_admin;
    adminBox.disabled = user.id === state.me.id;
    adminBox.title = user.id === state.me.id
      ? "You cannot change your own admin access"
      : "Admin";
    adminCell.append(adminBox);

    const usageCell = document.createElement("td");
    usageCell.className = "nowrap";
    usageCell.textContent = `${user.accounts} / ${user.running_bots} / ${user.smart_bots}`;

    const actions = document.createElement("td");
    const actionBox = document.createElement("div");
    actionBox.className = "row-actions";

    const save = document.createElement("button");
    save.type = "button";
    save.textContent = "Save";
    save.onclick = async () => {
      const payload = {};
      for (const key of ["max_accounts", "max_bots", "max_smart_bots"]) {
        const value = Number(limitInputs[key].value);
        if (!Number.isInteger(value) || value < 0) {
          banner("Limits must be whole numbers of 0 or more.");
          return;
        }
        if (value !== user[key]) payload[key] = value;
      }
      if (adminBox.checked !== user.is_admin) payload.is_admin = adminBox.checked;
      if (Object.keys(payload).length === 0) {
        banner("No changes to save.", "info", true);
        return;
      }
      try {
        await api(`/admin/users/${user.id}`, { method: "PATCH", body: JSON.stringify(payload) });
        banner("User updated.", "ok", true);
        await loadAdmin();
        if (user.id === state.me.id) await loadMe();
      } catch (error) {
        banner(error.message);
      }
    };
    actionBox.append(save);

    const toggle = document.createElement("button");
    toggle.type = "button";
    if (status === "disabled") {
      toggle.textContent = "Enable";
      toggle.onclick = async () => {
        try {
          await api(`/admin/users/${user.id}/enable`, { method: "POST" });
          banner(`${user.display_name} enabled.`, "ok", true);
          await loadAdmin();
        } catch (error) {
          banner(error.message);
        }
      };
    } else {
      toggle.textContent = "Disable";
      toggle.className = "danger";
      toggle.disabled = user.id === state.me.id;
      toggle.onclick = async () => {
        if (!confirm(`Disable ${user.display_name}? Their sessions end and their instances stop.`)) return;
        try {
          const result = await api(`/admin/users/${user.id}/disable`, { method: "POST" });
          banner(`${user.display_name} disabled. ${result.bots_stopped} instances stopped.`, "ok", true);
          await loadAdmin();
        } catch (error) {
          banner(error.message);
        }
      };
    }
    actionBox.append(toggle);

    if (status === "active" && user.id !== state.me.id) {
      const reset = document.createElement("button");
      reset.type = "button";
      reset.textContent = user.has_password ? "Reset password" : "Set password link";
      reset.onclick = async () => {
        if (!confirm(`Create a password link for ${user.display_name}? When it is used, their linked `
          + "Minecraft accounts are removed and they have to link them again. This keeps those "
          + "accounts private from everyone else, admins included.")) return;
        try {
          const result = await api(`/admin/users/${user.id}/reset-password`, { method: "POST" });
          showAdminLink(result.purpose, result.url, result.expires_at, user.display_name);
          banner("One-time password reset link created.", "ok", true);
          await loadAdmin();
        } catch (error) {
          banner(error.message);
        }
      };
      actionBox.append(reset);
    }

    if (status !== "disabled" && !user.has_password && user.id !== state.me.id) {
      const invite = document.createElement("button");
      invite.type = "button";
      invite.textContent = "New invite";
      invite.onclick = async () => {
        try {
          const result = await api(`/admin/users/${user.id}/invite`, { method: "POST" });
          showAdminLink(result.purpose, result.url, result.expires_at, user.display_name);
          banner("New invite link created.", "ok", true);
          await loadAdmin();
        } catch (error) {
          banner(error.message);
        }
      };
      actionBox.append(invite);
    }

    if (user.id !== state.me.id) {
      const signout = document.createElement("button");
      signout.type = "button";
      signout.textContent = "Sign out sessions";
      signout.onclick = async () => {
        if (!confirm(`Sign out all sessions of ${user.display_name}?`)) return;
        try {
          const result = await api(`/admin/users/${user.id}/revoke-sessions`, { method: "POST" });
          banner(`${result.sessions_revoked} sessions signed out.`, "ok", true);
          await loadAdmin();
        } catch (error) {
          banner(error.message);
        }
      };
      actionBox.append(signout);
    }

    actions.append(actionBox);
    row.append(identity, statusCell, limitsCell, adminCell, usageCell, actions);
    usersBody.append(row);
  }

  const audit = data.audit || [];
  $("admin-audit-empty").classList.toggle("hidden", audit.length > 0);
  $("admin-audit-table").classList.toggle("hidden", audit.length === 0);
  const auditBody = $("admin-audit-body");
  auditBody.replaceChildren();
  for (const entry of audit) {
    const row = document.createElement("tr");
    const cells = [
      new Date(entry.at * 1000).toLocaleString(),
      entry.actor_label || entry.actor_id || "—",
      entry.action,
      entry.target_label || entry.target_user_id || "—",
      auditDetailText(entry.detail) || "—",
    ];
    for (const [index, value] of cells.entries()) {
      const cell = document.createElement("td");
      cell.textContent = value;
      if (index === 2) cell.className = "mono";
      if (index === 4) cell.className = "muted small";
      row.append(cell);
    }
    auditBody.append(row);
  }
}

/* ---------- events ---------- */

function stopEvents() {
  if (state.source) state.source.close();
  state.source = null;
}

function connectEvents() {
  stopEvents();
  const source = new EventSource("/api/events");
  state.source = source;

  source.addEventListener("snapshot", () => {
    loadBots();
    if (state.accountId) loadChat(state.accountId);
  });

  source.addEventListener("bot", (event) => {
    let message = null;
    try { message = JSON.parse(event.data); } catch { return; }
    const data = message.data || {};
    const bot = state.bots.find((item) => item.bot_id === message.bot_id);

    if (message.type === "event.chat") {
      if (data.account_id && data.server) {
        addChat(chatKey(data.account_id, data.server), {
          id: data.id,
          at: data.at || Date.now() / 1000,
          sender: String(data.sender || ""),
          message: String(data.message || ""),
          system: Boolean(data.system),
        });
      }
    } else if (message.type === "event.accounts") {
      loadMe().catch(() => {});
    } else if (message.type === "event.status" && bot && data.state === bot.state) {
      // Plain health/position update: no need to ask the server again.
      for (const key of ["name", "health", "pos", "following", "error"]) {
        if (key in data) bot[key] = data[key];
      }
      route();
    } else if (message.type === "event.status" || message.type === "event.kicked") {
      loadBots();
    }
  });
}

/* ---------- health / boot ---------- */

async function loadHealth() {
  const status = $("top-status");
  try {
    const health = await api("/health");
    state.health = health;
    const connected = health.bot_server.connected;
    status.textContent = health.demo_mode ? "Demo mode" : connected ? "" : "Bot server offline";
    status.classList.toggle("bad", !connected);
    applyHealthUi();
    renderVersions();
    if (state.me) renderAddPanel();
  } catch {
    status.textContent = "Panel not reachable";
    status.classList.add("bad");
  }
}

function onSubmit(id, handler) {
  $(id).onsubmit = async (event) => {
    event.preventDefault();
    clearBanner();
    const button = event.target.querySelector("button[type=submit]");
    button.disabled = true;
    try {
      await handler();
    } catch (error) {
      banner(error.message);
    } finally {
      button.disabled = false;
    }
  };
}

function post(path, payload) {
  return api(path, { method: "POST", body: JSON.stringify(payload) });
}

function bindForms() {
  $("to-register").onclick = () => showForm("register");
  $("to-login").onclick = () => showForm("login");

  onSubmit("setup-form", async () => {
    await post("/auth/setup", {
      username: $("setup-username").value,
      password: $("setup-password").value,
      setup_token: $("setup-token").value,
    });
    $("setup-form").reset();
    await loadHealth();
    await enterApp();
  });
  onSubmit("login-form", async () => {
    await post("/auth/login", {
      username: $("login-username").value,
      password: $("login-password").value,
    });
    $("login-form").reset();
    await enterApp();
  });
  onSubmit("register-form", async () => {
    await post("/auth/register", {
      username: $("register-username").value,
      password: $("register-password").value,
    });
    $("register-form").reset();
    await enterApp();
  });
  onSubmit("demo-login-form", async () => {
    await post("/auth/demo", {
      username: $("demo-username").value,
      ...readLimits("demo"),
      is_admin: $("demo-admin").checked,
    });
    await enterApp();
  });
  $("token-form").onsubmit = submitTokenForm;
  $("token-back").onclick = () => {
    state.inviteToken = null;
    history.replaceState(null, "", "/");
    clearBanner();
    showForm("login");
    showAuth();
  };

  $("add-account").onclick = startMicrosoftFlow;
  $("relink-account").onclick = startMicrosoftFlow;
  onSubmit("demo-account-form", async () => {
    const account = await post("/accounts/demo", { name: $("demo-account-name").value });
    await loadMe();
    location.hash = `#/account/${account.id}`;
  });

  $("bot-form").onsubmit = startBot;
  for (const id of ["start-host", "start-port", "start-low-health", "start-version", "start-kind"]) {
    $(id).addEventListener("input", updateFormState);
  }
  $("start-version").addEventListener("change", updateVersionNote);
  $("stop-button").onclick = stopBot;
  $("remove-account").onclick = removeAccount;
  $("chat-form").onsubmit = sendChat;
  $("follow-form").onsubmit = (event) => {
    event.preventDefault();
    sendCommand({ action: "follow", player: $("follow-player").value.trim() });
  };
  $("goto-form").onsubmit = (event) => {
    event.preventDefault();
    sendCommand({
      action: "goto",
      x: Number($("goto-x").value),
      y: Number($("goto-y").value),
      z: Number($("goto-z").value),
    });
  };
  $("cancel-button").onclick = () => sendCommand({ action: "cancel" });

  onSubmit("password-form", async () => {
    const next = $("password-new").value;
    if (next !== $("password-confirm").value) throw new Error("The two new passwords do not match.");
    await post("/auth/password", {
      current_password: $("password-current").value,
      new_password: next,
    });
    $("password-form").reset();
    banner("Password changed. Other devices are signed out.", "ok", true);
  });

  $("logout-button").onclick = async () => {
    try { await api("/auth/logout", { method: "POST" }); } catch { /* ignore */ }
    stopEvents();
    location.href = "/";
  };

  $("flow-cancel").onclick = () => closeFlow(true);

  $("admin-refresh").onclick = () => loadAdmin().catch((error) => banner(error.message));
  $("admin-copy-link").onclick = async () => {
    const input = $("admin-link-input");
    try {
      await navigator.clipboard.writeText(input.value);
      banner("Link copied.", "ok", true);
    } catch {
      input.select();
      const ok = document.execCommand && document.execCommand("copy");
      banner(ok ? "Link copied." : "Copy failed. Select the link and copy it manually.", ok ? "ok" : "error", Boolean(ok));
    }
  };
  onSubmit("admin-registration-form", async () => {
    await post("/admin/registration", {
      enabled: $("registration-enabled").checked,
      ...readLimits("registration"),
    });
    banner("Registration settings saved.", "ok", true);
    await Promise.all([loadAdmin(), loadHealth()]);
  });
  $("admin-create-form").onsubmit = async (event) => {
    event.preventDefault();
    clearBanner();
    const payload = {
      username: $("admin-create-username").value,
      ...readLimits("admin-create"),
      is_admin: $("admin-create-admin").checked,
    };
    const button = event.target.querySelector("button[type=submit]");
    button.disabled = true;
    try {
      const result = await api("/admin/users", { method: "POST", body: JSON.stringify(payload) });
      showAdminLink(result.purpose, result.url, result.expires_at, result.user.display_name);
      banner(`${result.user.display_name} created. The invite link is below the form.`, "ok", true);
      $("admin-create-form").reset();
      await loadAdmin();
    } catch (error) {
      banner(error.message);
    } finally {
      button.disabled = false;
    }
  };
}

async function boot() {
  bindForms();
  window.addEventListener("hashchange", () => {
    clearBanner();
    route();
  });
  await loadHealth();
  const params = new URLSearchParams(location.search);
  const invite = params.get("invite");
  const reset = params.get("reset");
  state.inviteToken = invite || reset || null;
  state.invitePurpose = reset && !invite ? "reset" : "invite";
  state.msFlowId = params.get("ms_flow");
  state.msAuthError = params.get("ms_auth_error");

  setInterval(async () => {
    if (document.hidden) return;
    await Promise.allSettled([loadHealth(), state.me ? loadBots() : null]);
  }, 5000);

  if (state.inviteToken) {
    showAuth();
    await loadTokenInfo();
    return;
  }

  if (state.msFlowId || state.msAuthError) {
    const handled = await handleMicrosoftReturn();
    if (handled) return;
  }

  try {
    await enterApp();
  } catch (error) {
    showAuth();
    if (error.status !== 401) banner(error.message);
  }
}

async function handleMicrosoftReturn() {
  const errorCode = state.msAuthError;
  const flowId = state.msFlowId;
  state.msAuthError = null;
  state.msFlowId = null;
  history.replaceState(null, "", "/");
  if (errorCode) {
    banner("Microsoft sign-in link is invalid or expired. Start again.");
    return false;
  }
  if (!flowId) return false;

  let flow;
  try {
    await enterApp();
    flow = await api(`/auth/microsoft/${encodeURIComponent(flowId)}`);
  } catch (error) {
    if (error.status === 401) {
      showAuth();
      banner("Sign in, then link your Minecraft account again.");
    } else {
      banner(error.message || "Could not complete the Microsoft sign-in.");
    }
    return true;
  }
  if (flow.status === "complete") {
    if (flow.account_id) {
      history.replaceState(null, "", `#/account/${flow.account_id}`);
      route();
    }
    banner("Minecraft account linked.", "ok", true);
  } else {
    banner(flow.error || "Microsoft sign-in failed. Start again.");
  }
  return true;
}

async function enterApp() {
  const me = await api("/me");
  const bots = await api("/bots");
  state.me = me;
  state.accounts = me.accounts || [];
  state.bots = bots;
  state.view = null;
  state.formFor = null;
  hide("auth-view");
  show("app-view");
  renderUser();
  renderAddPanel();
  route();
  connectEvents();
}

boot();
