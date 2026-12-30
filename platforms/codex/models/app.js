"use strict";

const ROUTE_GROUPS = [
  { tier: "L1", title: "核心攻坚", tasks: [["architecture", "架构与复杂排障"], ["algorithm_state", "并发、状态机与算法"]] },
  { tier: "L2", title: "模块交付", tasks: [["backend_refactor", "模块编码、重构与测试"], ["frontend_ui", "前端与多模态"]] },
  { tier: "L3", title: "轻量任务", tasks: [["scout_daemon", "只读检索、文档与巡检"]] },
  { tier: "互审", title: "跨家族验证", tasks: [["cross_verify", "独立代码审查"]] },
];
const CHANNEL = { native: "原生", "codex-bridge": "Codex 桥接", "claude-cli": "Claude CLI", "agy-cli": "Antigravity CLI" };
const RUN_STATE = { completed: ["已完成", "good"], started: ["已启动", "neutral"], aborted: ["已中止", "warn"], error: ["异常", "warn"] };
const DISPATCH_BASIS = { primary: "主选模型", fallback: "备选模型", ranked: "可执行候选中评分最高" };
const timeFormat = new Intl.DateTimeFormat("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
const byId = id => document.getElementById(id);
let snapshot = null;
let refreshing = false;

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function badge(text, tone = "neutral") {
  return el("span", text, `badge ${tone}`);
}

function empty(text) {
  return el("p", text, "empty");
}

function splitRecommendation(model) {
  const match = model.match(/^(.*?)\s+\((low|medium|high|xhigh|max|ultra|minimal|none)\)$/);
  return match ? { id: match[1], effort: match[2] } : { id: model, effort: "" };
}

function catalogBadge(model, channel, catalogById, available) {
  if (channel && channel !== "native" && channel !== "codex-bridge") {
    return badge("外部通道");
  }
  if (!available) return badge("目录未知", "warn");
  const entry = catalogById.get(model.id);
  if (!entry) return badge("宿主目录未收录", "warn");
  if (entry.hidden) return badge("目录收录 · 隐藏", "warn");
  if (model.effort && entry.efforts.length && !entry.efforts.includes(model.effort)) {
    return badge("目录收录 · 档位未列出", "warn");
  }
  return badge("宿主目录收录", "good");
}

function evidenceLine(candidate) {
  if (!candidate) return "";
  const evidence = [];
  if (candidate.context_window) evidence.push(`上下文 ${Math.round(candidate.context_window / 1000)}K`);
  if (candidate.prior_source === "card") evidence.push("内置能力先验");
  else if (candidate.prior_source) evidence.push("推断能力先验");
  return evidence.join(" · ");
}

function scoreBreakdown(info) {
  if (!info?.components) return "";
  const labels = { fit: "匹配", capacity: "容量", quality: "质量", reliability: "可靠性", latency: "速度", cost: "成本" };
  const values = Object.entries(info.components)
    .map(([key, value]) => labels[key] + " " + ((info.policy?.weights[key] ?? 0)*100).toFixed(1) + "% · " + Number(value.toFixed(5)));
  const updated = info.updated ? " · " + timeFormat.format(new Date(info.updated * 1000)) : "";
  const policy = info.policy;
  const signal = policy?.signals;
  const reason = signal ? [
    ({low:"低风险",normal:"一般风险",high:"高风险"})[signal.risk],
    "复杂度 " + signal.complexity,
    signal.deadline_seconds && "目标 " + signal.deadline_seconds + " 秒",
    signal.max_cost_units && "成本上限 " + signal.max_cost_units,
    signal.min_context && "上下文下限 " + signal.min_context,
    ...Object.entries(policy.calibration).filter(([,v]) => v !== 0)
      .map(([key,v]) => labels[key] + "校准 " + (v > 0 ? "+" : "") + (v*100).toFixed(1) + "%")
  ].filter(Boolean).join(" · ") : "";
  return `${info.samples} 次执行 · ${info.assessed} 次确认${updated} · ${reason} · 权重与分值 · ${values.join(" ")}`;
}

function routeRow(title, route, candidate, catalogById, data, dispatch) {
  const row = el("article", "", "route-row");
  const heading = el("div", "", "route-heading");
  heading.append(el("h3", title));
  if (Number.isFinite(route.match_score)) {
    const score = el("span", String(route.match_score), "score");
    score.setAttribute("aria-label", `Swarm Mix 匹配度 ${score.textContent}`);
    score.title = "六项加权总分，并非成功率";
    heading.append(score);
  }
  const id = splitRecommendation(route.recommended_model);
  const model = el("div", "", "model-line");
  model.append(el("code", id.id));
  if (id.effort) model.append(el("span", id.effort, "effort"));
  const signals = el("div", "", "signals");
  signals.append(catalogBadge(id, route.channel, catalogById, data.catalog_available));
  if (route.channel) signals.append(badge(CHANNEL[route.channel] || route.channel));
  const sameModel = data.execution.runs.filter(run => run.model === id.id);
  const matches = sameModel.filter(run => !id.effort || run.effort === id.effort);
  const completed = matches.filter(run => run.state === "completed").length;
  if (completed) signals.append(badge(`本会话完成 ${completed} 次`, "good"));
  else if (matches.length) signals.append(badge("有同模型同档记录"));
  if (id.effort) {
    const otherEfforts = [...new Set(sameModel.filter(run => run.state === "completed" && run.effort && run.effort !== id.effort).map(run => run.effort))];
    if (otherEfforts.length) signals.append(badge(`同模型已实派 · ${otherEfforts.join(" / ")}`, "good"));
  }
  const detail = el("p", [evidenceLine(candidate), scoreBreakdown(route.evidence)].filter(Boolean).join(" · "), "evidence");
  row.append(heading, model, signals, detail);
  if (route.fallback_model) {
    const fallback = el("p", "备选 ", "fallback");
    fallback.append(el("code", route.fallback_model));
    row.append(fallback);
  }
  if (dispatch) {
    const preflight = el("p", "派单预检 ", "dispatch-line");
    if (dispatch.agent_type || dispatch.carrier) {
      preflight.append(el("code", `${dispatch.agent_type || dispatch.carrier} · ${dispatch.model} (${dispatch.effort})`));
      const checks = [DISPATCH_BASIS[dispatch.basis] || "宿主候选排序"];
      if (dispatch.transport === "agy-cli") checks.push("Antigravity · 纯文本");
      if (dispatch.override) checks.push("动态指定模型");
      if (dispatch.catalog_status === "unknown") checks.push("目录未知");
      preflight.append(document.createTextNode(` · ${checks.join(" · ")}`));
      if (dispatch.evidence?.id !== route.recommended_model && dispatch.evidence?.components) {
        preflight.append(el("span", ` · ${dispatch.evidence.score} · ${scoreBreakdown(dispatch.evidence)}`));
      }
    } else {
      preflight.append(document.createTextNode("暂无匹配的原生角色"));
    }
    row.append(preflight);
  }
  return row;
}

function renderRoutes(data, catalogById) {
  const list = byId("route-list");
  list.replaceChildren();
  const candidates = new Map(data.candidates.map(model => [model.id, model]));
  const count = Object.keys(data.recommendations).length;
  byId("route-summary").textContent = `${count} 类任务 · ${candidates.size} 个候选档位`;
  if (!count) {
    list.append(empty("暂无可用的 Swarm Mix 路由建议。"));
    return;
  }
  const known = new Set(ROUTE_GROUPS.flatMap(group => group.tasks.map(([key]) => key)));
  const extra = Object.entries(data.recommendations).filter(([key]) => !known.has(key))
    .map(([key, route]) => [key, route.label || key]);
  for (const group of [...ROUTE_GROUPS, { tier: "其他", title: "扩展任务", tasks: extra }]) {
    const tasks = group.tasks.filter(([key]) => data.recommendations[key]);
    if (!tasks.length) continue;
    const block = el("div", "", `route-group tier-${group.tier.toLowerCase()}`);
    const label = el("div", "", "tier-label");
    label.append(el("strong", group.tier), el("span", group.title));
    const rows = el("div", "", "route-rows");
    for (const [key, title] of tasks) {
      const route = data.recommendations[key];
      const row = routeRow(title, route, candidates.get(route.recommended_model), catalogById, data, data.dispatches?.[key]);
      const text = data.text_dispatches?.[key];
      if (text?.model && text.model !== data.dispatches?.[key]?.model) {
        row.append(el("p", `仅提供任务文本时可派给 ${text.model} (${text.effort}) · ${text.evidence.score}`, "dispatch-line"));
      }
      rows.append(row);
    }
    block.append(label, rows);
    list.append(block);
  }
}

function renderRuns(data) {
  const { thread, runs } = data.execution;
  const list = byId("run-list");
  list.replaceChildren();
  const count = runs.filter(run => run.tier !== "L1").length;
  byId("run-summary").textContent = thread ? `会话 ${thread} · ${count} 个子代理` : "最近会话";
  if (!runs.length) {
    list.append(empty("这个会话还没有可读取的执行记录。"));
    return;
  }
  const ordered = runs.slice().sort((a, b) => (a.tier || "L4").localeCompare(b.tier || "L4") || b.updated_at.localeCompare(a.updated_at));
  for (const run of ordered) {
    const row = el("article", "", "run-row");
    const role = el("div", "", `run-role tier-${(run.tier || "other").toLowerCase()}`);
    role.append(el("strong", run.tier || "其他"), el("span", run.role));
    const model = el("div", "", "model-line");
    model.append(el("code", run.model || "尚无模型记录"));
    if (run.channel) model.append(badge(run.channel));
    if (run.failure) model.append(badge(run.failure, "warn"));
    if (run.effort) model.append(el("span", run.effort, "effort"));
    const [state, tone] = RUN_STATE[run.state] || ["状态未知", "neutral"];
    const outcome = el("div", "", "run-outcome");
    const time = el("time", timeFormat.format(new Date(run.updated_at)));
    time.dateTime = run.updated_at;
    outcome.append(badge(state, tone), time);
    row.append(role, model, outcome);
    list.append(row);
  }
}

function renderCatalog(data) {
  const health = byId("channel-health");
  health.hidden = !data.routing;
  const channels = byId("channel-list");
  channels.replaceChildren();
  if (data.routing) {
    byId("default-route").textContent = "新会话默认 · " + data.routing.default;
    for (const item of data.routing.channels) {
      const row = el("div", "", "channel-check");
      row.append(el("strong", item.name), el("span", item.dependency), badge(item.state, item.tone));
      channels.append(row);
    }
    if (data.routing.issue) channels.append(el("p", data.routing.issue, "notice"));
  }
  const list = byId("catalog-list");
  list.replaceChildren();
  byId("catalog-summary").textContent = data.catalog_available ? `${data.host==="codex"?"model/list":"候选画像，非登录证明"} · ${data.catalog.length} 项` : "目录暂不可用";
  if (!data.catalog_available) {
    list.append(empty("可刷新重试宿主模型目录。"));
    return;
  }
  const search = byId("model-search").value.toLowerCase().trim();
  const models = data.catalog.filter(model => `${model.id} ${model.display_name || ""}`.toLowerCase().includes(search));
  if(search) byId("catalog-summary").textContent="匹配 "+models.length+" / "+data.catalog.length+" 项";
  if (!models.length) list.append(empty(search ? "没有匹配的模型。" : "宿主目录当前为空。"));
  for (const model of models) {
    const row = el("article", "", "catalog-row");
    const name = el("div", "", "catalog-name");
    name.append(el("code", model.id));
    const tags = el("div", "", "signals");
    tags.append(model.hidden ? badge("目录隐藏", "warn") : badge("目录可见", "good"));
    if (model.channel) tags.append(badge(model.channel));
    if (data.execution.runs.some(run => run.model === model.id && run.state === "completed")) tags.append(badge("本会话实跑", "good"));
    row.append(name, tags, el("p", model.efforts.join(" · ") || "目录未提供推理档位", "efforts"));
    list.append(row);
  }
}

const MODELS_CACHE_TTL_MS = 5 * 60 * 1000;
function readModelsCache(host) {
  try {
    const raw = sessionStorage.getItem("sm:models:snap:" + host);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (!parsed || Date.now() - Number(parsed.at || 0) > MODELS_CACHE_TTL_MS) return null;
    return parsed.data || null;
  } catch {
    return null;
  }
}

function writeModelsCache(host, data) {
  try {
    sessionStorage.setItem("sm:models:snap:" + host, JSON.stringify({ at: Date.now(), data }));
  } catch {}
}

function applySnapshot(next) {
  snapshot = next;
  renderRoutes(snapshot, new Map(snapshot.catalog.map(model => [model.id, model])));
  renderRuns(snapshot);
  renderCatalog(snapshot);
  dispatchPanel.save({host:snapshot.host});
  dispatchPanel.update(snapshot);
  insights.update(snapshot);
  byId("notice").textContent = snapshot.warnings.join(" ");
  byId("notice").hidden = !snapshot.warnings.length;
  byId("checked-at").textContent = `更新于 ${timeFormat.format(new Date(snapshot.generated_at))}`;
  byId("checked-at").dateTime = snapshot.generated_at;
}

function hydrateModelsCache(host) {
  const cached = readModelsCache(host);
  if (cached && cached.host === host && Array.isArray(cached.catalog)) {
    applySnapshot(cached);
    return true;
  }
  return false;
}

let staleFollowupTimer = null;
function clearStaleFollowup() {
  if (staleFollowupTimer) {
    clearTimeout(staleFollowupTimer);
    staleFollowupTimer = null;
  }
}

async function refresh(forceRefresh = false) {
  if (refreshing) return;
  clearStaleFollowup();
  refreshing = true;
  byId("refresh").disabled = true;
  byId("refresh").textContent = "读取中…";
  let shouldFollowupHost = "";
  try {
    byId("active-host").disabled=true;
    const host = byId("active-host").value;
    const forceQ = forceRefresh && document.documentElement.hasAttribute("data-sidecar") ? "&refresh=1" : "";
    const response = await modelRequest("api/models?host="+host+forceQ, { cache: "no-store" });
    if (!response.ok) throw new Error("HTTP error");
    const isStale = response.headers?.get("X-Swarm-Stale") === "1";
    const next=await response.json();
    if(next.host!==host)throw Error("host");
    const unchanged = snapshot && snapshot.host === next.host && snapshot.generated_at === next.generated_at;
    writeModelsCache(host, next);
    if (!unchanged) applySnapshot(next);
    if (isStale && !forceRefresh) shouldFollowupHost = host;
  } catch {
    byId("notice").hidden = false;
    if(snapshot)byId("active-host").value=snapshot.host;
    byId("notice").textContent = snapshot ? "刷新失败，仍显示 "+dispatchPanel.hostName(snapshot.host)+" 上次读取的数据。" : "无法读取 Models 数据，请刷新重试。";
  } finally {
    refreshing = false;
    byId("active-host").disabled=false;
    byId("refresh").disabled = false;
    byId("refresh").textContent = "刷新数据";
    document.body.classList.remove("switching");
    if (shouldFollowupHost && byId("active-host").value === shouldFollowupHost) {
      staleFollowupTimer = setTimeout(() => {
        staleFollowupTimer = null;
        if (document.visibilityState === "visible" && byId("active-host").value === shouldFollowupHost) {
          refresh(false);
        }
      }, 1500);
    }
  }
}

byId("refresh").addEventListener("click", () => refresh(true));
byId("active-host").value=new URLSearchParams(location.search).get("host")||dispatchPanel.state.host||"codex";
byId("active-host").onchange=()=>{clearStaleFollowup();document.body.classList.add("switching");hydrateModelsCache(byId("active-host").value);refresh(false)};
byId("model-search").addEventListener("input", () => { if (snapshot) renderCatalog(snapshot); });
setInterval(() => { if (document.visibilityState === "visible") refresh(false); }, 45000);
hydrateModelsCache(byId("active-host").value);
refresh(false);
