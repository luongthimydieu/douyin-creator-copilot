(() => {
  "use strict";
  const BASE = window.BASE;
  let META = null;

  // ---------------------------------------------------------------- dom helpers
  function h(tag, attrs, ...children) {
    const el = document.createElement(tag);
    if (attrs) for (const [k, v] of Object.entries(attrs)) {
      if (v == null || v === false) continue;
      if (k === "class") el.className = v;
      else if (k === "style") el.style.cssText = v;
      else if (k.startsWith("on")) el.addEventListener(k.slice(2).toLowerCase(), v);
      else if (k === "value") el.value = v;
      else if (k === "checked") el.checked = !!v;
      else if (k === "disabled") el.disabled = !!v;
      else el.setAttribute(k, v === true ? "" : v);
    }
    for (const c of children.flat(Infinity)) {
      if (c == null || c === false) continue;
      el.append(c instanceof Node ? c : document.createTextNode(String(c)));
    }
    return el;
  }
  const $ = (sel, root = document) => root.querySelector(sel);
  const clear = (el) => { while (el.firstChild) el.removeChild(el.firstChild); return el; };
  const compact = (arr) => arr.filter((x) => x != null && x !== false);
  function toast(msg, cls = "") {
    const t = h("div", { class: "toast " + cls }, String(msg));
    $("#toast").append(t);
    setTimeout(() => t.remove(), 3500);
  }
  const fmt = (n, d = 0) => (n == null || isNaN(n) ? "-" : Number(n).toLocaleString("zh-CN", { maximumFractionDigits: d, minimumFractionDigits: d }));
  const money = (n) => (n == null ? "-" : "¥" + Number(n).toFixed(2));
  const tc = (sec) => { sec = Math.round(sec || 0); return `${Math.floor(sec / 60)}:${String(sec % 60).padStart(2, "0")}`; };
  const pct = (v) => (v == null ? "-" : (v * 100).toFixed(1) + "%");
  const guard = (fn) => async (e) => { if (e) e.stopPropagation(); try { await fn(e); } catch (err) { toast(err.message, "bad"); } };
  function btn(label, fn, cls = "") { return h("button", { class: "btn " + cls, type: "button", onclick: guard(fn) }, label); }
  function card(title, ...kids) { const c = h("div", { class: "card" }); if (title) c.append(h("h2", null, title)); c.append(...compact(kids)); return c; }
  function fld(label, input, ...extra) { return h("label", { class: "fld" }, label, input, ...extra); }
  function badge(text, cls = "") { return h("span", { class: "badge " + cls }, text); }
  const STATUS = { generated: ["ok", "已生成"], failed: ["bad", "失败"], todo: ["gray", "待生成"], generating: ["warn", "生成中"], published: ["ok", "已发布"], edited: ["ok", "已剪辑"], backlog: ["gray", "待选"], suggested: ["warn", "建议"], selected: ["", "已选"], done: ["ok", "完成"], running: ["warn", "进行中"], queued: ["warn", "排队中"], cancelled: ["gray", "已取消"], skipped: ["gray", "跳过"], pending: ["warn", "等待中"], uncertain: ["bad", "结果不明"], download_failed: ["warn", "待重新下载"] };
  function statusBadge(s) { const m = STATUS[s] || ["gray", s || "-"]; return badge(m[1], m[0]); }
  function table(headers, rows) {
    const t = h("table", { class: "data" });
    t.append(h("thead", null, h("tr", null, ...headers.map((x) => h("th", null, x)))));
    const tb = h("tbody");
    rows.forEach((r) => tb.append(h("tr", null, ...r.map((c) => h("td", null, c == null ? "" : c)))));
    t.append(tb);
    return t;
  }
  function showIssues(el, issues) {
    clear(el);
    if (!issues || !issues.length) { el.append(badge("校验通过", "ok")); return; }
    issues.forEach((i) => el.append(h("div", { class: "issue " + (i.startsWith("WARN") ? "warn" : "err") }, i)));
  }
  function copyRow(label, text, joiner) {
    const value = Array.isArray(text) ? text.join(joiner || " ") : text;
    const btnCopy = btn("复制", async () => { await navigator.clipboard.writeText(value); toast("已复制", "ok"); }, "sm");
    return h("div", { class: "row", style: "margin-bottom:6px" }, h("div", { class: "grow" }, h("div", { class: "muted small" }, label), h("div", null, value || "-")), btnCopy);
  }
  function readTextFile(file) {
    return file.arrayBuffer().then((buf) => {
      const utf8 = new TextDecoder("utf-8").decode(buf);
      if (!utf8.includes("\uFFFD")) return utf8;
      try { return new TextDecoder("gb18030").decode(buf); } catch (e) { return utf8; }
    });
  }
  function csvInput(onText) {
    const file = h("input", { type: "file", accept: ".csv,text/csv", style: "max-width:260px", onchange: async () => { if (file.files[0]) onText(await readTextFile(file.files[0]), file.files[0].name); } });
    const area = h("textarea", { rows: 6, placeholder: "或者把 CSV 内容粘贴到这里…", oninput: () => onText(area.value, "") });
    return { el: h("div", { class: "stack" }, h("div", null, h("span", { class: "muted small" }, "选择文件（支持 UTF-8 / GBK）："), file), area), area };
  }

  // ---------------------------------------------------------------- api
  async function api(path, opts = {}) {
    const headers = Object.assign({}, opts.headers || {});
    const token = localStorage.getItem("copilot_token");
    if (token) headers["Authorization"] = "Bearer " + token;
    if (opts.body && typeof opts.body !== "string") { headers["Content-Type"] = "application/json"; opts = Object.assign({}, opts, { body: JSON.stringify(opts.body) }); }
    let res = await fetch(BASE + "api/" + path, Object.assign({}, opts, { headers }));
    if (res.status === 401) {
      const t = prompt("需要访问令牌（token）：");
      if (!t) throw new Error("未授权");
      localStorage.setItem("copilot_token", t);
      headers["Authorization"] = "Bearer " + t;
      res = await fetch(BASE + "api/" + path, Object.assign({}, opts, { headers }));
    }
    const text = await res.text();
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch (e) { data = text; }
    if (!res.ok) {
      const detail = data && data.detail;
      const msg = Array.isArray(detail) ? detail.map((d) => d.msg || JSON.stringify(d)).join("; ") : typeof detail === "string" ? detail : (typeof data === "string" && data.slice(0, 200)) || res.status + " " + res.statusText;
      throw new Error(msg);
    }
    return data;
  }
  const get = (p) => api(p);
  const post = (p, body) => api(p, { method: "POST", body: body || {} });
  const patch = (p, body) => api(p, { method: "PATCH", body });
  const put = (p, body) => api(p, { method: "PUT", body });
  const del = (p) => api(p, { method: "DELETE" });

  async function loadMeta() { if (!META) META = await get("meta"); $("#ws").textContent = META.workspace; return META; }

  // ---------------------------------------------------------------- router
  const NAV = [["overview", "概览"], ["topics", "选题"], ["episodes", "剧集"], ["data", "数据中心"], ["costs", "成本"], ["report", "周报"]];
  function buildNav() {
    const nav = $("#nav");
    NAV.forEach(([k, l]) => nav.append(h("a", { href: BASE + "#/" + k, "data-key": k }, l)));
  }
  function setActiveNav(key) { document.querySelectorAll("#nav a").forEach((a) => a.classList.toggle("active", a.dataset.key === key)); }
  async function render() {
    const parts = (location.hash.replace(/^#\/?/, "") || "overview").split("/");
    const view = clear($("#view"));
    view.append(h("div", { class: "empty" }, "加载中…"));
    setActiveNav(parts[0]);
    try {
      const meta = await loadMeta();
      if (parts[0] === "episodes" && parts[1]) await renderEpisode(view, parts[1], parts[2] || "brief", meta);
      else if (parts[0] === "data") await renderData(view, parts[1] || "import", meta);
      else if (parts[0] === "overview") await renderOverview(view, meta);
      else if (parts[0] === "topics") await renderTopics(view, meta);
      else if (parts[0] === "episodes") await renderEpisodes(view, meta);
      else if (parts[0] === "costs") await renderCosts(view, meta);
      else if (parts[0] === "report") await renderReport(view, meta);
      else await renderOverview(view, meta);
    } catch (err) {
      clear(view).append(card("出错了", h("div", { class: "warnbox" }, err.message)));
    }
  }

  // ---------------------------------------------------------------- overview
  function statCard(label, value, sub) {
    return card(null, h("div", { class: "stat-label" }, label), h("div", { class: "stat" }, value), h("div", { class: "muted small" }, sub || ""));
  }
  async function renderOverview(view) {
    const ov = await get("overview");
    const budget = ov.budget_cny_month;
    const used = budget ? Math.min(100, (ov.spent_month_cny / budget) * 100) : 0;
    view.append(
      h("div", { class: "grid cols-4" },
        statCard("剧集", ov.counts.episodes, `${ov.counts.shots} 个分镜`),
        statCard("选题", ov.counts.topics, "待选 / 建议 / 已选"),
        statCard("本月生成成本", money(ov.spent_month_cny), `累计 ${money(ov.spent_total_cny)}`),
        statCard("预算", budget ? money(budget) : "未设置", budget ? h("div", { class: "bar " + (used > 90 ? "bad" : used > 60 ? "warn" : "ok") }, h("span", { style: `width:${used}%` })) : "account.json 里设置 budget_cny_month")
      ),
      h("div", { class: "grid cols-2", style: "margin-top:14px" },
        card("本周建议", ov.report.recommendations.length ? h("ul", { style: "margin:0;padding-left:18px" }, ...ov.report.recommendations.map((r) => h("li", null, r))) : h("div", { class: "muted" }, "最近 7 天没有数据。去数据中心导入创作者中心的 CSV。")),
        card("待办", ov.todos.length ? h("div", { class: "stack" }, ...ov.todos.map((t) => h("div", { class: "row" }, h("a", { href: BASE + "#/episodes/" + t.slug }, t.title), h("span", { class: "muted" }, "· " + t.todo)))) : h("div", { class: "muted" }, "没有待办"))
      )
    );
  }

  // ---------------------------------------------------------------- topics
  async function renderTopics(view, meta) {
    const topics = await get("topics");
    const cols = [["backlog", "待选"], ["suggested", "建议"], ["selected", "已选"], ["done", "已完成"]];
    const by = {}; cols.forEach(([k]) => (by[k] = []));
    topics.forEach((t) => (by[t.status] || by.backlog).push(t));
    const title = h("input", { placeholder: "新选题标题", class: "grow" });
    const series = h("input", { placeholder: "系列（可空）", style: "width:160px" });
    const angle = h("input", { placeholder: "角度（可空）", class: "grow" });
    const form = h("form", { class: "inline-form", onsubmit: async (e) => {
      e.preventDefault();
      if (!title.value.trim()) return toast("标题不能为空", "bad");
      await post("topics", { title: title.value.trim(), series: series.value, angle: angle.value });
      toast("已加入待选", "ok"); render();
    } }, title, series, angle, h("button", { class: "btn primary", type: "submit" }, "加入待选"));
    const kanban = h("div", { class: "kanban" });
    for (const [key, label] of cols) {
      const col = h("div", { class: "kcol",
        ondragover: (e) => { e.preventDefault(); col.classList.add("over"); },
        ondragleave: () => col.classList.remove("over"),
        ondrop: async (e) => { e.preventDefault(); col.classList.remove("over"); const id = e.dataTransfer.getData("text/topic-id"); if (!id) return; await patch("topics/" + id, { status: key }); render(); },
      });
      col.append(h("h3", null, label, h("span", null, String(by[key].length))));
      by[key].forEach((t) => col.append(topicCard(t, meta)));
      kanban.append(col);
    }
    view.append(h("div", { class: "page-head" }, h("h1", null, "选题看板"), h("span", { class: "muted small" }, "拖拽卡片改状态")), card(null, form), h("div", { style: "height:12px" }), kanban);
  }
  function topicCard(t, meta) {
    const el = h("div", { class: "kcard", draggable: "true", ondragstart: (e) => e.dataTransfer.setData("text/topic-id", String(t.id)) });
    el.append(h("div", { class: "title" }, t.title), h("div", { class: "meta" }, [t.series, t.source && "来源: " + t.source, "热度 " + t.heat, "契合 " + t.fit].filter(Boolean).join(" · ")));
    if (t.angle) el.append(h("div", { class: "meta", style: "margin-top:4px" }, t.angle));
    const fmtSel = h("select", { class: "small", style: "padding:2px 4px;font-size:12px" }, ...meta.formats.map((f) => h("option", { value: f.key, selected: f.key === meta.default_format }, f.label)));
    el.append(h("div", { class: "row", style: "margin-top:8px" }, btn("转为剧集 →", async () => { await post(`topics/${t.id}/to-episode`, { format: fmtSel.value, series: t.series }); toast("已创建剧集", "ok"); render(); }, "sm primary"), fmtSel, btn("删除", async () => { if (!confirm("删除这个选题？")) return; await del("topics/" + t.id); render(); }, "sm danger")));
    return el;
  }

  // ---------------------------------------------------------------- episodes
  const EP_STATUS = ["idea", "brief", "storyboard", "generating", "edited", "published"];
  function statusSelect(e) {
    return h("select", { onchange: async (ev) => { await patch("episodes/" + e.slug, { status: ev.target.value }); toast("已保存", "ok"); } }, ...EP_STATUS.map((s) => h("option", { value: s, selected: s === e.status }, s)));
  }
  async function renderEpisodes(view, meta) {
    const eps = await get("episodes");
    const allSeries = [...new Set(Object.values(meta.account.formats || {}).flatMap((f) => [].concat(f.series || [])))];
    const title = h("input", { placeholder: "标题", class: "grow", required: true });
    const fmt = h("select", {}, ...meta.formats.map((f) => h("option", { value: f.key, selected: f.key === meta.default_format }, f.label)));
    const series = h("input", { list: "series-list", placeholder: "系列（可空）" });
    const duration = h("input", { type: "number", value: (meta.formats.find((f) => f.key === fmt.value) || {}).default_duration_sec || 180, style: "width:110px" });
    fmt.addEventListener("change", () => { duration.value = (meta.formats.find((f) => f.key === fmt.value) || {}).default_duration_sec || 180; });
    const form = h("form", { class: "inline-form", onsubmit: async (e) => {
      e.preventDefault();
      await post("episodes", { title: title.value.trim(), format: fmt.value, series: series.value, duration: +duration.value || null });
      toast("已创建", "ok"); render();
    } }, fld("标题", title), fld("格式", fmt), fld("系列", series, h("datalist", { id: "series-list" }, ...allSeries.map((s) => h("option", { value: s })))), fld("时长(秒)", duration), h("button", { class: "btn primary", type: "submit" }, "新建剧集"));
    const rows = eps.map((e) => [h("a", { href: BASE + "#/episodes/" + e.slug }, e.title), badge(e.format_label), statusSelect(e), `${e.shots} / ${e.generated}`, `${e.target_duration_sec}s`, money(e.cost_cny), e.job ? badge("任务进行中", "warn") : ""]);
    view.append(h("div", { class: "page-head" }, h("h1", null, "剧集")), card(null, form), card(null, eps.length ? table(["标题", "格式", "状态", "分镜 / 已生成", "时长", "成本", "任务"], rows) : h("div", { class: "empty" }, "还没有剧集")));
  }

  async function renderEpisode(view, slug, tab, meta) {
    const d = await get("episodes/" + slug);
    const ep = d.episode;
    const tabs = [["brief", "Brief"], ["storyboard", "分镜"], ["generate", "生成"], ["publish", "发布"], ["data", "数据"]];
    const series = h("input", { value: ep.series || "", placeholder: "系列", style: "width:150px" });
    const hook = h("input", { value: ep.hook || "", placeholder: "钩子（前 3 秒）", class: "grow" });
    const dur = h("input", { type: "number", value: ep.target_duration_sec, style: "width:100px" });
    const head = h("div", { class: "page-head" }, h("a", { href: BASE + "#/episodes" }, "← 剧集"), h("h1", null, ep.title), badge(d.format), statusSelect(ep), h("span", { class: "muted small monospace" }, slug));
    const info = card(null, h("div", { class: "inline-form" }, fld("系列", series), fld("钩子", hook), fld("时长(秒)", dur), h("button", { class: "btn", type: "button", onclick: async () => { await patch("episodes/" + slug, { series: series.value, hook: hook.value, target_duration_sec: +dur.value }); toast("已保存", "ok"); } }, "保存")));
    const body = h("div", { class: "stack" });
    view.append(head, info, h("div", { class: "tabs" }, ...tabs.map(([k, l]) => h("a", { href: BASE + "#/episodes/" + slug + "/" + k, class: k === tab ? "active" : "" }, l))), body);
    if (!d.shots.length && tab !== "brief" && tab !== "publish")
      body.append(card(null, h("div", { class: "row" }, h("span", { class: "muted" }, "还没有分镜。"), btn("按 brief 节拍生成骨架", async () => { const r = await post(`episodes/${slug}/storyboard/build`, {}); toast(`${r.shots} 个镜头，${r.total_sec}s`, "ok"); render(); }, "primary"))));
    if (tab === "brief") renderBriefTab(body, slug, d);
    else if (tab === "storyboard") renderStoryboardTab(body, slug, d, meta);
    else if (tab === "generate") renderGenerateTab(body, slug, d, meta);
    else if (tab === "publish") renderPublishTab(body, slug);
    else renderEpisodeDataTab(body, slug);
  }

  // ---------------------------------------------------------------- brief tab
  function renderBriefTab(body, slug, d) {
    const brief = JSON.parse(JSON.stringify(d.brief || { format: d.episode.format }));
    const issuesEl = h("div", { class: "stack" });
    const text = h("textarea", { class: "monospace", rows: Math.min(34, Math.max(14, JSON.stringify(brief, null, 2).split("\n").length + 1)), spellcheck: "false" });
    const serialize = () => { text.value = JSON.stringify(brief, null, 2); };
    serialize();
    const fields = h("div", { class: "grid cols-2" });
    const save = btn("保存并校验", async () => { const r = await put(`episodes/${slug}/brief`, { brief }); showIssues(issuesEl, r.issues); toast("已保存", "ok"); }, "primary");
    const bind = (k, el, transform) => { el.addEventListener("input", () => { brief[k] = transform ? transform(el.value) : el.value; }); el.addEventListener("change", serialize); };
    ["hook", "thesis", "summary", "cover_text"].forEach((k) => { const inp = h("input", { value: brief[k] || "", class: "w" }); bind(k, inp); fields.append(fld(k, inp)); });
    const tags = h("input", { value: (brief.tags || []).join(", "), class: "w" }); bind("tags", tags, (v) => v.split(/[,，]/).map((s) => s.trim()).filter(Boolean));
    fields.append(fld("tags（逗号分隔）", tags));
    const otherKeys = Object.keys(brief).filter((k) => !["hook", "thesis", "summary", "cover_text", "tags", "format"].includes(k));
    const pick = h("select", { class: "w", onchange: () => {
      const k = pick.value; if (!k) return;
      const cur = typeof brief[k] === "string" ? brief[k] : JSON.stringify(brief[k], null, 2);
      const v = prompt(`编辑 ${k}（对象/数组请用 JSON）：`, cur); if (v == null) return;
      try { brief[k] = JSON.parse(v); } catch (e) { brief[k] = v; }
      serialize();
    } }, h("option", { value: "" }, "— 选择其他字段编辑 —"), ...otherKeys.map((k) => h("option", { value: k }, k)));
    text.addEventListener("input", () => { try { const obj = JSON.parse(text.value); if (obj && typeof obj === "object") { Object.keys(brief).forEach((k) => delete brief[k]); Object.assign(brief, obj); } } catch (e) { /* still typing */ } });
    body.append(h("div", { class: "grid cols-2" },
      card("Brief（JSON）", h("div", { class: "row between", style: "margin-bottom:6px" }, h("span", { class: "muted small" }, "直接编辑 JSON；常用字段在右侧"), btn("格式化", serialize, "sm")), text),
      card("常用字段", fields, h("div", { style: "margin-top:10px" }, pick), h("div", { class: "row", style: "margin-top:12px" }, save))),
      card("校验", issuesEl));
    showIssues(issuesEl, d.issues);
  }

  // ---------------------------------------------------------------- storyboard tab
  async function patchShot(slug, s, fields, rerender) {
    await patch(`episodes/${slug}/shots/${s.seq}`, fields);
    toast("已保存", "ok");
    if (rerender) render();
  }
  function modelSelect(meta, current, onPick) {
    return h("select", { class: "small", onchange: (e) => onPick(e.target.value) }, h("option", { value: "" }, "默认"), ...Object.entries(meta.models).filter(([, m]) => m.provider !== "manual").map(([k, m]) => h("option", { value: k, selected: k === current }, m.label)));
  }
  function renderStoryboardTab(body, slug, d, meta) {
    const f = meta.formats.find((x) => x.label === d.format) || {};
    const dur = h("input", { type: "number", value: d.episode.target_duration_sec, style: "width:100px" });
    const ss = h("input", { type: "number", step: "0.5", value: f.shot_sec || 6, style: "width:90px" });
    const toolbar = h("div", { class: "row" }, fld("总时长(秒)", dur), fld("单镜秒数", ss),
      btn("重建分镜", async () => { if (!confirm("会覆盖现有分镜的描述和提示词，确定？")) return; const r = await post(`episodes/${slug}/storyboard/build`, { duration: +dur.value || null, shot_sec: +ss.value || null }); toast(`${r.shots} 个镜头，${r.total_sec}s`, "ok"); render(); }, "danger"));
    if (meta.llm.available) toolbar.append(btn("AI 写画面描述", async () => {
      if (!confirm(`用 ${meta.llm.model} 为空描述的镜头生成画面描述（填入后需保存）？`)) return;
      const empty = d.shots.filter((s) => !s.description);
      if (!empty.length) return toast("没有空描述的镜头");
      const r = await post("llm/shots", { slug, count: empty.length });
      for (let i = 0; i < empty.length && i < r.descriptions.length; i++) await patch(`episodes/${slug}/shots/${empty[i].seq}`, { description: r.descriptions[i], regenerate_prompt: true });
      toast(`已填入 ${Math.min(empty.length, r.descriptions.length)} 条`, "ok"); render();
    }, "primary"));
    toolbar.append(h("a", { class: "btn", href: BASE + "api/episodes/" + slug + "/export" }, "导出素材清单 CSV"));
    // A button, not a link: writing a draft creates files in JianYing's own folder, and a link
    // can be set off by a prefetch or a middle-click without anyone choosing to.
    const draftNote = h("div", { class: "muted small", style: "margin-top:6px" }, "把已生成的镜头按分镜时长排好，写成剪映草稿。没有生成好的镜头会拦住，不会留一段空的。");
    const writeDraft = async (force) => {
      const what = force
        ? "已有草稿会被改名留作备份（名字加 .prev-时间戳），然后在原位置写一个新的。在剪映里剪过的内容都在备份里。继续？"
        : "会在剪映的草稿目录里新建一个文件夹（名字以 copilot- 开头），并把素材复制进去。继续？";
      if (!confirm(what)) return;
      try {
        const r = await post(`episodes/${slug}/draft`, { force });
        const notes = [`已写入 ${r.clips} 个镜头，共 ${r.duration_sec.toFixed(2)} 秒。`];
        notes.push(`位置：${r.dir}`);
        notes.push("打开剪映，在「本地草稿」里按文件夹名找到它。");
        if (r.archived) notes.push(`旧草稿已改名保留，确认不需要了可以删：${r.archived}`);
        r.shortened.forEach((c) => notes.push(`第 ${c.seq} 个镜头的文件只有 ${c.file_sec} 秒，比分镜要求的 ${c.shot_sec} 秒短；它在时间线上仍占分镜时长，结尾是定格画面，需要重新生成。`));
        if (r.unknown.length) notes.push(`第 ${r.unknown.join("、")} 个镜头的文件读不出时长，按分镜长度截取，请在剪映里核对。`);
        clear(draftNote).append(...notes.map((t, i) => h("div", { class: i === 0 ? "" : "muted", style: "margin-top:4px" }, t)));
        toast("草稿已写入", "ok");
      } catch (err) {
        clear(draftNote).append(h("div", { class: "bad" }, err.message));
        toast(err.message, "bad");
      }
    };
    toolbar.append(btn("生成剪映草稿", () => writeDraft(false)));
    toolbar.append(btn("重新生成草稿", () => writeDraft(true), "sm"));
    body.append(card(null, toolbar, draftNote));
    const starts = []; let acc = 0; d.shots.forEach((s) => { starts.push(acc); acc += +s.duration_sec || 0; });
    const rows = d.shots.map((s, i) => {
      const desc = h("textarea", { class: "shot-desc", onchange: (e) => patchShot(slug, s, { description: e.target.value }) }, s.description || "");
      const prompt = h("textarea", { class: "shot-prompt", onchange: (e) => patchShot(slug, s, { prompt: e.target.value }) }, s.prompt || "");
      return [String(s.seq), s.beat || "", tc(starts[i]),
        h("input", { type: "number", step: "0.1", value: s.duration_sec, style: "width:70px", onchange: (e) => patchShot(slug, s, { duration_sec: +e.target.value }) }),
        desc,
        h("div", null, prompt, h("div", { class: "row", style: "margin-top:4px" }, btn("自动提示词", () => patchShot(slug, s, { regenerate_prompt: true }, true), "sm"))),
        modelSelect(meta, s.model, (v) => patchShot(slug, s, { model: v })),
        statusBadge(s.status), s.prompt_changed ? badge("提示词已改", "warn") : "",
        s.asset && s.asset.status === "generated" ? h("video", { src: `${BASE}api/media/${slug}/shot-${String(s.seq).padStart(2, "0")}.mp4`, controls: true, preload: "metadata", style: "width:110px;border-radius:6px;background:#000;display:block" }) : ""];
    });
    body.append(card(null, h("div", { style: "overflow:auto" }, table(["#", "节拍", "起点", "秒", "画面描述", "提示词", "模型", "状态", "", "预览"], rows))));
  }

  // ---------------------------------------------------------------- generate tab
  function planTable(planned) {
    return table(["#", "模型", "分辨率", "镜头", "生成", "预估", "动作 / 原因"], planned.map((p) => [String(p.seq), p.model.label, p.resolution, fmt(p.requested_sec, 1), String(p.generated_sec), money(p.cost_cny), compact([p.action === "generate" ? "生成" : p.reason, ...(p.notes || [])]).join("；")]));
  }
  function renderAssets(el, d) {
    clear(el);
    d.shots.forEach((s) => {
      if (!s.asset || s.asset.status !== "generated") return;
      el.append(h("div", { class: "asset" }, h("video", { src: `${BASE}api/media/${d.episode.slug}/shot-${String(s.seq).padStart(2, "0")}.mp4`, controls: true, preload: "metadata" }), h("div", { class: "cap" }, h("span", null, `#${s.seq} v${s.asset.prompt_version || 1}`), h("span", null, `${s.asset.model_label || s.asset.model} · ${money(s.asset.cost_cny)}`))));
    });
    if (!el.childNodes.length) el.append(h("div", { class: "muted" }, "还没有生成任何素材"));
  }
  function renderGenerateTab(body, slug, d, meta) {
    const g = meta.generate;
    const model = h("select", null, h("option", { value: "" }, `默认（${g.default_model}）`), ...Object.entries(meta.models).filter(([, m]) => m.provider !== "manual").map(([k, m]) => h("option", { value: k }, m.label)));
    const res = h("select", null, ...["480p", "720p", "768p", "1080p", "2k", "4k"].map((r) => h("option", { value: r, selected: r === g.default_resolution }, r)));
    const shots = h("input", { placeholder: "留空=全部，如 1-5,8", style: "width:150px" });
    const maxCost = h("input", { type: "number", value: g.max_cost_per_run_cny, style: "width:110px" });
    const force = h("input", { type: "checkbox" }); const mock = h("input", { type: "checkbox" }); const audio = h("input", { type: "checkbox" });
    const planEl = h("div"); const logEl = h("div", { class: "log" }, ""); const assetsEl = h("div", { class: "assets" });
    const options = () => ({ shots: shots.value, model: model.value, resolution: res.value, max_cost: +maxCost.value || null, force: force.checked, with_audio: audio.checked, provider: mock.checked ? "mock" : "auto" });
    let timer = null;
    const poll = (id) => {
      clearTimeout(timer);
      const tick = async () => {
        let j; try { j = await get("jobs/" + id); } catch (e) { return; }
        logEl.textContent = j.log.slice(-300).join("\n"); logEl.scrollTop = logEl.scrollHeight;
        if (j.status === "running" || j.status === "queued") { timer = setTimeout(tick, 2000); return; }
        const s = j.summary || {};
        logEl.textContent += `\n\n== 结束：${j.status}  完成 ${s.generated ?? "-"} / 失败 ${s.failed ?? "-"} / 等待 ${s.pending ?? "-"} / 跳过 ${s.skipped ? Object.values(s.skipped).reduce((a, b) => a + b, 0) : "-"}  成本 ${money(s.cost_cny)}` + (j.error ? `\n错误：${j.error}` : "");
        toast("任务结束：" + j.status, j.status === "done" ? "ok" : "bad");
        if (j.status === "done") render();
      };
      tick();
    };
    if (d.job && (d.job.status === "running" || d.job.status === "queued")) { logEl.textContent = d.job.log.join("\n"); poll(d.job.id); }
    renderAssets(assetsEl, d);
    const costs = d.shots.map((s) => s.asset).filter((a) => a && a.status === "generated").reduce((a, b) => a + (b.cost_cny || 0), 0);
    body.append(
      card("生成设置", h("div", { class: "inline-form" }, fld("模型", model), fld("分辨率", res), fld("镜头", shots), fld("本次预算上限(元)", maxCost),
        h("div", { class: "stack", style: "font-size:13px" }, h("label", { class: "row" }, force, "重做已生成的镜头"), h("label", { class: "row" }, audio, "让模型同时生成音频"), h("label", { class: "row" }, mock, "离线演练（mock，不联网不花钱）")),
        h("div", { class: "row" }, btn("查看计划", async () => { const r = await get(`episodes/${slug}/plan?` + new URLSearchParams({ shots: shots.value, model: model.value, resolution: res.value, force: force.checked })); planEl.replaceChildren(planTable(r.planned)); }), btn("开始生成", async () => {
          if (!mock.checked && !confirm("将调用真实生成 API 并产生费用，确定开始？")) return;
          const r = await post(`episodes/${slug}/generate`, options());
          toast("任务已启动", "ok"); poll(r.job.id);
        }, "primary"), d.job && ["running", "queued"].includes(d.job.status) ? btn("取消任务", async () => { await post(`jobs/${d.job.id}/cancel`); toast("已请求取消"); }, "danger") : ""))),
      h("div", { class: "grid cols-2" }, card("计划", planEl), card("日志", logEl)),
      card("素材", h("div", { class: "muted small", style: "margin-bottom:8px" }, `已生成 ${d.shots.filter((s) => s.asset && s.asset.status === "generated").length} 个 · 成本 ${money(costs)}`), assetsEl));
    if (!d.shots.length) planEl.append(h("div", { class: "muted" }, "先在「分镜」页生成骨架并填写画面描述，才有提示词可以生成。"));
  }

  // ---------------------------------------------------------------- publish tab
  async function renderPublishTab(body, slug) {
    const r = await get(`episodes/${slug}/metadata`);
    const m = r.metadata; const key = "copilot-checklist-" + slug;
    const saved = JSON.parse(localStorage.getItem(key) || "{}");
    for (const p of ["douyin", "bilibili"]) {
      const it = m[p];
      body.append(card(it.label, copyRow("标题", it.title), copyRow("封面字", it.cover_text), copyRow("标签", it.tags, p === "douyin" ? " " : " / "), h("div", { class: "muted small" }, "分区：" + (it.partition || "无") + " · 画幅 " + it.aspect_ratio), copyRow("简介", it.description)));
    }
    const list = h("div", { class: "stack" });
    r.checklist.forEach((line, i) => {
      if (!line.startsWith("- [ ] ")) return;
      const text = line.slice(6);
      const cb = h("input", { type: "checkbox", checked: !!saved[i], onchange: () => { saved[i] = cb.checked; localStorage.setItem(key, JSON.stringify(saved)); } });
      list.append(h("label", { class: "check" }, cb, text));
    });
    body.append(card("发布检查清单", h("div", { class: "muted small", style: "margin-bottom:6px" }, "勾选状态只保存在当前浏览器"), list));
  }

  // ---------------------------------------------------------------- episode data tab
  function lineChart(series, width = 640, height = 220) {
    const svgNS = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(svgNS, "svg"); svg.setAttribute("viewBox", `0 0 ${width} ${height}`); svg.style.width = "100%"; svg.style.height = "auto";
    const pad = 36; const all = series.flatMap((s) => s.points.map((p) => p.y)).filter((y) => y != null);
    const maxY = Math.max(1, ...all); const n = Math.max(1, ...series.map((s) => s.points.length));
    const x = (i) => pad + (i / Math.max(1, n - 1)) * (width - pad - 10); const y = (v) => height - pad - (v / maxY) * (height - 2 * pad);
    const mk = (tag, attrs) => { const e = document.createElementNS(svgNS, tag); for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v); svg.append(e); return e; };
    mk("line", { x1: pad, y1: height - pad, x2: width - 10, y2: height - pad, stroke: "#e5e7eb" });
    mk("text", { x: 4, y: y(maxY) + 4, "font-size": 10, fill: "#6b7280" }).textContent = fmt(maxY);
    series.forEach((s) => {
      const pts = s.points.map((p, i) => `${x(i)},${y(p.y)}`).join(" ");
      if (pts) mk("polyline", { points: pts, fill: "none", stroke: s.color, "stroke-width": 2 });
      s.points.forEach((p, i) => mk("circle", { cx: x(i), cy: y(p.y), r: 3, fill: s.color }));
    });
    const legend = h("div", { class: "row small" }, ...series.map((s) => h("span", { class: "row" }, h("span", { style: `width:10px;height:10px;background:${s.color};border-radius:2px;display:inline-block` }), s.name)));
    return h("div", null, svg, legend);
  }
  async function renderEpisodeDataTab(body, slug) {
    const rows = await get(`episodes/${slug}/metrics`);
    if (!rows.length) { body.append(card("数据", h("div", { class: "muted" }, "还没有这个剧集的数据。去数据中心导入创作者中心 CSV（按标题或 slug 匹配）。"))); return; }
    const platforms = [...new Set(rows.map((r) => r.platform))];
    const charts = h("div", { class: "stack" });
    platforms.forEach((p) => {
      const rs = rows.filter((r) => r.platform === p);
      charts.append(h("div", null, h("div", { class: "muted small" }, p), lineChart([{ name: "播放", color: "#2563eb", points: rs.map((r) => ({ y: r.views })) }, { name: "点赞", color: "#16a34a", points: rs.map((r) => ({ y: r.likes })) }])));
    });
    body.append(card("趋势", charts), card("快照", table(["平台", "时间", "h", "播放", "点赞", "评论", "分享", "收藏", "涨粉", "均看", "完播", "搜索", "推荐"], rows.map((r) => [r.platform, (r.captured_at || "").replace("T", " "), fmt(r.hours_since_publish, 1), fmt(r.views), fmt(r.likes), fmt(r.comments), fmt(r.shares), fmt(r.favorites), fmt(r.followers_delta), fmt(r.avg_watch_sec, 1), pct(r.completion_rate), fmt(r.traffic_search), fmt(r.traffic_recommend)]))));
  }

  // ---------------------------------------------------------------- data center
  async function renderData(view, tab, meta) {
    const tabs = [["import", "数据导入"], ["comments", "评论"], ["experiments", "实验"]];
    const body = h("div", { class: "stack" });
    view.append(h("div", { class: "page-head" }, h("h1", null, "数据中心")), h("div", { class: "tabs" }, ...tabs.map(([k, l]) => h("a", { href: BASE + "#/data/" + k, class: k === tab ? "active" : "" }, l))), body);
    if (tab === "import") await renderMetricsImport(body);
    else if (tab === "comments") await renderComments(body);
    else await renderExperiments(body);
  }
  async function renderMetricsImport(body) {
    const fieldsInfo = await get("metrics/fields");
    const state = { content: "", filename: "", mapping: {}, preview: null };
    const previewEl = h("div", { class: "stack" });
    const platform = h("select", null, h("option", { value: "" }, "自动识别"), h("option", { value: "douyin" }, "抖音"), h("option", { value: "bilibili" }, "B站"));
    const ci = csvInput(async (text, name) => { state.content = text; state.filename = name || state.filename; if (text.trim()) await doPreview(); });
    const doPreview = async () => {
      if (!state.content.trim()) return;
      state.preview = await post("metrics/preview", { content: state.content, filename: state.filename, platform: platform.value, mapping: Object.keys(state.mapping).length ? state.mapping : null });
      renderPreview();
    };
    const renderPreview = () => {
      clear(previewEl);
      const p = state.preview;
      previewEl.append(h("div", { class: "row" }, badge("平台：" + p.platform), badge(`${p.rows} 行`), p.can_import ? badge("可以导入", "ok") : badge("不能导入", "bad")));
      p.warnings.forEach((w) => previewEl.append(h("div", { class: "warnbox" }, w)));
      const colSel = (col) => h("select", { onchange: (e) => { if (e.target.value && e.target.value !== p.mapping[col]) { state.mapping[col] = e.target.value; doPreview(); } else if (!e.target.value && p.mapping[col]) { state.mapping[col] = ""; doPreview(); } } }, h("option", { value: "" }, "（忽略）"), ...fieldsInfo.fields.map((f) => h("option", { value: f, selected: (p.mapping[col] || "") === f }, f)));
      previewEl.append(h("div", { class: "grid cols-3" }, ...p.columns.map((c) => h("div", { class: "row" }, h("span", { class: "small", style: "width:110px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap", title: c }, c), colSel(c)))));
      if (p.preview.length) previewEl.append(h("div", null, h("div", { class: "muted small" }, "预览（前 5 行，已清洗）"), h("pre", { class: "monospace", style: "overflow:auto" }, JSON.stringify(p.preview, null, 2))));
      previewEl.append(h("div", { class: "row" }, btn("导入到数据库", async () => { const r = await post("metrics/import", { content: state.content, filename: state.filename, platform: platform.value, mapping: Object.keys(state.mapping).length ? state.mapping : null }); toast(`导入 ${r.imported} 行，跳过 ${r.skipped}`, "ok"); }, "primary")));
    };
    platform.addEventListener("change", doPreview);
    body.append(card("导入创作者中心 / B站后台 CSV", h("div", { class: "row between" }, h("span", { class: "muted small" }, "抖音创作者中心 → 数据中心 → 导出；B站创作中心 → 数据 → 导出。列名会自动映射，不对就手动选。"), fld("平台", platform)), ci.el), card("预览", previewEl));
  }
  async function renderComments(body) {
    const ci = csvInput(() => {});
    const resultEl = h("div", { class: "stack" });
    const days = h("input", { type: "number", value: 7, style: "width:90px" });
    const slugSel = h("select", null, h("option", { value: "" }, "全部剧集"));
    (await get("episodes")).forEach((e) => slugSel.append(h("option", { value: e.slug }, e.title)));
    const load = async () => {
      const r = await get("comments/clusters?" + new URLSearchParams({ days: days.value, slug: slugSel.value, top: 40 }));
      clear(resultEl);
      const s = r.summary;
      if (!s.total) { resultEl.append(h("div", { class: "muted" }, "还没有评论。导入评论 CSV（需含「评论内容」列，以及标题或 episode_slug 用于匹配剧集）。")); return; }
      resultEl.append(h("div", { class: "row" }, badge(`共 ${s.total} 条`), ...Object.entries(s.sentiment).map(([k, v]) => badge(`${{ positive: "正面", negative: "负面", neutral: "中性", untagged: "未标" }[k] || k} ${v}`, k === "positive" ? "ok" : k === "negative" ? "bad" : "gray"))), h("div", null, ...Object.entries(s.topics).map(([k, v]) => h("span", { class: "chip" }, `${k} ${v}`))));
      resultEl.append(table(["关键词", "次数", "点赞", "需求", "例句"], r.clusters.map((c) => [c.term, String(c.count), String(c.likes), c.tags.join(", "), c.examples.join(" ｜ ")])));
    };
    days.addEventListener("change", load); slugSel.addEventListener("change", load);
    body.append(card("导入评论", ci.el, h("div", { class: "row" }, btn("导入并打标签", async () => { if (!ci.area.value.trim()) return toast("先粘贴评论 CSV", "bad"); const r = await post("comments/import", { content: ci.area.value, filename: "" }); toast(`导入 ${r.imported}，跳过 ${r.skipped}`, "ok"); load(); }, "primary"))),
      card("关键词聚类与需求", h("div", { class: "row" }, fld("最近几天（0=不限）", days), fld("剧集", slugSel), h("button", { class: "btn", type: "button", onclick: guard(load) }, "刷新")), resultEl));
    await load();
  }
  async function renderExperiments(body) {
    const sm = await get("stats/meta");
    const metric = h("select", null, ...sm.metrics.map((m) => h("option", { value: m }, m)));
    const variable = h("select", null, ...sm.variables.map((v) => h("option", { value: v }, v)));
    const addVar = h("input", { placeholder: "或输入新变量名", style: "width:160px" });
    const atHours = h("input", { type: "number", min: "0", step: "1", value: 24, style: "width:90px", title: "用发布后多少小时的数据对比；0 = 最新快照" });
    const resultEl = h("div", { class: "stack" });
    const rows = await get("stats/experiments?metric=views");
    // Groups are keyed "variant" when one platform is compared and "platform:variant" when
    // several are, because the same variant name then means a different set of videos per platform.
    const groupOf = (r, pair, name) => r.groups[name] || r.groups[pair.platform + ":" + name];
    const run = async () => {
      const v = variable.value || addVar.value.trim(); if (!v) return toast("先选变量", "bad");
      const r = await get("stats/compare?" + new URLSearchParams({ variable: v, metric: metric.value, at_hours: atHours.value }));
      clear(resultEl);
      resultEl.append(h("div", { class: "warnbox" }, r.conclusion));
      if (r.at_hours) resultEl.append(h("div", { class: "muted small" }, `按发布后 ${r.at_hours} 小时的数据对比（容差 ±50%）。`));
      if (r.skipped && r.skipped.off_target) resultEl.append(h("div", { class: "muted small" }, `另有 ${r.skipped.off_target} 条实验在这个时点前后没有数据，未参与对比。`));
      if (r.skipped && r.skipped.no_data) resultEl.append(h("div", { class: "muted small" }, `另有 ${r.skipped.no_data} 条实验还没有导入任何数据。`));
      r.pairs.forEach((p) => {
        const ga = groupOf(r, p, p.a), gb = groupOf(r, p, p.b);
        if (!ga || !gb) return;
        const head = (r.platform ? "" : p.platform + " · ") + `${p.a} vs ${p.b}`;
        resultEl.append(card(head, h("div", { class: "row" }, badge(`n=${ga.n} 均值 ${fmt(ga.mean, 4)}`, ""), badge(`n=${gb.n} 均值 ${fmt(gb.mean, 4)}`, ""), p.diff_pct != null ? badge(`${p.diff_pct > 0 ? "+" : ""}${p.diff_pct}%`, p.diff_pct > 0 ? "ok" : "bad") : ""), h("div", { class: "muted small", style: "margin-top:6px" }, p.verdict + (p.p != null ? `（t=${p.t}, p=${p.p}, df=${p.df}）` : ""))));
      });
    };
    body.append(card("单变量对比", h("div", { class: "inline-form" }, fld("变量", variable), fld("或", addVar), fld("指标", metric), fld("发布后小时", atHours), h("button", { class: "btn primary", type: "button", onclick: guard(run) }, "对比")), h("div", { class: "muted small", style: "margin-top:6px" }, "每条视频都取发布后同一时点的数据来比，不拿发布一天的和发布七天的比。各平台分开比，不合并。用 CLI 记录实验：python -m copilot experiment add --hypothesis \"…\" --variable 钩子 --variant 悬念 --metric views --episode <slug>。每组至少 5 个样本才会给结论。"), resultEl),
      card("实验台账", rows.rows.length ? table(["#", "剧集", "假设", "变量", "变体", "views（最新）", "状态"], rows.rows.map((r) => [String(r.id), r.slug || "-", r.hypothesis, r.variable || "-", r.variant || "-", r.value == null ? "-" : fmt(r.value), r.status])) : h("div", { class: "muted" }, "还没有实验记录")));
  }

  // ---------------------------------------------------------------- costs / report
  async function renderCosts(view) {
    const c = await get("costs");
    const maxModel = Math.max(1, ...c.by_model.map((r) => r.cost_cny));
    const pctBudget = c.budget_cny_month ? Math.min(100, (c.month_total_cny / c.budget_cny_month) * 100) : 0;
    view.append(h("div", { class: "page-head" }, h("h1", null, "成本")),
      h("div", { class: "grid cols-3" }, statCard("本月已生成", money(c.month_total_cny), c.month), statCard("预算", c.budget_cny_month ? money(c.budget_cny_month) : "未设置", c.budget_cny_month ? h("div", { class: "bar " + (pctBudget > 90 ? "bad" : pctBudget > 60 ? "warn" : "ok") }, h("span", { style: `width:${pctBudget}%` })) : ""), statCard("按模型", c.by_model.length ? `${c.by_model.length} 种` : "-", "已生成素材口径")),
      h("div", { class: "grid cols-2", style: "margin-top:14px" },
        card("按剧集", c.rows.length ? table(["剧集", "已生成", "实际成本", "整集预估（standard）"], c.rows.map((r) => [h("a", { href: BASE + "#/episodes/" + r.slug }, r.title), String(r.generated), money(r.cost_cny), money(r.estimate_standard_cny)])) : h("div", { class: "muted" }, "还没有数据")),
        card("按模型", h("div", { class: "stack" }, ...c.by_model.map((r) => h("div", { class: "hbar" }, h("span", null, r.model), h("div", { class: "bar" }, h("span", { style: `width:${(r.cost_cny / maxModel) * 100}%` })), h("span", { class: "num" }, money(r.cost_cny))))))));
  }
  async function renderReport(view) {
    const days = h("input", { type: "number", value: 7, style: "width:90px" });
    const body = h("div", { class: "stack" });
    const load = async () => {
      const r = await get("report/weekly?days=" + days.value);
      const s = await post("report/suggest", { days: +days.value, add: false });
      clear(body);
      body.append(card("建议", h("ul", { style: "margin:0;padding-left:18px" }, ...r.recommendations.map((x) => h("li", null, x)))));
      body.append(card("本期数据", r.items.length ? table(["平台", "剧集", "播放", "点赞", "评论", "完播", "互动率", "涨粉"], [...r.items].sort((a, b) => (b.views || 0) - (a.views || 0)).map((it) => { const eng = it.views ? (it.likes + it.comments + it.shares + it.favorites) / it.views : null; return [it.platform, it.title, fmt(it.views), fmt(it.likes), fmt(it.comments), pct(it.completion_rate), pct(eng), fmt(it.followers_delta)]; })) : h("div", { class: "muted" }, "没有数据"), r.path ? h("div", { class: "muted small", style: "margin-top:8px" }, "报告已写入 " + r.path) : ""));
      const suggestionList = s.suggestions.length
        ? h("div", { class: "stack" },
            ...s.suggestions.map((x) => h("div", null,
              h("div", null, h("b", null, x.title), " ", h("span", { class: "muted small" }, `系列 ${x.series || "-"} · 热度 ${x.heat} · 契合 ${x.fit}`)),
              h("div", { class: "muted small" }, `${x.angle} · ${x.reason}`))),
            btn("全部加入选题库", async () => { await post("report/suggest", { days: +days.value, add: true }); toast("已加入（状态：建议）", "ok"); }, "primary"))
        : h("div", { class: "muted" }, "没有明显的信号，先保持周更。");
      body.append(card("下期选题建议", suggestionList));
    };
    days.addEventListener("change", load);
    view.append(h("div", { class: "page-head" }, h("h1", null, "周报"), fld("统计窗口（天）", days), h("button", { class: "btn", type: "button", onclick: guard(load) }, "刷新")), body);
    await load();
  }

  // ---------------------------------------------------------------- boot
  buildNav();
  window.addEventListener("hashchange", render);
  render();
})();
