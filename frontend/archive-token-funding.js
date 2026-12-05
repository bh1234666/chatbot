"use strict";

window.ArchiveTokenFunding = (() => {
  let selected = null, version = null, generation = 0, returnFocus = null, saving = false;
  const el = (tag, value, cls) => {
    const item = document.createElement(tag);
    if (value != null) item.textContent = value;
    if (cls) item.className = cls;
    return item;
  };
  const panel = () => document.getElementById("archive-token-funding");
  const path = archive => `/api/qq-admin/archives/${encodeURIComponent(archive.archive_id)}/token-funding`;
  const status = text => { panel().querySelector("[data-funding-status]").textContent = text; };
  function controls() {
    for (const selector of ["[data-funding-save]", "[data-funding-settings-save]"])
      panel().querySelector(selector).disabled = saving || version === null;
  }

  function render(data) {
    version = data.version;
    const settings = data.settings;
    panel().querySelector("[data-funding-enabled]").checked = settings.funding_enabled;
    panel().querySelector("[data-balance-enabled]").checked = settings.balance_enabled;
    panel().querySelector("[data-balance-explanation]").value = settings.balance_explanation;
    panel().querySelector("[data-funding-settings-summary]").textContent =
      `已保存：功德榜${settings.funding_enabled ? "开启" : "关闭"}；余额${settings.balance_enabled ? "开启（仅 DeepSeek 官方 API 生效）" : "关闭"}。`;
    panel().querySelector("[data-funding-total]").textContent = `累计登记：¥${data.total_amount_cny} 元人民币`;
    const list = panel().querySelector("[data-funding-list]");
    list.replaceChildren();
    if (!data.entries.length) list.append(el("p", "还没有资助记录，所有 QQ 号默认 0 元。", "muted"));
    for (const row of data.entries) {
      const item = el("article", null, "card");
      const button = el("button", "修改", "secondary");
      button.type = "button";
      button.addEventListener("click", () => {
        if (saving) return;
        panel().querySelector("[data-funding-qq]").value = row.qq;
        panel().querySelector("[data-funding-amount]").value = row.amount_cny;
        panel().querySelector("[data-funding-amount]").focus();
      });
      item.append(el("strong", `QQ ${row.qq}`), el("p", `¥${row.amount_cny} 元`), button);
      list.append(item);
    }
  }

  async function open(archive, api) {
    if (saving) return;
    const root = panel(), changed = selected?.archive_id !== archive.archive_id;
    if (root.hidden) returnFocus = document.activeElement;
    selected = archive;
    const ticket = ++generation;
    version = null;
    root.hidden = false;
    root.querySelector("[data-funding-title]").textContent = `功德榜 · ${archive.name}`;
    root.querySelector("[data-funding-scope]").textContent = `所属群：${archive.group_id || "尚未分配"} · 存档：${archive.archive_id}`;
    root.querySelector("[data-funding-list]").replaceChildren();
    root.querySelector("[data-funding-total]").textContent = "";
    if (changed) {
      root.querySelector("[data-funding-form]").reset();
      root.querySelector("[data-funding-settings-form]").reset();
    }
    root.querySelector("[data-funding-settings-summary]").textContent = "";
    controls();
    root.setAttribute("aria-busy", "true");
    status("正在读取当前存档的功德榜……");
    root.style.scrollMarginTop = `${(document.querySelector(".la-topbar")?.getBoundingClientRect().height || 0) + 16}px`;
    root.scrollIntoView({block: "start"});
    root.querySelector("[data-funding-title]").focus({preventScroll: true});
    try {
      const data = await api(path(archive));
      if (ticket !== generation) return;
      render(data);
      status("未登记账号默认为 0 元。修改后会在下一次模型处理时生效。");
      controls();
    } catch (error) {
      if (ticket === generation) status(`读取失败：${error.message}`);
    } finally {
      if (ticket === generation) root.setAttribute("aria-busy", "false");
    }
  }

  function bind(api) {
    const root = panel();
    if (!root) return;
    root.querySelector("[data-funding-refresh]").addEventListener("click", () => selected && open(selected, api));
    root.querySelector("[data-funding-close]").addEventListener("click", () => {
      if (saving) return;
      ++generation;
      root.hidden = true;
      selected = null;
      version = null;
      if (returnFocus?.isConnected) returnFocus.focus();
    });
    root.querySelector("[data-funding-settings-form]").addEventListener("submit", async event => {
      event.preventDefault();
      if (!selected || version === null || saving) return;
      const explanation = root.querySelector("[data-balance-explanation]").value;
      if (!explanation.trim() || explanation.length > 4000) {
        status("余额说明须为 1 至 4000 字的非空文字。");
        return;
      }
      const settings = {
        funding_enabled: root.querySelector("[data-funding-enabled]").checked,
        balance_enabled: root.querySelector("[data-balance-enabled]").checked,
        balance_explanation: explanation
      };
      saving = true;
      controls();
      root.setAttribute("aria-busy", "true");
      status("正在保存注入设置……");
      try {
        const data = await api(`${path(selected)}/settings`, {
          method: "PUT", body: JSON.stringify({expected_version: version, settings})
        });
        render(data);
        status("注入设置已保存，将在下一次模型处理时生效。资助金额保持不变。");
      } catch (error) {
        version = null;
        status(`设置保存未确认：${error.message}。请刷新核对后再编辑。`);
      } finally {
        saving = false;
        controls();
        root.setAttribute("aria-busy", "false");
      }
    });
    root.querySelector("[data-funding-form]").addEventListener("submit", async event => {
      event.preventDefault();
      if (!selected || version === null || saving) return;
      const qq = root.querySelector("[data-funding-qq]").value.trim();
      const amount = root.querySelector("[data-funding-amount]").value.trim();
      if (!/^[1-9][0-9]{0,31}$/.test(qq) || !/^(?:0|[1-9][0-9]{0,9})(?:\.[0-9]{1,2})?$/.test(amount)) {
        status("请输入有效 QQ 号及非负人民币金额，最多两位小数。");
        return;
      }
      saving = true;
      controls();
      root.setAttribute("aria-busy", "true");
      status("正在保存……");
      try {
        const data = await api(`${path(selected)}/${encodeURIComponent(qq)}`, {
          method: "PUT", body: JSON.stringify({expected_version: version, amount_cny: amount})
        });
        render(data);
        status(`已保存 QQ ${qq}：¥${data.entries.find(row => row.qq === qq)?.amount_cny || "0.00"} 元。`);
      } catch (error) {
        version = null;
        status(`保存未确认：${error.message}。请刷新核对后再编辑。`);
      } finally {
        saving = false;
        controls();
        root.setAttribute("aria-busy", "false");
      }
    });
  }
  return {open, bind};
})();
