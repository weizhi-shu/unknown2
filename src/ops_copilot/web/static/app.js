"use strict";

const byId = (id) => document.getElementById(id);
const routes = new Map([
  ["hybrid_mcp_rag", ["复合排错", ["Query", "MCP 工单查询", "信号增强", "Hybrid RAG", "综合答复"]]],
  ["rag_only", ["手册检索", ["Query", "Hybrid RAG", "引用答复"]]],
  ["mcp_only", ["工单台账", ["Query", "MCP 只读查询", "工单答复"]]],
  ["refused", ["拒答护栏", ["Query", "证据校验", "拒答"]]],
  ["security", ["安全", []]],
]);
const roleColors = new Map([
  ["primary", "rag_only"], ["fallback", "hybrid_mcp_rag"], ["mock", "security"],
  ["rag_refusal", "refused"], ["mcp_tool", "mcp_only"],
]);
const digits = new Intl.NumberFormat("zh-CN");
const formatCount = (value) => value == null ? "—" : digits.format(value);
const formatRate = (value) => value == null ? "—" : (value * 100).toFixed(1) + "%";
const formatTime = (value) => value == null ? "—" : value.toFixed(2) + " ms";

function element(tag, classes, text) {
  const node = document.createElement(tag);
  if (classes) node.className = classes;
  if (text != null) node.textContent = text;
  return node;
}

function badge(route, detail = false) {
  const info = routes.get(route);
  const text = detail || !info ? (route || "—") : info[0];
  const node = element("span", "route-badge" + (info ? " " + route : ""), text);
  if (route) node.title = route;
  return node;
}

function meter(value, max, label, color = "") {
  const node = element("progress", "meter " + color);
  node.max = max > 0 ? max : 1;
  node.value = value;
  node.setAttribute("aria-label", label);
  return node;
}

function note(text) {
  return element("p", "empty-note", text);
}

async function request(path, body) {
  const response = await fetch(path, body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "请求失败（HTTP " + response.status + "）");
  return data;
}

function loading(button, busy, label) {
  button.disabled = busy;
  button.classList.toggle("loading", busy);
  button.setAttribute("aria-busy", String(busy));
  button.querySelector(".button-label").textContent = label;
}

function status(target, text, error = false) {
  target.textContent = text;
  target.classList.toggle("is-error", error);
}

let toastTimer;
function toast(text) {
  const notice = byId("toast");
  notice.textContent = text;
  notice.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { notice.hidden = true; }, 2600);
}

function traceCopy(traceId) {
  const button = element("button", "trace-copy", traceId.slice(0, 8));
  button.type = "button";
  button.title = traceId;
  button.setAttribute("aria-label", "复制 trace ID " + traceId);
  button.addEventListener("click", async (event) => {
    event.stopPropagation();
    try {
      await navigator.clipboard.writeText(traceId);
      toast("Trace ID 已复制");
    } catch {
      toast("请手动复制 Trace ID " + traceId);
    }
  });
  return button;
}

function appendInline(parent, text) {
  const pattern = /\[(工单|来源)\s*[:：]\s*([^\]\n]+)\]|\x60([^\x60\n]+)\x60|\*\*([^*\n]+)\*\*/g;
  let offset = 0;
  for (const match of text.matchAll(pattern)) {
    parent.append(document.createTextNode(text.slice(offset, match.index)));
    if (match[1]) {
      parent.append(element("span", "inline-pill " + (match[1] === "工单" ? "inline-ticket" : "inline-source"), match[0]));
    } else if (match[3]) {
      parent.append(element("code", "", match[3]));
    } else {
      parent.append(element("strong", "", match[4]));
    }
    offset = match.index + match[0].length;
  }
  parent.append(document.createTextNode(text.slice(offset)));
}

