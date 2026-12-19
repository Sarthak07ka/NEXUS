"use strict";

const PROVIDER_COLORS = {
  antigravity: "#56b6c2",
  claude: "#e5a93c",
  gemini: "#8f7ae5",
  codex: "#2ecc71",
  chatgpt: "#8896a8",
};

const FALLBACK_COLORS = ["#4c8dff", "#e06c9f", "#f08c4b", "#56c2a2", "#b388eb", "#d9c25b"];

function providerColor(id) {
  if (PROVIDER_COLORS[id]) return PROVIDER_COLORS[id];
  let hash = 0;
  for (let i = 0; i < id.length; i += 1) {
    hash = (hash * 31 + id.charCodeAt(i)) >>> 0;
  }
  return FALLBACK_COLORS[hash % FALLBACK_COLORS.length];
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function formatTime(iso) {
  if (!iso) return "";
  try {
    return new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  } catch {
    return iso;
  }
}

const csrfMeta = document.querySelector('meta[name="nexus-csrf-token"]');
const CSRF_TOKEN = csrfMeta ? csrfMeta.getAttribute("content") || "" : "";

const state = {
  status: null,
  providers: [],
  conversations: [],
  activeConversationId: null,
  snapshot: null,
  lastEventId: 0,
  selectedTargets: new Set(),
  handoffSource: null,
  selectedProviderDetailId: null,
  dispatchMode: "shared", // "shared" | "assignments"
  assignmentDrafts: {}, // { [providerId]: string }
  assignmentPreview: null,
  assignmentPreviewSignature: null,
  contextPreview: null,
  contextPreviewOpen: true,
  contextMayBeStale: false,
  pollTimer: null,
};

const dom = {
  policyBanner: document.getElementById("policyBanner"),
  conversationList: document.getElementById("conversationList"),
  providerList: document.getElementById("providerList"),
  providerCountBadge: document.getElementById("providerCountBadge"),
  convTitle: document.getElementById("convTitle"),
  convMeta: document.getElementById("convMeta"),
  newConvBtn: document.getElementById("newConvBtn"),
  emptyNewConvBtn: document.getElementById("emptyNewConvBtn"),
  renameConvBtn: document.getElementById("renameConvBtn"),
  deleteConvBtn: document.getElementById("deleteConvBtn"),
  openWorkspaceBtn: document.getElementById("openWorkspaceBtn"),
  toggleDrawerBtn: document.getElementById("toggleDrawerBtn"),
  statusNotice: document.getElementById("statusNotice"),
  timeline: document.getElementById("timeline"),
  handoffBanner: document.getElementById("handoffBanner"),
  handoffBannerTitle: document.getElementById("handoffBannerTitle"),
  handoffBannerSource: document.getElementById("handoffBannerSource"),
  cancelHandoffBtn: document.getElementById("cancelHandoffBtn"),
  targetChips: document.getElementById("targetChips"),
  selectAllTargetsBtn: document.getElementById("selectAllTargetsBtn"),
  clearTargetsBtn: document.getElementById("clearTargetsBtn"),
  modeSharedBtn: document.getElementById("modeSharedBtn"),
  modeAssignmentsBtn: document.getElementById("modeAssignmentsBtn"),
  modeHint: document.getElementById("modeHint"),
  composerArea: document.querySelector(".composer-area"),
  assignmentDisclosure: document.getElementById("assignmentDisclosure"),
  assignmentInputs: document.getElementById("assignmentInputs"),
  resolvedTargetsHint: document.getElementById("resolvedTargetsHint"),
  contextDisclosureSummary: document.getElementById("contextDisclosureSummary"),
  refreshContextPreviewBtn: document.getElementById("refreshContextPreviewBtn"),
  toggleContextPreviewBtn: document.getElementById("toggleContextPreviewBtn"),
  contextPreviewPanel: document.getElementById("contextPreviewPanel"),
  composerForm: document.getElementById("composerForm"),
  promptInput: document.getElementById("promptInput"),
  sendBtn: document.getElementById("sendBtn"),
  inspectorDrawer: document.getElementById("inspectorDrawer"),
  tabEventsBtn: document.getElementById("tabEventsBtn"),
  tabProviderBtn: document.getElementById("tabProviderBtn"),
  tabWorkspaceBtn: document.getElementById("tabWorkspaceBtn"),
  closeDrawerBtn: document.getElementById("closeDrawerBtn"),
  eventsPanel: document.getElementById("eventsPanel"),
  providerDetailPanel: document.getElementById("providerDetailPanel"),
  workspacePlanPanel: document.getElementById("workspacePlanPanel"),
  workspaceInspectForm: document.getElementById("workspaceInspectForm"),
  workspacePathInput: document.getElementById("workspacePathInput"),
  workspaceInspectBtn: document.getElementById("workspaceInspectBtn"),
  workspaceError: document.getElementById("workspaceError"),
  workspaceResults: document.getElementById("workspaceResults"),
};

function showNotice(message, kind = "info") {
  dom.statusNotice.textContent = message;
  dom.statusNotice.className = `status-notice ${kind}`;
}

function clearNotice() {
  dom.statusNotice.className = "status-notice hidden";
  dom.statusNotice.textContent = "";
}

async function apiRequest(url, options = {}) {
  const headers = Object.assign({}, options.headers || {});
  const method = (options.method || "GET").toUpperCase();
  if (method !== "GET" && method !== "HEAD") {
    headers["X-NEXUS-CSRF"] = CSRF_TOKEN;
    if (options.body !== undefined) {
      headers["Content-Type"] = "application/json";
    }
  }
  const resp = await fetch(url, {
    method,
    headers,
    body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
    credentials: "same-origin",
  });
  let payload = {};
  try {
    payload = await resp.json();
  } catch {
    payload = {};
  }
  if (!resp.ok) {
    const errMsg = (payload.error && payload.error.message) || `Request failed (${resp.status})`;
    const err = new Error(errMsg);
    err.status = resp.status;
    err.code = payload.error && payload.error.code;
    err.payload = payload;
    throw err;
  }
  return payload;
}

function availabilityBadge(provider) {
  if (provider.is_test_only) return el("span", "badge badge-info", "TEST-ONLY FAKE");
  if (provider.integration_kind === "apple_on_device") {
    return provider.execution_enabled
      ? el("span", "badge badge-ok", "On-device available")
      : el("span", "badge badge-warn", "On-device unavailable");
  }
  if (provider.availability === "available") return el("span", "badge badge-ok", "CLI found");
  if (provider.availability === "missing_cli") return el("span", "badge badge-warn", "CLI missing");
  return el("span", "badge badge-danger", "Unsupported");
}

function statusBadge(status) {
  if (status === "completed") return el("span", "badge badge-ok", "completed");
  if (status === "error") return el("span", "badge badge-danger", "error");
  if (status === "timeout") return el("span", "badge badge-danger", "timeout");
  if (status === "unavailable") return el("span", "badge badge-warn", "unavailable");
  if (status === "unsupported") return el("span", "badge badge-warn", "unsupported");
  if (status === "disabled_policy") return el("span", "badge badge-warn", "disabled by policy");
  return el("span", "badge badge-muted", status);
}

function renderPolicyBanner() {
  if (!state.status) return;
  dom.policyBanner.className = "policy-banner";
  const local = (state.status.apple_local_status || "off").replace("local_unavailable", "unavailable");
  dom.policyBanner.textContent =
    `Loopback ${state.status.bind_host}:${state.status.bind_port} · External execution hard-disabled · Apple on-device: ${local} (Per-Agent Assignments only) · Two independent providers still unverified.`;
}

function renderProviders() {
  dom.providerCountBadge.textContent = String(state.providers.length);
  dom.providerList.textContent = "";
  for (const provider of state.providers) {
    const card = el("button", "provider-card");
    card.type = "button";
    const top = el("div", "provider-card-top");
    const nameWrap = el("div", "provider-name-wrap");
    const dot = el("span", "provider-dot");
    dot.style.background = providerColor(provider.id);
    nameWrap.appendChild(dot);
    nameWrap.appendChild(el("span", "", provider.display_name));
    top.appendChild(nameWrap);
    top.appendChild(availabilityBadge(provider));
    card.appendChild(top);

    const badges = el("div", "provider-badges");
    const readiness = provider.readiness || {};
    const overall = readiness.overall_status || "not_ready";
    if (provider.integration_kind === "apple_on_device") {
      badges.appendChild(el("span", "badge badge-info", "Assignments only"));
    } else if (provider.is_test_only) {
      badges.appendChild(el("span", "badge badge-info", "test-only"));
    } else if (overall === "unsupported") {
      badges.appendChild(el("span", "badge badge-danger", "unsupported"));
    } else {
      badges.appendChild(el("span", "badge badge-warn", "NOT READY"));
    }
    if (provider.integration_kind !== "apple_on_device") {
      if (provider.execution_enabled) {
        badges.appendChild(el("span", "badge badge-info", "fake enabled"));
      } else {
        badges.appendChild(el("span", "badge badge-muted", "hard-disabled"));
      }
      if (!provider.auth_verified) {
        badges.appendChild(el("span", "badge badge-muted", "auth/cost unverified"));
      }
    }
    card.appendChild(badges);

    card.addEventListener("click", () => {
      state.selectedProviderDetailId = provider.id;
      openDrawer("provider");
      renderProviderDetail();
    });
    dom.providerList.appendChild(card);
  }
}

function renderProviderDetail() {
  dom.providerDetailPanel.textContent = "";
  const provider =
    state.providers.find((p) => p.id === state.selectedProviderDetailId) || state.providers[0];
  if (!provider) {
    dom.providerDetailPanel.appendChild(el("div", "detail-block", "No providers registered."));
    return;
  }

  const head = el("div", "detail-block");
  const title = el("strong", "", `${provider.display_name} (${provider.id})`);
  head.appendChild(title);
  head.appendChild(el("div", "", provider.integration_summary));
  const badgeRow = el("div", "provider-badges");
  badgeRow.appendChild(availabilityBadge(provider));
  badgeRow.appendChild(el("span", "badge badge-muted", `cost: ${provider.cost_policy}`));
  badgeRow.appendChild(
    el("span", provider.execution_enabled ? "badge badge-info" : "badge badge-warn", provider.execution_enabled ? "enabled" : "blocked")
  );
  head.appendChild(badgeRow);
  dom.providerDetailPanel.appendChild(head);

  if (provider.integration_kind === "apple_on_device") {
    head.appendChild(el("div", "", provider.safety_note));
  } else {
    const cmdBlock = el("div", "detail-block");
    cmdBlock.appendChild(el("div", "detail-label", "Documented command"));
    cmdBlock.appendChild(el("div", "detail-mono", provider.documented_command || "None (unsupported integration)"));
    cmdBlock.appendChild(el("div", "detail-label", "Detected binary path"));
    cmdBlock.appendChild(el("div", "detail-mono", provider.binary_path || "Not found on PATH"));
    dom.providerDetailPanel.appendChild(cmdBlock);

    const policyBlock = el("div", "detail-block");
    policyBlock.appendChild(el("div", "detail-label", "Execution policy"));
    policyBlock.appendChild(el("div", "", provider.execution_enabled ? "Allowed for TEST-ONLY fake adapter only." : `${provider.block_code}: ${provider.block_reason}`));
    policyBlock.appendChild(el("div", "detail-label", "Preview caveat"));
    policyBlock.appendChild(
      el("div", "", "Prompt previews show outgoing text only and do NOT confine provider tools, file reads, network access, or costs.")
    );
    dom.providerDetailPanel.appendChild(policyBlock);
  }

  const readiness = provider.readiness || {};
  const checks = readiness.checks || {};
  const checkLabels = [
    ["supported_interface", "Supported interface"],
    ["installation", "Installation"],
    ["auth_and_entitlement", "Auth & entitlement"],
    ["no_overage_cost_guarantee", "No-overage / zero additional spend"],
    ["tool_and_workspace_scope", "Tool & workspace scope"],
  ];
  const rBlock = el("div", "detail-block");
  rBlock.appendChild(
    el(
      "div",
      "detail-label",
      `Provider readiness: ${readiness.overall_status || "not_ready"} (ready=${Boolean(readiness.ready)})`
    )
  );
  rBlock.appendChild(el("div", "", readiness.summary || "Not ready for live execution."));
  for (const [key, labelText] of checkLabels) {
    const check = checks[key];
    if (!check) continue;
    const row = el("div", "provider-card-top");
    row.appendChild(el("strong", "", labelText));
    row.appendChild(
      el(
        "span",
        check.verified ? "badge badge-ok" : "badge badge-warn",
        `${check.status} (verified=${Boolean(check.verified)})`
      )
    );
    rBlock.appendChild(row);
    rBlock.appendChild(el("div", "resolved-hint", check.note || ""));
  }
  dom.providerDetailPanel.appendChild(rBlock);

  if (provider.limitations && provider.limitations.length) {
    const limBlock = el("div", "detail-block");
    limBlock.appendChild(el("div", "detail-label", "Limitations"));
    const ul = el("ul", "detail-list");
    for (const item of provider.limitations) {
      ul.appendChild(el("li", "", item));
    }
    limBlock.appendChild(ul);
    dom.providerDetailPanel.appendChild(limBlock);
  }
}

function renderConversations() {
  dom.conversationList.textContent = "";
  if (!state.conversations.length) {
    dom.conversationList.appendChild(el("div", "conv-item-sub", "No conversations yet."));
    return;
  }
  for (const conv of state.conversations) {
    const btn = el("button", `conv-item${conv.id === state.activeConversationId ? " active" : ""}`);
    btn.type = "button";
    btn.appendChild(el("div", "conv-item-title", conv.title));
    btn.appendChild(el("div", "conv-item-sub", `${conv.message_count || 0} msgs · ${formatTime(conv.updated_at)}`));
    btn.addEventListener("click", () => selectConversation(conv.id));
    dom.conversationList.appendChild(btn);
  }
}

function parseMentionsFromInput(text) {
  const regex = /(?:^|[\s(\[{])@([a-zA-Z0-9][a-zA-Z0-9_-]*)/g;
  const map = new Map();
  for (const p of state.providers) {
    map.set(p.id.toLowerCase(), p.id);
    if (p.binary_name) map.set(p.binary_name.toLowerCase(), p.id);
  }
  const found = [];
  let match = regex.exec(text || "");
  while (match !== null) {
    const pid = map.get(match[1].toLowerCase());
    if (pid && !found.includes(pid)) found.push(pid);
    match = regex.exec(text || "");
  }
  return found;
}

function getEffectiveTargets() {
  if (state.dispatchMode === "assignments" && !state.handoffSource) {
    return Array.from(state.selectedTargets).sort();
  }
  const combined = Array.from(state.selectedTargets);
  for (const m of parseMentionsFromInput(dom.promptInput.value)) {
    if (!combined.includes(m)) combined.push(m);
  }
  return combined;
}

function getCurrentAssignmentsMap() {
  const map = {};
  const targets = Array.from(state.selectedTargets).sort();
  for (const pid of targets) {
    map[pid] = (state.assignmentDrafts[pid] || "").trim();
  }
  return map;
}

function computeAssignmentsSignature(map) {
  const keys = Object.keys(map).sort();
  return JSON.stringify(keys.map((k) => [k, map[k]]));
}

function isAssignmentPreviewFresh() {
  if (!state.assignmentPreview || !state.assignmentPreviewSignature) return false;
  if (state.contextMayBeStale) return false;
  const currentSig = computeAssignmentsSignature(getCurrentAssignmentsMap());
  return currentSig === state.assignmentPreviewSignature;
}

function renderModeUI() {
  const inHandoff = Boolean(state.handoffSource);
  const inAssignments = !inHandoff && state.dispatchMode === "assignments";
  dom.modeSharedBtn.disabled = inHandoff;
  dom.modeAssignmentsBtn.disabled = inHandoff;
  dom.modeSharedBtn.classList.toggle("active", !inAssignments);
  dom.modeAssignmentsBtn.classList.toggle("active", inAssignments);
  dom.modeSharedBtn.setAttribute("aria-selected", !inAssignments ? "true" : "false");
  dom.modeAssignmentsBtn.setAttribute("aria-selected", inAssignments ? "true" : "false");
  dom.composerArea.classList.toggle("assignments-mode", inAssignments);
  dom.assignmentDisclosure.classList.toggle("hidden", !inAssignments);
  dom.assignmentInputs.classList.toggle("hidden", !inAssignments);

  if (inHandoff) {
    dom.modeHint.textContent = "Targeted handoff overrides mode";
    dom.sendBtn.textContent = "Send Handoff";
  } else if (inAssignments) {
    dom.modeHint.textContent = "Distinct task per selected agent (isolated new assignments)";
    dom.sendBtn.textContent = "Send Assignments";
    renderAssignmentInputs();
  } else {
    dom.modeHint.textContent = "Same prompt to all selected targets";
    dom.sendBtn.textContent = "Send";
  }
}

function renderAssignmentInputs() {
  dom.assignmentInputs.textContent = "";
  const targets = Array.from(state.selectedTargets).sort();
  if (!targets.length) {
    dom.assignmentInputs.appendChild(
      el("div", "resolved-hint", "Select 1 or more target providers above to assign distinct tasks.")
    );
    return;
  }
  for (const pid of targets) {
    const provider = state.providers.find((p) => p.id === pid);
    const displayName = provider ? provider.display_name : pid;
    const row = el("div", "assignment-row");
    const label = el("label", "assignment-row-label");
    const dot = el("span", "provider-dot");
    dot.style.background = providerColor(pid);
    label.appendChild(dot);
    label.appendChild(el("span", "", `${displayName} (${pid})`));
    const ta = document.createElement("textarea");
    ta.rows = 2;
    ta.placeholder = `Distinct task for ${displayName}...`;
    ta.value = state.assignmentDrafts[pid] || "";
    ta.addEventListener("input", () => {
      state.assignmentDrafts[pid] = ta.value;
      renderContextDisclosure();
    });
    row.appendChild(label);
    row.appendChild(ta);
    dom.assignmentInputs.appendChild(row);
  }
}

function renderTargetChips() {
  dom.targetChips.textContent = "";
  for (const p of state.providers) {
    const selected = state.selectedTargets.has(p.id);
    const label = el("label", `target-chip${selected ? " selected" : ""}`);
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.checked = selected;
    checkbox.addEventListener("change", () => {
      if (checkbox.checked) {
        state.selectedTargets.add(p.id);
      } else {
        state.selectedTargets.delete(p.id);
      }
      renderTargetChips();
      renderResolvedTargetsHint();
      if (state.dispatchMode === "assignments" && !state.handoffSource) {
        renderAssignmentInputs();
        renderContextDisclosure();
      }
    });
    const dot = el("span", "provider-dot");
    dot.style.background = providerColor(p.id);
    label.appendChild(checkbox);
    label.appendChild(dot);
    label.appendChild(el("span", "", p.display_name));
    dom.targetChips.appendChild(label);
  }
  renderResolvedTargetsHint();
}

function renderResolvedTargetsHint() {
  const targets = getEffectiveTargets();
  if (!targets.length) {
    dom.resolvedTargetsHint.textContent =
      "Select 1 or more providers above (or type @provider) — no two-agent limit.";
    return;
  }
  if ((state.dispatchMode !== "assignments" || state.handoffSource) && targets.includes("apple-local")) {
    dom.resolvedTargetsHint.textContent = "Apple on-device requires Per-Agent Assignments and an exact preview.";
    return;
  }
  const names = targets.map((id) => {
    const p = state.providers.find((x) => x.id === id);
    return p ? p.display_name : id;
  });
  if (state.dispatchMode === "assignments" && !state.handoffSource) {
    dom.resolvedTargetsHint.textContent = `Assignment targets (${targets.length} concurrent, isolated new tasks): ${names.join(", ")}`;
  } else {
    dom.resolvedTargetsHint.textContent = `Next dispatch (${targets.length} concurrent target${targets.length === 1 ? "" : "s"}): ${names.join(", ")}`;
  }
}

function renderHandoffBanner() {
  if (!state.handoffSource) {
    dom.handoffBanner.classList.add("hidden");
    dom.promptInput.placeholder =
      "Message selected providers (or use @antigravity @claude @gemini @codex)... Shift+Enter for newline";
    renderModeUI();
    renderContextDisclosure();
    return;
  }
  const src = state.handoffSource;
  dom.handoffBanner.classList.remove("hidden");
  dom.handoffBannerTitle.textContent = `Targeted Handoff from ${src.sender_name} (${src.id})`;
  dom.handoffBannerSource.textContent = (src.content || "").slice(0, 180);
  dom.promptInput.placeholder = "Optional instruction for the target providers receiving this handoff...";
  renderModeUI();
  renderContextDisclosure();
}

function renderAssignmentPreviewDisclosure() {
  const currentMap = getCurrentAssignmentsMap();
  const targets = Object.keys(currentMap);
  const allFilled = targets.length > 0 && targets.every((k) => Boolean(currentMap[k]));
  const preview = state.assignmentPreview;
  const fresh = isAssignmentPreviewFresh();

  dom.refreshContextPreviewBtn.disabled = !allFilled;
  dom.refreshContextPreviewBtn.textContent = "Preview exact outgoing";

  if (!preview) {
    dom.contextDisclosureSummary.textContent = allFilled
      ? "Exact per-target outgoing preview not loaded yet — click 'Preview exact outgoing' before sending."
      : "Enter a distinct non-empty task for every selected target, then click 'Preview exact outgoing'.";
    dom.toggleContextPreviewBtn.disabled = true;
    dom.toggleContextPreviewBtn.setAttribute("aria-expanded", "false");
    dom.contextPreviewPanel.classList.add("hidden");
    return;
  }

  const ctxShort = preview.context_fingerprint ? preview.context_fingerprint.slice(0, 12) : "none";
  const asgShort = preview.assignment_fingerprint ? preview.assignment_fingerprint.slice(0, 12) : "none";
  const statusNote = !fresh
    ? "OUT OF DATE (targets, assignments, or history changed) — click 'Preview exact outgoing' before sending"
    : "exact preview bound to current targets, assignments & snapshot";
  dom.contextDisclosureSummary.textContent = `Assignment preview ctx:${ctxShort} · asg:${asgShort} · ${preview.targets.length} target${preview.targets.length === 1 ? "" : "s"} · ${statusNote}`;

  dom.toggleContextPreviewBtn.disabled = false;
  dom.toggleContextPreviewBtn.setAttribute("aria-expanded", state.contextPreviewOpen ? "true" : "false");
  dom.toggleContextPreviewBtn.textContent = state.contextPreviewOpen
    ? "Hide exact outgoing"
    : "Show exact outgoing";

  if (!state.contextPreviewOpen) {
    dom.contextPreviewPanel.classList.add("hidden");
    return;
  }
  dom.contextPreviewPanel.classList.remove("hidden");
  dom.contextPreviewPanel.textContent = "";
  dom.contextPreviewPanel.appendChild(
    el(
      "div",
      "context-preview-meta",
      `context_fingerprint=${preview.context_fingerprint} | assignment_fingerprint=${preview.assignment_fingerprint} | cutoff_rowid=${preview.context_preview.cutoff_rowid}`
    )
  );
  for (const item of preview.per_target || []) {
    const block = el("div", "preview-target-block");
    block.appendChild(
      el(
        "div",
        "context-preview-meta",
        `TO ${item.provider_name} (${item.provider_id}) | assignment_sha256=${item.assignment_sha256.slice(0, 12)} | outgoing_sha256=${item.outgoing_sha256.slice(0, 12)} | ${item.outgoing_chars} chars`
      )
    );
    block.appendChild(el("pre", "context-preview-exact", item.outgoing_prompt));
    dom.contextPreviewPanel.appendChild(block);
  }
}

function renderContextDisclosure() {
  if (state.handoffSource) {
    dom.contextDisclosureSummary.textContent =
      `Targeted handoff mode: sends provenance envelope for ${state.handoffSource.id} only (excludes unrelated dialogue history and failed/blocked outputs).`;
    dom.refreshContextPreviewBtn.disabled = true;
    dom.toggleContextPreviewBtn.disabled = true;
    dom.toggleContextPreviewBtn.setAttribute("aria-expanded", "false");
    dom.contextPreviewPanel.classList.add("hidden");
    return;
  }
  if (state.dispatchMode === "assignments") {
    renderAssignmentPreviewDisclosure();
    return;
  }
  dom.refreshContextPreviewBtn.textContent = "Refresh preview";
  const preview = state.contextPreview;
  if (!state.activeConversationId || !preview) {
    dom.contextDisclosureSummary.textContent =
      "Context snapshot: none yet (only completed prior dialogue messages are included; errors and blocked outputs are excluded).";
    dom.refreshContextPreviewBtn.disabled = !state.activeConversationId;
    dom.toggleContextPreviewBtn.disabled = true;
    dom.toggleContextPreviewBtn.setAttribute("aria-expanded", "false");
    dom.contextPreviewPanel.classList.add("hidden");
    return;
  }

  dom.refreshContextPreviewBtn.disabled = false;
  const fpShort = preview.context_fingerprint ? preview.context_fingerprint.slice(0, 12) : "none";
  const excludedDetails = Object.entries(preview.excluded_by_status || {})
    .map(([k, v]) => `${v} ${k}`)
    .join(", ");
  const parts = [
    `Pinned preview fp:${fpShort}`,
    `${preview.included_count}/${preview.max_messages} prior completed msg${preview.included_count === 1 ? "" : "s"} (${preview.total_chars}/${preview.max_chars} chars)`,
    "text only — does NOT confine tools/reads/network/costs",
  ];
  if (preview.omitted_for_bounds > 0) {
    parts.push(`${preview.omitted_for_bounds} older omitted for bounds`);
  }
  if (preview.excluded_count > 0) {
    parts.push(`${preview.excluded_count} excluded (${excludedDetails})`);
  } else {
    parts.push("errors/blocked excluded");
  }
  if (state.contextMayBeStale) {
    parts.push("new history arrived — click Refresh preview");
  }
  dom.contextDisclosureSummary.textContent = `Context disclosure: ${parts.join(" · ")}`;
  dom.toggleContextPreviewBtn.disabled = false;
  dom.toggleContextPreviewBtn.setAttribute("aria-expanded", state.contextPreviewOpen ? "true" : "false");
  dom.toggleContextPreviewBtn.textContent = state.contextPreviewOpen
    ? "Hide exact context"
    : "Preview exact context";

  if (!state.contextPreviewOpen) {
    dom.contextPreviewPanel.classList.add("hidden");
    return;
  }
  dom.contextPreviewPanel.classList.remove("hidden");
  dom.contextPreviewPanel.textContent = "";
  const exactText = preview.transmitted_context_text || "";
  const metaLine = el(
    "div",
    "context-preview-meta",
    `fingerprint=${preview.context_fingerprint} | cutoff_rowid=${preview.cutoff_rowid} | transmitted_chars=${exactText.length}`
  );
  dom.contextPreviewPanel.appendChild(metaLine);
  dom.contextPreviewPanel.appendChild(
    el(
      "pre",
      "context-preview-exact",
      exactText || "(empty — no prior completed context will be prepended to your next prompt)"
    )
  );
}

async function loadAssignmentPreview() {
  clearNotice();
  const map = getCurrentAssignmentsMap();
  const targets = Object.keys(map);
  if (!targets.length) {
    showNotice("Select at least one target provider for assignments.", "error");
    return null;
  }
  const empty = targets.filter((pid) => !map[pid]);
  if (empty.length) {
    showNotice(`Enter a non-empty task for: ${empty.join(", ")}`, "error");
    return null;
  }
  if (!state.activeConversationId) {
    const created = await apiRequest("/api/conversations", { method: "POST", body: {} });
    state.activeConversationId = created.conversation.id;
    state.contextPreview = created.context_preview || null;
    state.contextMayBeStale = false;
    dom.renameConvBtn.disabled = false;
    dom.deleteConvBtn.disabled = false;
    await loadConversations();
  }
  try {
    const data = await apiRequest(
      `/api/conversations/${encodeURIComponent(state.activeConversationId)}/assignment-preview`,
      { method: "POST", body: { assignments: map } }
    );
    state.assignmentPreview = data.assignment_preview;
    state.assignmentPreviewSignature = computeAssignmentsSignature(map);
    state.contextPreview = data.assignment_preview.context_preview || state.contextPreview;
    state.contextPreviewOpen = true;
    state.contextMayBeStale = false;
    renderContextDisclosure();
    return state.assignmentPreview;
  } catch (err) {
    showNotice(err.message, "error");
    return null;
  }
}

async function loadContextPreview() {
  if (!state.activeConversationId) {
    state.contextPreview = null;
    state.contextMayBeStale = false;
    renderContextDisclosure();
    return;
  }
  try {
    const data = await apiRequest(
      `/api/conversations/${encodeURIComponent(state.activeConversationId)}/context-preview`
    );
    state.contextPreview = data.context_preview || null;
    state.contextMayBeStale = false;
  } catch {
    state.contextPreview = null;
  }
  renderContextDisclosure();
}

function renderTimeline() {
  dom.timeline.textContent = "";
  const snap = state.snapshot;
  if (!snap) {
    const empty = el("div", "empty-state");
    empty.appendChild(el("h2", "", "One chat. Any combination of providers."));
    empty.appendChild(
      el(
        "p",
        "",
        "Select any subset of Antigravity, Claude, Gemini, Codex, and ChatGPT concurrently. Unavailable CLIs, unsupported integrations, and policy-disabled providers are shown honestly."
      )
    );
    const btn = el("button", "btn btn-primary", "Create conversation");
    btn.type = "button";
    btn.addEventListener("click", createConversation);
    empty.appendChild(btn);
    dom.timeline.appendChild(empty);
    return;
  }

  dom.convTitle.textContent = snap.conversation.title;
  dom.convMeta.textContent = `${snap.messages.length} messages · ${snap.runs.length} runs · ${snap.events.length} durable events`;

  if (!snap.messages.length) {
    const empty = el("div", "empty-state");
    empty.appendChild(el("h2", "", "Ready to dispatch"));
    empty.appendChild(
      el(
        "p",
        "",
        "Choose any number of target providers below and send a prompt. Each provider responds or reports its exact error/policy status independently."
      )
    );
    dom.timeline.appendChild(empty);
    return;
  }

  for (const msg of snap.messages) {
    const card = el("article", `message-card role-${msg.role} status-${msg.status}`);
    if (msg.role === "assistant") {
      card.style.borderLeftColor =
        msg.status === "completed" ? providerColor(msg.sender_id) : undefined;
    }

    const head = el("div", "message-header");
    const authorGroup = el("div", "message-author-group");
    if (msg.role === "assistant") {
      const dot = el("span", "provider-dot");
      dot.style.background = providerColor(msg.sender_id);
      authorGroup.appendChild(dot);
    }
    authorGroup.appendChild(el("span", "message-author", msg.sender_name));
    if (msg.role === "assistant") {
      authorGroup.appendChild(statusBadge(msg.status));
      if (msg.metadata && msg.metadata.dispatch_mode === "assignments") {
        authorGroup.appendChild(el("span", "badge badge-info", "assignment"));
      }
      if (msg.metadata && msg.metadata.is_test_only) {
        authorGroup.appendChild(el("span", "badge badge-info", "TEST-ONLY"));
      }
      if (msg.metadata && msg.metadata.model) {
        authorGroup.appendChild(el("span", "badge badge-muted", msg.metadata.model));
      }
      if (msg.metadata && msg.metadata.cost_policy) {
        authorGroup.appendChild(el("span", "badge badge-muted", `cost:${msg.metadata.cost_policy}`));
      }
    }
    if (msg.targets && msg.targets.length) {
      authorGroup.appendChild(el("span", "badge badge-info", `→ ${msg.targets.join(", ")}`));
    }
    head.appendChild(authorGroup);
    head.appendChild(el("span", "message-time", formatTime(msg.created_at)));
    card.appendChild(head);

    if (msg.provenance) {
      const prov = msg.provenance;
      const box = el("div", "provenance-box");
      const shaShort = prov.source_content_sha256 ? prov.source_content_sha256.slice(0, 12) : "n/a";
      box.appendChild(el("span", "", `Provenance: from ${prov.source_provider_name} (`));
      box.appendChild(el("code", "", prov.source_message_id));
      box.appendChild(el("span", "", `) · sha256:`));
      box.appendChild(el("code", "", shaShort));
      box.appendChild(el("span", "", ` · chain depth ${prov.chain_depth || 1}`));
      card.appendChild(box);
    }

    if (msg.metadata && msg.metadata.dispatch_mode === "assignments" && Array.isArray(msg.metadata.assignments)) {
      const list = el("div", "assignment-list");
      for (const item of msg.metadata.assignments) {
        const cardItem = el("div", "assignment-item");
        cardItem.style.borderLeftColor = providerColor(item.provider_id);
        const itemHead = el("div", "assignment-item-head");
        itemHead.appendChild(el("span", "", `→ ${item.provider_name} (${item.provider_id})`));
        itemHead.appendChild(
          el("span", "assignment-item-hash", `task:${String(item.assignment_sha256 || "").slice(0, 10)}`)
        );
        cardItem.appendChild(itemHead);
        cardItem.appendChild(el("div", "assignment-item-body", item.assignment_text));
        list.appendChild(cardItem);
      }
      card.appendChild(list);
    } else {
      card.appendChild(el("div", "message-body", msg.content));
    }

    const footer = el("div", "message-footer");
    const metaLeft = el("div", "message-meta-left");
    metaLeft.appendChild(el("span", "", msg.id));
    if (msg.metadata && typeof msg.metadata.latency_ms === "number") {
      metaLeft.appendChild(el("span", "", `${msg.metadata.latency_ms}ms`));
    }
    if (msg.metadata && typeof msg.metadata.error_code === "string" && msg.metadata.error_code) {
      metaLeft.appendChild(el("span", "", `code:${msg.metadata.error_code}`));
    }
    if (msg.role === "user" && msg.metadata && msg.metadata.assignment_fingerprint) {
      metaLeft.appendChild(el("span", "", `asg:${String(msg.metadata.assignment_fingerprint).slice(0, 10)}`));
    }
    if (msg.role === "user" && msg.metadata && msg.metadata.context_snapshot) {
      const cs = msg.metadata.context_snapshot;
      metaLeft.appendChild(
        el(
          "span",
          "",
          `context: ${cs.included_count} prior msg${cs.included_count === 1 ? "" : "s"} (${cs.total_chars} chars, ${cs.excluded_count} excluded, ${cs.omitted_for_bounds} omitted)`
        )
      );
    }
    footer.appendChild(metaLeft);

    const handoffBtn = el("button", "btn btn-xs", "Hand off");
    handoffBtn.type = "button";
    handoffBtn.addEventListener("click", () => {
      state.handoffSource = msg;
      // Default handoff targets to other providers cleanly if none selected.
      const others = state.providers.filter((p) => p.id !== msg.sender_id).map((p) => p.id);
      if (state.selectedTargets.size === 0 || (state.selectedTargets.size === 1 && state.selectedTargets.has(msg.sender_id))) {
        state.selectedTargets = new Set(others);
        renderTargetChips();
      }
      renderHandoffBanner();
      dom.promptInput.focus();
    });
    footer.appendChild(handoffBtn);
    card.appendChild(footer);

    dom.timeline.appendChild(card);
  }

  const runningRuns = (snap.runs || []).filter((r) => r.status === "running");
  for (const run of runningRuns) {
    dom.timeline.appendChild(
      el("div", "run-pill", `Dispatching concurrently (${run.requested_targets.join(", ")})…`)
    );
  }

  dom.timeline.scrollTop = dom.timeline.scrollHeight;
}

function renderEvents() {
  dom.eventsPanel.textContent = "";
  const events = (state.snapshot && state.snapshot.events) || [];
  if (!events.length) {
    dom.eventsPanel.appendChild(el("div", "detail-block", "No events recorded yet."));
    return;
  }
  const ordered = events.slice().reverse();
  for (const evt of ordered) {
    const item = el("div", "event-item");
    const head = el("div", "event-item-head");
    head.appendChild(el("span", "event-type", `#${evt.id} ${evt.event_type}`));
    head.appendChild(el("span", "", formatTime(evt.created_at)));
    item.appendChild(head);
    const sub = el("div", "conv-item-sub", `actor: ${evt.actor}${evt.run_id ? ` · ${evt.run_id}` : ""}`);
    item.appendChild(sub);
    item.appendChild(el("pre", "event-payload", JSON.stringify(evt.payload, null, 2)));
    dom.eventsPanel.appendChild(item);
  }
}

function openDrawer(tab) {
  dom.inspectorDrawer.classList.remove("hidden");
  const showEvents = tab === "events";
  const showProvider = tab === "provider";
  const showWorkspace = tab === "workspace";
  dom.tabEventsBtn.classList.toggle("active", showEvents);
  dom.tabProviderBtn.classList.toggle("active", showProvider);
  dom.tabWorkspaceBtn.classList.toggle("active", showWorkspace);
  dom.eventsPanel.classList.toggle("hidden", !showEvents);
  dom.providerDetailPanel.classList.toggle("hidden", !showProvider);
  dom.workspacePlanPanel.classList.toggle("hidden", !showWorkspace);
}

function renderWorkspacePlan(data) {
  dom.workspaceResults.textContent = "";
  const insp = data.inspection;
  const plan = data.isolation_plan;
  if (!insp || !plan) return;

  const summary = el("div", "detail-block");
  const topBadges = el("div", "workspace-status-grid");
  topBadges.appendChild(el("span", "badge badge-info", "PLANNING ONLY"));
  topBadges.appendChild(el("span", "badge badge-muted", "NO GIT WRITES"));
  topBadges.appendChild(el("span", "badge badge-muted", "NO FILE CONTENT OUTPUT"));
  topBadges.appendChild(el("span", "badge badge-muted", "NOT SENT TO PROVIDERS"));
  topBadges.appendChild(el("span", "badge badge-warn", "STATUS DISABLED (FILTERS)"));
  topBadges.appendChild(el("span", "badge badge-muted", "SUBMODULES UNCHECKED"));
  if (insp.is_symlink) {
    topBadges.appendChild(el("span", "badge badge-warn", "symlink resolved"));
  }
  if (insp.is_bare) {
    topBadges.appendChild(el("span", "badge badge-warn", "bare repo"));
  }
  if (insp.is_linked_worktree) {
    topBadges.appendChild(el("span", "badge badge-info", "linked worktree"));
  }
  summary.appendChild(topBadges);

  summary.appendChild(el("div", "detail-label", "Resolved repository root"));
  summary.appendChild(el("div", "detail-mono", insp.repo_root));
  if (insp.is_symlink) {
    summary.appendChild(el("div", "detail-label", "Input path (symlinked)"));
    summary.appendChild(el("div", "detail-mono", insp.input_path));
  }

  summary.appendChild(el("div", "detail-label", "HEAD"));
  let headText = "unborn (no commits)";
  if (!insp.head_unborn) {
    headText = insp.detached_head
      ? `detached at ${insp.head_short} (${insp.head_commit})`
      : `${insp.head_branch} @ ${insp.head_short}`;
  }
  summary.appendChild(el("div", "detail-mono", headText));

  summary.appendChild(el("div", "detail-label", "Working tree state (fail-closed)"));
  const st = insp.status || {};
  const stGrid = el("div", "workspace-status-grid");
  if (insp.is_bare) {
    stGrid.appendChild(el("span", "badge badge-muted", "n/a (bare)"));
  } else {
    stGrid.appendChild(el("span", "badge badge-warn", "unknown (not inspected)"));
  }
  stGrid.appendChild(el("span", "badge badge-muted", "git status: disabled"));
  stGrid.appendChild(el("span", "badge badge-muted", "plan ready: false"));
  if (st.has_gitmodules) {
    stGrid.appendChild(el("span", "badge badge-warn", ".gitmodules present (unchecked)"));
  }
  if (insp.existing_worktree_count !== null && insp.existing_worktree_count !== undefined) {
    stGrid.appendChild(el("span", "badge badge-muted", `worktrees: ${insp.existing_worktree_count}`));
  }
  summary.appendChild(stGrid);
  if (st.reason) {
    summary.appendChild(el("div", "resolved-hint", st.reason));
  }
  dom.workspaceResults.appendChild(summary);

  if (plan.blockers && plan.blockers.length) {
    const bBlock = el("div", "detail-block");
    bBlock.appendChild(el("div", "detail-label", "Plan blockers"));
    const ul = el("ul", "detail-list");
    for (const b of plan.blockers) ul.appendChild(el("li", "", b));
    bBlock.appendChild(ul);
    dom.workspaceResults.appendChild(bBlock);
  }

  if (plan.warnings && plan.warnings.length) {
    const wBlock = el("div", "detail-block");
    wBlock.appendChild(el("div", "detail-label", "Warnings"));
    const ul = el("ul", "detail-list");
    for (const w of plan.warnings) ul.appendChild(el("li", "", w));
    wBlock.appendChild(ul);
    dom.workspaceResults.appendChild(wBlock);
  }

  const agentsBlock = el("div", "detail-block");
  agentsBlock.appendChild(
    el("div", "detail-label", `Future per-agent isolation plan (${plan.agent_count} agents · NOT CREATED)`)
  );
  if (!plan.agents || !plan.agents.length) {
    agentsBlock.appendChild(el("div", "resolved-hint", "Select 1 or more targets in the composer to include them in the plan."));
  } else {
    for (const item of plan.agents) {
      const card = el("div", "workspace-agent-card");
      card.style.borderLeftColor = providerColor(item.provider_id);
      const head = el("div", "provider-card-top");
      head.appendChild(el("strong", "", `${item.provider_name} (${item.provider_id})`));
      head.appendChild(el("span", "badge badge-warn", "NOT CREATED"));
      card.appendChild(head);
      card.appendChild(el("div", "detail-mono", `branch: ${item.proposed_branch}`));
      card.appendChild(el("div", "detail-mono", `dir: ${item.proposed_worktree_label}`));
      agentsBlock.appendChild(card);
    }
  }
  dom.workspaceResults.appendChild(agentsBlock);
}

async function handleWorkspaceInspect(event) {
  event.preventDefault();
  dom.workspaceError.classList.add("hidden");
  dom.workspaceError.textContent = "";
  dom.workspaceResults.textContent = "";

  const targetPath = dom.workspacePathInput.value.trim();
  if (!targetPath) {
    dom.workspaceError.textContent = "Enter an explicit absolute directory path to inspect.";
    dom.workspaceError.classList.remove("hidden");
    return;
  }

  dom.workspaceInspectBtn.disabled = true;
  try {
    const targets = Array.from(state.selectedTargets).sort();
    const data = await apiRequest("/api/workspace/inspect-and-plan", {
      method: "POST",
      body: { path: targetPath, targets },
    });
    renderWorkspacePlan(data);
  } catch (err) {
    dom.workspaceError.textContent = err.message;
    dom.workspaceError.classList.remove("hidden");
  } finally {
    dom.workspaceInspectBtn.disabled = false;
  }
}

function stopPolling() {
  if (state.pollTimer !== null) {
    clearTimeout(state.pollTimer);
    state.pollTimer = null;
  }
}

function schedulePollIfRunning() {
  stopPolling();
  if (!state.activeConversationId || !state.snapshot) return;
  const hasRunning = (state.snapshot.runs || []).some((r) => r.status === "running");
  if (!hasRunning) return;
  state.pollTimer = setTimeout(pollConversationEvents, 350);
}

async function pollConversationEvents() {
  if (!state.activeConversationId) return;
  try {
    const data = await apiRequest(
      `/api/conversations/${encodeURIComponent(state.activeConversationId)}/events?after_id=${state.lastEventId}`
    );
    state.lastEventId = data.last_event_id || state.lastEventId;
    if (state.snapshot) {
      state.snapshot.conversation = data.conversation;
      state.snapshot.messages = data.messages;
      state.snapshot.runs = data.runs;
      if (data.events && data.events.length) {
        const seen = new Set(state.snapshot.events.map((e) => e.id));
        for (const e of data.events) {
          if (!seen.has(e.id)) state.snapshot.events.push(e);
        }
        // Keep the user's pinned preview fingerprint unchanged during drafting,
        // but flag that new completed/updated events arrived.
        if (data.events.some((e) => e.event_type === "provider.completed" || e.event_type === "handoff.created" || e.event_type === "message.user")) {
          state.contextMayBeStale = true;
        }
      }
      renderTimeline();
      renderEvents();
      renderContextDisclosure();
    }
    schedulePollIfRunning();
  } catch (err) {
    showNotice(err.message, "error");
  }
}

async function loadConversations() {
  const data = await apiRequest("/api/conversations");
  state.conversations = data.conversations || [];
  renderConversations();
}

async function selectConversation(conversationId, options = {}) {
  const preservePreviewOpen = Boolean(options.preservePreviewOpen);
  stopPolling();
  const isDifferentConversation = state.activeConversationId !== conversationId;
  state.activeConversationId = conversationId;
  if (!preservePreviewOpen || isDifferentConversation) {
    state.contextPreviewOpen = true;
    state.assignmentPreview = null;
    state.assignmentPreviewSignature = null;
  }
  state.handoffSource = null;
  renderHandoffBanner();
  dom.renameConvBtn.disabled = false;
  dom.deleteConvBtn.disabled = false;
  try {
    const snap = await apiRequest(`/api/conversations/${encodeURIComponent(conversationId)}`);
    state.snapshot = snap;
    state.lastEventId = snap.last_event_id || 0;
    renderConversations();
    renderTimeline();
    renderEvents();
    await loadContextPreview();
    schedulePollIfRunning();
  } catch (err) {
    showNotice(err.message, "error");
  }
}

async function createConversation() {
  clearNotice();
  try {
    const data = await apiRequest("/api/conversations", { method: "POST", body: {} });
    await loadConversations();
    await selectConversation(data.conversation.id);
    dom.promptInput.focus();
  } catch (err) {
    showNotice(err.message, "error");
  }
}

async function renameActiveConversation() {
  if (!state.activeConversationId || !state.snapshot) return;
  const next = window.prompt("Rename conversation:", state.snapshot.conversation.title);
  if (next === null || !next.trim()) return;
  clearNotice();
  try {
    await apiRequest(`/api/conversations/${encodeURIComponent(state.activeConversationId)}`, {
      method: "PATCH",
      body: { title: next.trim() },
    });
    await loadConversations();
    await selectConversation(state.activeConversationId, { preservePreviewOpen: true });
  } catch (err) {
    showNotice(err.message, "error");
  }
}

async function deleteActiveConversation() {
  if (!state.activeConversationId) return;
  clearNotice();
  try {
    await apiRequest(`/api/conversations/${encodeURIComponent(state.activeConversationId)}`, {
      method: "DELETE",
    });
    state.activeConversationId = null;
    state.snapshot = null;
    state.handoffSource = null;
    state.contextPreview = null;
    state.assignmentPreview = null;
    state.assignmentPreviewSignature = null;
    state.contextPreviewOpen = true;
    dom.renameConvBtn.disabled = true;
    dom.deleteConvBtn.disabled = true;
    dom.convTitle.textContent = "Select or start a conversation";
    renderHandoffBanner();
    await loadConversations();
    renderTimeline();
    renderEvents();
  } catch (err) {
    showNotice(err.message, "error");
  }
}

async function handleSubmit(event) {
  event.preventDefault();
  clearNotice();

  const text = dom.promptInput.value.trim();
  const targets = getEffectiveTargets();
  if (!state.handoffSource && state.dispatchMode === "assignments") {
    const map = getCurrentAssignmentsMap();
    const asgTargets = Object.keys(map);
    if (!asgTargets.length) {
      showNotice("Select at least one target provider for assignments.", "error");
      return;
    }
    const empty = asgTargets.filter((pid) => !map[pid]);
    if (empty.length) {
      showNotice(`Enter a non-empty task for: ${empty.join(", ")}`, "error");
      return;
    }
    if (!isAssignmentPreviewFresh()) {
      showNotice(
        "Review the exact outgoing content per target first: click 'Preview exact outgoing' (your targets, assignments, or conversation history changed).",
        "error"
      );
      return;
    }
    dom.sendBtn.disabled = true;
    try {
      const convId = state.activeConversationId;
      await apiRequest(`/api/conversations/${encodeURIComponent(convId)}/assignments`, {
        method: "POST",
        body: {
          assignments: map,
          expected_context_fingerprint: state.assignmentPreview.context_fingerprint,
          expected_assignment_fingerprint: state.assignmentPreview.assignment_fingerprint,
        },
      });
      for (const pid of asgTargets) {
        delete state.assignmentDrafts[pid];
      }
      state.assignmentPreview = null;
      state.assignmentPreviewSignature = null;
      await loadConversations();
      await selectConversation(convId, { preservePreviewOpen: true });
      renderAssignmentInputs();
    } catch (err) {
      if (err.code === "stale_assignment_preview" && err.payload && err.payload.assignment_preview) {
        // Preserve ALL per-agent drafts and force deliberate resend after reviewing refreshed preview.
        state.assignmentPreview = err.payload.assignment_preview;
        state.assignmentPreviewSignature = computeAssignmentsSignature(map);
        state.contextPreview = err.payload.assignment_preview.context_preview || state.contextPreview;
        state.contextPreviewOpen = true;
        state.contextMayBeStale = false;
        renderContextDisclosure();
        try {
          const snap = await apiRequest(`/api/conversations/${encodeURIComponent(state.activeConversationId)}`);
          state.snapshot = snap;
          state.lastEventId = snap.last_event_id || 0;
          renderTimeline();
          renderEvents();
        } catch {
          // Primary stale notice remains visible.
        }
        showNotice(
          "Assignment preview was stale — no message was saved and no provider was called. Review the refreshed exact per-target outgoing preview below, then click Send Assignments again.",
          "error"
        );
        return;
      }
      showNotice(err.message, "error");
    } finally {
      dom.sendBtn.disabled = false;
    }
    return;
  }

  if (!state.handoffSource && !text) {
    showNotice("Enter a prompt before sending.", "error");
    return;
  }
  if (!targets.length) {
    showNotice("Select at least one target provider (or add an @mention).", "error");
    return;
  }

  dom.sendBtn.disabled = true;
  try {
    if (!state.activeConversationId) {
      const created = await apiRequest("/api/conversations", { method: "POST", body: {} });
      state.activeConversationId = created.conversation.id;
      state.contextPreview = created.context_preview || null;
      state.contextPreviewOpen = true;
      state.contextMayBeStale = false;
      dom.renameConvBtn.disabled = false;
      dom.deleteConvBtn.disabled = false;
    }
    const convId = state.activeConversationId;
    if (state.handoffSource) {
      await apiRequest(`/api/conversations/${encodeURIComponent(convId)}/handoff`, {
        method: "POST",
        body: {
          source_message_id: state.handoffSource.id,
          targets,
          instruction: text,
        },
      });
      state.handoffSource = null;
      renderHandoffBanner();
    } else {
      if (!state.contextPreview || !state.contextPreview.context_fingerprint) {
        await loadContextPreview();
      }
      const expectedFp = state.contextPreview && state.contextPreview.context_fingerprint;
      if (!expectedFp) {
        showNotice("Unable to load context preview fingerprint. Refresh preview and try again.", "error");
        return;
      }
      await apiRequest(`/api/conversations/${encodeURIComponent(convId)}/messages`, {
        method: "POST",
        body: {
          prompt: text,
          targets,
          expected_context_fingerprint: expectedFp,
        },
      });
    }
    dom.promptInput.value = "";
    renderResolvedTargetsHint();
    await loadConversations();
    await selectConversation(convId, { preservePreviewOpen: true });
  } catch (err) {
    if (err.code === "stale_context_preview" && err.payload && err.payload.context_preview) {
      // Do NOT clear the user's draft prompt. Refresh preview and force deliberate resend.
      state.contextPreview = err.payload.context_preview;
      state.contextPreviewOpen = true;
      state.contextMayBeStale = false;
      renderContextDisclosure();
      try {
        const snap = await apiRequest(`/api/conversations/${encodeURIComponent(state.activeConversationId)}`);
        state.snapshot = snap;
        state.lastEventId = snap.last_event_id || 0;
        renderTimeline();
        renderEvents();
      } catch {
        // Ignore secondary refresh error; primary stale notice stays visible.
      }
      showNotice(
        "Context changed since your preview was loaded. Your prompt was NOT saved or sent to any provider. Review the refreshed exact context below, then click Send again.",
        "error"
      );
      return;
    }
    showNotice(err.message, "error");
  } finally {
    dom.sendBtn.disabled = false;
  }
}

async function bootstrap() {
  try {
    const [status, provData] = await Promise.all([
      apiRequest("/api/status"),
      apiRequest("/api/providers"),
    ]);
    state.status = status;
    state.providers = provData.providers || [];
    // The local model requires an explicit selection in assignment mode.
    state.selectedTargets = new Set(state.providers
      .filter((p) => p.integration_kind !== "apple_on_device")
      .map((p) => p.id));
    renderPolicyBanner();
    renderProviders();
    renderTargetChips();
    renderProviderDetail();
    await loadConversations();
    if (state.conversations.length) {
      await selectConversation(state.conversations[0].id);
    } else {
      renderTimeline();
    }
  } catch (err) {
    showNotice(`Failed to initialize NEXUS UI: ${err.message}`, "error");
  }
}

dom.newConvBtn.addEventListener("click", createConversation);
dom.emptyNewConvBtn.addEventListener("click", createConversation);
dom.renameConvBtn.addEventListener("click", renameActiveConversation);
dom.deleteConvBtn.addEventListener("click", deleteActiveConversation);
dom.cancelHandoffBtn.addEventListener("click", () => {
  state.handoffSource = null;
  renderHandoffBanner();
});
dom.modeSharedBtn.addEventListener("click", () => {
  state.dispatchMode = "shared";
  renderModeUI();
  renderResolvedTargetsHint();
  renderContextDisclosure();
});
dom.modeAssignmentsBtn.addEventListener("click", () => {
  state.dispatchMode = "assignments";
  renderModeUI();
  renderResolvedTargetsHint();
  renderContextDisclosure();
});
dom.refreshContextPreviewBtn.addEventListener("click", async () => {
  if (state.dispatchMode === "assignments" && !state.handoffSource) {
    await loadAssignmentPreview();
  } else {
    await loadContextPreview();
  }
});
dom.toggleContextPreviewBtn.addEventListener("click", () => {
  state.contextPreviewOpen = !state.contextPreviewOpen;
  renderContextDisclosure();
});
dom.selectAllTargetsBtn.addEventListener("click", () => {
  state.selectedTargets = new Set(state.providers.map((p) => p.id));
  renderTargetChips();
  if (state.dispatchMode === "assignments" && !state.handoffSource) {
    renderAssignmentInputs();
    renderContextDisclosure();
  }
});
dom.clearTargetsBtn.addEventListener("click", () => {
  state.selectedTargets = new Set();
  renderTargetChips();
  if (state.dispatchMode === "assignments" && !state.handoffSource) {
    renderAssignmentInputs();
    renderContextDisclosure();
  }
});
dom.promptInput.addEventListener("input", renderResolvedTargetsHint);
dom.promptInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    dom.composerForm.requestSubmit();
  }
});
dom.composerForm.addEventListener("submit", handleSubmit);
dom.openWorkspaceBtn.addEventListener("click", () => openDrawer("workspace"));
dom.workspaceInspectForm.addEventListener("submit", handleWorkspaceInspect);
dom.toggleDrawerBtn.addEventListener("click", () => {
  if (dom.inspectorDrawer.classList.contains("hidden")) {
    openDrawer("events");
  } else {
    dom.inspectorDrawer.classList.add("hidden");
  }
});
dom.tabEventsBtn.addEventListener("click", () => openDrawer("events"));
dom.tabProviderBtn.addEventListener("click", () => {
  openDrawer("provider");
  renderProviderDetail();
});
dom.tabWorkspaceBtn.addEventListener("click", () => openDrawer("workspace"));
dom.closeDrawerBtn.addEventListener("click", () => dom.inspectorDrawer.classList.add("hidden"));

bootstrap();
