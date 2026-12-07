/* Version badge and git-pull update panel. Depends on app.js globals. */
let updateStatus = { current_version: "", state: "idle", satellites: {} };
let updateBranch = null;
let updateChecking = false;
let updateCheckingSatellites = false;
let updateApplyingMaster = false;
let updateApplyingSatellites = false;
let updateMasterRestarting = false;
let updateUploading = false;
let updateUploadedArchive = null;
let updateForceDowngrade = false;
let updateTargetSatellites = new Set();
let updateTargetSatellitesInit = false;
let updateTargetSatellitesTouched = false;
let lastUpdatePanelMarkup = "";
let satelliteRestartPollTimer = null;
let masterRestartPollToken = 0;

function knownSatellites(status) {
  const merged = {};
  for (const [alias, info] of Object.entries(status?.satellites || {})) {
    merged[alias] = { ...info };
  }
  for (const config of (typeof satelliteConfigs !== "undefined" ? satelliteConfigs : [])) {
    const prev = merged[config.alias] || {};
    const isOnline = typeof prev.online === "boolean"
      ? prev.online
      : (config.status?.status === "online");
    const staleOfflineSkip = isOnline && prev.state === "skipped" && !prev.online;
    merged[config.alias] = {
      ...prev,
      current_version: prev.current_version || config.status?.agent_version || "",
      online: isOnline,
      state: staleOfflineSkip ? "" : (prev.state || ""),
      message: staleOfflineSkip ? "" : (prev.message || ""),
      branch: prev.branch || config.status?.branch || null,
    };
  }
  return merged;
}

function satelliteSelectable(info) {
  if (!info || (!info.online && !info.updateable)) return false;
  if (info.state === "updating" || info.state === "restarting") return false;
  if (updateUploadedArchive) return true;
  if (info.version_mismatch) return true;
  return Boolean(info.hash_checked && info.hash_matched === false);
}

function masterCanUpdate() {
  if (updateUploadedArchive) {
    return !updateUploadedArchive.is_older || updateForceDowngrade;
  }
  const info = updateBranch || {};
  return Boolean(
    info.available
    && !info.dirty
    && Number(info.ahead || 0) === 0
    && Number(info.behind) > 0
  );
}

function syncDefaultUpdateTargets(status) {
  const satellites = knownSatellites(status);
  for (const alias of [...updateTargetSatellites]) {
    if (!satelliteSelectable(satellites[alias])) {
      updateTargetSatellites.delete(alias);
    }
  }
}

function selectedOnlineSatellites(status) {
  const satellites = knownSatellites(status);
  return Object.entries(satellites)
    .filter(([alias, info]) => satelliteSelectable(info) && updateTargetSatellites.has(alias))
    .map(([alias]) => alias);
}

function toggleUpdateSatellite(alias, checked) {
  const info = knownSatellites(updateStatus)[alias];
  if (!satelliteSelectable(info)) {
    updateTargetSatellites.delete(alias);
    if (updateModalVisible()) renderUpdateModal(true);
    return;
  }
  updateTargetSatellitesTouched = true;
  if (checked) updateTargetSatellites.add(alias);
  else updateTargetSatellites.delete(alias);
  if (updateModalVisible()) renderUpdateModal(true);
}

function renderVersionBadge(status) {
  const badge = document.getElementById("versionBadge");
  if (!badge) return;
  const version = status?.current_version || "";
  badge.textContent = version ? `v${version}` : "v—";
  badge.classList.toggle("updating", Boolean(status?.active));
  const mismatch = Object.entries(knownSatellites(status)).filter(
    ([, info]) => info?.online && info?.current_version && version && info.current_version !== version
  );
  if (status?.active) badge.title = t("更新进行中：{state}", { state: status.state });
  else if (mismatch.length) badge.title = t("版本不一致：") + mismatch.map(([alias, info]) => `${alias} v${info.current_version}`).join(", ");
  else badge.title = "";
}

function updateModalVisible() {
  const modal = document.getElementById("modal");
  return Boolean(document.getElementById("updatePanel"))
    && modal !== null
    && !modal.classList.contains("hidden");
}