const fencePattern = /^ {0,3}(\x60{3,}|~{3,})(.*)$/;
const listPattern = /^\s*([-+*]|\d+[.)])\s+(.+)$/;
const headingPattern = /^ {0,3}#{1,6}\s+(.+)$/;
const tableDivider = /^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$/;
const hasHeader = (lines, i) => lines[i].includes("|") && tableDivider.test(lines[i + 1] || "");
const isPipeRow = (line) => /^\s*\|.+\|\s*$/.test(line);

function tableRow(line, tag) {
  const row = element("tr");
  const cells = line.trim().replace(/^\||\|$/g, "").replace(/\\\|/g, "\u0000").split("|");
  for (const cell of cells) {
    const node = element(tag);
    if (tag === "th") node.scope = "col";
    appendInline(node, cell.replace(/\u0000/g, "|").trim());
    row.append(node);
  }
  return row;
}

function renderMarkdown(text) {
  const content = element("div", "markdown");
  const lines = text.replace(/\r\n?/g, "\n").split("\n");
  for (let i = 0; i < lines.length;) {
    const line = lines[i];
    const fence = fencePattern.exec(line);
    const listItem = listPattern.exec(line);
    const heading = headingPattern.exec(line);
    if (!line.trim()) {
      i += 1;
    } else if (fence) {
      const code = [];
      i += 1;
      while (i < lines.length) {
        const close = fencePattern.exec(lines[i]);
        if (close && close[1].startsWith(fence[1]) && !close[2].trim()) break;
        code.push(lines[i++]);
      }
      if (i < lines.length) i += 1;
      const pre = element("pre");
      pre.append(element("code", "", code.join("\n")));
      content.append(pre);
    } else if (hasHeader(lines, i) || isPipeRow(line)) {
      const wrapper = element("div", "markdown-table");
      const table = element("table");
      const header = hasHeader(lines, i);
      if (header) {
        const head = element("thead");
        head.append(tableRow(line, "th"));
        table.append(head);
        i += 2;
      }
      const body = element("tbody");
      while (i < lines.length && (isPipeRow(lines[i]) || (header && lines[i].includes("|")))) {
        body.append(tableRow(lines[i++], "td"));
      }
      table.append(body);
      wrapper.append(table);
      content.append(wrapper);
    } else if (listItem) {
      const ordered = /^\d/.test(listItem[1]);
      const list = element(ordered ? "ol" : "ul");
      if (ordered) list.start = parseInt(listItem[1], 10);
      while (i < lines.length) {
        const item = listPattern.exec(lines[i]);
        if (!item || /^\d/.test(item[1]) !== ordered) break;
        const li = element("li");
        appendInline(li, item[2]);
        list.append(li);
        i += 1;
      }
      content.append(list);
    } else if (heading) {
      const title = element("h3");
      appendInline(title, heading[1]);
      content.append(title);
      i += 1;
    } else {
      const paragraph = [line];
      i += 1;
      while (i < lines.length && lines[i].trim() && !fencePattern.test(lines[i])
          && !listPattern.test(lines[i]) && !headingPattern.test(lines[i])
          && !hasHeader(lines, i) && !isPipeRow(lines[i])) {
        paragraph.push(lines[i++]);
      }
      const node = element("p");
      appendInline(node, paragraph.join("\n"));
      content.append(node);
    }
  }
  return content;
}

function renderTool(call) {
  const card = element("div", "evidence-card");
  const top = element("div", "evidence-card-top");
  top.append(element("code", "", call.tool_name), element("span", "status-badge good", "READ-ONLY"));
  const meta = element("div", "evidence-meta");
  meta.append(
    element("span", "mono", "row_count " + formatCount(call.row_count)),
    element("span", "mono", formatTime(call.latency_ms)),
  );
  if (call.status === "error") meta.append(element("span", "status-badge bad", "调用失败"));
  card.append(top, element("pre", "tool-args", JSON.stringify(call.arguments, null, 2)), meta);
  return card;
}

