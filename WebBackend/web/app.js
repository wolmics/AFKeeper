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
  authTab: "login",
  panel: "bots",
  flow: null,
  flowTimer: null,
  admin: null,
  bannerTimer: null,
  inviteToken: null,
  invitePurpose: "invite",
  msFlowId: null,
  msAuthError: null,
  presets: [],
};

const FALLBACK_PRESETS = [
  { slug: "starter", name: "Starter", max_accounts: 3, max_bots: 3, max_smart_bots: 0 },
  { slug: "standard", name: "Standard", max_accounts: 10, max_bots: 6, max_smart_bots: 2 },
  { slug: "full", name: "Full", max_accounts: 20, max_bots: 10, max_smart_bots: 10 },
];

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
  $("bots-list").replaceChildren();
  $("accounts-body").replaceChildren();
  $("chat-log").replaceChildren();
  show("top-links");
  hide("top-user");
  document.querySelectorAll("#app-tabs button").forEach((button) => {
    button.classList.toggle("active", button.dataset.panel === "bots");
  });
  applyAuthMode();
}

function showApp() {
  hide("auth-view");
  hide("top-links");
  show("app-view");
  show("top-user");
  switchPanel(state.panel);
}

function switchPanel(name) {
  state.panel = name;
  document.querySelectorAll("#app-tabs button").forEach((button) => {
    button.classList.toggle("active", button.dataset.panel === name);
  });
  document.querySelectorAll("section[data-panel]").forEach((section) => {
    section.classList.toggle("hidden", section.dataset.panel !== name);
  });
  if (name === "admin") loadAdmin().catch((error) => banner(error.message));
}

function switchAuthTab(name) {
  if (name === "register" && state.health && !state.health.registration) name = "login";
  state.authTab = name;
  document.querySelectorAll("[data-auth-tab]").forEach((button) => {
    button.classList.toggle("active", button.dataset.authTab === name);
  });
  $("login-form").classList.toggle("hidden", name !== "login");
  $("register-form").classList.toggle("hidden", name !== "register");
}

/* ---------- auth modes / presets / password policy ---------- */

function presetList() {
  return (state.health && state.health.presets) || state.presets || FALLBACK_PRESETS;
}

function fillPresetSelect(select, presets, selected = "starter") {
  select.replaceChildren();
  for (const preset of presets) {
    const option = document.createElement("option");
    option.value = preset.slug;
    option.textContent = `${preset.name} — ${preset.max_accounts} accounts, ${preset.max_bots} bots, ${preset.max_smart_bots} Smart`;
    select.append(option);
  }
  if ([...select.options].some((option) => option.value === selected)) select.value = selected;
}

function applyPasswordPolicy() {
  const min = (state.health && state.health.password_min_length) || 10;
  for (const id of [
    "setup-password", "token-password", "token-confirm", "register-password",
    "password-new", "password-confirm",
  ]) {
    const input = $(id);
    if (input) {
      input.minLength = min;
      input.placeholder = `At least ${min} characters`;
    }
  }
  const note = `At least ${min} characters.`;
  text("setup-password-hint", `${note} The token is set by the server operator.`);
  text("token-password-hint", `${note} The link works once.`);
  text("register-password-hint", `${note} Passwords are stored as scrypt hashes.`);
  text("password-note", `${note} Changing your password signs out your other devices and keeps this browser signed in.`);
}