function stopSatelliteRestartPoller() {
  if (satelliteRestartPollTimer) {
    clearTimeout(satelliteRestartPollTimer);
    satelliteRestartPollTimer = null;
  }
}

function hasRestartingSatellites(status) {
  return Object.values(knownSatellites(status)).some(
    info => info && (info.state === "restarting" || info.state === "updating")
  );
}

function syncSatelliteRestartPoller(status) {
  if (!updateModalVisible() || updateMasterRestarting || !hasRestartingSatellites(status)) {
    stopSatelliteRestartPoller();
    return;
  }
  if (satelliteRestartPollTimer) return;
  satelliteRestartPollTimer = setTimeout(async () => {
    satelliteRestartPollTimer = null;
    if (!updateModalVisible() || updateMasterRestarting) return;
    await refreshUpdateStatus(true);
    syncSatelliteRestartPoller(updateStatus);
  }, 2000);
}

async function refreshUpdateStatus(force = false) {
  if (!force && (updateChecking || updateCheckingSatellites || updateMasterRestarting)) return;
  try {
    let data;
    if (state.auth?.is_admin) {
      data = await api("/api/update/status");
    } else {
      const overview = await api("/api/system/overview");
      data = { current_version: overview.version, state: "idle", satellites: {} };
    }
    updateStatus = data;
    renderVersionBadge(data);
    if (updateModalVisible()) {
      renderUpdateModal();
      syncSatelliteRestartPoller(data);
    }
  } catch (_) {
    /* the console is offline; the service indicator already shows it */
  }
}

function updateStateBadge(stateName) {
  const key = stateName || "idle";
  const labels = {
    idle: "空闲",
    ready: "可更新",
    updating: "更新中",
    restarting: "重启中",
    up_to_date: "已是最新",
    skipped: "已跳过",
    done: "已完成",
    failed: "失败",
  };
  const label = t(labels[key] || key);
  return `<span class="update-state ${esc(key)}">${esc(label)}</span>`;
}

function updateSatelliteRows(satellites, busy) {
  const entries = Object.entries(satellites || {});
  if (!entries.length) {
    return `<div class="update-sat-empty">${esc(t("暂无卫星节点"))}</div>`;
  }
  return entries.map(([alias, info]) => {
    const version = info.current_version || "—";
    const satHash = info.code_hash || "";
    const satSha = info.sha || info.branch?.local_sha || "";
    const satHashHtml = satHash
      ? `<span class="mono update-commit-pill" title="${esc(t("白名单代码哈希") + ": " + satHash)}">#${esc(satHash.slice(0, 8))}</span>`
      : (satSha ? `<span class="mono update-commit-pill" title="${esc(satSha)}">${esc(satSha.slice(0, 8))}</span>` : "");
    const isMismatch = !info.online && Boolean(info.updateable);
    const online = info.online ? t("在线") : (isMismatch ? t("版本不一致") : t("离线"));
    const statusCls = info.online ? "online" : (isMismatch ? "error" : "offline");
    const stateName = info.state || "";
    const message = info.message ? `<div class="update-satellite-message">${esc(info.message)}</div>` : "";
    let capBadge = "";
    if (info.hash_checked) {
      if (info.hash_matched === true) {
        capBadge = `<span class="update-sat-cap ok">${esc(t("代码一致"))}</span>`;
      } else if (info.hash_matched === false) {
        capBadge = `<span class="update-sat-cap no">${esc(t("代码不一致"))}</span>`;
      }
    } else if (isMismatch) {
      capBadge = `<span class="update-sat-cap no" title="${esc(t("版本不一致，勾选后可推送覆盖更新"))}">${esc(t("待确认更新"))}</span>`;
    } else if (info.online) {
      capBadge = `<span class="update-sat-cap pending" title="${esc(t("请先点击「检查卫星一致性」进行对比"))}">${esc(t("待检测"))}</span>`;
    }
    const canSelect = satelliteSelectable(info);
    const checked = canSelect && updateTargetSatellites.has(alias);
    let checkTitle = t("离线节点暂无法检查或推送");
    if (canSelect) {
      checkTitle = t("勾选后点击「更新所选卫星」，由主控打包覆盖该卫星");
    } else if (info.state === "updating" || info.state === "restarting") {
      checkTitle = t("卫星正在更新或重启中");
    } else if (info.hash_checked && info.hash_matched === true) {
      checkTitle = t("代码已与主控一致，无需更新");
    } else if (info.online) {
      checkTitle = t("待检测：请先点击「检查卫星一致性」");
    }
    const checkbox = `<label class="update-target-check${canSelect ? "" : " is-disabled"}" title="${esc(checkTitle)}">
      <input type="checkbox"${checked ? " checked" : ""}${!canSelect || busy ? " disabled" : ""} onchange='toggleUpdateSatellite(${jsArg(alias)}, this.checked)'>
      <span class="satellite-row-alias">${esc(alias)}</span>
    </label>`;
    return `<div class="update-satellite-row">
      <div class="update-sat-main">
        ${checkbox}
        <span class="satellite-status ${statusCls}">${esc(online)}</span>
        <span class="mono update-sat-ver">v${esc(version)}</span>
        ${satHashHtml}
      </div>
      <div class="update-sat-meta">
        ${capBadge}
        ${stateName ? updateStateBadge(stateName) : ""}
      </div>
      ${message}
    </div>`;
  }).join("");
}