function renderCitation(citation, maxScore) {
  const card = element("div", "evidence-card");
  const meta = element("div", "evidence-meta");
  const score = "RRF " + citation.rrf_score.toFixed(4);
  meta.append(
    element("span", "mono", "L" + citation.line_start + "–L" + citation.line_end),
    element("span", "mono", score),
  );
  card.append(
    element("code", "citation-source", citation.source),
    element("p", "citation-heading", citation.heading_path || "文件开头"),
    meta,
    meter(citation.rrf_score, maxScore, citation.source + " " + score, "rag_only"),
  );
  return card;
}

let selectedReply = null;
function selectReply(card, result) {
  if (selectedReply) {
    selectedReply.classList.remove("selected");
    selectedReply.removeAttribute("aria-current");
  }
  selectedReply = card;
  card.classList.add("selected");
  card.setAttribute("aria-current", "true");
  byId("inspector-route").replaceChildren(badge(result.route));

  const info = routes.get(result.route);
  const steps = element("ol", "steps" + (info ? " " + result.route : ""));
  for (const [index, title] of (info ? info[1] : ["Query"]).entries()) {
    const step = element("li");
    step.append(element("span", "number", String(index + 1).padStart(2, "0")), document.createTextNode(title));
    steps.append(step);
  }
  byId("pipeline").replaceChildren(steps);

  byId("tool-count").textContent = formatCount(result.tool_calls.length);
  byId("tools").replaceChildren(...(result.tool_calls.length
    ? result.tool_calls.map(renderTool)
    : [note("本次路由未触发外部工具（最小权限原则）。")]));

  byId("citation-count").textContent = formatCount(result.citations.length);
  const maxScore = Math.max(0, ...result.citations.map((citation) => citation.rrf_score));
  byId("citations").replaceChildren(...(result.citations.length
    ? result.citations.map((citation) => renderCitation(citation, maxScore))
    : [note(result.refused ? "证据未达到回答条件。" : "本次回答来自工单资料。")]));
  document.querySelector(".inspector-scroll").scrollTop = 0;
}

function addReply(result) {
  const route = routes.has(result.route) ? result.route : "";
  const card = element("article", "reply " + route);
  card.tabIndex = 0;
  card.setAttribute("aria-label", "查看此回复的执行证据");
  const header = element("div", "reply-header");
  header.append(badge(result.route), element("span", "mono small-number", formatTime(result.latency_ms)));
  if (result.trace_id) header.append(traceCopy(result.trace_id));
  card.append(header, renderMarkdown(result.answer));
  card.addEventListener("click", () => selectReply(card, result));
  card.addEventListener("keydown", (event) => {
    if (event.target === card && (event.key === "Enter" || event.key === " ")) {
      event.preventDefault();
      selectReply(card, result);
    }
  });
  byId("messages").append(card);
  selectReply(card, result);
}

const scenarios = [...document.querySelectorAll(".scenario")];
const query = byId("query");
const send = byId("send");
function scrollConversation() {
  const viewport = byId("conversation-scroll");
  viewport.scrollTop = viewport.scrollHeight;
}

async function ask(value) {
  const question = value.trim();
  if (!question || send.disabled) return;
  loading(send, true, "发送中");
  for (const scenario of scenarios) scenario.disabled = true;
  status(byId("ask-status"), "正在处理问题…");
  byId("welcome").hidden = true;
  byId("messages").append(element("p", "user-message", question));
  query.value = "";
  scrollConversation();
  try {
    addReply(await request("/api/ask", { query: question, top_k: null, stream: false }));
    status(byId("ask-status"), "已完成");
  } catch (error) {
    byId("messages").append(element("p", "message-error", error.message));
    status(byId("ask-status"), "请求失败", true);
  } finally {
    loading(send, false, "发送");
    for (const scenario of scenarios) scenario.disabled = false;
    scrollConversation();
  }
}

