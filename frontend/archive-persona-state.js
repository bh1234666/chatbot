"use strict";

window.ArchivePersonaState = (() => {
  let selected = null, generation = 0, returnFocus = null;
  const node = (tag, content, className) => {
    const element = document.createElement(tag);
    if (content != null) element.textContent = String(content);
    if (className) element.className = className;
    return element;
  };
  const date = value => {
    const parsed = value ? new Date(value) : null;
    return parsed && Number.isFinite(parsed.getTime()) ? parsed.toLocaleString() : "尚无更新";
  };
  const description = value => typeof value === "string" ? value :
    (value?.description || value?.overview || "");
  const title = archive => `${archive.persona?.name || archive.persona?.stable_id || "人设"} → 群 ${archive.group_id || "尚未分配"} → ${archive.name}`;
  function reveal(panel) {
    const topbar = document.querySelector(".la-topbar");
    panel.style.scrollMarginTop = `${(topbar?.getBoundingClientRect().height || 0) + 16}px`;
    panel.scrollIntoView({block: "start", behavior: "auto"});
    panel.querySelector("[data-state-title]").focus({preventScroll: true});
  }

  function paragraphCard(title, value, fallback) {
    const card = node("article", null, "archive-state-card");
    card.append(node("h4", title));
    const words = description(value);
    card.append(node("p", words || fallback, words ? "archive-state-description" : "muted"));
    if (value && typeof value === "object" && (value.updated_at || value.as_of)) {
      card.append(node("p", `更新于 ${date(value.updated_at || value.as_of)}`, "muted"));
    }
    if (value?.expired || value?.stale || value?.valid_for_current_context === false) {
      card.append(node("p", value?.kind === "relationship" && value?.expired
        ? "这是此前积累的认识，仍会保留；需结合近期互动判断是否适用。"
        : "这段记录已过期或来源已变，目前仅供回看。", "muted"));
    }
    return card;
  }

  function renderHistory(root, history) {
    root.replaceChildren();
    const items = Array.isArray(history) ? history : (history?.items || []);
    if (!items.length) {
      root.append(node("p", "尚无人设变迁记录。积累足够交流依据后，变化及其原因会显示在这里。", "muted"));
      return;
    }
    for (const item of items) {
      const entry = node("details", null, "archive-state-change");
      const when = date(item.time || item.recorded_at || item.created_at || item.updated_at);
      entry.append(node("summary", `${when} · ${item.reason || item.change_reason || "人设变迁"}`));
      entry.append(node("h5", "修改前"), node("p", description(item.before_description ?? item.before) || "沿用基础人设", "archive-state-description"));
      entry.append(node("h5", "修改后"), node("p", description(item.after_description ?? item.after) || "沿用基础人设", "archive-state-description"));
      const evidence = item.evidence || item.evidence_refs || [];
      const excerpts = Array.isArray(evidence) ? evidence.filter(x => x && typeof x === "object" && (x.span || x.text)) : [];
      if (excerpts.length) {
        entry.append(node("h5", "交流依据"));
        for (const source of excerpts) entry.append(node("blockquote", source.span || source.text));
      }
      root.append(entry);
    }
  }

  function render(panel, data) {
    const archive = data.archive, social = data.social || {}, evolution = social.evolution || {};
    panel.querySelector("[data-state-title]").textContent = title(archive);
    const cards = panel.querySelector("[data-state-cards]");
    cards.replaceChildren(
      paragraphCard("当前心情", social.group, "还没有这个存档的心情描述。"),
      paragraphCard("对这位成员的印象", social.relationship, data.user_id ? "还没有对这位成员的有据印象。" : "输入成员 QQ 号后查看。"),
      paragraphCard("人设变迁", evolution, "目前沿用基础人设，尚未形成足够稳定的变化。"),
      paragraphCard("群聊温记忆", data.warm_memory, "还没有近期群聊的整体概况。"),
      paragraphCard("长期记忆", data.long_term_memory, "尚无需要长期保留的事实或事项。")
    );
    const pending = panel.querySelector("[data-state-pending]");
    const changes = Array.isArray(evolution.pending) ? evolution.pending : (evolution.pending ? [evolution.pending] : []);
    pending.replaceChildren();
    if (changes.length) {
      pending.append(node("h4", "仍在观察的变化"));
      for (const item of changes) pending.append(node("p", item.after_description || description(item.proposal) || description(item) || item.reason || "正在积累跨多次交流的依据。", "archive-state-description"));
    }
    renderHistory(panel.querySelector("[data-state-history]"), evolution.history);
  }

  async function open(archive, api) {
    const panel = document.getElementById("archive-persona-state");
    if (!panel) return;
    const newlySelected = panel.hidden || selected?.archive_id !== archive.archive_id;
    if (newlySelected) returnFocus = document.activeElement;
    selected = archive;
    const ticket = ++generation;
    panel.hidden = false;
    panel.querySelector("[data-state-title]").textContent = title(archive);
    panel.setAttribute("aria-busy", "true");
    panel.querySelector("[data-state-status]").textContent = "正在读取当前存档的状态与修改历史……";
    panel.querySelector("[data-state-cards]").replaceChildren();
    panel.querySelector("[data-state-history]").replaceChildren();
    panel.querySelector("[data-state-pending]").replaceChildren();
    const user = panel.querySelector("[data-state-user]").value.trim();
    if (user && !/^\d{1,32}$/.test(user)) {
      panel.querySelector("[data-state-status]").textContent = "成员 QQ 号应为数字。";
      panel.setAttribute("aria-busy", "false");
      if (newlySelected) reveal(panel);
      return;
    }
    if (newlySelected) reveal(panel);
    try {
      const query = user ? `?user_id=${encodeURIComponent(user)}` : "";
      const result = await api(`/api/qq-admin/archives/${encodeURIComponent(archive.archive_id)}/persona-state${query}`);
      if (ticket !== generation) return;
      render(panel, result);
      panel.querySelector("[data-state-status]").textContent = "这些状态属于此群的此存档；切换存档后分别积累。人设变迁由交流依据决定，下方可展开查看历次变化。";
      if (newlySelected) reveal(panel);
    } catch (error) {
      if (ticket === generation) panel.querySelector("[data-state-status]").textContent = `读取失败：${error.message}`;
    } finally {
      if (ticket === generation) panel.setAttribute("aria-busy", "false");
    }
  }

  function bind(api) {
    const panel = document.getElementById("archive-persona-state");
    if (!panel) return;
    panel.querySelector("[data-state-form]").addEventListener("submit", event => {
      event.preventDefault();
      if (selected) open(selected, api);
    });
    panel.querySelector("[data-state-close]").addEventListener("click", () => {
      ++generation;
      selected = null;
      panel.hidden = true;
      panel.setAttribute("aria-busy", "false");
      if (returnFocus?.isConnected) returnFocus.focus();
      returnFocus = null;
    });
  }
  return {open, bind};
})();
