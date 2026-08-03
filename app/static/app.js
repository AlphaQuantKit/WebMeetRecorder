"use strict";

const byId = (id) => document.getElementById(id);
const statusClasses = [
  "status-idle",
  "status-starting",
  "status-waiting",
  "status-recording",
  "status-stopping",
  "status-completed",
  "status-error"
];
const statusLabels = {
  idle: "空闲",
  starting: "正在启动",
  waiting: "等待音频",
  recording: "录制中",
  stopping: "正在停止",
  completed: "已完成",
  error: "出现错误"
};
const statusTitles = {
  idle: "等待新任务",
  starting: "正在启动浏览器",
  waiting: "已进入会议",
  recording: "正在捕获会议",
  stopping: "正在安全结束录像",
  completed: "录制任务已结束",
  error: "任务未能完成"
};

let currentSessionActive = false;
let captureInProgress = false;
let liveScreenshotObjectUrl = null;
let authTransportSecure = false;
let statusRefreshing = false;
let filesRefreshing = false;
let schedulesRefreshing = false;
let formSubmitting = false;

async function api(path, options = {}) {
  const headers = new Headers(options.headers || {});
  if (options.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }

  const response = await fetch(path, {...options, headers});
  let data = {};
  try {
    data = await response.json();
  } catch (_error) {
    if (!response.ok) {
      throw new Error(`请求失败（HTTP ${response.status}）`);
    }
  }

  if (!response.ok) {
    throw new Error(data.error || `请求失败（HTTP ${response.status}）`);
  }
  return data;
}

function showToast(message, type = "info") {
  const toast = document.createElement("div");
  toast.className = `toast ${type}`;
  toast.textContent = message;
  byId("toastRegion").appendChild(toast);
  window.setTimeout(() => toast.remove(), 4200);
}

function formatDate(value) {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString();
}

function fileName(path) {
  return String(path || "").split(/[\\/]/).pop() || "未命名录像";
}

function toLocalInputValue(date) {
  const shifted = new Date(date.getTime() - date.getTimezoneOffset() * 60000);
  return shifted.toISOString().slice(0, 16);
}

function updateSubmitButton() {
  const scheduling = byId("scheduleEnabled").checked;
  const button = byId("startButton");
  button.disabled = formSubmitting || (currentSessionActive && !scheduling);
  if (!formSubmitting) {
    button.innerHTML = scheduling
      ? "<span aria-hidden=\"true\">◷</span> 添加定时任务"
      : "<span aria-hidden=\"true\">●</span> 开始录制";
  }
}

function updateSchedulePreview() {
  const value = byId("scheduleStartAt").value;
  const amount = Number(byId("scheduleAdvance").value || 0);
  const unit = Number(byId("scheduleAdvanceUnit").value || 1);
  if (!value) {
    byId("schedulePreview").textContent = "请选择会议时间。";
    return;
  }
  const start = new Date(value);
  const join = new Date(start.getTime() - amount * unit * 60000);
  byId("schedulePreview").textContent =
    `计划于 ${join.toLocaleString()} 自动入会；会议时间 ${start.toLocaleString()}。`;
}

function toggleScheduleFields() {
  const enabled = byId("scheduleEnabled").checked;
  byId("scheduleFields").hidden = !enabled;
  byId("scheduleStartAt").required = enabled;
  byId("scheduleStartAt").min = toLocalInputValue(new Date());
  if (enabled && !byId("scheduleStartAt").value) {
    const defaultTime = new Date(Date.now() + 60 * 60000);
    byId("scheduleStartAt").value = toLocalInputValue(defaultTime);
  }
  updateSchedulePreview();
  updateSubmitButton();
}

function setStatusClass(element, status) {
  statusClasses.forEach((name) => element.classList.remove(name));
  element.classList.add(`status-${statusLabels[status] ? status : "idle"}`);
}

function setBadge(element, text, kind = "neutral") {
  element.className = `badge badge-${kind}`;
  element.textContent = text;
}

