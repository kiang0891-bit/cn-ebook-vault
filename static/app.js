/* 全点位电子图书馆中控台 v3.5 前端交互引擎 */
(function () {
  const TOPIC_TAGS = new Set();
  const DEFAULTS = {
    q: "", tag_mode: "and", node: "all", category: "", sub_category: "", format: "",
    reading_status: "", sort: "title_asc", page: "1", page_size: "50",
  };
  const SORT_TYPES = ["title_asc", "id_desc", "size_desc", "size_asc", "category_asc"];
  const READ_STATES = ["", "active", "want", "reading", "done"];
  const MAX_BATCH_BOOKS = 500;
  const CATALOG_CONTROLS = ["btnQuickSync", "btnDashFullRefresh", "btnDashTagsOnly", "btnSaveTagRules", "btnExecuteIngest"];
  const INGEST_CONTROLS = ["ingestDirInput", "btnPickFolder", "btnScanIngest", "btnExecuteIngest", "chkIngestToggleAll",
    "btnSelectAllNew", "chkSyncExcelAfterIngest", "chkQuarantineSkippedDups"];
  const activeOperations = new Map();
  const controlLocks = new WeakMap();
  const activeConversions = new Set();
  let searchTimer;
  let pendingBooks;

  const state = {
    statusData: null,
    books: [],
    total: 0,
    totalPages: 1,
    query: queryFromUrl(),
    selectedBooks: new Map(),
    selectionScope: "",
    selectionPending: false,
    activeTab: "library",
    drawerBusy: false,
    drawerOpener: null,
    drawerBaseline: "",
    drawerMoveBaseline: "",
    drawerPosition: 0,
    currentBook: null,
    drawerExcluded: new Set(),
    ingestItems: [],
    ingestSourceDir: "~/Downloads",
    tagRulesDoc: null,
    tagRuleCounts: {},
    selectedRuleTag: "",
  };

  function $(id) {
    return document.getElementById(id);
  }

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function highlightText(text, query) {
    text = String(text ?? "");
    const tokens = query.split(/\s+/).filter((token) => token && !token.startsWith("-"))
      .map((token) => token.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
    if (!tokens.length) return esc(text);
    let html = "";
    let end = 0;
    for (const match of text.matchAll(new RegExp(tokens.join("|"), "gi"))) {
      html += esc(text.slice(end, match.index)) + "<mark>" + esc(match[0]) + "</mark>";
      end = match.index + match[0].length;
    }
    return html + esc(text.slice(end));
  }

  function queryFromUrl() {
    const params = new URLSearchParams(location.search);
    const get = (key) => params.get(key) ?? DEFAULTS[key];
    const page = Number(get("page"));
    const pageSize = Number(get("page_size"));
    return {
      q: get("q"),
      includeTags: new Set(splitWords(params.get("include_tags") || "")),
      excludeTags: new Set(splitWords(params.get("exclude_tags") || "")),
      tagMode: get("tag_mode") === "or" ? "or" : "and",
      node: ["all", "HDD", "MD", "阿里云盘", "夸克与百度"].includes(get("node")) ? get("node") : "all",
      category: get("category"),
      subCategory: get("sub_category"),
      format: get("format"),
      starred: params.get("starred") === "1",
      untagged: params.get("untagged") === "1",
      readingStatus: READ_STATES.includes(get("reading_status")) ? get("reading_status") : "",
      sort: SORT_TYPES.includes(get("sort")) ? get("sort") : "title_asc",
      page: Number.isSafeInteger(page) && page > 0 ? page : 1,
      pageSize: [50, 100, 200].includes(pageSize) ? pageSize : 50,
    };
  }

  function queryParams() {
    const q = state.query;
    const entries = {
      q: q.q, include_tags: Array.from(q.includeTags).join(","), exclude_tags: Array.from(q.excludeTags).join(","),
      tag_mode: q.tagMode, node: q.node, category: q.category, sub_category: q.subCategory, format: q.format,
      starred: q.starred ? "1" : "", untagged: q.untagged ? "1" : "", reading_status: q.readingStatus,
      sort: q.sort, page: String(q.page), page_size: String(q.pageSize),
    };
    return new URLSearchParams(Object.entries(entries).filter(([key, value]) => value && value !== DEFAULTS[key]));
  }

  function syncQueryUrl(params = queryParams()) {
    const query = params.toString();
    const next = location.pathname + (query ? "?" + query : "") + location.hash;
    if (next !== location.pathname + location.search + location.hash) {
      history.replaceState(history.state, "", next);
    }
  }

  function restoreGroupFocus(box, key) {
    if (!key) return;
    Array.from(box.querySelectorAll("[data-focus-key]")).find((el) => el.dataset.focusKey === key)?.focus();
  }

  function toast(msg, type = "info") {
    const wrap = $($("bookDrawer").open ? "drawerToastWrap" : "toastWrap");
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = msg;
    wrap.appendChild(el);
    setTimeout(() => {
      el.remove();
    }, 3400);
  }

  async function apiGet(url, options) {
    const res = await fetch(url, options);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.message || "请求失败 (" + res.status + ")");
    return data;
  }

  async function apiPost(url, body, background = false) {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(background ? { ...body, background: true } : (body || {})),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.ok === false) {
      if (data.cancelled) return data;
      throw new Error(data.message || "操作失败 (" + res.status + ")");
    }
    if (res.status === 202 && data.job_id) return pollJob(data.job_id);
    return data;
  }

  async function pollJob(id) {
    let errors = 0;
    for (;;) {
      await new Promise((resolve) => setTimeout(resolve, errors ? 1600 : 500));
      let job;
      try {
        job = await apiGet("/api/jobs/" + encodeURIComponent(id), { cache: "no-store" });
        errors = 0;
      } catch (err) {
        if (++errors >= 4) throw new Error("暂时无法查询后台任务状态。任务编号 " + id + "（" + err.message + "）");
        continue;
      }
      if (job.status === "succeeded") return job.result || {};
      if (job.status === "failed") throw new Error(job.message || "后台操作失败");
      if (job.status !== "queued" && job.status !== "running") throw new Error("后台任务状态不可用。任务编号 " + id);
    }
  }

  function showOperations() {
    const el = $("operationStatus");
    el.textContent = Array.from(activeOperations.values()).filter(Boolean).join(" · ");
    el.hidden = !el.textContent;
  }

  function startOperation(key, label, controlIds) {
    if (activeOperations.has(key)) return null;
    activeOperations.set(key, label);
    const controls = controlIds.map($);
    controls.forEach((el) => {
      const lock = controlLocks.get(el) || { count: 0, disabled: el.disabled };
      lock.count++;
      controlLocks.set(el, lock);
      el.disabled = true;
    });
    showOperations();
    return () => {
      activeOperations.delete(key);
      controls.forEach((el) => {
        const lock = controlLocks.get(el);
        if (--lock.count === 0) {
          el.disabled = lock.disabled;
          controlLocks.delete(el);
        }
      });
      showOperations();
    };
  }

  /* ==================== GLOBAL STATUS & SIDEBAR ==================== */
  let statusReqSeq = 0;

  async function loadStatus() {
    const seq = ++statusReqSeq;
    const data = await apiGet("/api/status");
    if (seq !== statusReqSeq) return;
    state.statusData = data;
    const st = data.stats;
    const hw = data.hardware;

    $("topSubStats").textContent = `总馆藏 ${st.total_books.toLocaleString()} 册 (${st.total_gb} GB) · 核心专题 ${st.tier1_books.toLocaleString()} 册 · 星标 ${st.starred_books} 册`;

    // Hardware indicators
    const sg = hw.seagate;
    const driveName = sg.label || "外接硬盘";
    $("dotSeagate").className = `dot ${sg.mounted ? "online" : "offline"}`;
    $("txtSeagate").textContent = sg.mounted
      ? `${driveName} 在线 (余 ${sg.free_gb} GB)`
      : `${driveName} 未挂载`;
    $("lblNodeHdd").textContent = `💾 ${driveName}`;
    $("txtMdVault").textContent = `MD 书库 (${hw.md_vault.count} 篇)`;

    // Refresh dynamic topic tags from active dictionary
    TOPIC_TAGS.clear();
    (data.tags_by_dimension["核心研究专题"] || []).forEach((t) => TOPIC_TAGS.add(t.name));
    renderQuickTagPresets(data.all_tag_counts || {});

    // Sidebar counts
    $("cntAll").textContent = st.total_books;
    $("cntStarred").textContent = st.starred_books;
    const readingCnt = (st.reading_status.want || 0) + (st.reading_status.reading || 0);
    $("cntReading").textContent = readingCnt;
    $("cntMd").textContent = st.md_matched_books;
    $("cntUntagged").textContent = st.untagged_books ?? "-";

    $("cntNodeAll").textContent = st.total_books;
    $("cntNodeHdd").textContent = st.hdd_books;
    $("cntNodeAli").textContent = st.ali_books;
    $("cntNodeQuark").textContent = st.quark_books;

    renderCategoryTree(data.categories);
    renderFormatChips(data.formats);
    renderTagMatrix(data.tags_by_dimension);
    renderTargetSelectOptions();
    renderDashboard(data);
  }

  function renderQuickTagPresets(allTagCounts) {
    const bar = $("quickTagPresets");
    if (!bar) return;
    const entries = Object.entries(allTagCounts).sort((a, b) => b[1] - a[1]).slice(0, 6);
    bar.innerHTML = `<span class="preset-label">⚡ 高频标签直达：</span>`;
    if (!entries.length) {
      bar.innerHTML += `<span style="font-size:12px;color:var(--text-muted);">暂无标签（请到「标签体系与词典」添加或套用预设）</span>`;
      return;
    }
    entries.forEach(([tag, cnt]) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "preset-btn";
      btn.textContent = `${tag} (${cnt})`;
      btn.onclick = () => {
        resetAllFilters(false);
        state.query.includeTags.add(tag);
        if (state.statusData) renderTagMatrix(state.statusData.tags_by_dimension);
        loadBooks();
      };
      bar.appendChild(btn);
    });
  }

  function renderCategoryTree(categories) {
    const box = $("categoryTree");
    const focusKey = box.contains(document.activeElement) ? document.activeElement.dataset.focusKey : null;
    box.innerHTML = "";
    const hasCat = Boolean(state.query.category || state.query.subCategory);
    $("btnClearCat").style.display = hasCat ? "inline-flex" : "none";

    categories.forEach((cat) => {
      const isCatActive = state.query.category === cat.name && !state.query.subCategory;
      const item = document.createElement("button");
      item.type = "button";
      item.dataset.focusKey = cat.name;
      item.setAttribute("aria-pressed", String(isCatActive));
      item.className = `side-item ${isCatActive ? "active" : ""}`;
      item.innerHTML = `<span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">📁 ${esc(cat.name)}</span><span class="side-count">${cat.count}</span>`;
      item.onclick = () => {
        state.query.category = cat.name;
        state.query.subCategory = "";
        state.query.page = 1;
        syncSidebarActive();
        if (state.statusData) renderCategoryTree(state.statusData.categories);
        loadBooks();
      };
      box.appendChild(item);

      if (cat.subs && cat.subs.length) {
        cat.subs.forEach((sub) => {
          const isSubActive = state.query.category === cat.name && state.query.subCategory === sub.name;
          const subEl = document.createElement("button");
          subEl.type = "button";
          subEl.dataset.focusKey = JSON.stringify([cat.name, sub.name]);
          subEl.setAttribute("aria-pressed", String(isSubActive));
          subEl.className = `side-item side-sub ${isSubActive ? "active" : ""}`;
          subEl.innerHTML = `<span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">└ ${esc(sub.name)}</span><span class="side-count">${sub.count}</span>`;
          subEl.onclick = () => {
            state.query.category = cat.name;
            state.query.subCategory = sub.name;
            state.query.page = 1;
            syncSidebarActive();
            if (state.statusData) renderCategoryTree(state.statusData.categories);
            loadBooks();
          };
          box.appendChild(subEl);
        });
      }
    });
    restoreGroupFocus(box, focusKey);
  }

  function renderFormatChips(formats) {
    const box = $("formatChips");
    const focusKey = box.contains(document.activeElement) ? document.activeElement.dataset.focusKey : null;
    box.innerHTML = "";
    formats.slice(0, 10).forEach((f) => {
      if (!f.name || f.name.startsWith("(")) return;
      const chip = document.createElement("button");
      chip.type = "button";
      chip.dataset.focusKey = f.name;
      chip.setAttribute("aria-pressed", String(state.query.format === f.name));
      chip.className = `fmt-chip ${state.query.format === f.name ? "active" : ""}`;
      chip.textContent = `${f.name} (${f.count})`;
      chip.onclick = () => {
        state.query.format = state.query.format === f.name ? "" : f.name;
        state.query.page = 1;
        renderFormatChips(formats);
        loadBooks();
      };
      box.appendChild(chip);
    });
    restoreGroupFocus(box, focusKey);
  }

  function renderTagMatrix(tagsByDim) {
    const container = $("tagMatrixRows");
    const focusKey = container.contains(document.activeElement) ? document.activeElement.dataset.focusKey : null;
    container.innerHTML = "";
    const order = ["核心研究专题", "文献载体与体裁", "时代与学科", "自定义与手工标签"];
    const dims = Object.keys(tagsByDim).sort((a, b) => {
      const ia = order.indexOf(a);
      const ib = order.indexOf(b);
      return (ia === -1 ? 99 : ia) - (ib === -1 ? 99 : ib);
    });

    dims.forEach((dim) => {
      const list = tagsByDim[dim];
      if (!list || !list.length) return;
      const row = document.createElement("div");
      row.className = "tag-dim-row";
      const label = document.createElement("div");
      label.className = "tag-dim-label";
      label.textContent = dim.replace("与体裁", "").replace("与手工标签", "");
      const wrap = document.createElement("div");
      wrap.className = "tag-pills-wrap";

      list.forEach((t) => {
        const pill = document.createElement("button");
        pill.type = "button";
        pill.dataset.focusKey = t.name;
        let cls = "tag-pill";
        let prefix = "";
        if (state.query.includeTags.has(t.name)) {
          cls += " include";
          prefix = "+ ";
        } else if (state.query.excludeTags.has(t.name)) {
          cls += " exclude";
          prefix = "− ";
        }
        pill.className = cls;
        pill.setAttribute("aria-label", t.name + "，" + (prefix === "+ " ? "必含" : prefix ? "排除" : "未筛选") + "，" + t.count + " 册");
        pill.innerHTML = `<span>${prefix}${esc(t.name)}</span><span class="t-cnt">${t.count}</span>`;
        pill.onclick = () => cycleTagFilter(t.name);
        wrap.appendChild(pill);
      });

      row.appendChild(label);
      row.appendChild(wrap);
      container.appendChild(row);
    });
    restoreGroupFocus(container, focusKey);
  }

  function cycleTagFilter(tagName) {
    if (state.query.includeTags.has(tagName)) {
      state.query.includeTags.delete(tagName);
      state.query.excludeTags.add(tagName);
    } else if (state.query.excludeTags.has(tagName)) {
      state.query.excludeTags.delete(tagName);
    } else {
      state.query.includeTags.add(tagName);
    }
    state.query.page = 1;
    if (state.statusData) renderTagMatrix(state.statusData.tags_by_dimension);
    loadBooks();
  }

  /* ==================== BOOK SEARCH & TABLE ==================== */
  let bookReqSeq = 0;

  function prepareSelection(params) {
    state.selectionPending = true;
    const scope = new URLSearchParams(params);
    ["sort", "page", "page_size"].forEach((key) => scope.delete(key));
    if (state.selectionScope !== scope.toString()) {
      state.selectionScope = scope.toString();
      state.selectedBooks.clear();
      $("batchFeedback").textContent = "";
    }
    syncBookSelection();
  }

  async function loadBooks() {
    const seq = ++bookReqSeq;
    const params = queryParams();
    syncQueryUrl(params);
    prepareSelection(params);
    pendingBooks?.abort();
    const request = new AbortController();
    pendingBooks = request;
    try {
      const data = await apiGet("/api/books?" + params, { signal: request.signal });
      if (seq !== bookReqSeq) return false;
      state.books = data.items;
      state.total = data.total;
      state.totalPages = data.total_pages;
      state.query.page = data.page;
      state.selectionPending = false;
      syncQueryUrl();
      $("resultsSummary").textContent = "共命中 " + data.total.toLocaleString() + " 册文献（合计 " + data.total_size_gb + " GB）";
      $("pageIndicator").textContent = "第 " + data.page + " / " + data.total_pages + " 页";
      $("btnPrevPage").disabled = data.page <= 1;
      $("btnNextPage").disabled = data.page >= data.total_pages;
      renderActiveFilterPills();
      renderBookRows(data.items);
      updateDrawerNavigation();
      return true;
    } catch (err) {
      if (err.name !== "AbortError" && seq === bookReqSeq) {
        toast("检索失败：" + err.message, "error");
        $("resultsSummary").textContent = "检索请求失败，请重新尝试。";
      }
      return false;
    }
  }

  function renderActiveFilterPills() {
    const box = $("activeFilterPills");
    box.innerHTML = "";
    const q = state.query;
    const addChip = (label, onRemove, isDanger = false) => {
      const s = document.createElement("button");
      s.type = "button";
      s.setAttribute("aria-label", "移除筛选 " + label);
      s.className = `badge ${isDanger ? "badge-dup" : "badge-cloud"}`;
      s.style.cursor = "pointer";
      s.style.padding = "2px 8px";
      s.textContent = `${label} ✕`;
      s.onclick = onRemove;
      box.appendChild(s);
    };

    if (q.category) {
      addChip(`目录: ${q.subCategory || q.category}`, () => {
        q.category = "";
        q.subCategory = "";
        q.page = 1;
        if (state.statusData) renderCategoryTree(state.statusData.categories);
        loadBooks();
      });
    }
    if (q.format) {
      addChip(`格式: ${q.format.toUpperCase()}`, () => {
        q.format = "";
        q.page = 1;
        if (state.statusData) renderFormatChips(state.statusData.formats);
        loadBooks();
      });
    }
    q.includeTags.forEach((t) => {
      addChip(`+ ${t}`, () => {
        q.includeTags.delete(t);
        q.page = 1;
        if (state.statusData) renderTagMatrix(state.statusData.tags_by_dimension);
        loadBooks();
      });
    });
    q.excludeTags.forEach((t) => {
      addChip(`− 排除:${t}`, () => {
        q.excludeTags.delete(t);
        q.page = 1;
        if (state.statusData) renderTagMatrix(state.statusData.tags_by_dimension);
        loadBooks();
      }, true);
    });
  }

  function statusBadgeText(st) {
    if (st === "want") return "📌 待读";
    if (st === "reading") return "📖 在读";
    if (st === "done") return "✅ 已读";
    return "";
  }

  function syncBookSelection() {
    const selected = state.selectedBooks;
    const all = $("chkBookPage");
    const onPage = state.books.filter((b) => selected.has(b.id)).length;
    const busy = activeOperations.has("batch");
    all.checked = onPage > 0 && onPage === state.books.length;
    all.indeterminate = onPage > 0 && onPage < state.books.length;
    all.disabled = busy || state.selectionPending || !state.books.length;
    $("bookTableBody").querySelectorAll(".book-choice").forEach((box) => {
      box.checked = selected.has(Number(box.value));
      box.disabled = busy || state.selectionPending;
    });
    $("batchBar").hidden = !selected.size && !$("batchFeedback").textContent;
    $("selectionSummary").textContent = selected.size ? "已选择 " + selected.size + " 册（支持跨页）" : "";
    $("btnClearSelection").hidden = !selected.size;
    $("btnClearSelection").disabled = busy;
    $("batchActions").hidden = !selected.size;
    $("batchActions").disabled = busy || state.selectionPending;
    $("btnBatchRelocate").disabled = !selected.size || !Array.from(selected.values()).every((b) => b.node === "HDD");
    $("batchTarget").disabled = $("btnBatchRelocate").disabled;
    $("batchTarget").title = $("btnBatchRelocate").disabled ? "请仅选择移动硬盘书目" : "";
  }

  function selectBook(book, checked) {
    if (checked && !state.selectedBooks.has(book.id) && state.selectedBooks.size >= MAX_BATCH_BOOKS) return false;
    if (checked) state.selectedBooks.set(book.id, book);
    else state.selectedBooks.delete(book.id);
    return true;
  }

  async function applyBatch(action) {
    if (!state.selectedBooks.size || state.selectionPending || activeOperations.has("batch")) return;
    const ids = Array.from(state.selectedBooks.keys());
    const payload = { ids, action };
    if (action === "annotate") {
      const tags = splitWords($("batchTags").value);
      const status = $("batchStatus").value;
      if (tags.length) payload.add_tags = tags;
      if (status !== "keep") payload.reading_status = status;
      if (!tags.length && status === "keep") return toast("请输入要追加的标签，或选择新的阅读状态。", "error");
    } else {
      const target = $("batchTarget");
      if (!target.value) return toast("请选择移库目录。", "error");
      if (!confirm("确认将 " + ids.length + " 册书移至「" + target.selectedOptions[0].textContent + "」？")) return;
      payload.target_dir = target.value;
    }
    const finish = startOperation("batch", action === "annotate" ? "正在批量保存书目" : "正在批量移库", []);
    syncBookSelection();
    try {
      const result = await apiPost("/api/books/batch", payload, true);
      const failed = result.failures || [];
      (result.updated_ids || []).forEach((id) => state.selectedBooks.delete(id));
      const failures = failed.map((entry) => {
        const name = state.selectedBooks.get(entry.id)?.title || entry.id;
        return "《" + name + "》：" + entry.message;
      });
      $("batchFeedback").textContent = [result.message, ...failures].filter(Boolean).join("；");
      $("batchFeedback").classList.toggle("has-errors", Boolean(failed.length));
      if (!failed.length) {
        $("batchTags").value = "";
        $("batchStatus").value = "keep";
      }
      await Promise.all([loadStatus(), loadBooks()]);
    } catch (err) {
      $("batchFeedback").textContent = err.message;
      $("batchFeedback").classList.add("has-errors");
    } finally {
      finish();
      syncBookSelection();
    }
  }

  function renderBookRows(items) {
    const tbody = $("bookTableBody");
    tbody.innerHTML = "";
    if (!items.length) {
      syncBookSelection();
      tbody.innerHTML = `<tr><td colspan="6" style="text-align:center;padding:42px;color:var(--text-muted);">未检索到符合当前筛选条件的图书，可点击右上角「重置全部筛选」。</td></tr>`;
      return;
    }

    items.forEach((b) => {
      const tr = document.createElement("tr");
      const tdCheck = document.createElement("td");
      tdCheck.className = "check-cell";
      const check = document.createElement("input");
      check.type = "checkbox";
      check.className = "book-choice";
      check.value = b.id;
      check.setAttribute("aria-label", "选择 " + b.title);
      check.onchange = () => {
        if (!selectBook(b, check.checked)) toast("单次最多选择 " + MAX_BATCH_BOOKS + " 册。", "error");
        syncBookSelection();
      };
      tdCheck.appendChild(check);

      // Star column
      const tdStar = document.createElement("td");
      tdStar.style.textAlign = "center";
      const starBtn = document.createElement("button");
      starBtn.className = `star-btn ${b.starred ? "starred" : ""}`;
      starBtn.textContent = "★";
      starBtn.title = b.starred ? "取消星标" : "标记为重点星标书目";
      starBtn.setAttribute("aria-label", "星标 " + b.title);
      starBtn.setAttribute("aria-pressed", String(b.starred));
      starBtn.onclick = async () => {
        starBtn.disabled = true;
        try {
          const res = await apiPost("/api/book/annotate", { id: b.id, starred: !b.starred });
          b.starred = res.starred;
          starBtn.classList.toggle("starred", Boolean(b.starred));
          starBtn.setAttribute("aria-pressed", String(b.starred));
          starBtn.title = b.starred ? "取消星标" : "标记为重点星标书目";
          await loadStatus();
          if (state.query.starred) await loadBooks();
        } catch (err) {
          toast(err.message, "error");
        } finally {
          starBtn.disabled = false;
        }
      };
      tdStar.appendChild(starBtn);

      // Title & Path column
      const tdTitle = document.createElement("td");
      const stLabel = statusBadgeText(b.reading_status);
      const nodeBadge = b.node !== "HDD" ? `<span class="badge badge-cloud">☁️ ${esc(b.node)}</span>` : "";
      const mdBadge = b.has_md ? `<span class="badge badge-md" title="本地冷库已有 Markdown 版本">📝 MD就绪</span>` : "";
      const stBadge = stLabel ? `<span class="badge badge-status">${stLabel}</span>` : "";
      const noteHint = b.notes ? `<span style="color:var(--accent);font-size:11.5px;">💬 ${esc(b.notes.slice(0, 36))}</span>` : "";

      tdTitle.innerHTML = `
        <div class="book-title-cell">
          <div class="book-title-line">
            <span class="badge badge-fmt">${esc(b.format || "file")}</span>
            <button class="book-title-link" type="button" data-id="${b.id}">${highlightText(b.title, state.query.q)}</button>
            ${mdBadge}
            ${stBadge}
            ${nodeBadge}
          </div>
          <div class="book-path-sub">
            <span>📂 ${highlightText(b.rel_path, state.query.q)}</span>
            ${noteHint}
          </div>
        </div>
      `;
      tdTitle.querySelector(".book-title-link").onclick = (e) => openDrawer(b, e.currentTarget);

      // Tags column
      const tdTags = document.createElement("td");
      if (b.tags && b.tags.length) {
        b.tags.forEach((t) => {
          const sp = document.createElement("button");
          sp.type = "button";
          sp.className = `mini-tag ${TOPIC_TAGS.has(t) ? "topic" : ""}`;
          sp.textContent = t;
          sp.title = `点击添加「${t}」到必含筛选`;
          sp.onclick = () => {
            state.query.excludeTags.delete(t);
            state.query.includeTags.add(t);
            state.query.page = 1;
            if (state.statusData) renderTagMatrix(state.statusData.tags_by_dimension);
            loadBooks();
          };
          tdTags.appendChild(sp);
        });
      } else {
        tdTags.innerHTML = `<span style="color:var(--text-muted);font-size:12px;">-</span>`;
      }

      // Size column
      const tdSize = document.createElement("td");
      tdSize.style.textAlign = "right";
      tdSize.style.color = "var(--text-secondary)";
      tdSize.style.fontSize = "12.5px";
      tdSize.textContent = b.size_mb >= 1024 ? `${(b.size_mb / 1024).toFixed(2)} GB` : `${b.size_mb.toFixed(1)} MB`;

      // Direct Actions column
      const tdAct = document.createElement("td");
      const actWrap = document.createElement("div");
      actWrap.className = "row-actions";

      if (b.node === "HDD") {
        const btnOpen = document.createElement("button");
        btnOpen.className = "btn btn-xs btn-primary";
        btnOpen.textContent = "📖 阅读";
        btnOpen.onclick = () => triggerBookAction("open", b);

        const btnRev = document.createElement("button");
        btnRev.className = "btn btn-xs";
        btnRev.textContent = "📂 定位";
        btnRev.onclick = () => triggerBookAction("reveal", b);

        const btnMd = document.createElement("button");
        btnMd.dataset.convertId = b.id;
        btnMd.className = `btn btn-xs ${b.has_md ? "btn-accent" : ""}`;
        btnMd.textContent = b.has_md ? "📝 读MD" : "⚡ 转MD";
        btnMd.disabled = activeConversions.has(b.id);
        if (btnMd.disabled) btnMd.textContent = "⏳ 转换中";
        btnMd.onclick = () => {
          if (b.has_md) {
            triggerBookAction("open_md", b);
          } else {
            convertBookToMd(b, btnMd);
          }
        };

        actWrap.appendChild(btnOpen);
        actWrap.appendChild(btnRev);
        actWrap.appendChild(btnMd);
      }

      const btnEdit = document.createElement("button");
      btnEdit.className = "btn btn-xs";
      btnEdit.textContent = "⚙️";
      btnEdit.title = "打开详情抽屉：批注、改标签、重命名与移库";
      btnEdit.setAttribute("aria-label", "查看详情与批注：" + b.title);
      btnEdit.onclick = (e) => openDrawer(b, e.currentTarget);
      actWrap.appendChild(btnEdit);

      tdAct.appendChild(actWrap);

      tr.appendChild(tdCheck);
      tr.appendChild(tdStar);
      tr.appendChild(tdTitle);
      tr.appendChild(tdTags);
      tr.appendChild(tdSize);
      tr.appendChild(tdAct);
      tbody.appendChild(tr);
    });
    syncBookSelection();
  }

  async function triggerBookAction(action, book) {
    const sendKindle = action === "send_kindle";
    if (sendKindle && activeOperations.has("kindle")) return;
    const finish = sendKindle ? startOperation("kindle", "正在发往 Kindle", ["drBtnKindle"]) : null;
    updateDrawerPhysicalButtons();
    try {
      const res = await apiPost("/api/book/action", {
        action,
        rel_path: book.rel_path,
        md_path: book.md_path,
        tags: book.tags,
      }, sendKindle);
      toast(res.message, "success");
    } catch (err) {
      toast(err.message, "error");
    } finally {
      finish?.();
      updateDrawerPhysicalButtons();
    }
  }

  async function convertBookToMd(book, trigger) {
    if (activeConversions.has(book.id)) return;
    const operation = "md-" + book.id;
    const finish = startOperation(operation, "正在转换《" + book.title + "》为 Markdown", []);
    const oldText = trigger.textContent;
    activeConversions.add(book.id);
    trigger.disabled = true;
    trigger.textContent = "⏳ 转换中";
    updateDrawerPhysicalButtons();
    try {
      const res = await apiPost("/api/book/action", {
        action: "convert_md",
        rel_path: book.rel_path,
        tags: book.tags,
      }, true);
      book.has_md = true;
      book.md_path = res.md_path;
      if (state.currentBook?.id === book.id) {
        Object.assign(state.currentBook, { has_md: true, md_path: res.md_path });
      }
      toast(res.message, "success");
      await Promise.all([loadBooks(), loadStatus()]);
    } catch (err) {
      toast(err.message, "error");
    } finally {
      finish();
      activeConversions.delete(book.id);
      trigger.disabled = false;
      trigger.textContent = oldText;
      updateDrawerPhysicalButtons();
      $("bookTableBody").querySelectorAll("[data-convert-id]").forEach((btn) => {
        if (Number(btn.dataset.convertId) !== book.id) return;
        btn.disabled = false;
        btn.textContent = book.has_md ? "📝 读MD" : "⚡ 转MD";
      });
    }
  }

  /* ==================== BOOK DETAIL & EDIT DRAWER ==================== */
  function fillTargetOptions(select, placeholder, keepCurrent) {
    const selected = select.value;
    select.replaceChildren(new Option(placeholder, ""));
    state.statusData.targets.forEach((target) => select.add(new Option(target.label, target.path)));
    if (keepCurrent && selected && !Array.from(select.options).some((o) => o.value === selected)) {
      select.add(new Option(selected, selected));
    }
    select.value = Array.from(select.options).some((o) => o.value === selected) ? selected : "";
  }

  function renderTargetSelectOptions() {
    if (!state.statusData) return;
    fillTargetOptions($("drTargetDirSelect"), "保留当前目录", true);
    fillTargetOptions($("batchTarget"), "选择中图法目录", false);
  }

  function readDrawerMetadata() {
    return {
      starred: $("drStarred").checked,
      reading_status: $("drStatus").value,
      custom_tags: splitWords($("drCustomTags").value),
      excluded_tags: Array.from(state.drawerExcluded),
      notes: $("drNotes").value,
    };
  }

  function readDrawerMove() {
    return { new_title: $("drRenameInput").value.trim(), target_dir: $("drTargetDirSelect").value };
  }

  function drawerHasChanges() {
    return state.currentBook && (
      JSON.stringify(readDrawerMetadata()) !== state.drawerBaseline ||
      (state.currentBook.node === "HDD" && JSON.stringify(readDrawerMove()) !== state.drawerMoveBaseline)
    );
  }

  function showDrawerLocation(book) {
    $("drTitle").textContent = book.title;
    $("drPath").textContent = (book.node === "HDD" ? "移动硬盘/" : book.node + ": ") + book.rel_path + " (" + book.size_mb + " MB)";
    if (book.node === "HDD") {
      $("drRenameInput").value = book.title;
      const dir = book.rel_path.slice(0, Math.max(0, book.rel_path.lastIndexOf("/")));
      const sel = $("drTargetDirSelect");
      if (!Array.from(sel.options).some((o) => o.value === dir) && dir) sel.add(new Option(dir, dir));
      sel.value = dir;
    }
    state.drawerMoveBaseline = JSON.stringify(readDrawerMove());
  }

  function updateDrawerPhysicalButtons() {
    const book = state.currentBook;
    if (!book) return;
    const isHdd = book.node === "HDD";
    const converting = activeConversions.has(book.id);
    $("drBtnOpen").disabled = !isHdd;
    $("drBtnReveal").disabled = !isHdd;
    $("drBtnKindle").disabled = !isHdd || activeOperations.has("kindle");
    $("drBtnMd").disabled = converting || (!isHdd && !book.has_md);
    $("drBtnMd").textContent = converting ? "⏳ 正在转换 Markdown" : book.has_md ? "📝 打开已转 Markdown" : "⚡ 转为 Markdown 进冷库";
    if ($("drBtnOcrTitle")) {
      const isPdf = (book.format || "").toLowerCase() === "pdf";
      $("drBtnOcrTitle").disabled = !isHdd || !isPdf;
      $("drBtnOcrTitle").title = isPdf ? "扫描 PDF 封面/前 3 页提取中文书名并填入框内（确认后才改名）" : "仅 PDF 格式支持封面 OCR 识别";
    }
    if ($("drOcrHint")) $("drOcrHint").hidden = true;
    $("drRelocateSection").hidden = !isHdd;
    if (!state.drawerBusy) {
      const message = converting ? "正在转换 Markdown，可继续编辑批注或浏览相邻书目。" : activeOperations.get("kindle") || "";
      $("drawerStatus").textContent = message;
      $("drawerStatus").hidden = !message;
    }
  }

  function openDrawer(book, opener) {
    const drawer = $("bookDrawer");
    if (!drawer.open) state.drawerOpener = opener || document.activeElement;
    state.currentBook = book;
    state.drawerExcluded = new Set(book.excluded_tags || []);
    const index = state.books.findIndex((item) => item.id === book.id);
    if (index >= 0) state.drawerPosition = (state.query.page - 1) * state.query.pageSize + index;
    $("drStarred").checked = Boolean(book.starred);
    $("drStatus").value = book.reading_status || "";
    $("drCustomTags").value = (book.custom_tags || []).join(", ");
    $("drNotes").value = book.notes || "";
    state.drawerBaseline = JSON.stringify(readDrawerMetadata());
    showDrawerLocation(book);
    renderDrawerTagPills(book);
    updateDrawerPhysicalButtons();
    updateDrawerNavigation();
    $("drawerFields").scrollTop = 0;
    if (!drawer.open) drawer.showModal();
  }

  function drawerTargets() {
    const offset = (state.query.page - 1) * state.query.pageSize;
    const found = state.books.findIndex((book) => book.id === state.currentBook?.id);
    if (found >= 0) state.drawerPosition = offset + found;
    const position = state.drawerPosition;
    return { position, previous: position - 1, next: position + (found >= 0 ? 1 : 0) };
  }

  function updateDrawerNavigation() {
    if (!state.currentBook) return;
    const { position, previous, next } = drawerTargets();
    $("drPrevBook").disabled = state.drawerBusy || previous < 0 || previous >= state.total;
    $("drNextBook").disabled = state.drawerBusy || next < 0 || next >= state.total;
    $("drBookPosition").textContent = state.total ? "第 " + (Math.min(position, state.total - 1) + 1) + " / " + state.total + " 册" : "";
  }

  function setDrawerBusy(label = "") {
    state.drawerBusy = Boolean(label);
    $("drawerFields").disabled = state.drawerBusy;
    $("btnCloseDrawer").disabled = state.drawerBusy;
    updateDrawerNavigation();
    $("drawerStatus").textContent = label;
    $("drawerStatus").hidden = !label;
    if (!label) updateDrawerPhysicalButtons();
  }

  async function navigateDrawer(direction) {
    if (!state.currentBook || state.drawerBusy) return;
    if ($(direction < 0 ? "drPrevBook" : "drNextBook").disabled) return;
    if (drawerHasChanges() && !confirm("当前书目有尚未保存的改动，确认舍弃并切换书目？")) return;
    const targets = drawerTargets();
    const position = direction < 0 ? targets.previous : targets.next;
    const page = Math.floor(position / state.query.pageSize) + 1;
    const focus = document.activeElement;
    if (page !== state.query.page) {
      const oldPage = state.query.page;
      setDrawerBusy("正在载入相邻书目");
      state.query.page = page;
      const loaded = await loadBooks();
      setDrawerBusy();
      if (!loaded) {
        state.query.page = oldPage;
        syncQueryUrl();
        return;
      }
    }
    const book = state.books[position % state.query.pageSize];
    if (book) openDrawer(book);
    if (focus?.matches(".drawer-navigation button") && !focus.disabled) focus.focus();
    else if (!$("bookDrawer").contains(document.activeElement)) $("btnCloseDrawer").focus();
  }

  function renderDrawerTagPills(book) {
    const effBox = $("drEffectiveTags");
    effBox.innerHTML = "";
    const activeTags = (book.tags || []).filter((t) => !state.drawerExcluded.has(t));
    if (!activeTags.length) {
      effBox.innerHTML = `<span style="color:var(--text-muted);font-size:12px;">暂无自动标签，可在下方手工追加</span>`;
    } else {
      activeTags.forEach((t) => {
        const sp = document.createElement("button");
        sp.type = "button";
        sp.className = `mini-tag ${TOPIC_TAGS.has(t) ? "topic" : ""}`;
        sp.textContent = t + " ×";
        sp.setAttribute("aria-label", "在本书屏蔽标签 " + t);
        sp.onclick = () => {
          state.drawerExcluded.add(t);
          // Also remove from custom input if present
          const curCustom = $("drCustomTags")
            .value.split(/[,，]/)
            .map((x) => x.trim())
            .filter((x) => x && x !== t);
          $("drCustomTags").value = curCustom.join(", ");
          renderDrawerTagPills(book);
        };
        effBox.appendChild(sp);
      });
    }

    const exWrap = $("drExcludedWrap");
    const exBox = $("drExcludedTags");
    exBox.innerHTML = "";
    if (state.drawerExcluded.size) {
      exWrap.style.display = "flex";
      state.drawerExcluded.forEach((t) => {
        const sp = document.createElement("button");
        sp.type = "button";
        sp.className = "badge badge-dup";
        sp.style.cursor = "pointer";
        sp.style.padding = "2px 8px";
        sp.textContent = `${t} (点击恢复)`;
        sp.onclick = () => {
          state.drawerExcluded.delete(t);
          renderDrawerTagPills(book);
        };
        exBox.appendChild(sp);
      });
    } else {
      exWrap.style.display = "none";
    }
  }

  function closeDrawer(discard = false) {
    if (!state.currentBook || state.drawerBusy) return;
    if (!discard && drawerHasChanges() && !confirm("当前书目有尚未保存的改动，确认舍弃并关闭？")) return;
    const bookId = state.currentBook.id;
    $("bookDrawer").close();
    state.currentBook = null;
    const opener = state.drawerOpener?.isConnected ? state.drawerOpener :
      $("bookTableBody").querySelector(".book-title-link[data-id='" + bookId + "']") || $("searchInput");
    opener.focus();
    state.drawerOpener = null;
  }

  /* ==================== TAB 2: SMART INGEST ==================== */
  function updateIngestTableControls() {
    const busy = activeOperations.has("ingest");
    $("ingestTableBody").querySelectorAll("input, select").forEach((el) => { el.disabled = busy; });
    const selected = state.ingestItems.filter((item) => item.selected).length;
    $("chkIngestToggleAll").checked = selected > 0 && selected === state.ingestItems.length;
    $("chkIngestToggleAll").indeterminate = selected > 0 && selected < state.ingestItems.length;
  }

  async function loadIngestCandidates(dir, restoreEdits) {
    const data = await apiPost("/api/ingest/scan", { source_dir: dir }, true);
    if (restoreEdits) {
      const previous = new Map(state.ingestItems.map((item) => [item.src_path, item]));
      data.items.forEach((item) => {
        const old = previous.get(item.src_path);
        if (old) Object.assign(item, { clean_name: old.clean_name, target_dir: old.target_dir, selected: false });
      });
    }
    state.ingestItems = data.items;
    state.ingestSourceDir = data.source_dir;
    $("ingestResultCard").style.display = "block";
    $("ingestSummaryTitle").textContent = "共发现 " + data.total + " 个候选文件：全新可入库 " + data.new_count + " 个，疑似重复 " + data.dup_count + " 个";
    $("ingestSummarySub").textContent = "扫描源路径：" + data.source_dir +
      (restoreEdits ? "（请复核剩余文件后再勾选）" : "（疑似重复项默认不勾选，可手工复核）");
    renderIngestTable();
  }

  async function scanIngestFolder() {
    const dir = $("ingestDirInput").value.trim();
    if (!dir) return toast("请输入待扫描路径", "error");
    const finish = startOperation("ingest", "正在扫描并与全库比对", INGEST_CONTROLS);
    if (!finish) return;
    updateIngestTableControls();
    try {
      await loadIngestCandidates(dir, false);
    } catch (err) {
      toast(err.message, "error");
    } finally {
      finish();
      updateIngestTableControls();
    }
  }

  function renderIngestTable() {
    const tbody = $("ingestTableBody");
    tbody.innerHTML = "";
    if (!state.ingestItems.length) {
      tbody.innerHTML = `<tr><td colspan="6" style="text-align:center;padding:30px;color:var(--text-muted);">没有待处理的电子书或影音文件。</td></tr>`;
      updateIngestTableControls();
      return;
    }

    const targets = state.statusData ? state.statusData.targets : [];

    state.ingestItems.forEach((it, idx) => {
      const tr = document.createElement("tr");
      if (it.is_duplicate) tr.style.background = "#fff8f8";

      const dupHtml = it.is_duplicate
        ? `<span class="badge badge-dup">⚠️ 疑似重复</span>`
        : `<span class="badge badge-new">✨ 全新可入</span>`;

      const matchNote = it.dup_match
        ? `<div style="font-size:11.5px;color:var(--danger);margin-top:3px;">↳ 已有: ${esc(it.dup_match.title)} (${it.dup_match.size_mb} MB · ${esc(it.dup_match.node)})</div>`
        : "";

      let targetOpts = targets
        .map((t) => `<option value="${esc(t.path)}" ${t.path === it.target_dir ? "selected" : ""}>${esc(t.label)}</option>`)
        .join("");
      if (!targets.some((t) => t.path === it.target_dir)) {
        targetOpts += `<option value="${esc(it.target_dir)}" selected>${esc(it.target_dir)}</option>`;
      }

      const predTags = (it.predicted_tags || [])
        .map((t) => `<span class="mini-tag ${TOPIC_TAGS.has(t) ? "topic" : ""}">${esc(t)}</span>`)
        .join("") || `<span style="color:var(--text-muted);font-size:11.5px;">无</span>`;

      tr.innerHTML = `
        <td><input type="checkbox" class="chk-ingest-row" aria-label="选择 ${esc(it.rel_from_source)}" data-idx="${idx}" ${it.selected ? "checked" : ""} /></td>
        <td>${dupHtml}</td>
        <td>
          <input type="text" class="text-input inp-clean-name" aria-label="归档文件名" data-idx="${idx}" value="${esc(it.clean_name)}" style="padding:5px 8px;font-weight:600;" />
          <div style="font-size:11px;color:var(--text-muted);margin-top:3px;">原文件: ${esc(it.rel_from_source)}</div>
          ${matchNote}
        </td>
        <td>
          <select class="select-input sel-target-dir" aria-label="目标归档目录" data-idx="${idx}" style="width:100%;padding:5px 8px;">${targetOpts}</select>
        </td>
        <td>${predTags}</td>
        <td style="text-align:right;font-size:12.5px;">${it.size_mb.toFixed(2)} MB</td>
      `;
      tbody.appendChild(tr);
    });

    tbody.querySelectorAll(".chk-ingest-row").forEach((el) => {
      el.onchange = () => {
        state.ingestItems[Number(el.dataset.idx)].selected = el.checked;
        updateIngestTableControls();
      };
    });
    tbody.querySelectorAll(".inp-clean-name").forEach((el) => {
      el.onchange = () => {
        state.ingestItems[Number(el.dataset.idx)].clean_name = el.value.trim();
      };
    });
    tbody.querySelectorAll(".sel-target-dir").forEach((el) => {
      el.onchange = () => {
        state.ingestItems[Number(el.dataset.idx)].target_dir = el.value;
      };
    });
    updateIngestTableControls();
  }

  async function executeIngest() {
    if (activeOperations.has("catalog") || activeOperations.has("ingest")) return;
    const selected = state.ingestItems.filter((item) => item.selected).length;
    const moveOriginals = $("chkMoveIngestOriginals").checked;
    if (selected && moveOriginals && !confirm("确认归档 " + selected + " 个文件并在成功后移除原位置的文件？")) return;
    const quarantine = $("chkQuarantineSkippedDups").checked;
    const duplicateCount = state.ingestItems.filter((item) => !item.selected && item.is_duplicate).length;
    if (!selected && !(quarantine && duplicateCount)) return toast("请勾选待归档文件。", "error");
    if (quarantine && duplicateCount &&
        !confirm("确认将未勾选的 " + duplicateCount + " 个疑似重复文件移入移动硬盘隔离区？")) return;
    const finish = startOperation("catalog", "正在归档选中书目并更新索引", CATALOG_CONTROLS);
    const unlockCandidates = startOperation("ingest", "", INGEST_CONTROLS);
    updateIngestTableControls();
    try {
      const syncExcel = $("chkSyncExcelAfterIngest").checked;
      const result = await apiPost("/api/ingest/execute", {
        source_dir: state.ingestSourceDir,
        items: state.ingestItems,
        quarantine_skipped_dups: quarantine,
        move_originals: moveOriginals,
        sync_excel: syncExcel,
      }, true);
      const errors = result.errors || [];
      const title = result.message + (syncExcel ? (result.excel_synced ? "，Excel 已同步" : "，Excel 同步未完成") : "");
      $("ingestReportTitle").textContent = title + (errors.length ? "（" + errors.length + " 条待复核）" : "");
      $("ingestReportErrors").replaceChildren(...errors.map((msg) => {
        const li = document.createElement("li");
        li.textContent = msg;
        return li;
      }));
      $("ingestReportErrors").hidden = !errors.length;
      $("ingestReport").hidden = false;
      $("ingestReport").open = Boolean(errors.length);
      if (!errors.length) toast(title, "success");
      $("chkQuarantineSkippedDups").checked = false;
      $("chkMoveIngestOriginals").checked = false;
      try {
        await loadIngestCandidates(state.ingestSourceDir, true);
      } catch (err) {
        state.ingestItems = [];
        $("ingestSummarySub").textContent = "归档已结束，重新扫描失败：" + err.message;
        renderIngestTable();
      }
      await Promise.all([loadStatus(), loadBooks()]);
    } catch (err) {
      toast(err.message, "error");
    } finally {
      unlockCandidates();
      finish();
      updateIngestTableControls();
    }
  }

  /* ==================== TAB 3: TAG DICTIONARY STUDIO ==================== */
  async function loadTagPresets() {
    const grid = $("tagPresetsGrid");
    if (!grid) return;
    try {
      const data = await apiGet("/api/tags/presets");
      grid.innerHTML = "";
      (data.presets || []).forEach((p) => {
        const card = document.createElement("div");
        card.style.cssText = "border:1px solid var(--border);border-radius:8px;padding:10px 12px;background:var(--surface);display:flex;flex-direction:column;gap:6px;";
        card.innerHTML = `
          <div style="font-weight:700;font-size:13px;">${esc(p.name)} <span class="badge badge-fmt">${p.tag_count} 个标签</span></div>
          <div style="font-size:11.5px;color:var(--text-secondary);line-height:1.45;">${esc(p.description)}</div>
          <div style="font-size:11px;color:var(--text-muted);">包含：${esc(p.tag_names.slice(0, 8).join("、"))}${p.tag_names.length > 8 ? " 等" : ""}</div>
          <div style="display:flex;gap:6px;margin-top:auto;padding-top:4px;">
            <button type="button" class="btn btn-xs btn-primary" data-preset-apply="${esc(p.id)}" data-mode="merge">＋ 合并追加</button>
            <button type="button" class="btn btn-xs" data-preset-apply="${esc(p.id)}" data-mode="replace">↺ 整体切换</button>
          </div>
        `;
        card.querySelectorAll("[data-preset-apply]").forEach((btn) => {
          btn.onclick = () => applyTagPreset(btn.dataset.presetApply, btn.dataset.mode, p.name);
        });
        grid.appendChild(card);
      });
    } catch (err) {
      grid.innerHTML = `<div style="color:var(--text-muted);font-size:12px;">预设加载失败：${esc(err.message)}</div>`;
    }
  }

  async function applyTagPreset(presetId, mode, presetName) {
    const label = mode === "replace"
      ? `确认将当前词典整体切换为「${presetName}」？（旧词典会自动备份到 tag_rules.backup.json）`
      : `确认将「${presetName}」合并追加到当前词典并重算全库标签？`;
    if (!confirm(label)) return;
    const finish = startOperation("catalog", "正在应用预设词典并重算标签", CATALOG_CONTROLS);
    if (!finish) return;
    try {
      const res = await apiPost("/api/tags/apply_preset", { preset_id: presetId, mode }, true);
      toast(res.message, "success");
      state.tagRulesDoc = null;
      await Promise.all([loadTagRulesStudio(), loadStatus(), loadBooks()]);
    } catch (err) {
      toast(err.message, "error");
    } finally {
      finish();
    }
  }

  async function loadTagRulesStudio() {
    loadTagPresets();
    const data = await apiGet("/api/tags/rules");
    state.tagRulesDoc = data.doc;
    state.tagRuleCounts = data.counts || {};
    const tagNames = Object.keys(state.tagRulesDoc.tags || {});
    if (!state.selectedRuleTag || !state.tagRulesDoc.tags[state.selectedRuleTag]) {
      state.selectedRuleTag = tagNames[0] || "";
    }
    renderTagRuleSidebar();
    renderSelectedTagRule();
  }

  function renderTagRuleSidebar() {
    const box = $("tagRuleList");
    box.innerHTML = "";
    const tags = state.tagRulesDoc ? state.tagRulesDoc.tags : {};
    Object.entries(tags).forEach(([tname, cfg]) => {
      const item = document.createElement("button");
      item.type = "button";
      item.setAttribute("aria-pressed", String(state.selectedRuleTag === tname));
      item.className = `side-item ${state.selectedRuleTag === tname ? "active" : ""}`;
      const cnt = state.tagRuleCounts[tname] || 0;
      item.innerHTML = `
        <div>
          <div style="font-weight:600;">${esc(tname)}</div>
          <div style="font-size:11px;color:var(--text-muted);">${esc(cfg.dimension || "未分组")}</div>
        </div>
        <span class="side-count">${cnt} 册</span>
      `;
      item.onclick = () => {
        syncCurrentRuleEditsToMemory();
        state.selectedRuleTag = tname;
        renderTagRuleSidebar();
        renderSelectedTagRule();
      };
      box.appendChild(item);
    });
  }

  function splitWords(str) {
    return str
      .split(/[,，、\n\r]+/)
      .map((s) => s.trim())
      .filter(Boolean);
  }

  function syncCurrentRuleEditsToMemory() {
    const t = state.selectedRuleTag;
    if (!t || !state.tagRulesDoc || !state.tagRulesDoc.tags[t]) return;
    state.tagRulesDoc.tags[t] = {
      dimension: $("editTagDim").value,
      keywords: splitWords($("editTagKeywords").value),
      path_keywords: splitWords($("editTagPathKeywords").value),
      exclude_keywords: splitWords($("editTagExcludeKeywords").value),
    };
  }

  function renderSelectedTagRule() {
    const t = state.selectedRuleTag;
    if (!t || !state.tagRulesDoc || !state.tagRulesDoc.tags[t]) return;
    const cfg = state.tagRulesDoc.tags[t];
    $("editTagNameTitle").textContent = `编辑标签：「${t}」（当前命中 ${state.tagRuleCounts[t] || 0} 册）`;
    $("btnDeleteTag").style.display = "inline-flex";
    $("editTagDim").value = cfg.dimension || "核心研究专题";
    $("editTagKeywords").value = (cfg.keywords || []).join(", ");
    $("editTagPathKeywords").value = (cfg.path_keywords || []).join(", ");
    $("editTagExcludeKeywords").value = (cfg.exclude_keywords || []).join(", ");
    $("tagPreviewStats").textContent = "";
    $("tagPreviewBox").innerHTML = `<span style="color:var(--text-muted);">修改关键词或排除词后，点击上方「实时试算命中书目」可立即查看全库增减变化。</span>`;
  }

  async function previewCurrentTagRule() {
    syncCurrentRuleEditsToMemory();
    const t = state.selectedRuleTag;
    const button = $("btnPreviewTag");
    if (!t || button.disabled) return;
    const cfg = state.tagRulesDoc.tags[t];
    button.disabled = true;
    $("tagPreviewStats").textContent = "试算中...";
    try {
      const res = await apiPost("/api/tags/preview", {
        tag_name: t,
        keywords: cfg.keywords,
        path_keywords: cfg.path_keywords,
        exclude_keywords: cfg.exclude_keywords,
      });
      if (state.selectedRuleTag !== t) return;
      $("tagPreviewStats").innerHTML = `试算命中 <strong>${res.hit_count}</strong> 册（新增 <span style="color:var(--accent)">+${res.added_count}</span>，排除剥离 <span style="color:var(--danger)">-${res.removed_count}</span>）`;
      let html = "";
      if (res.removed.length) {
        html += `<div style="margin-bottom:8px;color:var(--danger);font-weight:600;">已成功剥离误标 (${res.removed_count} 册)：</div>`;
        html += res.removed.map((x) => `<div style="padding:2px 0;color:var(--text-secondary);">− ${esc(x.title)} <span style="color:var(--text-muted);">(${esc(x.rel_path)})</span></div>`).join("");
      }
      if (res.added.length) {
        html += `<div style="margin:8px 0 4px;color:var(--accent);font-weight:600;">新增命中 (${res.added_count} 册)：</div>`;
        html += res.added.map((x) => `<div style="padding:2px 0;">+ ${esc(x.title)}</div>`).join("");
      }
      html += `<div style="margin:8px 0 4px;font-weight:600;">命中书目抽样（前 ${res.sample_hits.length} 册）：</div>`;
      html += res.sample_hits.map((x) => `<div style="padding:2px 0;color:var(--text-secondary);">• ${esc(x.title)}</div>`).join("");
      $("tagPreviewBox").innerHTML = html;
    } catch (err) {
      if (state.selectedRuleTag === t) $("tagPreviewStats").textContent = err.message;
      toast(err.message, "error");
    } finally {
      button.disabled = false;
    }
  }

  /* ==================== TAB 4: DASHBOARD & DUPLICATE HEALTH ==================== */
  function renderDashboard(data) {
    const st = data.stats;
    const hw = data.hardware;
    $("dashTopCards").innerHTML = `
      <div class="stat-box">
        <div class="stat-label">全网纳管总馆藏</div>
        <div class="stat-val">${st.total_books.toLocaleString()} 册</div>
        <div class="stat-sub">总数据量 ${st.total_gb} GB · 移动硬盘 ${st.hdd_books} 册</div>
      </div>
      <div class="stat-box">
        <div class="stat-label">${esc(hw.seagate.label || "外接硬盘")}</div>
        <div class="stat-val" style="color:${hw.seagate.mounted ? "var(--accent)" : "var(--danger)"}">${hw.seagate.mounted ? "在线已挂载" : "离线未连接"}</div>
        <div class="stat-sub">${hw.seagate.mounted ? `已用 ${hw.seagate.used_gb} GB / 剩余可用 ${hw.seagate.free_gb} GB` : "离线时仍可检索全库书目与阅读 MD"}</div>
      </div>
      <div class="stat-box">
        <div class="stat-label">核心研究专题文献</div>
        <div class="stat-val">${st.tier1_books.toLocaleString()} 册</div>
        <div class="stat-sub">${esc(Object.entries(data.all_tag_counts || {}).slice(0, 3).map(([k, v]) => `${k} ${v}`).join(" · ") || "点击标签词典配置专题")}</div>
      </div>
      <div class="stat-box">
        <div class="stat-label">本地 Markdown 转化与研读</div>
        <div class="stat-val">${hw.md_vault.count} 篇</div>
        <div class="stat-sub">星标收藏 ${st.starred_books} 册 · 在读/待读 ${(st.reading_status.want || 0) + (st.reading_status.reading || 0)} 册</div>
      </div>
    `;

    // Category distribution
    const catBox = $("dashCatBars");
    catBox.innerHTML = "";
    const maxCat = Math.max(1, ...data.categories.map((c) => c.count));
    data.categories.forEach((cat) => {
      catBox.appendChild(createBarRow(cat.name, `${cat.count} 册 (${cat.size_gb} GB)`, (cat.count / maxCat) * 100, () => {
        switchTab("library");
        resetAllFilters(false);
        state.query.category = cat.name;
        if (state.statusData) renderCategoryTree(state.statusData.categories);
        loadBooks();
      }));
      (cat.subs || []).forEach((sub) => {
        catBox.appendChild(createBarRow(`  └ ${sub.name}`, `${sub.count} 册`, (sub.count / maxCat) * 100, () => {
          switchTab("library");
          resetAllFilters(false);
          state.query.category = cat.name;
          state.query.subCategory = sub.name;
          if (state.statusData) renderCategoryTree(state.statusData.categories);
          loadBooks();
        }));
      });
    });

    // Tag distribution
    const tagBox = $("dashTagBars");
    tagBox.innerHTML = "";
    const entries = Object.entries(data.all_tag_counts);
    const maxTag = Math.max(1, ...(entries.map((e) => e[1])));
    entries.forEach(([tname, cnt]) => {
      tagBox.appendChild(createBarRow(`#${tname}`, `${cnt} 册`, (cnt / maxTag) * 100, () => {
        switchTab("library");
        resetAllFilters(false);
        state.query.includeTags.add(tname);
        if (state.statusData) renderTagMatrix(state.statusData.tags_by_dimension);
        loadBooks();
      }));
    });
  }

  function createBarRow(label, rightText, pct, onClick) {
    const div = document.createElement("button");
    div.type = "button";
    div.className = "bar-row";
    div.style.cursor = "pointer";
    div.innerHTML = `
      <span style="width:190px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-weight:500;">${esc(label)}</span>
      <div class="bar-track"><div class="bar-fill" style="width:${Math.max(2, pct)}%"></div></div>
      <span style="width:125px;text-align:right;color:var(--text-secondary);font-size:12px;">${esc(rightText)}</span>
    `;
    div.onclick = onClick;
    return div;
  }

  async function runDuplicateAudit() {
    const btn = $("btnRunDupAudit");
    btn.disabled = true;
    btn.textContent = "⏳ 正在分析全库 9,000+ 册书名指纹...";
    try {
      const data = await apiGet("/api/audit/duplicates");
      const box = $("dupAuditResult");
      if (!data.groups.length) {
        box.innerHTML = `<div style="color:var(--accent);font-weight:600;">🎉 未发现疑似重复书目，馆藏非常整洁！</div>`;
        return;
      }
      let html = `<div style="margin-bottom:10px;font-weight:600;color:var(--text);">共检出 <span style="color:var(--danger)">${data.group_count}</span> 组疑似同书多副本（预计可释放约 ${(data.potential_reclaim_mb / 1024).toFixed(2)} GB 冗余空间）：</div>`;
      data.groups.forEach((g) => {
        html += `<div style="border:1px solid var(--border);border-radius:8px;padding:10px 12px;margin-bottom:10px;background:var(--surface-alt);">`;
        g.items.forEach((it, idx) => {
          html += `
            <div style="display:flex;justify-content:space-between;align-items:center;padding:4px 0;${idx > 0 ? "border-top:1px dashed var(--border);" : ""}">
              <div style="min-width:0;flex:1;">
                <span class="badge ${idx === 0 ? "badge-new" : "badge-fmt"}">${idx === 0 ? "最大体积主本" : "疑似副本"}</span>
                <strong style="margin-left:6px;">${esc(it.title)}.${esc(it.format)}</strong>
                <span style="color:var(--text-muted);font-size:12px;margin-left:8px;">(${it.size_mb.toFixed(2)} MB · ${esc(it.rel_path)})</span>
              </div>
              <div style="display:flex;gap:6px;flex-shrink:0;">
                <button class="btn btn-xs act-dup-open" data-rel="${esc(it.rel_path)}">打开比对</button>
                <button class="btn btn-xs act-dup-rev" data-rel="${esc(it.rel_path)}">访达定位</button>
                <button class="btn btn-xs btn-danger act-dup-quar" data-rel="${esc(it.rel_path)}">移入隔离区</button>
              </div>
            </div>
          `;
        });
        html += `</div>`;
      });
      box.innerHTML = html;

      box.querySelectorAll(".act-dup-open").forEach((b) => {
        b.onclick = () => triggerBookAction("open", { rel_path: b.dataset.rel });
      });
      box.querySelectorAll(".act-dup-rev").forEach((b) => {
        b.onclick = () => triggerBookAction("reveal", { rel_path: b.dataset.rel });
      });
      box.querySelectorAll(".act-dup-quar").forEach((b) => {
        b.onclick = async () => {
          if (!confirm(`确认将「${b.dataset.rel}」移入移动硬盘 99_待清理与隔离区？（可随时从隔离区找回）`)) return;
          try {
            const res = await apiPost("/api/book/action", { action: "quarantine", rel_path: b.dataset.rel });
            toast(res.message, "success");
            runDuplicateAudit();
            loadStatus();
            loadBooks();
          } catch (err) {
            toast(err.message, "error");
          }
        };
      });
    } catch (err) {
      toast(err.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "🔍 重新扫描馆内重复书目";
    }
  }

  /* ==================== NAVIGATION & EVENT BINDINGS ==================== */
  function switchTab(tabName) {
    state.activeTab = tabName;
    document.querySelectorAll(".nav-tab").forEach((btn) => {
      const active = btn.dataset.tab === tabName;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", String(active));
      btn.tabIndex = active ? 0 : -1;
    });
    document.querySelectorAll(".view-panel").forEach((panel) => {
      panel.classList.toggle("active", panel.id === "view-" + tabName);
    });
    if (tabName === "tags" && !state.tagRulesDoc) {
      loadTagRulesStudio().catch((err) => toast(err.message, "error"));
    }
  }

  function syncSidebarActive() {
    const q = state.query;
    const mode = q.starred ? "starred" : q.untagged ? "untagged" :
      q.node === "MD" ? "md" : q.readingStatus === "active" ? "reading" :
      q.node === "all" ? "all" : "";
    document.querySelectorAll("[data-quick], [data-node]").forEach((el) => {
      const active = el.dataset.quick === mode || el.dataset.node === q.node;
      el.classList.toggle("active", active);
      el.setAttribute("aria-pressed", String(active));
    });
  }

  function syncFilterControls() {
    const q = state.query;
    $("searchInput").value = q.q;
    $("btnClearSearch").style.display = q.q ? "block" : "none";
    $("readingStatusFilter").value = q.readingStatus;
    $("tagModeSelect").value = q.tagMode;
    $("sortSelect").value = q.sort;
    $("pageSizeSelect").value = q.pageSize;
    syncSidebarActive();
    if (state.statusData) {
      renderCategoryTree(state.statusData.categories);
      renderFormatChips(state.statusData.formats);
      renderTagMatrix(state.statusData.tags_by_dimension);
    }
  }

  function resetAllFilters(reload = true) {
    clearTimeout(searchTimer);
    state.query = {
      ...state.query, q: "", includeTags: new Set(), excludeTags: new Set(), tagMode: "and", node: "all",
      category: "", subCategory: "", format: "", starred: false, untagged: false, readingStatus: "", page: 1,
    };
    syncFilterControls();
    if (reload) loadBooks();
  }

  async function runRefresh(mode) {
    const finish = startOperation("catalog", mode === "full" ?
      "正在扫描移动硬盘并同步 SQLite 与 Excel" : "正在重算 SQLite 标签", CATALOG_CONTROLS);
    if (!finish) return;
    try {
      const result = await apiPost("/api/catalog/refresh", { mode }, true);
      toast(result.message, "success");
      await Promise.all([loadStatus(), loadBooks()]);
    } catch (err) {
      toast(err.message, "error");
    } finally {
      finish();
    }
  }

  function bindEvents() {
    // Top tabs
    const tabs = Array.from(document.querySelectorAll(".nav-tab"));
    tabs.forEach((btn, index) => {
      btn.onclick = () => switchTab(btn.dataset.tab);
      btn.onkeydown = (event) => {
        const steps = { ArrowLeft: -1, ArrowRight: 1, Home: -index, End: tabs.length - index - 1 };
        if (!(event.key in steps)) return;
        event.preventDefault();
        const next = tabs[(index + steps[event.key] + tabs.length) % tabs.length];
        switchTab(next.dataset.tab);
        next.focus();
      };
    });

    // Hardware quick pills
    $("pillSeagate").onclick = () => apiPost("/api/book/action", { action: "open_special", target: "seagate" }).catch((e) => toast(e.message, "error"));
    $("pillMdVault").onclick = () => apiPost("/api/book/action", { action: "open_special", target: "md_vault" }).catch((e) => toast(e.message, "error"));
    $("pillCards").onclick = () => apiPost("/api/book/action", { action: "open_special", target: "cards" }).catch((e) => toast(e.message, "error"));
    $("pillExcel").onclick = () => apiPost("/api/book/action", { action: "open_special", target: "excel" }).catch((e) => toast(e.message, "error"));
    $("pillGuide").onclick = () => $("guideDialog").showModal();
    $("btnCloseGuide").onclick = () => $("guideDialog").close();

    $("btnQuickSync").onclick = () => runRefresh("full");
    $("btnDashFullRefresh").onclick = () => runRefresh("full");
    $("btnDashTagsOnly").onclick = () => runRefresh("tags_only");
    $("btnOpenQuarantine").onclick = () => apiPost("/api/book/action", { action: "open_special", target: "quarantine" }).catch((e) => toast(e.message, "error"));

    // Sidebar quick views
    document.querySelectorAll("[data-quick]").forEach((el) => {
      el.onclick = () => {
        resetAllFilters(false);
        const mode = el.dataset.quick;
        if (mode === "starred") state.query.starred = true;
        else if (mode === "reading") state.query.readingStatus = "active";
        else if (mode === "md") state.query.node = "MD";
        else if (mode === "untagged") state.query.untagged = true;
        $("readingStatusFilter").value = state.query.readingStatus;
        syncSidebarActive();
        loadBooks();
      };
    });

    // Sidebar nodes
    document.querySelectorAll("[data-node]").forEach((el) => {
      el.onclick = () => {
        state.query.node = el.dataset.node;
        state.query.starred = false;
        state.query.untagged = false;
        state.query.page = 1;
        syncSidebarActive();
        loadBooks();
      };
    });

    $("btnClearCat").onclick = () => {
      state.query.category = "";
      state.query.subCategory = "";
      state.query.page = 1;
      if (state.statusData) renderCategoryTree(state.statusData.categories);
      loadBooks();
    };

    // Search input with debounce & `/` shortcut
    $("searchInput").addEventListener("input", (event) => {
      $("btnClearSearch").style.display = event.target.value ? "block" : "none";
      state.query.q = event.target.value.trim();
      state.query.page = 1;
      const params = queryParams();
      syncQueryUrl(params);
      prepareSelection(params);
      pendingBooks?.abort();
      clearTimeout(searchTimer);
      if (!event.isComposing) searchTimer = setTimeout(loadBooks, 180);
    });
    $("searchInput").addEventListener("compositionend", () => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(loadBooks, 180);
    });

    $("btnClearSearch").onclick = () => {
      clearTimeout(searchTimer);
      $("searchInput").value = "";
      $("btnClearSearch").style.display = "none";
      state.query.q = "";
      state.query.page = 1;
      loadBooks();
      $("searchInput").focus();
    };

    $("btnSidebarFilters").onclick = () => {
      const active = $("view-library").classList.toggle("filters-open");
      $("btnSidebarFilters").setAttribute("aria-expanded", String(active));
      if (active) $("librarySidebar").querySelector("button").focus();
    };

    document.addEventListener("keydown", (event) => {
      if (event.isComposing || event.defaultPrevented) return;
      const editing = event.target.closest?.("input, textarea, select, [contenteditable='true']");
      if (event.key === "Escape" && $("view-library").classList.contains("filters-open") &&
          $("librarySidebar").contains(event.target)) {
        $("btnSidebarFilters").click();
        $("btnSidebarFilters").focus();
      } else if (event.key === "/" && !editing && !event.ctrlKey && !event.altKey && !event.metaKey && !$("bookDrawer").open) {
        event.preventDefault();
        if (state.activeTab !== "library") switchTab("library");
        $("searchInput").focus();
      }
    });

    window.addEventListener("popstate", () => {
      clearTimeout(searchTimer);
      state.query = queryFromUrl();
      syncFilterControls();
      loadBooks();
    });
    window.addEventListener("beforeunload", (event) => {
      if (!drawerHasChanges()) return;
      event.preventDefault();
      event.returnValue = true;
    });

    $("readingStatusFilter").onchange = (e) => {
      state.query.readingStatus = e.target.value;
      state.query.page = 1;
      syncSidebarActive();
      loadBooks();
    };

    $("sortSelect").onchange = (e) => {
      state.query.sort = e.target.value;
      state.query.page = 1;
      loadBooks();
    };

    $("tagModeSelect").onchange = (e) => {
      state.query.tagMode = e.target.value;
      state.query.page = 1;
      loadBooks();
    };

    $("btnToggleTags").onclick = () => {
      const p = $("tagMatrixPanel");
      const hidden = p.style.display === "none";
      p.style.display = hidden ? "block" : "none";
      $("btnToggleTags").textContent = hidden ? "🏷️ 收起标签台" : "🏷️ 展开标签台";
      $("btnToggleTags").setAttribute("aria-expanded", String(hidden));
    };

    $("btnResetAll").onclick = () => resetAllFilters(true);

    // Scholarly One-Click Presets
    document.querySelectorAll("[data-preset]").forEach((btn) => {
      btn.onclick = () => {
        resetAllFilters(false);
        const p = btn.dataset.preset;
        if (p === "ne_mono") {
          state.query.includeTags.add("东北");
          state.query.excludeTags.add("期刊报纸");
          state.query.excludeTags.add("地方志");
          state.query.excludeTags.add("地图");
        } else if (p === "ne_fz") {
          state.query.includeTags.add("东北");
          state.query.includeTags.add("地方志");
        } else if (p === "ne_map") {
          state.query.includeTags.add("东北");
          state.query.includeTags.add("地图");
        } else if (p === "tibet") {
          state.query.includeTags.add("西藏");
        } else if (p === "env") {
          state.query.includeTags.add("环境史");
        } else if (p === "mingqing_arch") {
          state.query.includeTags.add("档案史料");
          state.query.q = "";
        }
        if (state.statusData) renderTagMatrix(state.statusData.tags_by_dimension);
        loadBooks();
      };
    });

    // Pagination
    $("pageSizeSelect").onchange = (e) => {
      state.query.pageSize = Number(e.target.value);
      state.query.page = 1;
      loadBooks();
    };
    $("btnPrevPage").onclick = () => {
      if (state.query.page > 1) {
        state.query.page--;
        loadBooks();
      }
    };
    $("btnNextPage").onclick = () => {
      if (state.query.page < state.totalPages) {
        state.query.page++;
        loadBooks();
      }
    };

    $("chkBookPage").onchange = (event) => {
      let skipped = false;
      state.books.forEach((book) => {
        if (!selectBook(book, event.target.checked)) skipped = true;
      });
      if (skipped) toast("单次最多选择 " + MAX_BATCH_BOOKS + " 册。", "error");
      syncBookSelection();
    };
    $("btnClearSelection").onclick = () => {
      state.selectedBooks.clear();
      $("batchFeedback").textContent = "";
      syncBookSelection();
      $("chkBookPage").focus();
    };
    $("btnBatchAnnotate").onclick = () => applyBatch("annotate");
    $("btnBatchRelocate").onclick = () => applyBatch("relocate");

    // Drawer actions
    const drawer = $("bookDrawer");
    drawer.addEventListener("cancel", (event) => {
      event.preventDefault();
      closeDrawer();
    });
    drawer.addEventListener("click", (event) => {
      if (event.target !== drawer) return;
      const bounds = drawer.getBoundingClientRect();
      if (event.clientX < bounds.left || event.clientX > bounds.right ||
          event.clientY < bounds.top || event.clientY > bounds.bottom) closeDrawer();
    });
    drawer.addEventListener("keydown", (event) => {
      if (event.isComposing || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey ||
          event.target.closest?.("input, textarea, select, [contenteditable='true']")) return;
      if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
        event.preventDefault();
        navigateDrawer(event.key === "ArrowLeft" ? -1 : 1);
      }
    });
    $("btnCloseDrawer").onclick = () => closeDrawer();
    $("drPrevBook").onclick = () => navigateDrawer(-1);
    $("drNextBook").onclick = () => navigateDrawer(1);
    $("drBtnOpen").onclick = () => state.currentBook && triggerBookAction("open", state.currentBook);
    $("drBtnReveal").onclick = () => state.currentBook && triggerBookAction("reveal", state.currentBook);
    $("drBtnKindle").onclick = () => state.currentBook && triggerBookAction("send_kindle", state.currentBook);
    $("drBtnMd").onclick = () => {
      if (!state.currentBook) return;
      if (state.currentBook.has_md) triggerBookAction("open_md", state.currentBook);
      else convertBookToMd(state.currentBook, $("drBtnMd"));
    };
    $("drBtnCard").onclick = async () => {
      const b = state.currentBook;
      if (!b) return;
      try {
        const res = await apiPost("/api/book/action", {
          action: "create_card",
          title: b.title,
          rel_path: b.rel_path,
          md_path: b.md_path || "",
          format: b.format || "",
          reading_status: b.reading_status || "",
          notes: $("drNotes").value || b.notes || "",
          tags: b.tags || [],
        });
        toast(res.message, "success");
      } catch (err) {
        toast(err.message, "error");
      }
    };
    $("drBtnOcrTitle").onclick = async () => {
      const b = state.currentBook;
      const btn = $("drBtnOcrTitle");
      const hint = $("drOcrHint");
      if (!b) return;
      btn.disabled = true;
      btn.textContent = "⏳ 识别中...";
      hint.hidden = false;
      hint.textContent = "正在读取封面与前 3 页文字...";
      try {
        const res = await apiPost("/api/book/action", { action: "ocr_title", rel_path: b.rel_path });
        if (res.suggested_title) {
          $("drRenameInput").value = res.suggested_title;
          hint.textContent = `✅ 已识别并填入建议书名（引擎：${res.engine}）。请核对后再点击下方「执行重命名 / 移动目录」。`;
          toast("已识别建议书名，请核对后保存", "success");
        } else {
          hint.textContent = res.message || "未识别到可用中文书名";
        }
      } catch (err) {
        hint.textContent = "识别失败：" + err.message;
        toast(err.message, "error");
      } finally {
        btn.disabled = false;
        btn.textContent = "🔎 OCR 识别书名";
      }
    };

    $("drBtnSaveMeta").onclick = async () => {
      const book = state.currentBook;
      if (!book || state.drawerBusy) return;
      const metadata = readDrawerMetadata();
      const original = JSON.parse(state.drawerBaseline);
      const changes = Object.fromEntries(Object.entries(metadata).filter(([key, value]) =>
        JSON.stringify(value) !== JSON.stringify(original[key])));
      if (!Object.keys(changes).length) return toast("批注与标签没有改动。");
      setDrawerBusy("正在保存批注与标签");
      try {
        const res = await apiPost("/api/book/annotate", { id: book.id, ...changes });
        Object.assign(book, {
          tags: res.tags, starred: res.starred, reading_status: res.reading_status,
          custom_tags: res.custom_tags, excluded_tags: res.excluded_tags, notes: res.notes,
        });
        state.drawerExcluded = new Set(res.excluded_tags);
        $("drStarred").checked = res.starred;
        $("drStatus").value = res.reading_status;
        $("drCustomTags").value = res.custom_tags.join(", ");
        $("drNotes").value = res.notes;
        renderDrawerTagPills(book);
        state.drawerBaseline = JSON.stringify(readDrawerMetadata());
        toast(res.message, "success");
        await Promise.all([loadStatus(), loadBooks()]);
      } catch (err) {
        toast(err.message, "error");
      } finally {
        setDrawerBusy();
        $("drBtnSaveMeta").focus();
      }
    };

    $("drBtnRelocate").onclick = async () => {
      const book = state.currentBook;
      if (!book || state.drawerBusy) return;
      const changes = readDrawerMove();
      setDrawerBusy("正在重命名或移动文件");
      try {
        const res = await apiPost("/api/book/relocate", { id: book.id, ...changes });
        Object.assign(book, { title: res.title || book.title, rel_path: res.rel_path, tags: res.tags || book.tags });
        showDrawerLocation(book);
        renderDrawerTagPills(book);
        toast(res.message, "success");
        await Promise.all([loadStatus(), loadBooks()]);
      } catch (err) {
        toast(err.message, "error");
      } finally {
        setDrawerBusy();
        $("drBtnRelocate").focus();
      }
    };

    $("drBtnQuarantine").onclick = async () => {
      const book = state.currentBook;
      if (!book || state.drawerBusy) return;
      const warning = drawerHasChanges() ? "当前未保存的编辑也会舍弃。" : "";
      if (!confirm("确认将《" + book.title + "》移入移动硬盘 99_待清理与隔离区？" + warning)) return;
      setDrawerBusy("正在移入隔离区");
      try {
        const res = await apiPost("/api/book/action", { action: "quarantine", rel_path: book.rel_path });
        setDrawerBusy();
        closeDrawer(true);
        toast(res.message, "success");
        await Promise.all([loadStatus(), loadBooks()]);
      } catch (err) {
        toast(err.message, "error");
      } finally {
        setDrawerBusy();
      }
    };

    // Tab 2: Ingest events
    $("btnPickFolder").onclick = async () => {
      const finish = startOperation("ingest", "等待选择扫描目录", INGEST_CONTROLS);
      if (!finish) return;
      updateIngestTableControls();
      let dir;
      try {
        const res = await apiPost("/api/book/action", { action: "pick_folder" });
        dir = res.path;
      } catch (err) {
        toast(err.message, "error");
      } finally {
        finish();
        updateIngestTableControls();
      }
      if (dir) {
        $("ingestDirInput").value = dir;
        scanIngestFolder();
      }
    };
    $("btnScanIngest").onclick = scanIngestFolder;
    $("btnExecuteIngest").onclick = executeIngest;
    $("chkIngestToggleAll").onchange = (e) => {
      const checked = e.target.checked;
      state.ingestItems.forEach((x) => (x.selected = checked));
      renderIngestTable();
    };
    $("btnSelectAllNew").onclick = () => {
      state.ingestItems.forEach((x) => (x.selected = !x.is_duplicate));
      renderIngestTable();
    };

    // Tab 3: Tag rules studio events
    $("btnPreviewTag").onclick = previewCurrentTagRule;
    $("btnExportTagRules").onclick = async () => {
      try {
        const res = await apiGet("/api/tags/export");
        const blob = new Blob([JSON.stringify(res.doc, null, 2)], { type: "application/json;charset=utf-8" });
        const a = document.createElement("a");
        a.href = URL.createObjectURL(blob);
        a.download = "tag_rules_export.json";
        a.click();
        URL.revokeObjectURL(a.href);
        toast("已导出当前标签词典 JSON", "success");
      } catch (err) {
        toast(err.message, "error");
      }
    };
    $("btnImportTagRules").onclick = () => $("inpImportTagFile").click();
    $("inpImportTagFile").onchange = async (e) => {
      const file = e.target.files?.[0];
      e.target.value = "";
      if (!file) return;
      try {
        const parsed = JSON.parse(await file.text());
        const tags = parsed.tags || parsed;
        const replace = confirm("点击「确定」= 整体替换为导入的词典；\n点击「取消」= 合并追加到当前词典。");
        const res = await apiPost("/api/tags/import", { tags, mode: replace ? "replace" : "merge" }, true);
        toast(res.message, "success");
        state.tagRulesDoc = null;
        await Promise.all([loadTagRulesStudio(), loadStatus(), loadBooks()]);
      } catch (err) {
        toast("导入失败：" + err.message, "error");
      }
    };
    $("btnNewTag").onclick = () => {
      const name = prompt("请输入新标签名称（例如：海洋史、晋商、边疆）：");
      if (!name || !name.trim()) return;
      const clean = name.trim();
      syncCurrentRuleEditsToMemory();
      if (!state.tagRulesDoc.tags[clean]) {
        state.tagRulesDoc.tags[clean] = {
          dimension: "核心研究专题",
          keywords: [clean],
          path_keywords: [],
          exclude_keywords: [],
        };
      }
      state.selectedRuleTag = clean;
      renderTagRuleSidebar();
      renderSelectedTagRule();
    };
    $("btnDeleteTag").onclick = () => {
      const t = state.selectedRuleTag;
      if (!t) return;
      if (!confirm(`确认从词典规则中移除标签「${t}」？`)) return;
      delete state.tagRulesDoc.tags[t];
      state.selectedRuleTag = Object.keys(state.tagRulesDoc.tags)[0] || "";
      renderTagRuleSidebar();
      renderSelectedTagRule();
    };
    $("btnSaveTagRules").onclick = async () => {
      if (!state.tagRulesDoc) return;
      syncCurrentRuleEditsToMemory();
      const finish = startOperation("catalog", "正在保存规则并重算标签",
        [...CATALOG_CONTROLS, "btnNewTag", "btnDeleteTag", "editTagDim", "editTagKeywords",
          "editTagPathKeywords", "editTagExcludeKeywords"]);
      if (!finish) return;
      const editedTag = state.selectedRuleTag;
      try {
        const res = await apiPost("/api/tags/save", { tags: state.tagRulesDoc.tags }, true);
        state.tagRuleCounts = res.tag_counts || {};
        toast(res.message, "success");
        renderTagRuleSidebar();
        if (state.selectedRuleTag === editedTag) renderSelectedTagRule();
        await Promise.all([loadStatus(), loadBooks()]);
      } catch (err) {
        toast(err.message, "error");
      } finally {
        finish();
      }
    };

    // Tab 4: Duplicate Audit
    $("btnRunDupAudit").onclick = runDuplicateAudit;
  }

  async function init() {
    bindEvents();
    syncFilterControls();
    syncBookSelection();
    try {
      await Promise.all([loadStatus(), loadBooks()]);
    } catch (err) {
      toast(`初始化失败: ${err.message}`, "error");
    }
  }

  init();
})();