function branchRefText() {
  const configured = updateStatus?.branch?.configured || {};
  return `${configured.remote || "origin"}/${configured.name || "main"}`;
}

function updateBranchSummary() {
  if (updateChecking) {
    return { tone: "checking", title: t("正在检查远端分支…"), detail: branchRefText() };
  }
  const info = updateBranch;
  if (!info || !Object.keys(info).length) {
    return updateStatus?.branch?.available
      ? { tone: "checking", title: t("等待检查远端分支"), detail: branchRefText() }
      : { tone: "warn", title: t("非 git 仓库部署（不支持 git 在线拉取）"), detail: t("可通过下方上传 .zip / .tar.gz 更新包升级主控或卫星") };
  }
  if (!info.available) {
    if (info.reason === "not_git") {
      return {
        tone: "warn",
        title: t("非 git 仓库部署（不支持 git 在线拉取）"),
        detail: t("可通过下方上传 .zip / .tar.gz 更新包升级主控或卫星"),
      };
    }
    return { tone: "error", title: t("分支检查失败"), detail: info.reason || "unknown" };
  }
  if (info.dirty) {
    return { tone: "warn", title: t("工作区有未提交改动，无法更新主控"), detail: t("请先提交或清理本地改动后再试（仍可单独勾选更新卫星）") };
  }
  if (Number(info.ahead) > 0) {
    return { tone: "warn", title: t("本地有未推送提交，无法更新主控"), detail: t("请先推送或清理本地提交后再试（仍可单独勾选更新卫星）") };
  }
  if (Number(info.behind) > 0) {
    const detail = [info.latest_subject, info.remote_sha ? info.remote_sha.slice(0, 8) : ""].filter(Boolean).join(" · ");
    return { tone: "ready", title: t("发现新版本 · 落后 {count} 个提交", { count: info.behind }), detail };
  }
  return {
    tone: "ok",
    title: t("当前主控已是最新版本"),
    detail: info.remote_sha ? `${branchRefText()} · ${info.remote_sha.slice(0, 8)}` : branchRefText(),
  };
}

function isUpdateLocked() {
  return Boolean(
    updateApplyingMaster
    || updateApplyingSatellites
    || updateMasterRestarting
    || updateUploading
    || updateStatus?.active
  );
}

function canApplyMasterUpdate(status) {
  if (updateChecking || isUpdateLocked()) return false;
  const wdOnline = status?.watchdog_active !== false;
  return masterCanUpdate() && wdOnline;
}

function canApplySatellitesUpdate(status) {
  if (updateChecking || updateCheckingSatellites || isUpdateLocked()) return false;
  return selectedOnlineSatellites(status).length > 0;
}

function toggleForceDowngrade(checked) {
  updateForceDowngrade = Boolean(checked);
  if (updateModalVisible()) renderUpdateModal();
}