function applyHealthUi() {
  const health = state.health || {};
  const registration = Boolean(health.registration);
  $("demo-login-box").classList.toggle("hidden", !health.demo_mode);
  $("microsoft-login-box").classList.toggle("hidden", !health.microsoft_signin);
  const loginHint = $("microsoft-login-hint");
  if (loginHint) {
    loginHint.textContent = health.microsoft_legacy
      ? "Legacy private mode: uses Botcraft's public app with a device code. Open microsoft.com/link and enter the code shown. This is not phishing-resistant."
      : "Opens Microsoft sign-in in this browser (Authorization Code + PKCE). Tokens stay encrypted on this server.";
  }
  $("auth-register-tab").classList.toggle("hidden", !registration);
  $("hero-register-button").classList.toggle("hidden", !registration);
  $("login-register-hint").classList.toggle("hidden", !registration);
  $("invite-only-note").classList.toggle("hidden", registration);
  fillPresetSelect($("demo-preset"), presetList(), $("demo-preset").value || "standard");
  applyPasswordPolicy();
  if (state.authTab === "register" && !registration) {
    state.authTab = "login";
    $("login-form").classList.remove("hidden");
    $("register-form").classList.add("hidden");
    document.querySelectorAll("[data-auth-tab]").forEach((button) => {
      button.classList.toggle("active", button.dataset.authTab === "login");
    });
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
    text("token-title", info.purpose === "reset" ? "Choose a new password" : "Set your password");
    const who = info.email || info.display_name || "your account";
    text("token-desc", info.purpose === "reset"
      ? `Set a new password for ${who}. All other sessions will be signed out.`
      : `Create a password for ${who}. You will be signed in right away.`);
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
      body: JSON.stringify({ password }),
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

/* ---------- header / plan ---------- */

function kindLabel(kind) {
  if (kind === "CONNECTION" || kind === "AFK") return "Connection";
  if (kind === "SMART" || kind === "ACTIVE") return "Smart";
  return kind || "?";
}

function kindOptionLabel(kind) {
  return kind === "SMART"
    ? "Smart — full client, accepts commands"
    : "Connection — light, keeps the account online";
}

function renderHeader() {
  const me = state.me;
  if (!me) return;
  const plan = me.plan;

  const isDemo = Boolean(state.health && state.health.demo_mode);
  text("welcome-email", me.email || (isDemo ? "Demo account" : "Microsoft account"));
  text("welcome-name", me.display_name || "Dashboard");
  text("top-name", me.display_name || me.email || "");
  const smartUsed = me.usage.smart_bots || 0;
  text("usage", `${me.usage.accounts}/${plan.max_accounts} accounts · ${me.usage.bots}/${plan.max_bots} bots · ${smartUsed}/${plan.max_smart_bots} Smart`);
  const atLimit = me.usage.accounts >= plan.max_accounts
    || me.usage.bots >= plan.max_bots
    || (plan.max_smart_bots > 0 && smartUsed >= plan.max_smart_bots);
  $("usage").className = "usage" + (atLimit ? " at-limit" : "");

  text("top-tier", plan.name);
  $("top-tier").className = "chip" + (plan.max_smart_bots > 0 ? " accent" : "");

  $("admin-tab").classList.toggle("hidden", !me.is_admin);
  $("admin-shortcut").classList.toggle("hidden", !me.is_admin);

  text("tier-summary", `${plan.name} plan: ${plan.max_accounts} accounts, ${plan.max_bots} bots, ${plan.max_smart_bots} Smart ${plan.max_smart_bots === 1 ? "slot" : "slots"} · ${plan.max_smart_bots > 0 ? "Connection and Smart bots" : "Connection bots only"} · low-health disconnect.`);

  renderSettings();
}

function renderSettings() {
  const me = state.me;
  if (!me) return;
  const isDemo = Boolean(state.health && state.health.demo_mode);
  text("settings-name", me.display_name || "—");
  text("settings-email", me.email || (isDemo ? "Demo account (no email)" : "Microsoft account (no email)"));
  const plan = me.plan;
  text("settings-plan", `${plan.name} · ${plan.max_accounts} accounts · ${plan.max_bots} bots · ${plan.max_smart_bots} Smart`);
  text("settings-auth", me.has_password
    ? "Email and password"
    : isDemo ? "Demo sign-in" : "Microsoft sign-in");

  const hasPassword = Boolean(me.has_password);
  $("password-form").classList.toggle("hidden", !hasPassword);
  $("password-unavailable").classList.toggle("hidden", hasPassword);
  text("password-unavailable", isDemo
    ? "Demo accounts have no password. Register an email + password account to use this form."
    : "This account signs in with Microsoft. It has no password to change.");
}

function renderAccounts() {
  const me = state.me;
  if (!me) return;
  const plan = me.plan;
  const accounts = me.accounts || [];
  state.accounts = accounts;

  text("account-usage", `${accounts.length}/${plan.max_accounts}`);
  $("accounts-empty").classList.toggle("hidden", accounts.length > 0);
  $("accounts-table").classList.toggle("hidden", accounts.length === 0);

  const body = $("accounts-body");
  body.replaceChildren();
  for (const account of accounts) {
    const row = document.createElement("tr");

    const name = document.createElement("td");
    const strong = document.createElement("strong");
    strong.textContent = account.mc_name;
    name.append(strong);
    const uuid = document.createElement("div");
    uuid.className = "mono muted";
    uuid.textContent = account.mc_uuid;
    name.append(uuid);

    const source = document.createElement("td");
    source.textContent = account.auth_source === "botcraft"
      ? "Botcraft (old)"
      : account.auth_source === "demo"
        ? "Simulated"
        : account.auth_source === "pkce"
          ? "Microsoft sign-in"
          : "Microsoft (legacy)";

    const status = document.createElement("td");
    if (account.reauth_required) {
      status.textContent = "Needs re-link";
      status.className = "state-reconnecting";
    } else if (account.auth_source === "demo") {
      status.textContent = "Simulated";
    } else {
      status.textContent = "Linked";
      status.className = "state-connected";
    }

    const session = document.createElement("td");
    if (account.auth_source === "demo") {
      session.textContent = "None";
      session.className = "muted";
    } else if (account.mc_token_expires_at) {
      session.textContent = new Date(account.mc_token_expires_at * 1000).toLocaleString();
    } else {
      session.textContent = "Unknown";
    }

    const actions = document.createElement("td");
    const remove = document.createElement("button");
    remove.className = "danger";
    remove.textContent = "Remove";
    remove.onclick = async () => {
      if (!confirm(`Remove ${account.mc_name}?`)) return;
      try {
        await api(`/accounts/${account.id}`, { method: "DELETE" });
        banner(`${account.mc_name} removed.`, "ok", true);
        await loadMe();
      } catch (error) {
        banner(error.message);
      }
    };
    actions.append(remove);

    row.append(name, source, status, session, actions);
    body.append(row);
  }

  const full = accounts.length >= plan.max_accounts;
  const health = state.health;
  const demo = Boolean(health && health.demo_mode);
  const canLink = Boolean(health && health.microsoft_auth && !demo);
  $("add-account").classList.toggle("hidden", demo);
  $("add-account").disabled = full || !canLink;
  $("add-account").textContent = full
    ? `Account limit reached (${plan.max_accounts})`
    : canLink ? "Link a Minecraft account" : "Minecraft sign-in is not configured";

  if (!health) {
    text("account-note", "Loading sign-in capabilities…");
  } else if (demo) {
    text("account-note", "Demo mode: create simulated accounts below. No Microsoft sign-in is involved.");
  } else if (!health.microsoft_auth) {
    text("account-note",
      "Minecraft account linking is off. Set MS_CLIENT_ID and MS_REDIRECT_URI for an approved " +
      "Microsoft app, or MS_ALLOW_BOTCRAFT_CLIENT_ID=true for the private legacy device-code fallback.");
  } else if (health.microsoft_legacy) {
    text("account-note",
      "Legacy private mode: sign-in uses Botcraft's public app ID and a device code. This is not " +
      "phishing-resistant. Set MS_CLIENT_ID to use an approved app with browser sign-in.");
  } else {
    text("account-note",
      "Microsoft sign-in opens in this browser with Authorization Code + PKCE. Refresh and Minecraft " +
      "tokens are stored encrypted in this site's database; BotServer receives only short-lived " +
      "Minecraft tokens.");
  }

  $("demo-account-form").classList.toggle("hidden", !demo);

  renderAccountOptions();
}

function renderAccountOptions() {
  const select = $("start-account");
  const previous = select.value;
  select.replaceChildren();
  for (const account of state.accounts) {
    const option = document.createElement("option");
    option.value = account.id;
    option.textContent = account.mc_name + (account.reauth_required ? " (needs re-link)" : "");
    option.disabled = account.reauth_required;
    select.append(option);
  }
  if (previous && state.accounts.some((account) => account.id === previous && !account.reauth_required)) {
    select.value = previous;
  }

  updateStartNote();
}

function applyPlanToForm() {
  if (!state.me) return;
  const plan = state.me.plan;
  const kind = $("start-kind");
  const previous = kind.value;
  kind.replaceChildren();

  for (const allowed of plan.allowed_kinds) {
    const option = document.createElement("option");
    option.value = allowed;
    option.textContent = kindOptionLabel(allowed);
    kind.append(option);
  }
  if (plan.allowed_kinds.includes(previous)) kind.value = previous;

  const low = $("start-low-health");
  low.disabled = !plan.low_health_disconnect;
  if (!plan.low_health_disconnect) low.value = "0";
  updateStartNote();
}

function updateStartNote() {
  if (!state.me) return;
  const plan = state.me.plan;
  const usage = state.me.usage;
  const smartUsed = usage.smart_bots || 0;
  const smartFull = plan.max_smart_bots > 0 && smartUsed >= plan.max_smart_bots;
  const kind = $("start-kind");
  const smartOption = [...kind.options].find((option) => option.value === "SMART");
  if (smartOption) {
    smartOption.disabled = smartFull && kind.value !== "SMART";
    smartOption.textContent = smartFull
      ? `Smart — Smart limit reached (${plan.max_smart_bots})`
      : kindOptionLabel("SMART");
  }
  if (smartFull && kind.value === "SMART") kind.value = "CONNECTION";

  const atBotLimit = usage.bots >= plan.max_bots;
  $("start-bot-form").querySelector("button[type=submit]").disabled =
    state.accounts.length === 0 || atBotLimit;
  let note = "";
  if (state.accounts.length === 0) {
    note = "Link a Minecraft account first.";
  } else if (atBotLimit) {
    note = `You already run the maximum ${plan.max_bots} bots for your plan.`;
  } else if (plan.max_smart_bots === 0) {
    note = "Your plan does not include Smart bots. Connection bots are available.";
  } else if (smartFull) {
    note = `All ${plan.max_smart_bots} Smart bot slots are in use. Stop one or start a Connection bot.`;
  } else {
    note = `Smart bots: ${smartUsed}/${plan.max_smart_bots} slots in use.`;
  }
  text("start-note", note);
}

/* ---------- bots ---------- */

async function loadBots() {
  try {
    state.bots = await api("/bots");
    renderBots();
    renderCommandOptions();
  } catch (error) {
    if (error.status === 401) showAuth();
    else banner(error.message);
  }
}

function renderBots() {
  const list = $("bots-list");
  list.replaceChildren();
  $("bots-empty").classList.toggle("hidden", state.bots.length > 0);

  const names = new Map(state.accounts.map((account) => [account.id, account.mc_name]));

  for (const bot of state.bots) {
    const card = document.createElement("article");
    card.className = "bot-card";

    const head = document.createElement("div");
    head.className = "bot-head";
    const title = document.createElement("div");
    const name = document.createElement("strong");
    name.textContent = bot.name || "Connecting…";
    const sub = document.createElement("div");
    sub.className = "muted";
    sub.textContent = `${names.get(bot.account_id) || bot.account_id} · ${kindLabel(bot.kind)} · ${bot.host}:${bot.port}${bot.mc_version ? ` · MC ${bot.mc_version}` : ""}`;
    title.append(name, sub);

    const pill = document.createElement("span");
    pill.className = "state-pill state-" + bot.state;
    pill.textContent = bot.state;
    head.append(title, pill);

    const health = document.createElement("div");
    health.className = "health";
    const healthValue = bot.health === null || bot.health === undefined ? 0 : Number(bot.health);
    const bar = document.createElement("div");
    bar.className = "health-bar";
    const fill = document.createElement("span");
    fill.style.width = `${Math.max(0, Math.min(100, (healthValue / 20) * 100))}%`;
    fill.className = healthValue <= (bot.low_health_disconnect || 0) && bot.low_health_disconnect > 0
      ? "low"
      : "";
    bar.append(fill);
    const healthText = document.createElement("span");
    healthText.className = "muted";
    healthText.textContent = bot.health === null || bot.health === undefined
      ? "health —"
      : `${healthValue.toFixed(1)} / 20`;
    health.append(bar, healthText);

    const meta = document.createElement("div");
    meta.className = "bot-meta";
    const pos = document.createElement("span");
    pos.textContent = bot.pos ? `pos ${bot.pos.map((v) => Math.round(v * 10) / 10).join(", ")}` : "pos —";
    const low = document.createElement("span");
    low.textContent = bot.low_health_disconnect > 0
      ? `disconnect ≤ ${bot.low_health_disconnect} hp`
      : "low-health disconnect off";
    const following = document.createElement("span");
    if (bot.following) following.textContent = "following";
    meta.append(pos, low);
    if (bot.following) meta.append(following);

    const footer = document.createElement("div");
    footer.className = "bot-foot";
    const stop = document.createElement("button");
    stop.className = "danger";
    stop.textContent = "Stop";
    stop.onclick = async () => {
      if (!confirm(`Stop ${bot.bot_id}?`)) return;
      try {
        await api(`/bots/${bot.bot_id}`, { method: "DELETE" });
        banner("Client stopped.", "ok", true);
        await Promise.all([loadBots(), loadMe()]);
      } catch (error) {
        banner(error.message);
      }
    };
    if (bot.kind === "SMART") {
      const cancel = document.createElement("button");
      cancel.className = "ghost";
      cancel.textContent = "Cancel action";
      cancel.disabled = bot.state !== "connected"
        || !(bot.capabilities || []).includes("cancel");
      cancel.onclick = async () => {
        try {
          await api(`/bots/${bot.bot_id}/commands`, {
            method: "POST",
            body: JSON.stringify({ action: "cancel" }),
          });
          banner("Cancel sent.", "ok", true);
          await loadBots();
        } catch (error) {
          banner(error.message);
        }
      };
      footer.append(cancel);
    }
    footer.append(stop);

    if (bot.error) {
      const error = document.createElement("p");
      error.className = "error";
      error.textContent = bot.error;
      footer.append(error);
    }

    card.append(head, health, meta, footer);
    list.append(card);
  }
}

async function loadMe() {
  state.me = await api("/me");
  renderHeader();
  renderAccounts();
  applyPlanToForm();
  renderBots();
  renderCommandOptions();
}

/* ---------- chat / commands ---------- */

function appendChat(message, sender, system = false) {
  const log = $("chat-log");
  const line = document.createElement("div");
  line.className = "chat-line" + (system ? " system" : "");

  const time = document.createElement("span");
  time.className = "muted mono";
  time.textContent = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });

  const who = document.createElement("strong");
  who.textContent = system ? "server" : (sender || "?");

  const body = document.createElement("span");
  body.textContent = message;

  line.append(time, who, body);
  log.append(line);
  while (log.children.length > 500) log.firstChild.remove();
  log.scrollTop = log.scrollHeight;
}

