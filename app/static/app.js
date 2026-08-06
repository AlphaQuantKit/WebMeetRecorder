"use strict";

const byId = (id) => document.getElementById(id);
const statusClasses = [
  "status-idle",
  "status-starting",
  "status-waiting",
  "status-recording",
  "status-attending",
  "status-stopping",
  "status-completed",
  "status-error"
];
const statusLabels = {
  idle: "空闲",
  starting: "正在启动",
  waiting: "等待音频",
  recording: "录制中",
  attending: "参会中",
  stopping: "正在停止",
  completed: "已完成",
  error: "出现错误"
};
const statusTitles = {
  idle: "等待新任务",
  starting: "正在启动浏览器",
  waiting: "已进入会议",
  recording: "正在捕获会议",
  attending: "已加入会议",
  stopping: "正在停止会议任务",
  completed: "会议任务已结束",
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
let editingScheduleId = null;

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

function selectedTaskMode() {
  return byId("taskModeAttend").checked ? "attend" : "record";
}

function updateSubmitButton() {
  const scheduling = byId("scheduleEnabled").checked;
  const attendingOnly = selectedTaskMode() === "attend";
  const button = byId("startButton");
  button.disabled = formSubmitting || (currentSessionActive && !scheduling);
  if (!formSubmitting) {
    if (editingScheduleId) {
      button.innerHTML = "<span aria-hidden=\"true\">✓</span> 保存定时任务修改";
    } else if (scheduling) {
      button.innerHTML = attendingOnly
        ? "<span aria-hidden=\"true\">◷</span> 添加定时参会"
        : "<span aria-hidden=\"true\">◷</span> 添加定时录制";
    } else {
      button.innerHTML = attendingOnly
        ? "<span aria-hidden=\"true\">◎</span> 仅加入会议"
        : "<span aria-hidden=\"true\">●</span> 开始参会并录制";
    }
  }
}

function finishScheduleEdit({resetForm = true} = {}) {
  editingScheduleId = null;
  byId("editScheduleBanner").hidden = true;
  byId("editScheduleTitle").textContent = "—";
  byId("scheduleEnabled").disabled = false;
  byId("clearPasswordField").hidden = true;
  byId("clearSchedulePassword").checked = false;
  byId("passwordHint").textContent = "链接含 pwd 时无需填写。";
  byId("password").value = "";
  byId("advancedOptions").open = false;

  if (resetForm) {
    byId("recordingForm").reset();
    byId("scheduleEnabled").checked = false;
    byId("taskModeRecord").checked = true;
    toggleScheduleFields();
    updateTaskModeUI();
  } else {
    updateSubmitButton();
  }
}

function beginScheduleEdit(item) {
  if (!item || item.status !== "scheduled") {
    showToast("只有等待执行的定时任务可以修改", "error");
    return;
  }

  editingScheduleId = item.id;
  byId("editScheduleBanner").hidden = false;
  byId("editScheduleTitle").textContent = item.name || "自动命名任务";
  byId("url").value = item.url || "";
  byId("name").value = item.name || "";
  byId("guest").value = item.guest_name || "";
  byId("password").value = "";
  byId("debug").checked = item.debug !== false;
  byId("autoStopOnEnd").checked = item.auto_stop_on_end !== false;
  byId("recordingFormat").value = item.format === "mp4" ? "mp4" : "mkv";
  byId("taskModeAttend").checked = item.mode === "attend";
  byId("taskModeRecord").checked = item.mode !== "attend";

  byId("scheduleEnabled").checked = true;
  byId("scheduleEnabled").disabled = true;
  byId("scheduleStartAt").value = toLocalInputValue(new Date(item.start_at));
  const advanceMinutes = Number(item.advance_minutes || 0);
  const useHours = advanceMinutes > 0 && advanceMinutes % 60 === 0;
  byId("scheduleAdvanceUnit").value = useHours ? "60" : "1";
  byId("scheduleAdvance").max = useHours ? "168" : "10080";
  byId("scheduleAdvance").value = String(
    useHours ? advanceMinutes / 60 : advanceMinutes
  );

  const hasPassword = Boolean(item.has_password);
  byId("clearPasswordField").hidden = !hasPassword;
  byId("clearSchedulePassword").checked = false;
  byId("passwordHint").textContent = hasPassword
    ? "服务器已保存单独会议密码；留空会保留，输入新值会替换。"
    : "当前任务没有保存单独会议密码，可输入新密码。";
  byId("advancedOptions").open = true;

  toggleScheduleFields();
  updateTaskModeUI();
  byId("recordingForm").scrollIntoView({behavior: "smooth", block: "start"});
}

function updateTaskModeUI() {
  const attendingOnly = selectedTaskMode() === "attend";
  byId("formatField").hidden = attendingOnly;
  byId("recordingFormat").disabled = attendingOnly;
  byId("autoStopDescription").textContent = attendingOnly
    ? "识别主持人结束会议、会议已结束或被移出后关闭浏览器；关闭后需手动停止任务。"
    : "识别主持人结束会议、会议已结束或被移出后安全保存录像；关闭后需手动停止任务。";
  byId("scheduleDescription").textContent = attendingOnly
    ? "设置会议时间和提前量，到点后服务器会自动进入会议并保持在线，不生成录像。"
    : "设置会议时间和提前量，到点后服务器会自动进入会议并开始录制。";
  updateSchedulePreview();
  updateSubmitButton();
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
  const action = selectedTaskMode() === "attend" ? "仅参会" : "参会并录制";
  byId("schedulePreview").textContent =
    `计划于 ${join.toLocaleString()} 自动入会（${action}）；会议时间 ${start.toLocaleString()}。`;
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
  const taskMode = data.mode === "attend" ? "attend" : "record";
  const attendingOnly = taskMode === "attend";
  const hasTask = status !== "idle" || Boolean(data.name || data.url || data.started_at);
  currentSessionActive = Boolean(data.active);

  setStatusClass(byId("statusCard"), status);
  setStatusClass(byId("headerStatus"), status);
  byId("headerStatusText").textContent = statusLabels[status];
  byId("statusTitle").textContent = status === "completed"
    ? (attendingOnly ? "参会任务已结束" : "录制任务已结束")
    : statusTitles[status];
  byId("statusMessage").textContent = data.message || "—";

  const badgeKind = status === "error"
    ? "danger"
    : (["recording", "attending", "completed"].includes(status) ? "success" :
      (["starting", "waiting", "stopping"].includes(status) ? "warning" : "neutral"));
  setBadge(byId("statusBadge"), statusLabels[status], badgeKind);

  byId("metricDuration").textContent = data.duration || "0m00s";
  byId("metricSize").textContent = hasTask
    ? (attendingOnly ? "不生成" : (data.size || "—"))
    : "—";
  byId("metricFormat").textContent = hasTask
    ? (attendingOnly ? "仅参会" : "参会并录制")
    : "—";
  byId("detailName").textContent = data.name || "—";
  byId("detailStarted").textContent = formatDate(data.started_at);
  byId("detailFormat").textContent = attendingOnly
    ? "不录制"
    : (data.format ? String(data.format).toUpperCase() : "—");
  byId("detailEndMode").textContent = hasTask
    ? (data.auto_stop_on_end === false ? "手动停止" : "会议结束后自动停止")
    : "—";
  byId("detailUrl").textContent = data.url || "—";
  byId("detailOutput").textContent = attendingOnly
    ? "不生成录像文件"
    : (data.output || "—");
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

function applyAuthTransportState(secure) {
  authTransportSecure = Boolean(secure);
  const warning = byId("authTransportWarning");
  warning.hidden = authTransportSecure;
  warning.textContent = authTransportSecure
    ? ""
    : "当前连接不是 HTTPS，Cookie 与账号密码管理已禁用。";

  byId("authFile").disabled = !authTransportSecure;
  byId("authUpload").disabled = !authTransportSecure;
  byId("zoomAccount").disabled = !authTransportSecure;
  byId("zoomPassword").disabled = !authTransportSecure;
  byId("credentialSave").disabled = !authTransportSecure;
}

function renderAuthStatus(data) {
  applyAuthTransportState(data.secure_transport);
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
    const expiry = data.earliest_expiration
      ? `最早持久 Cookie 到期 ${formatDate(data.earliest_expiration)}`
      : "仅含会话 Cookie";
    const sessionCount = Number(data.session_cookie_count || 0);
    const keepalive = data.keepalive || {};
    let keepaliveText = "保活状态未知";
    if (!keepalive.enabled) {
      keepaliveText = "后台保活已关闭";
    } else if (keepalive.running) {
      keepaliveText = "正在访问 Zoom 刷新登录态";
    } else if (keepalive.last_error) {
      keepaliveText = `上次保活失败，将于 ${formatDate(keepalive.next_run_at)} 重试`;
    } else if (keepalive.last_success_at) {
      keepaliveText = `上次保活 ${formatDate(keepalive.last_success_at)} · 下次 ${formatDate(keepalive.next_run_at)}`;
    } else if (keepalive.next_run_at) {
      keepaliveText = `等待首次保活：${formatDate(keepalive.next_run_at)}`;
    }
    detail.textContent = `${domains} · 更新于 ${formatDate(data.updated_at)} · ${sessionCount} 个会话 Cookie · ${expiry} · ${keepaliveText}`;
    setBadge(
      byId("authBadge"),
      keepalive.running ? "保活中" : (keepalive.last_error ? "保活异常" : "已登录"),
      keepalive.last_error ? "warning" : "success",
    );
  }

  copy.append(title, detail);
  target.append(icon, copy);
}

function renderCredentialStatus(data) {
  applyAuthTransportState(data.secure_transport);
  byId("credentialDelete").disabled = !authTransportSecure || !data.configured;

  const target = byId("credentialStatus");
  target.replaceChildren();
  const icon = document.createElement("span");
  icon.className = "auth-icon";
  icon.setAttribute("aria-hidden", "true");
  const copy = document.createElement("div");
  const title = document.createElement("strong");
  const detail = document.createElement("p");

  if (!data.configured) {
    icon.textContent = "◇";
    title.textContent = "未配置账号密码";
    detail.textContent = "Cookie 失效时不会尝试自动登录。";
    setBadge(byId("credentialBadge"), "未配置", "neutral");
  } else if (!data.valid) {
    icon.textContent = "!";
    title.textContent = "账号密码配置无效";
    detail.textContent = "请重新输入并保存；服务器不会回显已有内容。";
    setBadge(byId("credentialBadge"), "需更新", "danger");
  } else {
    icon.textContent = "✓";
    title.textContent = "已配置后备自动登录";
    detail.textContent = `保存于 ${formatDate(data.updated_at)} · 账号和密码不会回显`;
    setBadge(byId("credentialBadge"), "已配置", "success");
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

async function refreshCredentialStatus(silent = false) {
  try {
    renderCredentialStatus(await api("/api/auth/credentials/status", {cache: "no-store"}));
  } catch (error) {
    setBadge(byId("credentialBadge"), "读取失败", "danger");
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

async function saveZoomCredentials(event) {
  event.preventDefault();
  if (!authTransportSecure) {
    showToast("账号密码仅允许通过 HTTPS 保存", "error");
    return;
  }

  const accountInput = byId("zoomAccount");
  const passwordInput = byId("zoomPassword");
  const account = accountInput.value.trim();
  const password = passwordInput.value;
  if (!account || !password) {
    showToast("请输入 Zoom 账号和密码", "error");
    return;
  }

  const button = byId("credentialSave");
  button.disabled = true;
  button.textContent = "正在安全保存…";
  try {
    const result = await api("/api/auth/credentials", {
      method: "POST",
      body: JSON.stringify({account, password})
    });
    accountInput.value = "";
    passwordInput.value = "";
    renderCredentialStatus(result);
    showToast("Zoom 账号密码已保存");
  } catch (error) {
    passwordInput.value = "";
    showToast(error.message, "error");
  } finally {
    button.textContent = "保存或替换账号密码";
    button.disabled = !authTransportSecure;
  }
}

async function deleteZoomCredentials() {
  if (!authTransportSecure) {
    showToast("账号密码管理仅允许通过 HTTPS 使用", "error");
    return;
  }
  if (!window.confirm("确定删除服务器上的 Zoom 账号密码？Cookie 登录态不会被删除。")) return;

  try {
    const result = await api("/api/auth/credentials", {method: "DELETE"});
    byId("zoomAccount").value = "";
    byId("zoomPassword").value = "";
    renderCredentialStatus(result);
    showToast("服务器账号密码已删除");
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
  const taskMode = selectedTaskMode();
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
      mode: taskMode,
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
      payload.clear_password = Boolean(
        editingScheduleId && byId("clearSchedulePassword").checked
      );
      const scheduleId = editingScheduleId;
      await api(
        scheduleId
          ? `/api/schedules?id=${encodeURIComponent(scheduleId)}`
          : "/api/schedules",
        {
          method: scheduleId ? "PUT" : "POST",
          body: JSON.stringify(payload)
        }
      );
      showToast(scheduleId
        ? "定时任务修改已保存"
        : (
          taskMode === "attend"
            ? "定时参会任务已保存，服务器会在提前入会时间自动执行"
            : "定时录制任务已保存，服务器会在提前入会时间自动执行"
        ));
      await refreshSchedules(true);
      if (scheduleId) {
        finishScheduleEdit();
      } else {
        byId("scheduleEnabled").checked = false;
        toggleScheduleFields();
      }
      return;
    }

    const data = await api("/api/start", {
      method: "POST",
      body: JSON.stringify(payload)
    });
    showStatus(data);
    showToast(taskMode === "attend" ? "仅参会任务已创建" : "录制任务已创建");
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
    showToast("正在安全停止会议任务");
  } catch (error) {
    showToast(error.message, "error");
    button.disabled = !currentSessionActive;
  }
}

async function deleteRecording(path, button) {
  const name = fileName(path);
  if (!window.confirm(`确定永久删除录像文件“${name}”？此操作无法撤销。`)) {
    return;
  }

  button.disabled = true;
  button.textContent = "删除中…";
  try {
    await api(`/api/recordings?path=${encodeURIComponent(path)}`, {
      method: "DELETE"
    });
    showToast(`录像“${name}”已删除`);
    await Promise.all([
      refreshRecordings(true),
      refreshStatus(true)
    ]);
  } catch (error) {
    button.disabled = false;
    button.textContent = "删除";
    showToast(error.message, "error");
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

    const actions = document.createElement("div");
    actions.className = "file-actions";
    const link = document.createElement("a");
    link.className = "download-link";
    link.href = `/api/download?path=${encodeURIComponent(item.path)}`;
    link.textContent = "下载";
    const remove = document.createElement("button");
    remove.className = "recording-delete";
    remove.type = "button";
    remove.textContent = "删除";
    remove.addEventListener("click", () => deleteRecording(item.path, remove));
    actions.append(link, remove);

    row.append(mark, copy, actions);
    target.appendChild(row);
  });
}

const scheduleStatusLabels = {
  scheduled: "等待执行",
  running: "执行中",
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
    const attendingOnly = item.mode === "attend";
    title.textContent = item.name || "自动命名任务";
    const message = document.createElement("p");
    message.textContent = `${item.message || ""} · ${item.url || ""}`;
    main.append(title, message);

    const time = document.createElement("div");
    time.className = "schedule-time";
    const join = document.createElement("strong");
    join.textContent = `入会 ${formatDate(item.join_at)}`;
    const start = document.createElement("span");
    start.textContent = `会议 ${formatDate(item.start_at)} · 提前 ${item.advance_minutes || 0} 分钟 · ${attendingOnly ? "仅参会" : "参会并录制"} · ${item.auto_stop_on_end !== false ? "自动结束" : "手动停止"}`;
    time.append(join, start);

    const actions = document.createElement("div");
    actions.className = "schedule-actions";
    const kind = item.status === "error"
      ? "danger"
      : (item.status === "completed" ? "success" :
        (item.status === "running" ? "warning" : "neutral"));
    const badge = document.createElement("span");
    setBadge(badge, scheduleStatusLabels[item.status] || item.status || "未知", kind);
    actions.appendChild(badge);
    if (item.status === "scheduled") {
      const edit = document.createElement("button");
      edit.className = "schedule-edit";
      edit.type = "button";
      edit.textContent = "修改";
      edit.addEventListener("click", () => beginScheduleEdit(item));
      actions.appendChild(edit);
    }
    const remove = document.createElement("button");
    remove.className = "schedule-delete";
    remove.type = "button";
    remove.textContent = "删除";
    remove.disabled = item.status === "running";
    remove.addEventListener("click", () => deleteSchedule(item.id));
    actions.appendChild(remove);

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
    if (editingScheduleId === scheduleId) finishScheduleEdit();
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
byId("credentialForm").addEventListener("submit", saveZoomCredentials);
byId("credentialDelete").addEventListener("click", deleteZoomCredentials);
byId("cancelScheduleEdit").addEventListener("click", () => finishScheduleEdit());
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
byId("taskModeRecord").addEventListener("change", updateTaskModeUI);
byId("taskModeAttend").addEventListener("change", updateTaskModeUI);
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
  refreshCredentialStatus(false),
  refreshRecordings(false),
  refreshSchedules(false)
]);
toggleScheduleFields();
updateTaskModeUI();
window.setInterval(() => refreshStatus(true), 3000);
window.setInterval(() => refreshRecordings(true), 15000);
window.setInterval(() => refreshSchedules(true), 15000);
window.setInterval(() => refreshAuthStatus(true), 60000);
window.setInterval(() => refreshCredentialStatus(true), 60000);
