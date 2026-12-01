(() => {
  "use strict";

  document.documentElement.classList.add("js-enabled");

  // 1. Accessible mobile navigation drawer toggle with Escape & outside-click dismissal.
  const navToggle = document.getElementById("nav-toggle");
  const navCollapse = document.getElementById("topbar-collapse");
  const topbar = document.querySelector(".topbar");
  if (navToggle && navCollapse) {
    const mobileQuery = window.matchMedia("(max-width: 860px)");
    const closeNav = (restoreFocus) => {
      if (!mobileQuery.matches) return;
      navToggle.setAttribute("aria-expanded", "false");
      navCollapse.hidden = true;
      if (restoreFocus) navToggle.focus();
    };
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
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && navToggle.getAttribute("aria-expanded") === "true") {
        closeNav(true);
      }
    });
    document.addEventListener("click", (event) => {
      if (
        mobileQuery.matches &&
        navToggle.getAttribute("aria-expanded") === "true" &&
        topbar &&
        !topbar.contains(event.target)
      ) {
        closeNav(false);
      }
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

  // 5. Accessible native <dialog> confirmation modal.
  const confirmDialog = document.getElementById("confirm-dialog");
  const confirmTitleEl = document.getElementById("confirm-dialog-title");
  const confirmMessageEl = document.getElementById("confirm-dialog-message");
  const confirmProceedBtn = confirmDialog
    ? confirmDialog.querySelector("[data-dialog-confirm]")
    : null;
  let pendingConfirm = null;

  const closeConfirmDialog = (restoreFocus) => {
    const trigger = pendingConfirm ? pendingConfirm.submitter : null;
    pendingConfirm = null;
    if (confirmDialog && confirmDialog.open) {
      confirmDialog.close();
    }
    if (restoreFocus && trigger && typeof trigger.focus === "function") {
      trigger.focus();
    }
  };

  if (confirmDialog) {
    confirmDialog.querySelectorAll("[data-dialog-cancel]").forEach((btn) => {
      btn.addEventListener("click", () => closeConfirmDialog(true));
    });
    confirmDialog.addEventListener("cancel", () => {
      pendingConfirm = null;
    });
    confirmDialog.addEventListener("click", (event) => {
      if (event.target === confirmDialog) {
        closeConfirmDialog(true);
      }
    });
    if (confirmProceedBtn) {
      confirmProceedBtn.addEventListener("click", () => {
        if (!pendingConfirm) {
          closeConfirmDialog(false);
          return;
        }
        const { form, submitter } = pendingConfirm;
        pendingConfirm = null;
        if (confirmDialog.open) confirmDialog.close();
        form.dataset.confirmed = "true";
        if (typeof form.requestSubmit === "function") {
          form.requestSubmit(submitter || undefined);
        } else {
          if (submitter && submitter.name) {
            const mirror = document.createElement("input");
            mirror.type = "hidden";
            mirror.name = submitter.name;
            mirror.value = submitter.value;
            mirror.dataset.submitterMirror = submitter.name;
            form.appendChild(mirror);
          }
          form.submit();
        }
      });
    }
  }

  // 6. Clear inline comment validation errors immediately as the user types (Postel's Law).
  document.addEventListener("input", (event) => {
    const target = event.target;
    if (!(target instanceof HTMLElement) || !target.id) return;
    if (target.getAttribute("aria-invalid") === "true" && target.value && target.value.trim()) {
      target.removeAttribute("aria-invalid");
      const relatedButtons = document.querySelectorAll(
        `[data-require-comment="${CSS.escape(target.id)}"]`
      );
      relatedButtons.forEach((btn) => {
        const errId = btn.getAttribute("data-comment-error");
        const errEl = errId ? document.getElementById(errId) : null;
        if (errEl) {
          errEl.textContent = "";
          errEl.hidden = true;
        }
      });
    }
  });

  // 7. Pre-confirm comment check + dialog guard + loading state / double-submit protection.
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

    // Validate required revision/rejection comments BEFORE opening confirmation dialogs.
    const requiredCommentId = submitter && submitter.getAttribute("data-require-comment");
    if (requiredCommentId) {
      const commentField = document.getElementById(requiredCommentId);
      if (commentField && !String(commentField.value || "").trim()) {
        event.preventDefault();
        commentField.setAttribute("aria-invalid", "true");
        const errorId = submitter.getAttribute("data-comment-error");
        const errorEl = errorId ? document.getElementById(errorId) : null;
        if (errorEl) {
          errorEl.textContent = "Please add a comment explaining your decision before continuing.";
          errorEl.hidden = false;
        }
        commentField.focus();
        return;
      }
    }

    const confirmMessage =
      (submitter && submitter.getAttribute("data-confirm")) ||
      form.getAttribute("data-confirm");
    if (confirmMessage) {
      if (form.dataset.confirmed === "true") {
        delete form.dataset.confirmed;
      } else if (confirmDialog && typeof confirmDialog.showModal === "function") {
        event.preventDefault();
        const title =
          (submitter && submitter.getAttribute("data-confirm-title")) ||
          form.getAttribute("data-confirm-title") ||
          "Confirm action";
        const confirmLabel =
          (submitter && submitter.getAttribute("data-confirm-label")) ||
          form.getAttribute("data-confirm-label") ||
          "Confirm";
        const isDanger =
          (submitter && submitter.getAttribute("data-confirm-danger") === "true") ||
          form.getAttribute("data-confirm-danger") === "true";

        if (confirmTitleEl) confirmTitleEl.textContent = title;
        if (confirmMessageEl) confirmMessageEl.textContent = confirmMessage;
        if (confirmProceedBtn) {
          confirmProceedBtn.textContent = confirmLabel;
          confirmProceedBtn.classList.toggle("danger", isDanger);
          confirmProceedBtn.classList.toggle("primary", !isDanger);
        }
        pendingConfirm = { form, submitter };
        confirmDialog.showModal();
        return;
      } else if (!window.confirm(confirmMessage)) {
        event.preventDefault();
        return;
      }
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
      submitter.setAttribute("aria-busy", "true");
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

  // 8. Subtle top progress indicator on internal navigation clicks.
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
          btn.removeAttribute("aria-busy");
        });
      });
    });
  }
})();