byId("ask-form").addEventListener("submit", (event) => {
  event.preventDefault();
  ask(query.value);
});
query.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    ask(query.value);
  }
});
for (const scenario of scenarios) {
  scenario.addEventListener("click", () => ask(scenario.dataset.query));
}

function kpi(title, value, detail, wide = false) {
  const card = element("section", "panel kpi-card" + (wide ? " wide" : ""));
  card.append(element("h2", "", title), element("p", "metric-value", value));
  if (detail) card.append(element("p", "metric-detail", detail));
  return card;
}

function evalKpis(summary) {
  byId("eval-kpis").replaceChildren(
    kpi("总通过率", formatRate(summary?.pass_rate), summary && summary.passed + " / " + summary.total + " 条用例"),
    kpi("路由准确率", formatRate(summary?.route_accuracy)),
    kpi("手册 / 工单召回率", formatRate(summary?.citation_recall) + " / " + formatRate(summary?.incident_recall)),
    kpi("P50 / P95 端到端耗时", formatTime(summary?.p50_latency_ms) + " / " + formatTime(summary?.p95_latency_ms)),
  );
}

let latestEval = null;
function drawCaseRows() {
  if (!latestEval) return;
  const filter = byId("case-filter").value;
  const results = latestEval.results.filter((row) => !filter || row.category === filter);
  const rows = results.map((entry) => {
    const row = element("tr");
    const label = element("th", "mono", entry.case_id);
    label.scope = "row";
    const mark = element("td");
    mark.append(element("span", "status-badge " + (entry.passed ? "good" : "bad"), entry.passed ? "PASS" : "FAIL"));
    const route = element("td");
    const pair = element("div", "route-pair");
    pair.append(badge(entry.expected_route, true), document.createTextNode("→"), badge(entry.actual_route, true));
    route.append(pair);
    const evidence = element("td", "case-evidence");
    const matches = [...entry.actual_sources, ...entry.actual_incidents, ...entry.actual_tools];
    for (const match of matches) evidence.append(element("span", "mono", match));
    for (const failure of entry.failed_checks) evidence.append(element("span", "case-error", failure));
    if (!matches.length && !entry.failed_checks.length) evidence.textContent = "—";
    const trace = element("td");
    trace.append(entry.trace_id ? traceCopy(entry.trace_id) : document.createTextNode("—"));
    row.append(label, mark, route, evidence, element("td", "mono", formatTime(entry.latency_ms)), trace);
    return row;
  });
  if (!rows.length) {
    const row = element("tr");
    const empty = element("td", "empty-cell", "此类别无用例。");
    empty.colSpan = 6;
    row.append(empty);
    rows.push(row);
  }
  byId("case-rows").replaceChildren(...rows);
}

function renderEval(summary) {
  latestEval = summary;
  evalKpis(summary);
  const groups = [...routes].map(([category, [label]]) => {
    const cases = summary.results.filter((item) => item.category === category);
    return element("span", "route-badge " + category, label + " " + cases.filter((item) => item.passed).length + "/" + cases.length);
  });
  byId("eval-distribution").replaceChildren(...groups);
  drawCaseRows();
}

byId("case-filter").addEventListener("change", drawCaseRows);
byId("run-eval").addEventListener("click", async () => {
  const button = byId("run-eval");
  loading(button, true, "评测中");
  status(byId("eval-status"), "正在运行黄金用例…");
  try {
    const summary = await request("/api/eval", {});
    renderEval(summary);
    status(byId("eval-status"), "评测完成，" + summary.passed + " / " + summary.total + " 条通过。");
  } catch (error) {
    status(byId("eval-status"), error.message, true);
  } finally {
    loading(button, false, "运行 24 条黄金评测");
  }
});

