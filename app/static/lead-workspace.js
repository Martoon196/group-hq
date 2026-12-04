(() => {
  const workspace = document.querySelector("[data-lead-workspace]");
  const feedback = document.querySelector("[data-lead-feedback]");
  if (!workspace || !feedback || !window.fetch) return;

  let activePanel = "";
  let saving = false;
  let feedbackTimer;

  function showPanel(id) {
    activePanel = id;
    workspace.querySelector("[data-lead-actions]").hidden = false;
    for (const button of workspace.querySelectorAll("[aria-controls]")) {
      button.setAttribute("aria-expanded", String(button.getAttribute("aria-controls") === id));
    }
    for (const panel of workspace.querySelectorAll("[data-lead-panel]")) {
      panel.hidden = panel.id !== id;
    }
  }

  function announce(message, error = false, clear = false) {
    clearTimeout(feedbackTimer);
    feedback.classList.toggle("lead-feedback-error", error);
    feedback.textContent = message;
    if (clear) feedbackTimer = setTimeout(() => { feedback.textContent = ""; }, 5000);
  }

  function refreshWorkspace(next, submittedForm) {
    // Fresh forms bring fresh command keys and row versions. Keep drafts in other forms.
    const drafts = [...workspace.querySelectorAll("[data-lead-edited]")]
      .filter(field => field.form !== submittedForm)
      .map(field => [field.id, field.value]);
    const focused = document.activeElement;
    const focusWithin = workspace.contains(focused);
    const fallbackFocus = submittedForm.closest("[data-lead-panel]")?.id || "tasks-h";
    const scrollY = window.scrollY;
    workspace.replaceChildren(...next.childNodes);
    showPanel(activePanel);
    for (const [id, value] of drafts) {
      const field = document.getElementById(id);
      if (!field) continue;
      // A route, stage or assignee may have become unavailable since the draft was entered.
      if (field instanceof HTMLSelectElement &&
          ![...field.options].some(option => !option.disabled && option.value === value)) {
        field.selectedIndex = -1;
        field.setCustomValidity("That option is no longer available. Choose again.");
      } else {
        field.value = value;
      }
      field.dataset.leadEdited = "";
    }
    if (focusWithin || focused === document.body) {
      const focusTarget = (focused.id && document.getElementById(focused.id)) ||
        document.getElementById(activePanel || fallbackFocus);
      focusTarget?.focus({ preventScroll: true });
    }
    window.scrollTo({ top: scrollY, behavior: "instant" });
  }

  function openLinkedPanel() {
    const target = document.getElementById(location.hash.slice(1));
    const panel = target?.closest("[data-lead-panel]");
    if (panel && workspace.contains(panel)) {
      showPanel(panel.id);
      target.scrollIntoView({ block: "start" });
    } else {
      showPanel("");
    }
  }

  openLinkedPanel();
  window.addEventListener("hashchange", openLinkedPanel);

  workspace.addEventListener("click", event => {
    const button = event.target.closest("[data-lead-actions] button");
    if (!button) return;
    const id = button.getAttribute("aria-controls");
    showPanel(id === activePanel ? "" : id);
    if (activePanel) {
      const panel = document.getElementById(activePanel);
      panel.focus({ preventScroll: true });
      if (panel.getBoundingClientRect().top >= window.innerHeight) {
        panel.scrollIntoView({ block: "start" });
      }
    }
  });

  workspace.addEventListener("input", event => {
    const field = event.target;
    if (field.id && field.form) {
      field.dataset.leadEdited = "";
      field.setCustomValidity("");
    }
  });

  workspace.addEventListener("submit", async event => {
    const form = event.target;
    if (event.defaultPrevented || form.method !== "post") return;
    event.preventDefault();
    if (saving) return;
    saving = true;
    const body = new URLSearchParams(new FormData(form));
    form.inert = true;
    announce("Saving…");
    try {
      const response = await fetch(form.action, { method: "POST", body, credentials: "same-origin" });
      const destination = new URL(response.url);
      if (destination.pathname === "/login" || destination.pathname === "/password") {
        announce("Your session needs attention. Sign in in another tab and try again. Your entry is still here.", true);
        return;
      }
      const ok = destination.searchParams.get("ok");
      const error = destination.searchParams.get("err");
      if (destination.pathname === location.pathname && error) {
        announce(error, true);
        return;
      }
      if (destination.pathname === location.pathname && ok) {
        const page = new DOMParser().parseFromString(await response.text(), "text/html");
        const next = page.querySelector("[data-lead-workspace]");
        if (response.ok && next) {
          refreshWorkspace(next, form);
          announce(ok, false, true);
        } else {
          announce(ok + " Reload to see the latest lead details.");
        }
        return;
      }
      if (response.status === 403) {
        announce("You don’t have access to save this lead. Your entry is still here.", true);
      } else if (response.status === 400) {
        announce("This form could not be accepted. Copy your entry before reloading.", true);
      } else {
        throw new Error("No confirmed save result");
      }
    } catch {
      // Keep the fields and command key together so a retry can safely replay the same submission.
      announce("Couldn’t confirm the save. Your entry is still here. Try submitting the same entry again.", true);
    } finally {
      form.inert = false;
      saving = false;
      if (form.isConnected && document.activeElement === document.body) {
        event.submitter?.focus({ preventScroll: true });
      }
    }
  });
})();