function showStatus(data) {
  const status = statusLabels[data.status] ? data.status : "idle";
  currentSessionActive = Boolean(data.active);

  setStatusClass(byId("statusCard"), status);
  setStatusClass(byId("headerStatus"), status);
  byId("headerStatusText").textContent = statusLabels[status];
  byId("statusTitle").textContent = statusTitles[status];
  byId("statusMessage").textContent = data.message || "—";

  const badgeKind = status === "error"
    ? "danger"
    : (["recording", "completed"].includes(status) ? "success" :
      (["starting", "waiting", "stopping"].includes(status) ? "warning" : "neutral"));
  setBadge(byId("statusBadge"), statusLabels[status], badgeKind);

  byId("metricDuration").textContent = data.duration || "0m00s";
  byId("metricSize").textContent = data.size || "—";
  byId("metricFormat").textContent = data.format ? String(data.format).toUpperCase() : "—";
  byId("detailName").textContent = data.name || "—";
  byId("detailStarted").textContent = formatDate(data.started_at);
  byId("detailUrl").textContent = data.url || "—";
  byId("detailOutput").textContent = data.output || "—";
  byId("rawStatus").textContent = JSON.stringify(data, null, 2);

  byId("liveScreenshotButton").disabled = !currentSessionActive || captureInProgress;
  byId("stopButton").disabled = !currentSessionActive;
  updateSubmitButton();

  const download = byId("currentDownload");
  if (data.output) {
    download.href = `/api/download?path=${encodeURIComponent(data.output)}`;
    download.hidden = false;
  } else {
    download.hidden = true;
    download.removeAttribute("href");
  }

  const failureTarget = byId("failureScreenshot");
  failureTarget.replaceChildren();
  if (data.failure_screenshot) {
    const link = document.createElement("a");
    link.target = "_blank";
    link.rel = "noopener";
    link.href = `/api/download?path=${encodeURIComponent(data.failure_screenshot)}`;
    link.textContent = "查看失败现场截图 →";
    failureTarget.appendChild(link);
  }
}

async function refreshStatus(silent = false) {
  if (statusRefreshing) return;
  statusRefreshing = true;
  try {
    showStatus(await api("/api/status", {cache: "no-store"}));
  } catch (error) {
    setStatusClass(byId("headerStatus"), "error");
    byId("headerStatusText").textContent = "连接失败";
    if (!silent) showToast(error.message, "error");
  } finally {
    statusRefreshing = false;
  }
}

async function captureLiveScreenshot() {
  captureInProgress = true;
  byId("liveScreenshotButton").disabled = true;
  byId("liveScreenshotMeta").textContent = "正在获取服务器画面…";

  try {
    const response = await fetch(`/api/screenshot?ts=${Date.now()}`, {cache: "no-store"});
    if (!response.ok) {
      let message = "实时截屏失败";
      try {
        const payload = await response.json();
        message = payload.error || message;
      } catch (_error) {
        // Keep the generic message for non-JSON failures.
      }
      throw new Error(message);
    }

    const blob = await response.blob();
    if (liveScreenshotObjectUrl) URL.revokeObjectURL(liveScreenshotObjectUrl);
    liveScreenshotObjectUrl = URL.createObjectURL(blob);
    byId("liveScreenshotImage").src = liveScreenshotObjectUrl;
    byId("livePreview").hidden = false;
    byId("liveScreenshotMeta").textContent = `截屏时间：${new Date().toLocaleString()}`;
  } catch (error) {
    byId("liveScreenshotMeta").textContent = error.message;
    showToast(error.message, "error");
  } finally {
    captureInProgress = false;
    byId("liveScreenshotButton").disabled = !currentSessionActive;
  }
}

function renderAuthStatus(data) {
  authTransportSecure = Boolean(data.secure_transport);
  const warning = byId("authTransportWarning");
  warning.hidden = authTransportSecure;
  warning.textContent = authTransportSecure
    ? ""
    : "当前连接不是 HTTPS，登录态上传和删除已禁用。";

  byId("authFile").disabled = !authTransportSecure;
  byId("authUpload").disabled = !authTransportSecure;
  byId("authDelete").disabled = !authTransportSecure || !data.configured;

  const target = byId("authStatus");
  target.replaceChildren();
  const icon = document.createElement("span");
  icon.className = "auth-icon";
  icon.setAttribute("aria-hidden", "true");
  const copy = document.createElement("div");
  const title = document.createElement("strong");
  const detail = document.createElement("p");

  if (!data.configured) {
    icon.textContent = "◇";
    title.textContent = "未配置登录态";
    detail.textContent = "公开会议仍可匿名加入。";
    setBadge(byId("authBadge"), "未配置", "neutral");
  } else if (!data.valid) {
    icon.textContent = "!";
    title.textContent = "登录态已失效";
    detail.textContent = "请从本地浏览器重新导出并上传。";
    setBadge(byId("authBadge"), "需更新", "danger");
  } else {
    icon.textContent = "✓";
    title.textContent = `${data.cookie_count} 个有效 Cookie`;
    const domains = Array.isArray(data.domains) ? data.domains.join("、") : "Zoom";
    detail.textContent = `${domains} · 更新于 ${formatDate(data.updated_at)}`;
    setBadge(byId("authBadge"), "已登录", "success");
  }

  copy.append(title, detail);
  target.append(icon, copy);
}

async function refreshAuthStatus(silent = false) {
  try {
    renderAuthStatus(await api("/api/auth/status", {cache: "no-store"}));
  } catch (error) {
    setBadge(byId("authBadge"), "读取失败", "danger");
    if (!silent) showToast(error.message, "error");
  }
}

