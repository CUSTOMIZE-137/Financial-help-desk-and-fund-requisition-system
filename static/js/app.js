(() => {
  "use strict";

  document.documentElement.classList.add("js-enabled");

  // 1. Accessible mobile navigation drawer toggle.
  const navToggle = document.getElementById("nav-toggle");
  const navCollapse = document.getElementById("topbar-collapse");
  if (navToggle && navCollapse) {
    const mobileQuery = window.matchMedia("(max-width: 860px)");
    const syncNavVisibility = () => {
      if (mobileQuery.matches) {
        const expanded = navToggle.getAttribute("aria-expanded") === "true";
        navCollapse.hidden = !expanded;
      } else {
        navCollapse.hidden = false;
      }
    };
    navToggle.addEventListener("click", () => {
      const nextExpanded = navToggle.getAttribute("aria-expanded") !== "true";
      navToggle.setAttribute("aria-expanded", String(nextExpanded));
      navCollapse.hidden = !nextExpanded;
    });
    if (typeof mobileQuery.addEventListener === "function") {
      mobileQuery.addEventListener("change", syncNavVisibility);
    }
    syncNavVisibility();
  }

  // 2. Dismissible flash messages.
  document.addEventListener("click", (event) => {
    const dismissBtn = event.target.closest(".message-dismiss");
    if (!dismissBtn) return;
    const messageEl = dismissBtn.closest(".message");
    if (messageEl) messageEl.remove();
  });

  // 3. Password visibility toggles.
  document.addEventListener("click", (event) => {
    const toggleBtn = event.target.closest("[data-toggle-password]");
    if (!toggleBtn) return;
    const targetId = toggleBtn.getAttribute("data-toggle-password");
    const input = targetId ? document.getElementById(targetId) : null;
    if (!input) return;
    const isPassword = input.type === "password";
    input.type = isPassword ? "text" : "password";
    toggleBtn.textContent = isPassword ? "Hide" : "Show";
    toggleBtn.setAttribute("aria-pressed", String(isPassword));
  });

  // 4. Dynamic Internal Audit report period fields (show Month only for Monthly, Quarter only for Quarterly).
  const periodSelect = document.getElementById("period");
  const monthField = document.querySelector("[data-period-field='month']");
  const quarterField = document.querySelector("[data-period-field='quarter']");
  if (periodSelect && (monthField || quarterField)) {
    const syncPeriodFields = () => {
      const value = periodSelect.value;
      if (monthField) {
        monthField.hidden = value !== "month";
      }
      if (quarterField) {
        quarterField.hidden = value !== "quarter";
      }
    };
    periodSelect.addEventListener("change", syncPeriodFields);
    syncPeriodFields();
  }

  // 5. Confirmation guard + loading state / double-submit protection on forms.
  let lastSubmitter = null;
  document.addEventListener("click", (event) => {
    const btn = event.target.closest("button[type='submit'], button:not([type]), input[type='submit']");
    if (btn && btn.form) {
      lastSubmitter = btn;
    }
  });

  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement)) return;

    const submitter = event.submitter || lastSubmitter;
    const confirmMessage =
      (submitter && submitter.getAttribute("data-confirm")) ||
      form.getAttribute("data-confirm");
    if (confirmMessage && !window.confirm(confirmMessage)) {
      event.preventDefault();
      return;
    }

    if (form.dataset.submitting === "true") {
      event.preventDefault();
      return;
    }
    form.dataset.submitting = "true";

    // Preserve the clicked submit button's name/value before disabling it.
    if (
      submitter &&
      submitter.name &&
      !form.querySelector(`input[type='hidden'][data-submitter-mirror='${submitter.name}']`)
    ) {
      const mirror = document.createElement("input");
      mirror.type = "hidden";
      mirror.name = submitter.name;
      mirror.value = submitter.value;
      mirror.dataset.submitterMirror = submitter.name;
      form.appendChild(mirror);
    }

    if (submitter && submitter.classList.contains("button")) {
      submitter.classList.add("is-loading");
      const loadingLabel = submitter.getAttribute("data-loading-text");
      if (loadingLabel) {
        submitter.textContent = loadingLabel;
      }
    }

    // Disable submit buttons on the next tick so native form submission proceeds uninterrupted.
    window.setTimeout(() => {
      form.querySelectorAll("button[type='submit'], button:not([type]), input[type='submit']").forEach((btn) => {
        btn.disabled = true;
      });
    }, 0);
  });

  // 6. Subtle top progress indicator on internal navigation clicks.
  const progressBar = document.getElementById("nav-progress");
  if (progressBar) {
    document.addEventListener("click", (event) => {
      const link = event.target.closest("a[href]");
      if (!link) return;
      if (
        event.defaultPrevented ||
        event.metaKey ||
        event.ctrlKey ||
        event.shiftKey ||
        event.altKey ||
        link.target === "_blank" ||
        link.hasAttribute("download")
      ) {
        return;
      }
      const href = link.getAttribute("href") || "";
      if (
        !href ||
        href.startsWith("#") ||
        href.startsWith("mailto:") ||
        href.includes("/download/") ||
        href.includes("format=csv")
      ) {
        return;
      }
      progressBar.classList.add("is-active");
    });

    window.addEventListener("pageshow", () => {
      progressBar.classList.remove("is-active");
      document.querySelectorAll("form[data-submitting='true']").forEach((form) => {
        delete form.dataset.submitting;
        form.querySelectorAll("button, input[type='submit']").forEach((btn) => {
          btn.disabled = false;
          btn.classList.remove("is-loading");
        });
      });
    });
  }
})();
