"use strict";

const el = id => document.getElementById(id);
const kind = () => el("settings").elements.kind.value;
const active = new Set(["RUNNING", "VERIFIED", "PARTIAL"]);
const states = {
  RUNNING: ["运行中", "busy"],
  VERIFIED: ["验收通过", "good"],
  PARTIAL: ["验证不完整", "warn"],
  BLOCKED: ["需要处理", "warn"],
  FAILED: ["启动失败", "bad"],
  CANCELLED: ["已取消", "idle"],
  STOPPED: ["已停止", "idle"],
  EXITED: ["进程已退出", "bad"]
};
const checks = [
  ["K1", "目标进程", "核对启动记录，确认进程属于本次任务。"],
  ["K2", "端口归属", "识别真正监听服务端口的进程。"],
  ["K3", "接口响应", "核对本机服务返回的状态和内容。"],
  ["K4", "持续可用", "重复探测，排除启动后立即退出的情况。"]
].map(([id, name, detail]) => ({id, name, detail, status: "PENDING"}));
const results = {PASS:"通过", FAIL:"失败", UNKNOWN:"待核实", PENDING:"待检查"};
let current = null;
let connected = false;
let submitting = false;
let polling = false;
let revision = 0;

function text(id, value) {
  const node = el(id);
  const next = String(value ?? "—");
  if (node.textContent !== next) node.textContent = next;
}

function element(tag, value, className) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (value != null) node.textContent = String(value);
  return node;
}

function notify(id, message) {
  text(id, message);
  el(id).hidden = !message;
}

function controls() {
  const project = kind() === "project";
  const run = current?.run;
  const running = active.has(run?.state);
  const busy = submitting || !connected;
  el("inputs").disabled = busy || running;
  el("demoInfo").hidden = project;
  el("projectInfo").hidden = !project;
  el("missing").hidden = !!current?.project;
  el("authorized").hidden = !current?.project;
  text("projectName", current?.project || "");
  el("start").hidden = running;
  el("start").disabled = busy || running || (project && (!current?.project || !el("trust").checked));
  text("actionName", project ? "构建并启动" : "运行演示");
  el("stop").hidden = !running;
  const stopping = run?.stage === "正在停止";
  el("stop").disabled = busy || !running || stopping;
  text("stop", stopping ? "正在停止…" : run?.state === "RUNNING" ? "取消本次启动" : "停止本次服务");
  el("download").disabled = !run;
}

function renderChecks(items) {
  const passed = items.filter(item => item.status === "PASS").length;
  text("score", items === checks ? "等待检查" : passed + " / " + items.length + " 项通过");
  el("checks").replaceChildren(...items.map(item => {
    const row = element("li");
    row.dataset.status = item.status;
    const copy = element("div");
    copy.append(element("strong", item.name), element("p", item.detail));
    row.append(element("span", item.id, "checkId"), copy,
      element("span", results[item.status] || "待核实", "verdict"));
    return row;
  }));
}

function renderEvents(events, fresh) {
  const list = el("events");
  const atEnd = list.scrollHeight - list.scrollTop - list.clientHeight < 24;
  el("empty").hidden = events.length > 0;
  list.hidden = events.length === 0;
  list.replaceChildren(...events.map(event => {
    const item = element("li");
    item.append(element("time", event.time), document.createTextNode(String(event.text)));
    return item;
  }));
  if (atEnd || fresh) list.scrollTop = list.scrollHeight;
}

function renderAddress(run) {
  const link = el("service");
  link.hidden = true;
  link.removeAttribute("href");
  if (!connected || run?.state !== "VERIFIED" || !run.url) return;
  try {
    const url = new URL(run.url);
    if (url.protocol !== "http:" || url.hostname !== "127.0.0.1" ||
        url.username || url.password || Number(url.port) !== run.port) return;
    link.href = url.href;
    text("service", url.href);
    link.hidden = false;
  } catch {
    // A malformed address should never become an actionable link.
  }
}

function renderRun(run, fresh) {
  const [label, tone] = states[run?.state] || ["未启动", "idle"];
  text("state", label);
  el("state").dataset.tone = tone;
  text("target", run ? (run.kind === "demo" ? "HTTP 进程演示" : current.project || "本地项目") : "");
  text("stage", run?.stage || "等待启动");
  text("message", run?.message || (run ? label : "选择运行方式，查看进程归属和接口探测结果。"));
  text("pid", run?.pid);
  text("boundPort", run?.port);
  text("samples", run?.samples);
  renderAddress(run);
  renderChecks(run?.checks?.length ? run.checks : checks);
  renderEvents(run?.events || [], fresh);
}