function renderCommandOptions() {
  if (!state.me) return;
  const plan = state.me.plan;
  const allowed = plan.can_send_commands;

  $("command-form").classList.toggle("hidden", !allowed);
  $("readonly-commands").classList.toggle("hidden", allowed);
  if (!allowed) {
    text("readonly-commands",
      "Your plan does not include Smart bots: you can watch chat, but follow/goto/say/cancel " +
      "need at least one Smart bot slot. An admin can raise your limit.");
    return;
  }

  const select = $("command-bot");
  const previous = select.value;
  const active = state.bots.filter((bot) => bot.kind === "SMART");
  select.replaceChildren();
  for (const bot of active) {
    const option = document.createElement("option");
    option.value = bot.bot_id;
    option.textContent = `${bot.name || bot.bot_id} (${bot.state})`;
    select.append(option);
  }
  if (previous && active.some((bot) => bot.bot_id === previous)) select.value = previous;

  $("command-form").querySelector("button").disabled = active.length === 0;
  $("command-hint").textContent = active.length
    ? "Commands are queued by BotServer while the Smart bot is connected. Cancel stops the current action and drops waiting commands."
    : "Start a Smart bot to use commands.";
}

function syncCommandFields() {
  const action = $("command-action").value;
  document.querySelectorAll(".cmd-field").forEach((field) => {
    field.classList.toggle("hidden", field.dataset.for !== action);
  });
}