function clearUploadedArchive() {
  updateUploadedArchive = null;
  updateForceDowngrade = false;
  if (updateModalVisible()) renderUpdateModal();
}

function updateArchiveBoxMarkup(busy) {
  if (updateUploadedArchive) {
    const a = updateUploadedArchive;
    const verText = `v${a.version || "—"}`;
    const curText = `v${a.current_version || updateStatus?.current_version || "—"}`;
    const sizeKb = Math.max(1, Math.round((Number(a.size) || 0) / 1024));
    const downgradeHtml = a.is_older
      ? `<div class="update-upload-warn">
          <div>${esc(t("注意：上传包版本（{ver}）低于当前版本（{cur}）。", { ver: verText, cur: curText }))}</div>
          <label class="update-target-check" style="margin-top:4px;">
            <input type="checkbox"${updateForceDowngrade ? " checked" : ""}${busy ? " disabled" : ""} onchange="toggleForceDowngrade(this.checked)">
            <span>${esc(t("允许降级覆盖"))}</span>
          </label>
        </div>`
      : "";
    const reqWarnHtml = a.requirements_changed
      ? `<div class="update-upload-warn">${esc(t("检测到 requirements.txt 依赖有变化，离线环境请确认目标机器已安装对应依赖："))} <span class="mono">${esc((a.requirements_diff || []).join("; "))}</span></div>`
      : "";
    return `<div class="update-upload-box">
      <div class="update-upload-head">
        <span>${esc(t("已就绪的离线更新包"))}</span>
        <button class="button ghost small" type="button" onclick="clearUploadedArchive()"${busy ? " disabled" : ""}>${esc(t("清除"))}</button>
      </div>
      <div class="update-upload-meta">
        <div><strong class="mono">${esc(a.filename || "")}</strong> · <span class="mono">${esc(verText)}</span> (${sizeKb} KB, ${Number(a.file_count || 0)} ${esc(t("个文件"))})</div>
        <div class="mono" style="font-size:11px;color:var(--muted);">SHA256: ${esc(String(a.sha256 || "").slice(0, 16))}…</div>
      </div>
      ${downgradeHtml}
      ${reqWarnHtml}
    </div>`;
  }
  return `<div class="update-upload-box">
    <div class="update-upload-head">
      <span>${esc(t("离线更新（上传 .zip / .tar.gz 更新包）"))}</span>
    </div>
    <div class="update-upload-row">
      <input id="updateArchiveFile" class="update-upload-input" type="file" accept=".zip,.tar.gz,.tgz"${busy || updateUploading ? " disabled" : ""}>
      <button class="button ghost small" type="button" onclick="uploadUpdateArchive()"${busy || updateUploading ? " disabled" : ""}>${updateUploading ? esc(t("上传校验中…")) : esc(t("上传更新包"))}</button>
    </div>
  </div>`;
}

