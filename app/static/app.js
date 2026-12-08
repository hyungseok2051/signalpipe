// SignalPipe UI: theme toggle, filter helpers, copy buttons.
(function () {
  const root = document.documentElement;
  const stored = localStorage.getItem("sp-theme");
  const prefersLight = window.matchMedia("(prefers-color-scheme: light)").matches;
  const initial = stored || (prefersLight ? "light" : "dark");
  root.setAttribute("data-theme", initial);

  function paint(theme) {
    root.setAttribute("data-theme", theme);
    localStorage.setItem("sp-theme", theme);
    document.querySelectorAll("[data-theme-icon]").forEach(function (el) {
      el.textContent = theme === "dark" ? "☀" : "☾";
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    paint(root.getAttribute("data-theme") || "dark");
    document.querySelectorAll("[data-theme-toggle]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        paint(root.getAttribute("data-theme") === "dark" ? "light" : "dark");
      });
    });

    // Auto-submit dashboard filters when a select changes.
    document.querySelectorAll("[data-autosubmit]").forEach(function (el) {
      el.addEventListener("change", function () {
        const form = el.closest("form");
        if (form) form.submit();
      });
    });

    // Copy-to-clipboard buttons.
    document.querySelectorAll("[data-copy]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        const target = document.querySelector(btn.getAttribute("data-copy"));
        if (!target) return;
        const text = target.innerText || target.value || "";
        navigator.clipboard.writeText(text).then(function () {
          const original = btn.textContent;
          btn.textContent = "Copied";
          setTimeout(function () { btn.textContent = original; }, 1400);
        });
      });
    });
  });
})();