function renderChart(target, counts, colors) {
  const entries = Object.entries(counts).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
  const max = Math.max(0, ...entries.map(([, count]) => count));
  const bars = entries.map(([name, count]) => {
    const row = element("div");
    const label = element("p", "chart-label");
    label.append(element("span", "mono", name), element("span", "mono", formatCount(count)));
    row.append(label, meter(count, max, name + " " + count, colors.get(name) || "mcp_only"));
    return row;
  });
  target.replaceChildren(...(bars.length ? bars : [note("当前日志中没有记录。")]));
}

function streamKpi(title, count, p50, p95, emptyLabel) {
  return kpi(title, count ? formatTime(p50) + " / " + formatTime(p95) : "—",
    count ? formatCount(count) + " 个真实流式样本" : emptyLabel);
}

function renderTrace(summary) {
  byId("trace-kpis").replaceChildren(
    kpi("有效记录", formatCount(summary.total_records), "跳过 " + formatCount(summary.invalid_records) + " 条无效记录"),
    kpi("成功率", formatRate(summary.success_rate), formatCount(summary.success_count) + " 成功 / " + formatCount(summary.error_count) + " 错误"),
    kpi("Failover 切换率", formatRate(summary.fallback_rate), formatCount(summary.fallback_count) + " 条切换记录"),
    kpi("拒答率", formatRate(summary.refusal_rate), formatCount(summary.refusal_count) + " 条拒答记录"),
    kpi("Prompt / Completion Tokens", formatCount(summary.total_prompt_tokens) + " / " + formatCount(summary.total_completion_tokens), "", true),
    streamKpi("真实流式 TTFT · P50 / P95", summary.ttft_samples, summary.p50_ttft_ms, summary.p95_ttft_ms, "暂无真实流式样本"),
    streamKpi("近似 TPOT · P50 / P95", summary.tpot_samples, summary.p50_tpot_ms, summary.p95_tpot_ms, "暂无可计算的样本"),
  );
  renderChart(byId("role-chart"), summary.by_provider_role, roleColors);
  renderChart(byId("tool-chart"), summary.mcp_tool_counts, new Map());
}

async function refreshTrace() {
  const button = byId("refresh-trace");
  if (button.disabled) return;
  loading(button, true, "刷新中");
  status(byId("trace-status"), "正在汇总日志…");
  try {
    renderTrace(await request("/api/report"));
    status(byId("trace-status"), "已更新 · " + new Date().toLocaleTimeString("zh-CN"));
  } catch (error) {
    status(byId("trace-status"), error.message, true);
  } finally {
    loading(button, false, "刷新报表");
  }
}

byId("refresh-trace").addEventListener("click", refreshTrace);
const tabs = [...document.querySelectorAll("[role=tab]")];
function activateTab(tab) {
  for (const entry of tabs) {
    const active = entry === tab;
    entry.setAttribute("aria-selected", String(active));
    entry.tabIndex = active ? 0 : -1;
    byId(entry.getAttribute("aria-controls")).hidden = !active;
  }
  if (tab.id === "tab-trace") refreshTrace();
}
for (const [index, tab] of tabs.entries()) {
  tab.addEventListener("click", () => activateTab(tab));
  tab.addEventListener("keydown", (event) => {
    const next = {
      ArrowRight: (index + 1) % tabs.length,
      ArrowLeft: (index + tabs.length - 1) % tabs.length,
      Home: 0,
      End: tabs.length - 1,
    }[event.key];
    if (next === undefined) return;
    event.preventDefault();
    tabs[next].focus();
    activateTab(tabs[next]);
  });
}

evalKpis(null);
request("/api/health").then((health) => {
  const mode = byId("mode");
  mode.textContent = health.mock_mode ? "OFFLINE MOCK" : "LIVE LLM";
  mode.classList.add(health.mock_mode ? "mock" : "live");
  mode.title = health.model;
  byId("index-status").textContent = formatCount(health.doc_chunks) + " 个文档片段 · "
    + formatCount(health.services.length) + " 项服务";
}).catch(() => {
  byId("mode").textContent = "连接失败";
  byId("mode").classList.add("error");
});