async function uploadUpdateArchive() {
  const input = document.getElementById("updateArchiveFile");
  const file = input?.files?.[0];
  if (!file) {
    toast(t("请先选择一个 .zip 或 .tar.gz 更新包"), true);
    return;
  }
  updateUploading = true;
  if (updateModalVisible()) renderUpdateModal();
  try {
    const form = new FormData();
    form.append("file", file);
    const headers = {};
    if (typeof csrfToken === "function" && csrfToken()) headers["X-CSRF-Token"] = csrfToken();
    const res = await fetch("/api/update/upload", {
      method: "POST",
      body: form,
      credentials: "same-origin",
      headers,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.ok) {
      throw new Error(data.error || `HTTP ${res.status}`);
    }
    updateUploadedArchive = data;
    updateForceDowngrade = false;
    toast(t("更新包校验通过：v{ver}", { ver: data.version || "" }));
  } catch (e) {
    toast(e.message, true);
  } finally {
    updateUploading = false;
    if (updateModalVisible()) renderUpdateModal();
  }
}

function updatePanelMarkup() {
  const data = updateStatus || {};
  syncDefaultUpdateTargets(data);
  const current = data.current_version || "—";
  const summary = updateBranchSummary();
  const satellites = knownSatellites(data);
  const satCount = Object.keys(satellites).length;
  const locked = isUpdateLocked();
  const busy = Boolean(updateChecking || locked);
  const masterReady = canApplyMasterUpdate(data);
  const satReady = canApplySatellitesUpdate(data);
  const wdOnline = data.watchdog_active !== false;
  const wdBadge = wdOnline
    ? ""
    : `<span class="update-sat-cap no" title="${esc(t("未检测到主控看门狗，无法在线重启主控"))}">${esc(t("未启看门狗"))}</span>`;
  const masterHash = data.master_code_hash || "";
  const masterHashHtml = masterHash
    ? `<span class="mono update-commit-pill" title="${esc(t("主控白名单代码哈希") + ": " + masterHash)}">#${esc(masterHash.slice(0, 8))}</span>`
    : "";
  const masterSha = updateBranch?.local_sha || data.branch?.local_sha || "";
  const masterShaHtml = masterSha
    ? `<span class="mono update-commit-pill" title="${esc(masterSha)}">${esc(masterSha.slice(0, 8))}</span>`
    : "";
  const commitsUrl = updateBranch?.commits_url || data.branch?.commits_url || "";
  const hasAnyUpdate = Number(updateBranch?.behind || 0) > 0
    || Object.values(satellites).some(info => info?.online && info?.state === "ready");
  const commitsLinkHtml = commitsUrl && hasAnyUpdate
    ? `<a class="update-commits-link" href="${esc(commitsUrl)}" target="_blank" rel="noopener noreferrer">${esc(t("查看提交记录"))} ↗</a>`
    : "";
  const masterBtnLabel = updateMasterRestarting
    ? t("主控重启中…")
    : (updateApplyingMaster
      ? t("正在更新…")
      : (updateUploadedArchive ? t("更新主控（包）") : t("更新主控")));
  const satBtnLabel = updateApplyingSatellites
    ? t("正在推送…")
    : (updateUploadedArchive ? t("推送更新包到所选卫星") : t("更新所选卫星"));
  const restartBanner = updateMasterRestarting
    ? `<div class="update-notice">${esc(t("主控正在通过看门狗重启，等待重新上线…（请留在此窗口，重启完成后可继续更新卫星）"))}</div>`
    : (data.message ? `<div class="update-notice">${esc(data.message)}</div>` : "");
  return `<div class="update-panel" id="updatePanel">
    <div class="update-hero">
      <div class="update-hero-left">
        <div class="update-hero-label">
          <span>${esc(t("主控（Server）"))}</span>
          ${wdBadge}
        </div>
        <div class="update-hero-ver-row">
          <b class="mono update-hero-ver">v${esc(current)}</b>
          ${masterHashHtml}
          ${masterShaHtml}
          ${updateStateBadge(updateMasterRestarting ? "restarting" : data.state)}
        </div>
        <div class="update-hero-ref mono">${data.branch?.available ? `git pull · ${esc(branchRefText())}` : esc(t("发布包部署 · 支持上传 .zip / .tar.gz 更新"))}</div>
      </div>
      <div class="update-hero-right">
        ${data.branch?.available ? `<button class="button ghost small" type="button" onclick="checkBranchUpdate(true)"${updateChecking || locked ? " disabled" : ""}>${updateChecking ? esc(t("检查中…")) : esc(t("重新检查"))}</button>` : ""}
        <button class="button small" type="button" onclick="applyMasterUpdate()"${masterReady ? "" : " disabled"}>${esc(masterBtnLabel)}</button>
      </div>
    </div>

    <div class="update-diff-card tone-${esc(summary.tone)}">
      <div class="update-diff-head">
        <div class="update-diff-title">${esc(summary.title)}</div>
        ${commitsLinkHtml}
      </div>
      ${summary.detail ? `<div class="update-diff-detail">${esc(summary.detail)}</div>` : ""}
    </div>

    ${restartBanner}

    ${updateArchiveBoxMarkup(busy)}

    <div class="update-sat-section">
      <div class="update-sat-head">
        <span>${esc(t("卫星节点（与主控白名单代码保持一致）"))} <span class="tf-count-badge">${satCount}</span></span>
        <div class="update-sat-head-actions">
          <button class="button ghost small" type="button" onclick="checkSatellitesConsistency()"${busy || updateCheckingSatellites || !satCount ? " disabled" : ""}>${updateCheckingSatellites ? esc(t("检查中…")) : esc(t("检查卫星一致性"))}</button>
          <button class="button small" type="button" onclick="applySatellitesUpdate()"${satReady ? "" : " disabled"}>${esc(satBtnLabel)}</button>
        </div>
      </div>
      <div class="update-satellites">${updateSatelliteRows(satellites, busy || updateCheckingSatellites)}</div>
    </div>

    <div class="update-actions">
      ${data.active && !updateMasterRestarting ? `<button class="button danger" type="button" onclick="abortUpdate()">${esc(t("中止更新"))}</button>` : ""}
      <button class="button ghost" type="button" onclick="closeUpdateModal()"${updateMasterRestarting ? " disabled" : ""}>${esc(t("关闭"))}</button>
    </div>
  </div>`;
}

function renderUpdateModal(force = false) {
  const existing = document.getElementById("updatePanel");
  const modal = document.getElementById("modal");
  const markup = updatePanelMarkup();
  const blockBackdrop = Boolean(updateStatus?.active || updateApplyingMaster || updateApplyingSatellites || updateMasterRestarting);
  if (existing && modal && !modal.classList.contains("hidden")) {
    modalBackdropClosable = !blockBackdrop;
    if (!force && markup === lastUpdatePanelMarkup) return;
    lastUpdatePanelMarkup = markup;
    existing.outerHTML = markup;
    return;
  }
  lastUpdatePanelMarkup = markup;
  openModal(t("版本与更新"), markup, !blockBackdrop, "compact");
}

async function openUpdateSettings() {
  stopSatelliteRestartPoller();
  updateBranch = null;
  updateChecking = true;
  updateUploadedArchive = null;
  updateForceDowngrade = false;
  updateTargetSatellites.clear();
  updateTargetSatellitesInit = false;
  updateTargetSatellitesTouched = false;
  lastUpdatePanelMarkup = "";
  renderUpdateModal(true);
  await refreshUpdateStatus(true);
  if (!updateModalVisible()) return;
  await checkBranchUpdate(false);
  if (updateModalVisible()) syncSatelliteRestartPoller(updateStatus);
}

function closeUpdateModal() {
  stopSatelliteRestartPoller();
  closeModal();
}

async function checkSatellitesConsistency() {
  updateCheckingSatellites = true;
  if (updateModalVisible()) renderUpdateModal(true);
  try {
    const data = await api("/api/update/check-satellites", {
      method: "POST",
      body: "{}",
    });
    updateStatus = {
      ...updateStatus,
      master_code_hash: data.master_code_hash || updateStatus.master_code_hash || "",
      satellites: data.satellites || updateStatus.satellites || {},
    };
    const mismatched = Object.entries(data.satellites || {})
      .filter(([, info]) => satelliteSelectable(info) && info.hash_matched === false)
      .map(([alias]) => alias);
    // Remove any previously selected satellite that is now up-to-date or non-selectable;
    // do NOT auto-check satellites — let the user explicitly pick which ones to update.
    syncDefaultUpdateTargets(updateStatus);
    if (mismatched.length > 0) {
      toast(t("发现 {count} 台卫星与主控代码不一致，请勾选后点击「更新所选卫星」", { count: mismatched.length }));
    } else {
      toast(t("已检查：在线卫星与主控白名单代码一致"));
    }
  } catch (e) {
    toast(e.message, true);
  } finally {
    updateCheckingSatellites = false;
    if (updateModalVisible()) renderUpdateModal(true);
  }
}

async function checkBranchUpdate(manual = false) {
  updateChecking = true;
  if (updateModalVisible()) renderUpdateModal();
  try {
    const data = await api("/api/update/check", {
      method: "POST",
      body: JSON.stringify({ target: "" }),
    });
    updateBranch = data.branch || {};
    updateStatus = {
      ...updateStatus,
      target_version: data.target || "",
      satellites: data.satellites || updateStatus.satellites || {},
    };
    if (manual) {
      toast(updateBranch.behind > 0
        ? t("落后 {count} 个提交", { count: updateBranch.behind })
        : t("本地已是最新"));
    }
  } catch (e) {
    updateBranch = { available: false, reason: e.message };
    if (manual) toast(e.message, true);
  } finally {
    updateChecking = false;
    if (updateModalVisible()) renderUpdateModal();
  }
}

async function waitForMasterRestart() {
  const token = ++masterRestartPollToken;
  updateMasterRestarting = true;
  if (updateModalVisible()) renderUpdateModal();
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  const deadline = Date.now() + 90000;
  let sawOffline = false;
  await sleep(1500);
  while (token === masterRestartPollToken && Date.now() < deadline) {
    try {
      const res = await fetch("/api/update/status", {
        cache: "no-store",
        credentials: "same-origin",
      });
      if (res.ok) {
        const data = await res.json().catch(() => null);
        if (data && (sawOffline || (data.state !== "restarting" && data.state !== "updating"))) {
          if (token !== masterRestartPollToken) return;
          updateMasterRestarting = false;
          updateApplyingMaster = false;
          updateTargetSatellites.clear();
          updateTargetSatellitesInit = false;
          updateTargetSatellitesTouched = false;
          updateStatus = data;
          renderVersionBadge(data);
          if (typeof loadSystemStatus === "function") loadSystemStatus();
          if (updateModalVisible()) {
            renderUpdateModal();
            await checkBranchUpdate(false);
            syncSatelliteRestartPoller(updateStatus);
          }
          toast(t("主控已完成重启（v{ver}），请点击「检查卫星一致性」后更新卫星节点", { ver: data.current_version || "" }));
          return;
        }
      } else {
        sawOffline = true;
      }
    } catch (_) {
      sawOffline = true;
    }
    await sleep(1500);
  }
  if (token === masterRestartPollToken) {
    updateMasterRestarting = false;
    updateApplyingMaster = false;
    if (updateModalVisible()) renderUpdateModal();
    toast(t("等待主控重启超时，请检查主控服务状态后重试"), true);
  }
}

async function applyMasterUpdate() {
  if (!canApplyMasterUpdate(updateStatus)) return;
  if (updateUploadedArchive) {
    const ver = `v${updateUploadedArchive.version || ""}`;
    const detail = t("将使用上传的更新包 {ver} 覆盖主控（Server）并由看门狗重启（同时重载看门狗），卫星节点保持不变。", { ver });
    if (!await confirmDialog(t("应用离线更新包 {ver} 到主控？", { ver }), detail, { confirmText: t("确认") })) return;
    updateApplyingMaster = true;
    if (updateModalVisible()) renderUpdateModal();
    try {
      const data = await api("/api/update/apply-archive", {
        method: "POST",
        body: JSON.stringify({
          archive_id: updateUploadedArchive.archive_id,
          include_master: true,
          satellites: [],
          force_downgrade: updateForceDowngrade,
        }),
      });
      if (data.ok) {
        updateUploadedArchive = null;
        if (data.restarting) {
          toast(t("已提交离线更新包，主控正在通过看门狗重启…"));
          waitForMasterRestart();
        } else {
          updateApplyingMaster = false;
          toast(t("主控更新已完成"));
          await refreshUpdateStatus(true);
        }
      } else {
        updateApplyingMaster = false;
        toast(data.error || t("更新已中止"), true);
        await refreshUpdateStatus(true);
      }
    } catch (e) {
      updateApplyingMaster = false;
      if (updateModalVisible()) renderUpdateModal();
      toast(e.message, true);
    }
    return;
  }

  const target = updateStatus?.target_version || updateBranch?.remote_sha || "";
  const ref = updateBranch?.name || updateStatus?.branch?.configured?.name || "main";
  const detail = t("主控（Server）将执行 git pull --ff-only 并通过看门狗重启，卫星节点不会同步重启，可在主控重启后再单独更新卫星。");
  if (!await confirmDialog(t("更新主控到 {ref} 最新版本？", { ref }), detail, { confirmText: t("确认") })) return;
  updateApplyingMaster = true;
  if (updateModalVisible()) renderUpdateModal();
  try {
    const data = await api("/api/update", {
      method: "POST",
      body: JSON.stringify({
        target,
        include_master: true,
        satellites: [],
      }),
    });
    if (data.ok) {
      if (data.restarting) {
        toast(t("已拉取最新代码，主控正在通过看门狗重启…"));
        waitForMasterRestart();
      } else {
        updateApplyingMaster = false;
        toast(t("主控更新已完成"));
        await refreshUpdateStatus(true);
      }
    } else {
      updateApplyingMaster = false;
      toast(data.error || t("更新已中止"), true);
      await refreshUpdateStatus(true);
    }
  } catch (e) {
    updateApplyingMaster = false;
    if (updateModalVisible()) renderUpdateModal();
    toast(e.message, true);
  }
}

async function applySatellitesUpdate() {
  if (!canApplySatellitesUpdate(updateStatus)) return;
  const satellites = selectedOnlineSatellites(updateStatus);
  if (!satellites.length) {
    toast(t("请至少勾选一个卫星节点"), true);
    return;
  }

  if (updateUploadedArchive) {
    const ver = `v${updateUploadedArchive.version || ""}`;
    const detail = t("将上传的更新包 {ver} 分发给所选卫星（{sats}）并由看门狗覆盖重启，主控保持运行。", { ver, sats: satellites.join(", ") });
    if (!await confirmDialog(t("推送离线更新包 {ver} 到所选卫星？", { ver }), detail, { confirmText: t("确认") })) return;
    updateApplyingSatellites = true;
    if (updateModalVisible()) renderUpdateModal();
    try {
      const data = await api("/api/update/apply-archive", {
        method: "POST",
        body: JSON.stringify({
          archive_id: updateUploadedArchive.archive_id,
          include_master: false,
          satellites,
          force_downgrade: updateForceDowngrade,
        }),
      });
      updateApplyingSatellites = false;
      if (data.ok) {
        updateUploadedArchive = null;
        toast(t("已向所选卫星分发更新包，等待卫星重启…"));
      } else {
        toast(data.error || t("更新已中止"), true);
      }
      await refreshUpdateStatus(true);
      syncSatelliteRestartPoller(updateStatus);
    } catch (e) {
      updateApplyingSatellites = false;
      if (updateModalVisible()) renderUpdateModal();
      toast(e.message, true);
    }
    return;
  }

  const detail = t("主控将按当前代码打包分发给所选卫星（{sats}）并重启，主控保持运行不重启。", { sats: satellites.join(", ") });
  if (!await confirmDialog(t("更新所选卫星节点？"), detail, { confirmText: t("确认") })) return;
  updateApplyingSatellites = true;
  if (updateModalVisible()) renderUpdateModal();
  try {
    const data = await api("/api/update", {
      method: "POST",
      body: JSON.stringify({
        target: "",
        include_master: false,
        satellites,
      }),
    });
    updateApplyingSatellites = false;
    if (data.ok) {
      toast(t("已触发所选卫星更新，等待卫星重启…"));
    } else {
      toast(data.error || t("更新已中止"), true);
    }
    await refreshUpdateStatus(true);
    syncSatelliteRestartPoller(updateStatus);
  } catch (e) {
    updateApplyingSatellites = false;
    if (updateModalVisible()) renderUpdateModal();
    toast(e.message, true);
  }
}

async function abortUpdate() {
  try {
    await api("/api/update/abort", { method: "POST", body: "{}" });
    masterRestartPollToken++;
    updateApplyingMaster = false;
    updateApplyingSatellites = false;
    updateMasterRestarting = false;
    stopSatelliteRestartPoller();
    toast(t("更新已中止"));
    await refreshUpdateStatus(true);
  } catch (e) {
    toast(e.message, true);
  }
}

window.addEventListener("dagrunner-language-change", () => {
  renderVersionBadge(updateStatus);
  if (updateModalVisible()) renderUpdateModal();
});

startPoller("update", refreshUpdateStatus, 10000, 30000);
