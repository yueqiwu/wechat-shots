/* 笔录工具箱 · Windows 版官网
   - 主题切换 / 导航阴影 / 滚动入场
   - 从线上版本清单读取最新版本号、大小、下载地址与更新说明
*/

(() => {
  "use strict";

  const MANIFEST_URL = "https://qipaclub.top/wechat-shots-app/record-toolbox-version.json";
  const FALLBACK = {
    version: "1.0.6",
    zip: "https://qipaclub.top/wechat-shots-app/record-toolbox-1.0.6-win64.zip",
    size: 24_929_000,
    publishedAt: "2026-11-29",
    notes: [
      "交易明细导出支持 Word（.docx）与纯文本（.txt）两种格式",
      "TXT 使用同一套模板文案，UTF-8 编码，记事本可直接打开",
      "分开导出与合并导出都支持选择格式",
      "其余为 1.0.5 的修复与改进（ADB 长图重复栏、超长录屏流式保存、更新进度条等）",
    ],
  };

  const THEME_KEY = "rtb-site-theme";

  /* -------------------------------------------------- 主题 */
  const html = document.documentElement;
  const savedTheme = (() => {
    try {
      return localStorage.getItem(THEME_KEY);
    } catch (err) {
      return null;
    }
  })();
  if (savedTheme === "dark" || savedTheme === "light") {
    html.dataset.theme = savedTheme;
  } else if (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches) {
    html.dataset.theme = "dark";
  }

  const themeToggle = document.getElementById("themeToggle");
  if (themeToggle) {
    themeToggle.addEventListener("click", () => {
      const next = html.dataset.theme === "dark" ? "light" : "dark";
      html.dataset.theme = next;
      try {
        localStorage.setItem(THEME_KEY, next);
      } catch (err) {
        /* 忽略隐私模式下的写入失败 */
      }
    });
  }

  /* -------------------------------------------------- 导航阴影 */
  const nav = document.getElementById("nav");
  const onScroll = () => {
    if (nav) nav.classList.toggle("scrolled", window.scrollY > 8);
  };
  window.addEventListener("scroll", onScroll, { passive: true });
  onScroll();

  /* -------------------------------------------------- 滚动入场 */
  const revealEls = Array.from(document.querySelectorAll(".reveal"));
  const staticMode = location.search.indexOf("static=1") >= 0;
  if (staticMode || !("IntersectionObserver" in window)) {
    revealEls.forEach((el) => el.classList.add("is-visible"));
  } else {
    const io = new IntersectionObserver(
      (entries) => {
        entries.forEach((entry) => {
          if (entry.isIntersecting) {
            entry.target.classList.add("is-visible");
            io.unobserve(entry.target);
          }
        });
      },
      { threshold: 0.12, rootMargin: "0px 0px -40px 0px" }
    );
    revealEls.forEach((el) => io.observe(el));
  } else {
    revealEls.forEach((el) => el.classList.add("is-visible"));
  }

  /* -------------------------------------------------- 版本信息 */
  function formatSize(bytes) {
    if (!bytes || !Number.isFinite(Number(bytes))) return "";
    const mb = Number(bytes) / 1024 / 1024;
    return "约 " + (mb >= 10 ? Math.round(mb) : mb.toFixed(1)) + " MB";
  }

  function formatDate(value) {
    if (!value) return "";
    const m = String(value).match(/^(\d{4})-(\d{2})-(\d{2})/);
    if (!m) return String(value);
    return `${m[1]} 年 ${Number(m[2])} 月 ${Number(m[3])} 日`;
  }

  function applyVersion(info) {
    if (!info) return;
    document.querySelectorAll("[data-version]").forEach((el) => {
      el.textContent = info.version || "";
    });
    if (info.size) {
      const sizeText = formatSize(info.size);
      document.querySelectorAll("[data-size]").forEach((el) => {
        el.textContent = sizeText;
      });
    }
    if (info.zip) {
      document.querySelectorAll("[data-download]").forEach((el) => {
        el.setAttribute("href", info.zip);
        el.setAttribute("download", "");
      });
    }
    if (info.publishedAt) {
      document.querySelectorAll("[data-date]").forEach((el) => {
        el.textContent = formatDate(info.publishedAt);
      });
    }
    if (Array.isArray(info.notes) && info.notes.length) {
      document.querySelectorAll("[data-notes]").forEach((list) => {
        list.innerHTML = "";
        info.notes.forEach((line) => {
          const li = document.createElement("li");
          li.textContent = line;
          list.appendChild(li);
        });
      });
    }
  }

  async function loadVersion() {
    try {
      const resp = await fetch(MANIFEST_URL, { cache: "no-store" });
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      const info = await resp.json();
      if (info && info.version) {
        applyVersion(info);
        return;
      }
    } catch (err) {
      /* 离线打开或清单暂不可达时使用内置兜底信息 */
    }
    applyVersion(FALLBACK);
  }

  applyVersion(FALLBACK);
  loadVersion();

  /* -------------------------------------------------- 年份 */
  const yearEl = document.getElementById("year");
  if (yearEl) yearEl.textContent = String(new Date().getFullYear());
})();
