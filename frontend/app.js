(() => {
  "use strict";

  const DEFAULT_PROFILE_ID = "paperyy_standard";

  const state = {
    user: null,
    isAdmin: false,
    csrfToken: "",
    inputMode: "text",
    selectedFile: null,
    jobs: [],
    currentJobId: null,
    currentJobData: null,
    pollTimer: null,
    settingsData: null,
    activeView: "workbench",
  };

  const STATUS_META = {
    queued: { label: "排队中", cls: "tag-run", dot: "dot-run" },
    round1: { label: "第 1 轮中", cls: "tag-run", dot: "dot-run" },
    round2: { label: "第 2 轮中", cls: "tag-run", dot: "dot-run" },
    validating: { label: "校验中", cls: "tag-run", dot: "dot-run" },
    pausing: { label: "暂停中", cls: "tag-run", dot: "dot-run" },
    paused: { label: "已暂停", cls: "tag-neutral", dot: "dot-neutral" },
    completed: { label: "已完成", cls: "tag-ok", dot: "dot-ok" },
    failed: { label: "失败", cls: "tag-bad", dot: "dot-bad" },
    cancelled: { label: "已取消", cls: "tag-neutral", dot: "dot-neutral" },
  };

  const byId = (id) => document.getElementById(id);

  let toastTimer = null;
  function showToast(message, isError = false) {
    const el = byId("toast");
    el.textContent = message;
    el.classList.toggle("toast-error", Boolean(isError));
    el.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add("hidden"), 3200);
  }

  function randomKey() {
    if (window.crypto && typeof window.crypto.randomUUID === "function") {
      return window.crypto.randomUUID();
    }
    return `idem_${Date.now()}_${Math.random().toString(36).slice(2, 10)}`;
  }

  async function apiFetch(url, options = {}) {
    const method = (options.method || "GET").toUpperCase();
    const headers = Object.assign({}, options.headers || {});
    if (method !== "GET" && method !== "HEAD" && state.csrfToken) {
      headers["X-CSRF-Token"] = state.csrfToken;
    }
    let body = options.body;
    if (body && !(body instanceof FormData) && typeof body === "object") {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(body);
    }
    const resp = await fetch(url, {
      method,
      headers,
      body,
      credentials: "same-origin",
    });
    const contentType = resp.headers.get("content-type") || "";
    const data = contentType.includes("application/json") ? await resp.json() : await resp.text();
    if (!resp.ok) {
      throw new Error((data && data.error) || `请求失败（HTTP ${resp.status}）`);
    }
    return data;
  }

  function formatTime(iso) {
    if (!iso) return "-";
    try {
      const d = new Date(iso);
      const pad = (n) => String(n).padStart(2, "0");
      return `${d.getFullYear()}/${pad(d.getMonth() + 1)}/${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
    } catch {
      return iso;
    }
  }

  function shortJobId(jobId) {
    const clean = String(jobId || "").replace(/^job_/, "");
    return `#${clean.slice(0, 6)}`;
  }

  function createStatusTag(status) {
    const meta = STATUS_META[status] || { label: status, cls: "tag-neutral", dot: "dot-neutral" };
    const span = document.createElement("span");
    span.className = `tag ${meta.cls}`;
    const dot = document.createElement("span");
    dot.className = `status-dot ${meta.dot}`;
    span.append(dot, document.createTextNode(meta.label));
    return span;
  }

  function setStatusTag(el, status) {
    const meta = STATUS_META[status] || { label: status, cls: "tag-neutral", dot: "dot-neutral" };
    el.className = `tag ${meta.cls}`;
    el.innerHTML = "";
    const dot = document.createElement("span");
    dot.className = `status-dot ${meta.dot}`;
    el.append(dot, document.createTextNode(meta.label));
  }

  async function copyTextWithToast(text, label) {
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      showToast(`已复制${label}到剪贴板`);
    } catch {
      showToast("浏览器禁止剪贴板写入，请手动选中复制", true);
    }
  }

  function syncRoleUI() {
    byId("admin-nav").classList.toggle("hidden", !state.isAdmin);
    byId("open-login-btn").classList.toggle("hidden", state.isAdmin);
    byId("logout-btn").classList.toggle("hidden", !state.isAdmin);
    byId("privacy-text").textContent = state.isAdmin
      ? `管理员：${state.user?.username || "admin"}`
      : "仅本人可见";
    byId("jobs-panel-sub").textContent = state.isAdmin
      ? "保留全站历史改写记录与前后全文，选择一项在上方查看对照；中断的任务可以续跑。"
      : "保留本人历史改写记录与前后全文，选择一项在上方查看对照；中断的任务可以续跑。";
  }

  function switchView(viewName) {
    if (viewName === "settings" && !state.isAdmin) {
      openLoginModal();
      return;
    }
    state.activeView = viewName;
    byId("view-workbench").classList.toggle("hidden", viewName !== "workbench");
    byId("view-settings").classList.toggle("hidden", viewName !== "settings");
    document.querySelectorAll("#admin-nav [data-view]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.view === viewName);
    });
    if (viewName === "settings") {
      stopPolling();
      loadSettingsAndUsage();
    } else if (state.currentJobId) {
      loadJobDetail(state.currentJobId, true);
    }
  }

  function openLoginModal() {
    byId("login-error").classList.add("hidden");
    byId("login-password").value = "";
    byId("login-modal").classList.remove("hidden");
    if (!byId("login-username").value.trim()) {
      byId("login-username").focus();
    } else {
      byId("login-password").focus();
    }
  }

  function closeLoginModal() {
    byId("login-modal").classList.add("hidden");
  }

  async function bootstrap() {
    try {
      const auth = await apiFetch("/api/auth/me");
      state.user = auth.user || null;
      state.isAdmin = Boolean(auth.is_admin);
      state.csrfToken = auth.csrf_token || "";
      syncRoleUI();
      await Promise.all([refreshHealthPill(), loadHistory()]);
      switchView("workbench");
    } catch (err) {
      showToast(err.message || "初始化工作台失败", true);
    }
  }

  async function refreshHealthPill() {
    const pill = byId("provider-pill");
    if (!state.isAdmin) {
      pill.classList.add("hidden");
      return;
    }
    try {
      const status = await apiFetch("/api/status");
      pill.classList.remove("hidden");
      if (status.provider === "openai_compatible") {
        pill.textContent = "外部 HTTPS 模型";
        pill.className = "pill pill-accent";
      } else {
        pill.textContent = "离线模拟引擎";
        pill.className = "pill pill-neutral";
      }
    } catch {
      pill.classList.add("hidden");
    }
  }

  function stopPolling() {
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
  }

  function schedulePollingIfNeeded(job) {
    const jobRunning = ["queued", "round1", "round2", "validating", "pausing"].includes(job.status);
    if (jobRunning && state.activeView === "workbench") {
      if (!state.pollTimer) {
        state.pollTimer = setInterval(async () => {
          if (state.currentJobId) {
            await Promise.all([loadJobDetail(state.currentJobId, true), loadHistory(true)]);
          }
        }, 1200);
      }
    } else {
      stopPolling();
    }
  }

  /* 字词级差异高亮（按段落对齐，红=原文删改，绿=改写新增/替换） */
  function tokenizeForDiff(text, coarse = false) {
    if (!text) return [];
    if (coarse) {
      return text.match(/[^，。；！？,.;!?\n]+[，。；！？,.;!?\n]*|[，。；！？,.;!?\n]+/g) || [text];
    }
    return text.match(/[A-Za-z0-9_./%-]+|[\u4e00-\u9fff]|\s+|./g) || [text];
  }

  function diffTokenArrays(tokensA, tokensB) {
    const n = tokensA.length;
    const m = tokensB.length;
    const dp = Array.from({ length: n + 1 }, () => new Uint16Array(m + 1));
    for (let i = n - 1; i >= 0; i -= 1) {
      const aVal = tokensA[i];
      const row = dp[i];
      const nextRow = dp[i + 1];
      for (let j = m - 1; j >= 0; j -= 1) {
        if (aVal === tokensB[j]) {
          row[j] = nextRow[j + 1] + 1;
        } else {
          row[j] = nextRow[j] >= row[j + 1] ? nextRow[j] : row[j + 1];
        }
      }
    }

    const leftRuns = [];
    const rightRuns = [];
    const pushRun = (arr, kind, text) => {
      if (!text) return;
      const last = arr[arr.length - 1];
      if (last && last.kind === kind) {
        last.text += text;
      } else {
        arr.push({ kind, text });
      }
    };

    let i = 0;
    let j = 0;
    while (i < n && j < m) {
      if (tokensA[i] === tokensB[j]) {
        pushRun(leftRuns, "same", tokensA[i]);
        pushRun(rightRuns, "same", tokensB[j]);
        i += 1;
        j += 1;
      } else if (dp[i + 1][j] >= dp[i][j + 1]) {
        pushRun(leftRuns, "del", tokensA[i]);
        i += 1;
      } else {
        pushRun(rightRuns, "add", tokensB[j]);
        j += 1;
      }
    }
    while (i < n) {
      pushRun(leftRuns, "del", tokensA[i]);
      i += 1;
    }
    while (j < m) {
      pushRun(rightRuns, "add", tokensB[j]);
      j += 1;
    }
    return { leftRuns, rightRuns };
  }

  function diffParagraphPair(origPara, outPara) {
    if (origPara === outPara) {
      return {
        leftRuns: origPara ? [{ kind: "same", text: origPara }] : [],
        rightRuns: outPara ? [{ kind: "same", text: outPara }] : [],
      };
    }
    if (!origPara) {
      return { leftRuns: [], rightRuns: [{ kind: "add", text: outPara }] };
    }
    if (!outPara) {
      return { leftRuns: [{ kind: "del", text: origPara }], rightRuns: [] };
    }
    let tokensA = tokenizeForDiff(origPara, false);
    let tokensB = tokenizeForDiff(outPara, false);
    if (tokensA.length * tokensB.length > 260000) {
      tokensA = tokenizeForDiff(origPara, true);
      tokensB = tokenizeForDiff(outPara, true);
    }
    if (tokensA.length * tokensB.length > 260000) {
      return {
        leftRuns: [{ kind: "del", text: origPara }],
        rightRuns: [{ kind: "add", text: outPara }],
      };
    }
    return diffTokenArrays(tokensA, tokensB);
  }

  function appendRunsToEl(el, runs) {
    runs.forEach((run) => {
      if (run.kind === "same") {
        el.appendChild(document.createTextNode(run.text));
      } else {
        const mark = document.createElement("mark");
        mark.className = run.kind === "del" ? "diff-del" : "diff-add";
        mark.textContent = run.text;
        el.appendChild(mark);
      }
    });
  }

  function splitNonEmptyParagraphs(text) {
    return (text || "")
      .split("\n")
      .map((line) => line.trim())
      .filter((line) => line.length > 0);
  }

  function formatBytes(bytes) {
    if (!Number.isFinite(bytes) || bytes < 0) return "0 B";
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
  }

  function updateInputMeta() {
    if (state.inputMode === "file") {
      if (state.selectedFile) {
        byId("input-char-count").textContent = formatBytes(state.selectedFile.size);
      } else {
        byId("input-char-count").textContent = "未选择文件";
      }
      byId("clear-input-btn").classList.add("hidden");
      return;
    }
    const val = byId("job-text").value;
    const paras = splitNonEmptyParagraphs(val).length;
    byId("input-char-count").textContent = `${paras} 段 · ${val.length} 字`;
    byId("clear-input-btn").classList.toggle("hidden", val.length === 0);
  }

  function setInputMode(mode) {
    state.inputMode = mode === "file" ? "file" : "text";
    const isFile = state.inputMode === "file";
    byId("source-text-panel").classList.toggle("hidden", isFile);
    byId("source-file-panel").classList.toggle("hidden", !isFile);
    byId("tab-source-text").classList.toggle("active", !isFile);
    byId("tab-source-text").setAttribute("aria-selected", String(!isFile));
    byId("tab-source-file").classList.toggle("active", isFile);
    byId("tab-source-file").setAttribute("aria-selected", String(isFile));
    updateInputMeta();
  }

  function setSelectedFile(file) {
    if (!file) {
      state.selectedFile = null;
      byId("job-file").value = "";
      byId("selected-file-card").classList.add("hidden");
      byId("file-dropzone").classList.remove("hidden");
      updateInputMeta();
      return;
    }
    const name = file.name || "";
    const ext = name.includes(".") ? name.slice(name.lastIndexOf(".")).toLowerCase() : "";
    if (![".docx", ".pdf", ".txt", ".md"].includes(ext)) {
      showToast(`暂不支持 ${ext || "该格式"}，请选择 .docx、.pdf、.txt 或 .md 文件`, true);
      return;
    }
    if (file.size > 20 * 1024 * 1024) {
      showToast("文件体积超过 20 MB 上限，请拆分后导入", true);
      return;
    }
    state.selectedFile = file;
    const extLabel = ext.replace(".", "").toUpperCase() || "FILE";
    const tipMap = {
      DOCX: "导出 DOCX 时将自动保留原文档排版与表格样式",
      PDF: "将自动提取可编辑正文并智能合并 PDF 断行，完成后可导出 DOCX",
      TXT: "将按自然段无损分块，完成后可导出 DOCX 或逐段复制",
      MD: "将按自然段无损分块，完成后可导出 DOCX 或逐段复制",
    };
    byId("selected-file-badge").textContent = extLabel;
    byId("selected-file-name").textContent = name;
    byId("selected-file-meta").textContent = `${formatBytes(file.size)} · ${tipMap[extLabel] || "已就绪"}`;
    byId("file-dropzone").classList.add("hidden");
    byId("selected-file-card").classList.remove("hidden");
    updateInputMeta();
  }

  function calcEditRatioFromRuns(leftRuns, rightRuns) {
    let sameChars = 0;
    let delChars = 0;
    let addChars = 0;
    leftRuns.forEach((r) => {
      if (r.kind === "same") sameChars += r.text.length;
      else delChars += r.text.length;
    });
    rightRuns.forEach((r) => {
      if (r.kind === "add") addChars += r.text.length;
    });
    const denom = sameChars + Math.max(delChars, addChars);
    if (denom <= 0) return 0;
    return Math.min(1, Math.max(delChars, addChars) / denom);
  }

  function formatDuration(startIso, endIso) {
    if (!startIso) return "";
    const startMs = Date.parse(startIso);
    const endMs = endIso ? Date.parse(endIso) : Date.now();
    if (Number.isNaN(startMs) || Number.isNaN(endMs) || endMs < startMs) return "";
    const sec = Math.max(1, Math.round((endMs - startMs) / 1000));
    if (sec < 60) return `${sec} 秒`;
    const mins = Math.floor(sec / 60);
    const rem = sec % 60;
    return `${mins} 分 ${rem} 秒`;
  }

  function collectFactWarnings(chunks) {
    const factCodes = new Set([
      "date_mismatch",
      "number_mismatch",
      "citation_mismatch",
      "quote_changed",
      "identifier_missing",
    ]);
    const list = [];
    (chunks || []).forEach((chunk) => {
      (chunk.warnings || []).forEach((w) => {
        if (factCodes.has(w.code)) {
          list.push(w);
        }
      });
    });
    return list;
  }

  function renderParagraphComparison(job, chunks) {
    const rowsWrap = byId("detail-compare-rows");
    const badgesWrap = byId("detail-quality-badges");
    rowsWrap.innerHTML = "";
    badgesWrap.innerHTML = "";

    const origText = job.input_text || "";
    const outText = job.output_text || "";
    const origParas = splitNonEmptyParagraphs(origText);
    const outParas = splitNonEmptyParagraphs(outText);

    byId("detail-original-meta").textContent = `${origParas.length} 段 · ${origText.length} 字`;
    byId("detail-output-meta").textContent = outText
      ? `${outParas.length} 段 · ${outText.length} 字`
      : "处理中…";

    const maxCount = Math.max(origParas.length, outParas.length, 1);
    const hasOutput = outParas.length > 0;
    let totalSame = 0;
    let totalChanged = 0;

    for (let idx = 0; idx < maxCount; idx += 1) {
      const pOrig = origParas[idx] || "";
      const pOut = outParas[idx] || "";

      const row = document.createElement("div");
      row.className = "compare-row";

      const leftWrap = document.createElement("div");
      leftWrap.className = "compare-cell-wrap";
      const leftCell = document.createElement("div");
      leftCell.className = "cell";
      const leftBody = document.createElement("div");
      leftBody.className = "cell-body";
      const leftNum = document.createElement("span");
      leftNum.className = "cell-num";
      leftNum.textContent = String(idx + 1);
      leftBody.appendChild(leftNum);

      const rightWrap = document.createElement("div");
      rightWrap.className = "compare-cell-wrap compare-cell-wrap-result";
      const rightCell = document.createElement("div");
      rightCell.className = hasOutput && pOut ? "cell" : "cell pending";
      const rightBody = document.createElement("div");
      rightBody.className = "cell-body";
      const rightNum = document.createElement("span");
      rightNum.className = "cell-num";
      rightNum.textContent = String(idx + 1);
      rightBody.appendChild(rightNum);

      let paraEditRatio = 0;
      if (!hasOutput) {
        leftBody.appendChild(document.createTextNode(pOrig || "（空段）"));
        rightBody.appendChild(document.createTextNode("正在生成改写结果，请稍候…"));
      } else {
        const { leftRuns, rightRuns } = diffParagraphPair(pOrig, pOut);
        paraEditRatio = calcEditRatioFromRuns(leftRuns, rightRuns);
        let pSame = 0;
        let pDel = 0;
        let pAdd = 0;
        leftRuns.forEach((r) => {
          if (r.kind === "same") pSame += r.text.length;
          else pDel += r.text.length;
        });
        rightRuns.forEach((r) => {
          if (r.kind === "add") pAdd += r.text.length;
        });
        totalSame += pSame;
        totalChanged += Math.max(pDel, pAdd);

        if (leftRuns.length) {
          appendRunsToEl(leftBody, leftRuns);
        } else {
          leftBody.appendChild(document.createTextNode("（无对应原文段）"));
        }
        if (rightRuns.length) {
          appendRunsToEl(rightBody, rightRuns);
        } else {
          rightBody.appendChild(document.createTextNode("等待处理…"));
        }
      }

      leftCell.appendChild(leftBody);
      rightCell.appendChild(rightBody);

      if (hasOutput && pOut) {
        const foot = document.createElement("div");
        foot.className = "cell-foot";
        const metrics = document.createElement("div");
        metrics.className = "cell-foot-metrics";
        const deltaPct = pOrig.length > 0 ? Math.round(((pOut.length - pOrig.length) / pOrig.length) * 100) : 0;
        const sign = deltaPct > 0 ? "+" : "";
        metrics.textContent = `${pOrig.length} → ${pOut.length} 字（${sign}${deltaPct}%）· 改幅 ${Math.round(paraEditRatio * 100)}%`;

        const copyBtn = document.createElement("button");
        copyBtn.type = "button";
        copyBtn.className = "cell-copy-btn";
        copyBtn.textContent = "复制本段";
        copyBtn.addEventListener("click", () => copyTextWithToast(pOut, `第 ${idx + 1} 段`));

        foot.append(metrics, copyBtn);
        rightCell.appendChild(foot);
      }

      leftWrap.appendChild(leftCell);
      rightWrap.appendChild(rightCell);
      row.append(leftWrap, rightWrap);
      rowsWrap.appendChild(row);
    }

    if (hasOutput && origText.length > 0) {
      const lenPct = (((outText.length - origText.length) / origText.length) * 100).toFixed(1);
      const sign = Number(lenPct) > 0 ? "+" : "";
      const overallDenom = totalSame + totalChanged;
      const overallEditPct = overallDenom > 0 ? Math.round((totalChanged / overallDenom) * 100) : 0;

      const ratioPill = document.createElement("span");
      ratioPill.className = "pill pill-accent tabular";
      ratioPill.textContent = `字数 ${sign}${lenPct}% · 改写幅度 ${overallEditPct}%`;
      badgesWrap.appendChild(ratioPill);

      if (job.status === "completed") {
        const factWarnings = collectFactWarnings(chunks);
        const guardTag = document.createElement("span");
        if (factWarnings.length === 0) {
          guardTag.className = "tag tag-ok";
          guardTag.textContent = "✓ 事实 / 数值 / 引文一致";
        } else {
          guardTag.className = "tag tag-run";
          guardTag.textContent = `⚠ ${factWarnings.length} 处数值/引文变动`;
          guardTag.title = factWarnings
            .map((w) => {
              const detail = [...(w.missing || []).map((x) => `漏:${x}`), ...(w.added || []).map((x) => `增:${x}`)].join(" ");
              return detail ? `${w.message}（${detail}）` : w.message;
            })
            .join("\n");
        }
        badgesWrap.appendChild(guardTag);
      }
    }
  }

  async function selectJob(jobId, scrollToCompare = false) {
    state.currentJobId = jobId;
    if (!state.isAdmin && jobId) {
      window.sessionStorage.setItem("aigc_guest_last_job", jobId);
    }
    renderHistoryRows();
    await loadJobDetail(jobId);
    if (scrollToCompare) {
      byId("compare-panel").scrollIntoView({ behavior: "smooth", block: "start" });
    }
  }

  async function loadJobDetail(jobId, silent = false) {
    try {
      const data = await apiFetch(`/api/jobs/${encodeURIComponent(jobId)}`);
      state.currentJobData = data;
      renderComparePanel(data);
      schedulePollingIfNeeded(data.job);
    } catch (err) {
      stopPolling();
      if (!silent) showToast(err.message, true);
    }
  }

  function renderComparePanel(data) {
    const { job, chunks } = data;
    byId("compare-panel").classList.remove("hidden");
    setStatusTag(byId("detail-status-badge"), job.status);
    byId("detail-id-code").textContent = `#${String(job.id || "").replace(/^job_/, "")}`;

    const totalTok = (job.usage?.input_tokens || 0) + (job.usage?.output_tokens || 0);
    const elapsedText = formatDuration(job.started_at || job.created_at, job.finished_at);
    const srcLabel = job.meta?.filename
      ? `${job.source_type.toUpperCase()}（${job.meta.filename}${job.meta.page_count ? ` · ${job.meta.page_count} 页` : ""}）`
      : job.source_type === "text"
        ? "粘贴正文"
        : job.source_type.toUpperCase();
    const metaParts = [
      `来源：${srcLabel}`,
      `创建：${formatTime(job.created_at)}`,
      `分块：${job.completed_chunks}/${job.total_chunks}`,
    ];
    if (elapsedText && job.status === "completed") metaParts.push(`耗时：${elapsedText}`);
    if (totalTok > 0) metaParts.push(`Token：${totalTok}`);
    byId("detail-meta-line").textContent = metaParts.join(" · ");

    const pct = job.total_chunks > 0 ? Math.round((job.completed_chunks / job.total_chunks) * 100) : 0;
    const isRunning = ["queued", "round1", "round2", "validating", "pausing"].includes(job.status);
    const stageLabels = {
      queued: "等待队列调度中",
      round1: "第 1 轮过程化展开重构中",
      round2: "第 2 轮均衡复核防反弹中",
      validating: "事实与数值一致性校验中",
      pausing: "正在暂停当前任务",
    };
    const stageDesc = stageLabels[job.status] || "处理中";
    byId("detail-progress-section").classList.toggle("hidden", !isRunning);
    byId("detail-progress-bar").style.width = `${Math.min(100, pct)}%`;
    const runningElapsed = isRunning ? formatDuration(job.started_at || job.created_at, null) : "";
    byId("detail-progress-text").textContent = `${stageDesc} · ${job.completed_chunks} / ${job.total_chunks} 块（${pct}%）${runningElapsed ? ` · 已用 ${runningElapsed}` : ""}`;
    byId("detail-usage-text").textContent = `Token：${totalTok}`;

    const errBanner = byId("detail-error-banner");
    if (job.error_message) {
      errBanner.textContent = job.error_message;
      errBanner.classList.remove("hidden");
    } else {
      errBanner.classList.add("hidden");
    }

    const canPause = ["queued", "round1", "round2", "validating"].includes(job.status);
    const canResume = ["paused", "failed"].includes(job.status);
    const canCancel = !["completed", "cancelled"].includes(job.status);
    byId("btn-pause").classList.toggle("hidden", !canPause);
    byId("btn-resume").classList.toggle("hidden", !canResume);
    byId("btn-cancel").classList.toggle("hidden", !canCancel);

    byId("btn-copy-original").disabled = !job.input_text;
    byId("btn-copy-fulltext").disabled = !job.output_text;
    byId("btn-export-docx").disabled = !job.output_text;

    renderParagraphComparison(job, chunks);
  }

  async function loadHistory(silent = false) {
    try {
      const queryText = encodeURIComponent(byId("history-search").value.trim());
      const statusVal = encodeURIComponent(byId("history-status").value);
      const jobsData = await apiFetch(`/api/jobs?status=${statusVal}&q=${queryText}`);
      state.jobs = jobsData.jobs || [];
      renderHistoryRows();
      if (state.currentJobId && !state.jobs.some((j) => j.id === state.currentJobId)) {
        if (!queryText && statusVal === "all") {
          state.currentJobId = null;
          state.currentJobData = null;
          byId("compare-panel").classList.add("hidden");
        }
      }
      if (!state.currentJobId && state.jobs.length > 0 && !silent) {
        await selectJob(state.jobs[0].id, false);
      }
    } catch (err) {
      if (!silent) showToast(err.message, true);
    }
  }

  function renderHistoryRows() {
    const listEl = byId("history-list");
    listEl.innerHTML = "";
    if (state.jobs.length === 0) {
      const empty = document.createElement("div");
      empty.className = "job-empty";
      empty.textContent = "暂无历史任务记录，请在上方粘贴正文开始改写。";
      listEl.appendChild(empty);
      return;
    }

    state.jobs.forEach((job) => {
      const row = document.createElement("div");
      row.className = `job-row${state.currentJobId === job.id ? " active" : ""}`;
      row.setAttribute("role", "button");
      row.tabIndex = 0;
      if (state.currentJobId === job.id) {
        row.setAttribute("aria-current", "true");
      }

      const idSpan = document.createElement("span");
      idSpan.className = "job-row-id";
      idSpan.textContent = shortJobId(job.id);

      const statusTag = createStatusTag(job.status);

      const metaSpan = document.createElement("span");
      metaSpan.className = "job-row-meta";
      const srcTag = job.source_type && job.source_type !== "text" ? `${job.source_type.toUpperCase()} · ` : "";
      metaSpan.textContent = `${srcTag}${job.input_chars || 0} 字 · ${job.completed_chunks}/${job.total_chunks} 块`;

      const timeSpan = document.createElement("span");
      timeSpan.className = "job-row-time";
      timeSpan.textContent = formatTime(job.created_at);

      const previewSpan = document.createElement("span");
      previewSpan.className = "job-row-preview";
      previewSpan.textContent = job.input_preview || job.title;

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "btn btn-danger-ghost btn-xs";
      delBtn.textContent = "删除";
      delBtn.addEventListener("click", async (evt) => {
        evt.stopPropagation();
        if (!window.confirm(`确认删除历史记录 ${shortJobId(job.id)}？`)) return;
        try {
          await apiFetch(`/api/jobs/${encodeURIComponent(job.id)}`, { method: "DELETE" });
          if (state.currentJobId === job.id) {
            state.currentJobId = null;
            state.currentJobData = null;
            byId("compare-panel").classList.add("hidden");
          }
          showToast("历史记录已删除");
          await loadHistory();
        } catch (err) {
          showToast(err.message, true);
        }
      });

      const activate = () => selectJob(job.id, true);
      row.addEventListener("click", activate);
      row.addEventListener("keydown", (evt) => {
        if (evt.key === "Enter" || evt.key === " ") {
          evt.preventDefault();
          activate();
        }
      });

      row.append(idSpan, statusTag, metaSpan, timeSpan, previewSpan, delBtn);
      listEl.appendChild(row);
    });
  }

  /* 管理员设置 */
  async function loadSettingsAndUsage() {
    try {
      const [data, usageData] = await Promise.all([
        apiFetch("/api/settings"),
        apiFetch("/api/usage"),
      ]);
      byId("stat-calls").textContent = String(usageData.calls || 0);
      byId("stat-in").textContent = String(usageData.input_tokens || 0);
      byId("stat-out").textContent = String(usageData.output_tokens || 0);
      byId("stat-total").textContent = String(usageData.total_tokens || 0);

      state.settingsData = data;
      const modelCfg = data.model;
      byId("set-provider").value = modelCfg.provider || "mock";
      byId("set-model-name").value = modelCfg.model_name || "";
      byId("set-base-url").value = modelCfg.base_url || "";
      byId("set-api-key").value = "";
      byId("api-key-status").textContent = modelCfg.has_api_key ? `已配置（${modelCfg.masked_api_key}）` : "未配置";
      byId("set-connect-timeout").value = modelCfg.connect_timeout;
      byId("set-response-timeout").value = modelCfg.response_timeout;
      byId("set-max-retries").value = modelCfg.max_retries;
      byId("set-concurrency").value = modelCfg.concurrency;
      syncPromptEditor();
    } catch (err) {
      showToast(err.message, true);
    }
  }

  function syncPromptEditor() {
    if (!state.settingsData || !state.settingsData.prompts) return;
    const rno = byId("prompt-round-select").value;
    const item = (state.settingsData.prompts[DEFAULT_PROFILE_ID] || {})[rno] || {};
    byId("prompt-version-info").textContent = item.version ? `v${item.version} · ${formatTime(item.updated_at)}` : "v1";
    byId("prompt-content-editor").value = item.content || "";
  }

  function bindEvents() {
    byId("open-login-btn").addEventListener("click", openLoginModal);
    byId("login-modal-close").addEventListener("click", closeLoginModal);
    byId("login-modal").addEventListener("click", (evt) => {
      if (evt.target === byId("login-modal")) closeLoginModal();
    });
    document.addEventListener("keydown", (evt) => {
      if (evt.key === "Escape" && !byId("login-modal").classList.contains("hidden")) {
        closeLoginModal();
      }
    });

    byId("login-form").addEventListener("submit", async (evt) => {
      evt.preventDefault();
      const errEl = byId("login-error");
      errEl.classList.add("hidden");
      const btn = byId("login-submit");
      btn.disabled = true;
      try {
        const data = await apiFetch("/api/auth/login", {
          method: "POST",
          body: {
            username: byId("login-username").value.trim(),
            password: byId("login-password").value,
          },
        });
        state.user = data.user;
        state.isAdmin = true;
        state.csrfToken = data.csrf_token;
        state.currentJobId = null;
        state.currentJobData = null;
        byId("compare-panel").classList.add("hidden");
        closeLoginModal();
        syncRoleUI();
        showToast("已登录管理员账号");
        await Promise.all([refreshHealthPill(), loadHistory()]);
      } catch (err) {
        errEl.textContent = err.message;
        errEl.classList.remove("hidden");
      } finally {
        btn.disabled = false;
      }
    });

    byId("logout-btn").addEventListener("click", async () => {
      try {
        await apiFetch("/api/auth/logout", { method: "POST" });
      } catch {
        // ignore
      }
      state.isAdmin = false;
      state.currentJobId = null;
      state.currentJobData = null;
      byId("compare-panel").classList.add("hidden");
      showToast("已退出管理员模式，返回游客工作台");
      await bootstrap();
    });

    document.querySelectorAll("#admin-nav [data-view]").forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.dataset.view));
    });
    byId("back-to-workbench-btn").addEventListener("click", () => switchView("workbench"));

    byId("tab-source-text").addEventListener("click", () => setInputMode("text"));
    byId("tab-source-file").addEventListener("click", () => setInputMode("file"));

    const fileInput = byId("job-file");
    const dropzone = byId("file-dropzone");
    const openPicker = () => fileInput.click();
    dropzone.addEventListener("click", openPicker);
    dropzone.addEventListener("keydown", (evt) => {
      if (evt.key === "Enter" || evt.key === " ") {
        evt.preventDefault();
        openPicker();
      }
    });
    byId("change-file-btn").addEventListener("click", openPicker);
    byId("remove-file-btn").addEventListener("click", () => setSelectedFile(null));
    fileInput.addEventListener("change", () => {
      const f = fileInput.files && fileInput.files[0];
      if (f) setSelectedFile(f);
    });

    ["dragenter", "dragover"].forEach((evName) => {
      dropzone.addEventListener(evName, (evt) => {
        evt.preventDefault();
        dropzone.classList.add("dragover");
      });
    });
    ["dragleave", "drop"].forEach((evName) => {
      dropzone.addEventListener(evName, (evt) => {
        evt.preventDefault();
        dropzone.classList.remove("dragover");
      });
    });
    dropzone.addEventListener("drop", (evt) => {
      const f = evt.dataTransfer?.files && evt.dataTransfer.files[0];
      if (f) setSelectedFile(f);
    });

    byId("job-text").addEventListener("input", updateInputMeta);
    byId("clear-input-btn").addEventListener("click", () => {
      byId("job-text").value = "";
      updateInputMeta();
      byId("job-text").focus();
    });

    byId("create-job-form").addEventListener("submit", async (evt) => {
      evt.preventDefault();
      const submitBtn = byId("create-job-submit");
      const statEl = byId("submit-status");
      submitBtn.disabled = true;
      statEl.textContent = state.inputMode === "file" ? "正在解析文档并提交…" : "正在提交…";
      try {
        const idemKey = randomKey();
        let resp;
        if (state.inputMode === "file") {
          if (!state.selectedFile) {
            throw new Error("请先选择或拖入需要改写的 DOCX / PDF / TXT 文档");
          }
          const formData = new FormData();
          formData.append("file", state.selectedFile);
          resp = await apiFetch("/api/jobs", {
            method: "POST",
            headers: { "Idempotency-Key": idemKey },
            body: formData,
          });
          setSelectedFile(null);
        } else {
          const text = byId("job-text").value;
          if (!text.trim()) {
            throw new Error("请先输入需要改写的正文");
          }
          resp = await apiFetch("/api/jobs", {
            method: "POST",
            headers: { "Idempotency-Key": idemKey },
            body: {
              text,
            },
          });
        }
        statEl.textContent = "";
        showToast("已提交改写任务");
        await loadHistory(true);
        await selectJob(resp.job.id, true);
      } catch (err) {
        statEl.textContent = "";
        showToast(err.message, true);
      } finally {
        submitBtn.disabled = false;
      }
    });

    ["pause", "resume", "cancel"].forEach((act) => {
      byId(`btn-${act}`).addEventListener("click", async () => {
        if (!state.currentJobId) return;
        try {
          await apiFetch(`/api/jobs/${encodeURIComponent(state.currentJobId)}/${act}`, { method: "POST" });
          showToast(act === "pause" ? "已发送暂停请求" : act === "resume" ? "任务已继续排队" : "任务已取消");
          await Promise.all([loadJobDetail(state.currentJobId), loadHistory(true)]);
        } catch (err) {
          showToast(err.message, true);
        }
      });
    });

    byId("btn-export-docx").addEventListener("click", () => {
      if (!state.currentJobId) return;
      window.location.href = `/api/jobs/${encodeURIComponent(state.currentJobId)}/export?format=docx`;
    });

    byId("btn-copy-original").addEventListener("click", async () => {
      const text = state.currentJobData?.job?.input_text || "";
      await copyTextWithToast(text, "原文");
    });

    byId("btn-copy-fulltext").addEventListener("click", async () => {
      const text = state.currentJobData?.job?.output_text || "";
      await copyTextWithToast(text, "修改后文章");
    });

    byId("refresh-history-btn").addEventListener("click", () => loadHistory());
    byId("history-status").addEventListener("change", () => loadHistory());
    byId("history-search").addEventListener("input", () => {
      clearTimeout(window.__histSearchTimer);
      window.__histSearchTimer = setTimeout(() => loadHistory(), 250);
    });

    byId("settings-model-form").addEventListener("submit", async (evt) => {
      evt.preventDefault();
      try {
        const payload = {
          provider: byId("set-provider").value,
          model_name: byId("set-model-name").value.trim(),
          base_url: byId("set-base-url").value.trim(),
          connect_timeout: Number(byId("set-connect-timeout").value),
          response_timeout: Number(byId("set-response-timeout").value),
          max_retries: Number(byId("set-max-retries").value),
          concurrency: Number(byId("set-concurrency").value),
        };
        const rawKey = byId("set-api-key").value.trim();
        if (rawKey) payload.api_key = rawKey;
        await apiFetch("/api/settings", { method: "PUT", body: payload });
        showToast("模型设置已保存");
        await Promise.all([loadSettingsAndUsage(), refreshHealthPill()]);
      } catch (err) {
        showToast(err.message, true);
      }
    });

    byId("btn-clear-key").addEventListener("click", async () => {
      if (!window.confirm("确认清除已保存的外部模型 API Key？")) return;
      try {
        await apiFetch("/api/settings", {
          method: "PUT",
          body: {
            provider: byId("set-provider").value,
            model_name: byId("set-model-name").value.trim(),
            base_url: byId("set-base-url").value.trim(),
            clear_api_key: true,
          },
        });
        showToast("API Key 已清除");
        await loadSettingsAndUsage();
      } catch (err) {
        showToast(err.message, true);
      }
    });

    byId("btn-test-model").addEventListener("click", async () => {
      const btn = byId("btn-test-model");
      const outEl = byId("model-test-result");
      btn.disabled = true;
      outEl.className = "muted-sm";
      outEl.textContent = "正在检测接口连通性…";
      outEl.classList.remove("hidden");
      try {
        const res = await apiFetch("/api/settings/test-model", { method: "POST" });
        const msg = res.message || "模型连通正常";
        outEl.className = "muted-sm test-result-ok";
        outEl.textContent = `✓ ${msg}`;
        showToast(msg);
      } catch (err) {
        outEl.className = "muted-sm test-result-err";
        outEl.textContent = `✕ ${err.message}`;
        showToast(err.message, true);
      } finally {
        btn.disabled = false;
      }
    });

    byId("prompt-round-select").addEventListener("change", syncPromptEditor);

    byId("btn-save-prompt").addEventListener("click", async () => {
      try {
        await apiFetch("/api/settings/prompts", {
          method: "PUT",
          body: {
            profile_id: DEFAULT_PROFILE_ID,
            round_no: Number(byId("prompt-round-select").value),
            content: byId("prompt-content-editor").value,
          },
        });
        showToast("提示词已保存并更新版本");
        await loadSettingsAndUsage();
      } catch (err) {
        showToast(err.message, true);
      }
    });

    byId("password-form").addEventListener("submit", async (evt) => {
      evt.preventDefault();
      try {
        await apiFetch("/api/auth/password", {
          method: "POST",
          body: {
            current_password: byId("pw-current").value,
            new_password: byId("pw-new").value,
          },
        });
        byId("pw-current").value = "";
        byId("pw-new").value = "";
        showToast("管理员密码已更新");
      } catch (err) {
        showToast(err.message, true);
      }
    });
  }

  bindEvents();
  bootstrap();
})();
