/* ============================================================
 * 医保飞检院内压力测试看板 — 轻量交互
 * 功能：
 *   1. 折叠面板（题目详情 / 风险条目详情）
 *   2. 表格列排序（点击 th）
 *   3. Tab 切换（按 hash 锚点 + 平滑滚动）
 *   4. 筛选表单 Enter 提交支持
 *   5. 空 hash 时默认激活第一个 tab
 * 设计原则：纯 vanilla JS、零依赖、defer 加载、不破坏无 JS 时的可读性
 * ============================================================ */

(function () {
  "use strict";

  // ---------- 1. 折叠面板 ----------
  function initCollapsibles() {
    var items = document.querySelectorAll("[data-collapsible]");
    if (!items.length) return;

    items.forEach(function (item) {
      // 找到 header 和 body（兼容多种结构）
      var header = item.querySelector(".question-header, .risk-row-collapse, [data-collapse-trigger]");
      var body = item.querySelector(".question-body, .collapse-body");
      var toggle = item.querySelector(".collapse-toggle");

      if (!header || !body) {
        // 整行点击（如 risk-row）— 用行自身作为切换
        if (item.tagName === "TR") {
          item.addEventListener("click", function (e) {
            // 避免链接/按钮被吞
            if (e.target.tagName === "A" || e.target.tagName === "BUTTON") return;
            item.classList.toggle("is-open");
            var hidden = item.querySelectorAll("[hidden]");
            hidden.forEach(function (h) {
              if (h.hasAttribute("hidden")) h.removeAttribute("hidden");
              else h.setAttribute("hidden", "");
            });
          });
          item.style.cursor = "pointer";
        }
        return;
      }

      function togglePanel() {
        var isHidden = body.hasAttribute("hidden");
        if (isHidden) {
          body.removeAttribute("hidden");
          item.classList.add("is-open");
          if (toggle) toggle.textContent = "−";
        } else {
          body.setAttribute("hidden", "");
          item.classList.remove("is-open");
          if (toggle) toggle.textContent = "+";
        }
      }

      header.addEventListener("click", function (e) {
        // 避免内部链接/按钮被吞
        if (e.target.tagName === "A" || e.target.tagName === "BUTTON") return;
        togglePanel();
      });

      if (toggle) {
        toggle.addEventListener("click", function (e) {
          e.stopPropagation();
          togglePanel();
        });
      }
    });
  }

  // ---------- 2. 表格列排序 ----------
  function initTableSort() {
    var tables = document.querySelectorAll("table.data-table[data-sortable]");
    if (!tables.length) return;

    tables.forEach(function (table) {
      var headers = table.querySelectorAll("thead th");
      headers.forEach(function (th, idx) {
        if (th.hasAttribute("data-no-sort")) return;
        th.style.cursor = "pointer";
        th.setAttribute("title", "点击排序");
        th.addEventListener("click", function () {
          sortTableByColumn(table, idx, th);
        });
      });
    });
  }

  function sortTableByColumn(table, colIdx, th) {
    var tbody = table.querySelector("tbody");
    if (!tbody) return;
    var rows = Array.prototype.slice.call(tbody.querySelectorAll("tr"));
    var currentOrder = th.getAttribute("data-sort-order") || "none";
    var newOrder = currentOrder === "asc" ? "desc" : "asc";

    // 清除其它列的排序标记
    table.querySelectorAll("thead th").forEach(function (other) {
      if (other !== th) other.removeAttribute("data-sort-order");
    });
    th.setAttribute("data-sort-order", newOrder);

    var isNumeric = th.hasAttribute("data-sort-type") && th.getAttribute("data-sort-type") === "num";

    rows.sort(function (a, b) {
      var cellA = a.cells[colIdx] ? a.cells[colIdx].textContent.trim() : "";
      var cellB = b.cells[colIdx] ? b.cells[colIdx].textContent.trim() : "";
      var cmp;
      if (isNumeric) {
        var numA = parseFloat(cellA.replace(/[^\d.\-]/g, "")) || 0;
        var numB = parseFloat(cellB.replace(/[^\d.\-]/g, "")) || 0;
        cmp = numA - numB;
      } else {
        cmp = cellA.localeCompare(cellB, "zh-CN");
      }
      return newOrder === "asc" ? cmp : -cmp;
    });

    rows.forEach(function (row) {
      tbody.appendChild(row); // 重新插入按新顺序
    });
  }

  // ---------- 3. Tab 切换 ----------
  function initTabs() {
    var tabbar = document.querySelector(".tabbar");
    if (!tabbar) return;
    var links = tabbar.querySelectorAll(".tab-link");

    function activateByHash() {
      var hash = window.location.hash;
      var matched = false;
      links.forEach(function (link) {
        var href = link.getAttribute("href") || "";
        if (hash && href === hash) {
          link.classList.add("is-active");
          matched = true;
        } else {
          link.classList.remove("is-active");
        }
      });
      // 默认激活第一个
      if (!matched && links.length > 0) {
        links[0].classList.add("is-active");
      }
    }

    links.forEach(function (link) {
      link.addEventListener("click", function () {
        links.forEach(function (l) { l.classList.remove("is-active"); });
        link.classList.add("is-active");
      });
    });

    window.addEventListener("hashchange", activateByHash);
    activateByHash();
  }

  // ---------- 4. 筛选表单 ----------
  function initFilterForm() {
    var form = document.querySelector(".filter-form");
    if (!form) return;
    // Enter 自动提交已经由浏览器原生处理；这里仅做"应用筛选"按钮的禁用状态提示
    var submit = form.querySelector(".filter-submit");
    if (submit) {
      form.addEventListener("submit", function () {
        submit.disabled = true;
        submit.textContent = "正在应用…";
        // 真实场景下页面会刷新，这里只是 fallback
        setTimeout(function () {
          submit.disabled = false;
          submit.textContent = "应用筛选";
        }, 1500);
      });
    }
  }

  // ---------- 5. KPI 数字滚动入场（轻量） ----------
  function animateKpi() {
    var values = document.querySelectorAll(".kpi-value");
    if (!values.length || !("IntersectionObserver" in window)) return;

    var observer = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (entry.isIntersecting) {
          entry.target.classList.add("is-visible");
          observer.unobserve(entry.target);
        }
      });
    }, { threshold: 0.3 });

    values.forEach(function (v) { observer.observe(v); });
  }

  // ---------- 入口 ----------
  function init() {
    try {
      initCollapsibles();
      initTableSort();
      initTabs();
      initFilterForm();
      animateKpi();
    } catch (err) {
      // 静默失败：JS 错误不应影响页面可读性
      if (window.console && console.error) {
        console.error("[inspection-bank] init error:", err);
      }
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