async function uploadZoomCookies() {
  if (!authTransportSecure) {
    showToast("Cookie 上传仅允许通过 HTTPS 使用", "error");
    return;
  }

  const input = byId("authFile");
  const file = input.files[0];
  if (!file) {
    showToast("请先选择 Cookie Editor 导出的 JSON 文件", "error");
    return;
  }
  if (file.size > 512 * 1024) {
    showToast("Cookie 文件不能超过 512 KiB", "error");
    return;
  }

  const button = byId("authUpload");
  button.disabled = true;
  button.textContent = "正在上传…";
  try {
    const payload = JSON.parse(await file.text());
    const result = await api("/api/auth/cookies", {
      method: "POST",
      body: JSON.stringify(payload)
    });
    input.value = "";
    renderAuthStatus(result);
    showToast("Zoom 登录态已安全保存");
  } catch (error) {
    showToast(error.message, "error");
  } finally {
    button.textContent = "上传或替换";
    button.disabled = !authTransportSecure;
  }
}

async function deleteZoomCookies() {
  if (!authTransportSecure) {
    showToast("登录态管理仅允许通过 HTTPS 使用", "error");
    return;
  }
  if (!window.confirm("确定删除服务器上的 Zoom 登录态？")) return;

  try {
    const result = await api("/api/auth/cookies", {method: "DELETE"});
    renderAuthStatus(result);
    showToast("服务器登录态已删除");
  } catch (error) {
    showToast(error.message, "error");
  }
}

async function startRecording(event) {
  event.preventDefault();
  const button = byId("startButton");
  const scheduling = byId("scheduleEnabled").checked;
  formSubmitting = true;
  updateSubmitButton();
  button.innerHTML = scheduling
    ? "<span aria-hidden=\"true\">◌</span> 正在保存计划…"
    : "<span aria-hidden=\"true\">◌</span> 正在创建任务…";

  try {
    const payload = {
      url: byId("url").value.trim(),
      password: byId("password").value,
      name: byId("name").value.trim(),
      guest_name: byId("guest").value.trim(),
      debug: byId("debug").checked,
      auto_stop_on_end: byId("autoStopOnEnd").checked,
      format: byId("recordingFormat").value
    };

    if (scheduling) {
      const start = new Date(byId("scheduleStartAt").value);
      if (Number.isNaN(start.getTime())) throw new Error("请选择有效的会议时间");
      const advanceAmount = Number(byId("scheduleAdvance").value || 0);
      const advanceUnit = Number(byId("scheduleAdvanceUnit").value || 1);
      payload.start_at = start.toISOString();
      payload.advance_minutes = Math.round(advanceAmount * advanceUnit);
      await api("/api/schedules", {
        method: "POST",
        body: JSON.stringify(payload)
      });
      showToast("定时任务已保存，服务器会在提前入会时间自动执行");
      await refreshSchedules(true);
      byId("scheduleEnabled").checked = false;
      toggleScheduleFields();
      return;
    }

    const data = await api("/api/start", {
      method: "POST",
      body: JSON.stringify(payload)
    });
    showStatus(data);
    showToast("录制任务已创建");
  } catch (error) {
    showToast(error.message, "error");
  } finally {
    formSubmitting = false;
    updateSubmitButton();
  }
}

async function stopRecording() {
  const button = byId("stopButton");
  button.disabled = true;
  try {
    const data = await api("/api/stop", {method: "POST", body: "{}"});
    showStatus(data);
    showToast("正在安全结束录像");
  } catch (error) {
    showToast(error.message, "error");
    button.disabled = !currentSessionActive;
  }
}

function renderRecordings(items) {
  const target = byId("files");
  target.replaceChildren();
  byId("recordingCount").textContent = String(items.length);

  if (!items.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = "暂无录像文件";
    target.appendChild(empty);
    return;
  }

  items.forEach((item) => {
    const row = document.createElement("article");
    row.className = "recording-item";

    const mark = document.createElement("span");
    mark.className = "file-mark";
    mark.textContent = String(item.format || fileName(item.path).split(".").pop() || "FILE").toUpperCase();

    const copy = document.createElement("div");
    copy.className = "file-copy";
    const title = document.createElement("strong");
    title.title = item.path;
    title.textContent = fileName(item.path);
    const meta = document.createElement("span");
    meta.textContent = `${item.size || "—"} · ${formatDate(item.modified_at)}`;
    copy.append(title, meta);

    const link = document.createElement("a");
    link.className = "download-link";
    link.href = `/api/download?path=${encodeURIComponent(item.path)}`;
    link.textContent = "下载";

    row.append(mark, copy, link);
    target.appendChild(row);
  });
}

const scheduleStatusLabels = {
  scheduled: "等待执行",
  running: "正在录制",
  completed: "已完成",
  error: "执行失败"
};