async function sendCommand(event) {
  event.preventDefault();
  const botId = $("command-bot").value;
  if (!botId) return;

  const action = $("command-action").value;
  const payload = { action };
  if (action === "follow") payload.player = $("follow-player").value.trim();
  if (action === "goto") {
    payload.x = Number($("goto-x").value);
    payload.y = Number($("goto-y").value);
    payload.z = Number($("goto-z").value);
  }
  if (action === "say") payload.message = $("say-message").value;

  try {
    await api(`/bots/${botId}/commands`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
    banner(`Command "${action}" queued.`, "ok", true);
  } catch (error) {
    banner(error.message);
  }
}

/* ---------- Microsoft sign-in flows (browser PKCE or legacy device code) ---------- */

function flowBase(flow) {
  return "/auth/microsoft/";
}

async function startMicrosoftFlow(mode) {
  clearBanner();
  try {
    const flow = await api("/auth/microsoft/start", {
      method: "POST",
      body: JSON.stringify({ mode }),
    });
    if (flow.authorization_url) {
      window.location.assign(flow.authorization_url);
      return;
    }
    openFlow(
      flow,
      mode === "login" ? "microsoft-login" : "microsoft-link",
      mode === "login" ? "Sign in with Microsoft" : "Link a Minecraft account",
    );
  } catch (error) {
    banner(error.message);
  }
}

function openFlow(flow, kind, title) {
  state.flow = { ...flow, id: flow.flow_id, kind };
  stopFlowTimer();
  text("modal-title", title || "Link a Minecraft account");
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
  if (status === "complete" && flow.kind === "microsoft-login") {
    text("flow-status", "Signed in.");
  } else if (status === "success" || status === "complete") {
    text("flow-status", flow.account ? `Linked ${flow.account.mc_name}.` : "Account linked.");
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
  $("flow-cancel").textContent = ["success", "complete"].includes(status) ? "Close" : "Cancel";
}

async function finishFlow(flow) {
  closeFlow(false);
  if (flow.kind === "microsoft-login") {
    await enterApp();
    banner("Signed in.", "ok", true);
    return;
  }
  await loadMe();
  banner("Minecraft account linked.", "ok", true);
}

async function pollFlow() {
  const current = state.flow;
  if (!current) return;
  try {
    const result = await api(flowBase(current) + current.id);
    const merged = {
      ...current,
      mode: result.mode || current.mode,
      auth_mode: result.auth_mode || current.auth_mode,
      status: result.status,
      error: result.error,
      account_id: result.account_id,
      account: result.account || current.account,
    };
    state.flow = merged;
    renderFlow(merged);
    if (result.status === "success" || result.status === "complete") {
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
    try { await api(flowBase(flow) + flow.id, { method: "DELETE" }); } catch { /* ignore */ }
  }
}

/* ---------- admin ---------- */

async function loadAdmin() {
  if (!state.me || !state.me.is_admin) return;
  state.admin = await api("/admin/overview");
  renderAdmin();
}

function statCard(label, value, sub = "") {
  const card = document.createElement("div");
  card.className = "stat";
  const valueElement = document.createElement("strong");
  valueElement.textContent = value;
  const labelElement = document.createElement("span");
  labelElement.textContent = label;
  card.append(valueElement, labelElement);
  if (sub) {
    const subElement = document.createElement("small");
    subElement.textContent = sub;
    card.append(subElement);
  }
  return card;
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

function renderAdmin() {
  const data = state.admin;
  if (!data) return;
  state.presets = data.presets || state.presets;
  const usersStats = data.stats.users;
  const byPreset = Object.entries(usersStats.by_preset || {})
    .map(([key, value]) => `${value} ${key}`).join(" · ");
  const stats = $("admin-stats");
  stats.replaceChildren(
    statCard("Users", usersStats.total, `${usersStats.active} active · ${usersStats.invited} invited · ${usersStats.disabled} disabled`),
    statCard("Admins", usersStats.admins),
    statCard("Pending resets", usersStats.reset_required),
    statCard("Accounts", data.stats.accounts),
    statCard("Running bots", data.stats.bots.running, Object.entries(data.stats.bots.by_state).map(([key, value]) => `${key} ${value}`).join(" · ")),
    statCard("BotServer", data.bot_server.connected ? "connected" : "offline", `${data.bot_server.bots} bots · MC ${data.bot_server.mc_version || "?"} · ${data.bot_server.features.join(", ") || "no features"}`),
    statCard("Uptime", `${Math.floor(data.uptime_s / 3600)}h ${Math.floor((data.uptime_s % 3600) / 60)}m`),
    statCard("New in 24h", usersStats.new_24h, byPreset),
  );

  fillPresetSelect($("admin-create-preset"), data.presets, $("admin-create-preset").value || "starter");

  text("admin-updated", new Date(data.generated_at * 1000).toLocaleTimeString());

  $("admin-bots-empty").classList.toggle("hidden", data.bots.length > 0);
  $("admin-bots-table").classList.toggle("hidden", data.bots.length === 0);
  const botsBody = $("admin-bots-body");
  botsBody.replaceChildren();
  for (const bot of data.bots) {
    const row = document.createElement("tr");
    const cells = [
      bot.bot_id,
      bot.owner_email || bot.owner_name || "—",
      bot.mc_name || bot.account_id,
      `${bot.host}:${bot.port}`,
      kindLabel(bot.kind),
      bot.mc_version || "—",
      bot.state,
      bot.health === null || bot.health === undefined ? "—" : Number(bot.health).toFixed(1),
      bot.low_health_disconnect > 0 ? `≤ ${bot.low_health_disconnect}` : "off",
      bot.error || "",
    ];
    for (const [index, value] of cells.entries()) {
      const cell = document.createElement("td");
      cell.textContent = value;
      if (index === 5) cell.title = (bot.capabilities || []).join(", ");
      if (index === 6) cell.className = "state-" + bot.state;
      if (index === cells.length - 1) cell.className = "muted";
      row.append(cell);
    }
    botsBody.append(row);
  }

  const usersBody = $("admin-users-body");
  usersBody.replaceChildren();
  for (const user of data.users) {
    const row = document.createElement("tr");
    const status = user.status || "active";

    const identity = document.createElement("td");
    const strong = document.createElement("strong");
    strong.textContent = user.display_name;
    const email = document.createElement("div");
    email.className = "muted mono";
    email.textContent = user.email || user.id;
    const seen = document.createElement("div");
    seen.className = "muted small";
    const createdText = new Date(user.created_at * 1000).toLocaleDateString();
    const loginText = user.last_login_at
      ? new Date(user.last_login_at * 1000).toLocaleString()
      : "never";
    seen.textContent = `joined ${createdText} · last login ${loginText}`;
    identity.append(strong, email, seen);

    const statusCell = document.createElement("td");
    const chip = document.createElement("span");
    chip.className = "chip status-chip status-" + status;
    let statusLabel = status;
    if (status === "active" && user.invite_pending) statusLabel = "active · invite sent";
    if (user.reset_pending) statusLabel += " · reset sent";
    chip.textContent = statusLabel;
    statusCell.append(chip);

    const presetCell = document.createElement("td");
    const preset = document.createElement("select");
    fillPresetSelect(preset, data.presets, user.quota_preset);
    presetCell.append(preset);

    const limitsCell = document.createElement("td");
    const limits = document.createElement("div");
    limits.className = "limit-inputs";
    const limitInputs = {};
    preset.addEventListener("change", () => {
      const chosen = (data.presets || []).find((item) => item.slug === preset.value);
      if (!chosen) return;
      limitInputs.max_accounts.value = String(chosen.max_accounts);
      limitInputs.max_bots.value = String(chosen.max_bots);
      limitInputs.max_smart_bots.value = String(chosen.max_smart_bots);
    });
    for (const [key, label, value] of [
      ["max_accounts", "Accounts", user.max_accounts],
      ["max_bots", "Bots", user.max_bots],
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
    usageCell.className = "small";
    usageCell.textContent = `${user.accounts} accounts · ${user.running_bots} bots · ${user.smart_bots} Smart`;

    const actions = document.createElement("td");
    const actionBox = document.createElement("div");
    actionBox.className = "row-actions";

    const save = document.createElement("button");
    save.type = "button";
    save.textContent = "Save";
    save.onclick = async () => {
      const payload = {};
      if (preset.value !== user.quota_preset) payload.quota_preset = preset.value;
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
        if (!confirm(`Disable ${user.display_name}? Their sessions end and their bots stop.`)) return;
        try {
          const result = await api(`/admin/users/${user.id}/disable`, { method: "POST" });
          banner(`${user.display_name} disabled. ${result.bots_stopped} bots stopped.`, "ok", true);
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
    row.append(identity, statusCell, presetCell, limitsCell, adminCell, usageCell, actions);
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

  source.addEventListener("snapshot", () => loadBots().catch(() => {}));

  source.addEventListener("bot", (event) => {
    let message = null;
    try { message = JSON.parse(event.data); } catch { return; }
    const type = message.type || "";
    const data = message.data || {};

    if (type === "event.chat") {
      appendChat(String(data.message || ""), data.sender || "", Boolean(data.system));
      return;
    }
    if (type === "event.accounts") {
      loadMe().catch(() => {});
      return;
    }
    if (type === "event.status" || type === "event.kicked") {
      loadBots().catch(() => {});
    }
  });
}

/* ---------- health / boot ---------- */

async function loadHealth() {
  try {
    const health = await api("/health");
    state.health = health;
    const connected = health.bot_server.connected;
    const label = health.demo_mode
      ? "demo (simulated)"
      : connected
        ? `online · ${health.bot_server.bots} bots`
        : "offline";
    text("top-status", `BotServer: ${label}`);
    $("top-status").className = "top-status " + (connected ? "ok" : "bad");
    applyHealthUi();
    if (state.me) renderAccounts();
  } catch {
    text("top-status", "BotServer: unknown");
    $("top-status").className = "top-status bad";
  }
}

async function boot() {
  try { await loadHealth(); } catch { /* shown in the top bar */ }
  const params = new URLSearchParams(location.search);
  const invite = params.get("invite");
  const reset = params.get("reset");
  state.inviteToken = invite || reset || null;
  state.invitePurpose = reset && !invite ? "reset" : "invite";
  state.msFlowId = params.get("ms_flow");
  state.msAuthError = params.get("ms_auth_error");
  applyHealthUi();

  // Auth tabs, including the inline "Create one" link and the hero button.
  document.querySelectorAll("[data-auth-tab]").forEach((button) => {
    button.onclick = (event) => {
      event.preventDefault();
      switchAuthTab(button.dataset.authTab);
      if (!button.closest(".tabbar")) {
        $("auth-card").scrollIntoView({ behavior: "smooth", block: "start" });
      }
    };
  });

  $("setup-form").onsubmit = async (event) => {
    event.preventDefault();
    clearBanner();
    const min = (state.health && state.health.password_min_length) || 10;
    if ($("setup-password").value.length < min) {
      banner(`The password must be at least ${min} characters.`);
      return;
    }
    const button = event.target.querySelector("button[type=submit]");
    button.disabled = true;
    try {
      await api("/auth/setup", {
        method: "POST",
        body: JSON.stringify({
          email: $("setup-email").value,
          password: $("setup-password").value,
          display_name: $("setup-name").value || null,
          setup_token: $("setup-token").value,
        }),
      });
      $("setup-form").reset();
      banner("Admin account created.", "ok", true);
      await loadHealth().catch(() => {});
      await enterApp();
    } catch (error) {
      banner(error.message);
    } finally {
      button.disabled = false;
    }
  };

  $("token-form").onsubmit = submitTokenForm;
  $("token-back").onclick = () => {
    state.inviteToken = null;
    history.replaceState(null, "", "/");
    showAuth();
    switchAuthTab("login");
  };

  $("login-form").onsubmit = async (event) => {
    event.preventDefault();
    clearBanner();
    try {
      await api("/auth/login", {
        method: "POST",
        body: JSON.stringify({
          email: $("login-email").value,
          password: $("login-password").value,
        }),
      });
      await enterApp();
    } catch (error) {
      banner(error.message);
    }
  };

  $("register-form").onsubmit = async (event) => {
    event.preventDefault();
    clearBanner();
    try {
      await api("/auth/register", {
        method: "POST",
        body: JSON.stringify({
          email: $("register-email").value,
          password: $("register-password").value,
          display_name: $("register-name").value || null,
        }),
      });
      await enterApp();
    } catch (error) {
      banner(error.message);
    }
  };

  $("demo-login-form").onsubmit = async (event) => {
    event.preventDefault();
    clearBanner();
    try {
      await api("/auth/demo", {
        method: "POST",
        body: JSON.stringify({
          username: $("demo-username").value,
          preset: $("demo-preset").value,
          is_admin: $("demo-admin").checked,
        }),
      });
      await enterApp();
    } catch (error) {
      banner(error.message);
    }
  };

  $("microsoft-login-button").onclick = () => startMicrosoftFlow("login");

  document.querySelectorAll("#app-tabs button").forEach((button) => {
    button.onclick = () => switchPanel(button.dataset.panel);
  });
  $("admin-shortcut").onclick = () => switchPanel("admin");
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
  $("admin-create-form").onsubmit = async (event) => {
    event.preventDefault();
    clearBanner();
    const payload = {
      email: $("admin-create-email").value,
      display_name: $("admin-create-name").value || null,
      quota_preset: $("admin-create-preset").value,
      is_admin: $("admin-create-admin").checked,
    };
    for (const [key, id] of [
      ["max_accounts", "admin-create-accounts"],
      ["max_bots", "admin-create-bots"],
      ["max_smart_bots", "admin-create-smart"],
    ]) {
      const raw = $(id).value.trim();
      if (raw === "") continue;
      const value = Number(raw);
      if (!Number.isInteger(value) || value < 0) {
        banner("Limits must be whole numbers of 0 or more.");
        return;
      }
      payload[key] = value;
    }
    const button = event.target.querySelector("button[type=submit]");
    button.disabled = true;
    try {
      const result = await api("/admin/users", { method: "POST", body: JSON.stringify(payload) });
      showAdminLink(result.purpose, result.url, result.expires_at, result.user.display_name);
      banner(`${result.user.display_name} created. Copy the invite link now.`, "ok");
      $("admin-create-email").value = "";
      $("admin-create-name").value = "";
      $("admin-create-accounts").value = "";
      $("admin-create-bots").value = "";
      $("admin-create-smart").value = "";
      $("admin-create-admin").checked = false;
      await loadAdmin();
    } catch (error) {
      banner(error.message);
    } finally {
      button.disabled = false;
    }
  };

  $("add-account").onclick = () => startMicrosoftFlow("link");

  $("demo-account-form").onsubmit = async (event) => {
    event.preventDefault();
    try {
      await api("/accounts/demo", {
        method: "POST",
        body: JSON.stringify({ name: $("demo-account-name").value }),
      });
      banner("Simulated account created.", "ok", true);
      await loadMe();
    } catch (error) {
      banner(error.message);
    }
  };

  $("start-kind").onchange = updateStartNote;
  $("start-bot-form").onsubmit = async (event) => {
    event.preventDefault();
    clearBanner();
    if (!state.me) return;
    const plan = state.me.plan;
    const kind = $("start-kind").value;
    if (kind === "SMART") {
      if (plan.max_smart_bots <= 0) {
        banner("Your plan does not include Smart bots. An admin can raise your Smart bot limit.");
        return;
      }
      if ((state.me.usage.smart_bots || 0) >= plan.max_smart_bots) {
        banner(`All ${plan.max_smart_bots} Smart bot slots are in use. Stop one or start a Connection bot.`);
        return;
      }
    }
    if (state.me.usage.bots >= plan.max_bots) {
      banner(`Your plan allows at most ${plan.max_bots} bots at the same time.`);
      return;
    }
    try {
      const bot = await api("/bots", {
        method: "POST",
        body: JSON.stringify({
          account_id: $("start-account").value,
          host: $("start-host").value.trim(),
          port: Number($("start-port").value),
          kind,
          low_health_disconnect: Number($("start-low-health").value) || 0,
        }),
      });
      banner(`Bot ${bot.bot_id} started.`, "ok", true);
      await Promise.all([loadBots(), loadMe()]);
    } catch (error) {
      banner(error.message);
    }
  };

  $("command-action").onchange = syncCommandFields;
  $("command-form").onsubmit = sendCommand;
  $("clear-chat").onclick = () => $("chat-log").replaceChildren();

  $("password-form").onsubmit = async (event) => {
    event.preventDefault();
    clearBanner();
    const current = $("password-current").value;
    const next = $("password-new").value;
    if (next !== $("password-confirm").value) {
      banner("The two new passwords do not match.");
      return;
    }
    const min = (state.health && state.health.password_min_length) || 10;
    if (next.length < min) {
      banner(`The new password must be at least ${min} characters.`);
      return;
    }
    const button = event.target.querySelector("button[type=submit]");
    button.disabled = true;
    try {
      await api("/auth/password", {
        method: "POST",
        body: JSON.stringify({ current_password: current, new_password: next }),
      });
      $("password-form").reset();
      banner("Password changed. Other devices are signed out.", "ok", true);
    } catch (error) {
      banner(error.message);
    } finally {
      button.disabled = false;
    }
  };

  $("logout-button").onclick = async () => {
    try { await api("/auth/logout", { method: "POST" }); } catch { /* ignore */ }
    stopEvents();
    location.href = "/";
  };

  $("flow-cancel").onclick = () => closeFlow(true);
  $("modal-close").onclick = () => closeFlow(true);
  $("modal").addEventListener("click", (event) => {
    if (event.target === $("modal")) closeFlow(true);
  });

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
    if (error.status === 401) showAuth();
    else banner(error.message);
  }

  setInterval(async () => {
    if (document.hidden || !state.me) return;
    await Promise.allSettled([loadBots(), loadHealth()]);
  }, 4000);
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
    flow = await api(`/auth/microsoft/${encodeURIComponent(flowId)}`);
  } catch (error) {
    banner(error.message || "Could not complete the Microsoft sign-in.");
    return false;
  }

  if (flow.status === "complete") {
    if (flow.mode === "login") {
      try {
        await enterApp();
      } catch (error) {
        if (error.status === 401) {
          showAuth();
          banner("This sign-in link was already used or expired. Sign in again.");
          return true;
        }
        throw error;
      }
      banner("Signed in.", "ok", true);
      return true;
    }
    try {
      await enterApp();
      banner("Minecraft account linked.", "ok", true);
    } catch (error) {
      if (error.status === 401) {
        showAuth();
        banner("Sign in again to finish linking your Minecraft account.");
      } else {
        banner(error.message);
      }
    }
    return true;
  }

  banner(flow.error || "Microsoft sign-in failed. Start again.");
  return false;
}

async function enterApp() {
  state.me = await api("/me");
  state.panel = "bots";
  $("chat-log").replaceChildren();
  showApp();
  renderHeader();
  renderAccounts();
  applyPlanToForm();
  await Promise.all([loadBots(), loadHealth()]);
  renderCommandOptions();
  connectEvents();
}

boot();