function update(data) {
  const previous = current;
  const fresh = data.run?.id !== previous?.run?.id;
  const changed = !connected || JSON.stringify(data.run) !== JSON.stringify(previous?.run);
  if (!previous || previous.token !== data.token || previous.project !== data.project) {
    el("trust").checked = false;
  }
  if (!previous || fresh) {
    el("settings").elements.kind.value = data.project && !active.has(data.run?.state)
      ? "project" : data.run?.kind || "demo";
  }
  if (fresh) {
    el("trust").checked = false;
    notify("actionError", "");
  }
  current = data;
  connected = true;
  text("linkState", "本机已连接");
  el("linkState").dataset.online = "true";
  text("model", data.model ? "本地模型建议已启用" : "本地规则模式");
  notify("offline", "");
  if (changed) renderRun(data.run, fresh);
  controls();
}

function disconnect(message) {
  connected = false;
  text("linkState", "连接中断");
  el("linkState").dataset.online = "false";
  notify("offline", message || "暂时无法连接本机助手，正在重试。已显示的记录可能过期，请勿重复启动。");
  text("state", "状态待核实");
  el("state").dataset.tone = "warn";
  renderAddress(null);
  controls();
}

async function fetchLocal(path, options = {}) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 10000);
  try {
    const response = await fetch("/api/startup" + path, {
      ...options, cache: "no-store", redirect: "error", mode: "same-origin", signal: controller.signal
    });
    return {ok: response.ok, data: await response.json()};
  } finally {
    clearTimeout(timeout);
  }
}

async function refresh() {
  if (submitting || polling) return;
  const snapshot = revision;
  polling = true;
  try {
    const {ok, data} = await fetchLocal("");
    // Ignore GET requests that started before the user's latest change.
    if (snapshot !== revision) return;
    if (!ok || !data.token) {
      disconnect(typeof data.detail === "string" ? data.detail : "");
      return;
    }
    update(data);
  } catch {
    if (snapshot === revision) disconnect();
  } finally {
    polling = false;
  }
}

async function submit(action, payload) {
  if (submitting || !connected || !current?.token) return;
  revision++;
  submitting = true;
  notify("actionError", "");
  controls();
  try {
    const {ok, data} = await fetchLocal("/" + action, {
      method:"POST",
      headers:{"Content-Type":"application/json", "X-TraceLoop-Token":current.token},
      body:JSON.stringify(payload)
    });
    if (!ok) {
      notify("actionError", typeof data.detail === "string" ? data.detail : "操作未完成，请核对设置。");
      return;
    }
    update(data);
    if (window.matchMedia("(max-width: 735px)").matches) {
      document.querySelector(".monitor").scrollIntoView({block:"nearest"});
    }
  } catch {
    disconnect();
  } finally {
    submitting = false;
    controls();
  }
}

el("settings").addEventListener("change", event => {
  if (event.target.name === "kind") el("trust").checked = false;
  notify("actionError", "");
  controls();
});
el("settings").addEventListener("submit", event => {
  event.preventDefault();
  if (el("start").disabled) return;
  submit("start", {
    kind:kind(), port:el("port").valueAsNumber, allow_alt:el("alternate").checked,
    trust:kind() === "project" && el("trust").checked
  });
});
el("stop").addEventListener("click", () => submit("stop", {}));
el("download").addEventListener("click", () => {
  // Only export the diagnostic record, never the local control token.
  const run = current?.run;
  if (!run) return;
  const blob = new Blob([JSON.stringify(run, null, 2)], {type:"application/json"});
  const link = document.createElement("a");
  link.href = URL.createObjectURL(blob);
  link.download = "TraceLoop-" + String(run.id).replace(/[^a-zA-Z0-9_-]/g, "_") + ".json";
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
});

let timer;
window.addEventListener("pagehide", () => {
  clearInterval(timer);
  revision++;
});
window.addEventListener("pageshow", () => {
  clearInterval(timer);
  refresh();
  timer = setInterval(refresh, 1000);
});
renderChecks(checks);