function renderSchedules(items) {
  const target = byId("schedules");
  target.replaceChildren();
  byId("scheduleCount").textContent = String(items.length);

  if (!items.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = "暂无定时任务";
    target.appendChild(empty);
    return;
  }

  items.forEach((item) => {
    const row = document.createElement("article");
    row.className = "schedule-item";

    const main = document.createElement("div");
    main.className = "schedule-main";
    const title = document.createElement("strong");
    title.textContent = item.name || "自动命名录制";
    const message = document.createElement("p");
    message.textContent = `${item.message || ""} · ${item.url || ""}`;
    main.append(title, message);

    const time = document.createElement("div");
    time.className = "schedule-time";
    const join = document.createElement("strong");
    join.textContent = `入会 ${formatDate(item.join_at)}`;
    const start = document.createElement("span");
    start.textContent = `会议 ${formatDate(item.start_at)} · 提前 ${item.advance_minutes || 0} 分钟 · ${item.auto_stop_on_end !== false ? "自动结束" : "手动停止"}`;
    time.append(join, start);

    const actions = document.createElement("div");
    actions.className = "schedule-actions";
    const kind = item.status === "error"
      ? "danger"
      : (item.status === "completed" ? "success" :
        (item.status === "running" ? "warning" : "neutral"));
    const badge = document.createElement("span");
    setBadge(badge, scheduleStatusLabels[item.status] || item.status || "未知", kind);
    const remove = document.createElement("button");
    remove.className = "schedule-delete";
    remove.type = "button";
    remove.textContent = "删除";
    remove.disabled = item.status === "running";
    remove.addEventListener("click", () => deleteSchedule(item.id));
    actions.append(badge, remove);

    row.append(main, time, actions);
    target.appendChild(row);
  });
}

async function refreshSchedules(silent = false) {
  if (schedulesRefreshing) return;
  schedulesRefreshing = true;
  byId("refreshSchedulesButton").disabled = true;
  try {
    const data = await api("/api/schedules", {cache: "no-store"});
    renderSchedules(Array.isArray(data.items) ? data.items : []);
  } catch (error) {
    if (!silent) showToast(error.message, "error");
  } finally {
    schedulesRefreshing = false;
    byId("refreshSchedulesButton").disabled = false;
  }
}

async function deleteSchedule(scheduleId) {
  if (!window.confirm("确定删除这个定时任务？")) return;
  try {
    await api(`/api/schedules?id=${encodeURIComponent(scheduleId)}`, {method: "DELETE"});
    showToast("定时任务已删除");
    await refreshSchedules(true);
  } catch (error) {
    showToast(error.message, "error");
  }
}

async function refreshRecordings(silent = false) {
  if (filesRefreshing) return;
  filesRefreshing = true;
  byId("refreshFilesButton").disabled = true;
  try {
    const data = await api("/api/recordings", {cache: "no-store"});
    renderRecordings(Array.isArray(data.items) ? data.items : []);
  } catch (error) {
    if (!silent) showToast(error.message, "error");
  } finally {
    filesRefreshing = false;
    byId("refreshFilesButton").disabled = false;
  }
}

byId("recordingForm").addEventListener("submit", startRecording);
byId("stopButton").addEventListener("click", stopRecording);
byId("liveScreenshotButton").addEventListener("click", captureLiveScreenshot);
byId("authUpload").addEventListener("click", uploadZoomCookies);
byId("authDelete").addEventListener("click", deleteZoomCookies);
byId("refreshFilesButton").addEventListener("click", () => refreshRecordings(false));
byId("refreshSchedulesButton").addEventListener("click", () => refreshSchedules(false));
byId("scheduleEnabled").addEventListener("change", toggleScheduleFields);
byId("scheduleStartAt").addEventListener("input", updateSchedulePreview);
byId("scheduleAdvance").addEventListener("input", updateSchedulePreview);
byId("scheduleAdvanceUnit").addEventListener("change", () => {
  byId("scheduleAdvance").max = byId("scheduleAdvanceUnit").value === "60"
    ? "168"
    : "10080";
  updateSchedulePreview();
});
window.addEventListener("beforeunload", () => {
  if (liveScreenshotObjectUrl) URL.revokeObjectURL(liveScreenshotObjectUrl);
});
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) {
    refreshStatus(true);
    refreshRecordings(true);
    refreshSchedules(true);
  }
});

Promise.allSettled([
  refreshStatus(false),
  refreshAuthStatus(false),
  refreshRecordings(false),
  refreshSchedules(false)
]);
toggleScheduleFields();
window.setInterval(() => refreshStatus(true), 3000);
window.setInterval(() => refreshRecordings(true), 15000);
window.setInterval(() => refreshSchedules(true), 15000);
window.setInterval(() => refreshAuthStatus(true), 60000);
