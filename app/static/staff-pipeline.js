(() => {
  const workspace = document.querySelector("[data-pipeline-workspace]");
  const feedback = document.querySelector("[data-pipeline-feedback]");
  if (!workspace || !feedback || !window.fetch) return;

  let draggedCard;
  let dropColumn;
  let saving = false;
  let feedbackTimer;
  const scrollRegion = () => workspace.querySelector("[data-pipeline-scroll]");

  function announce(text, error = false) {
    clearTimeout(feedbackTimer);
    feedback.classList.toggle("lead-feedback-error", error);
    feedback.textContent = text;
    if (!error && !saving) feedbackTimer = setTimeout(() => { feedback.textContent = ""; }, 4500);
  }

  function clearDrag() {
    draggedCard?.classList.remove("is-dragging");
    dropColumn?.classList.remove("is-drop-target");
    draggedCard = dropColumn = null;
  }

  workspace.addEventListener("dragstart", event => {
    const card = event.target.closest('[data-pipeline-card][draggable="true"]');
    if (!card) return;
    if (saving || event.target.closest("a,.pipeline-move")) {
      event.preventDefault();
      return;
    }
    draggedCard = card;
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("text/plain", draggedCard.dataset.pipelineCard);
    const bounds = draggedCard.getBoundingClientRect();
    event.dataTransfer.setDragImage(draggedCard, Math.min(bounds.width - 10, 150), 24);
    draggedCard.classList.add("is-dragging");
  });

  workspace.addEventListener("dragend", clearDrag);
  workspace.addEventListener("dragover", event => {
    if (!draggedCard || saving) return;
    const column = event.target.closest("[data-pipeline-stage]");
    if (column !== dropColumn) {
      dropColumn?.classList.remove("is-drop-target");
      dropColumn = column === draggedCard.closest("[data-pipeline-stage]") ? null : column;
      dropColumn?.classList.add("is-drop-target");
    }
    const region = scrollRegion();
    const bounds = region.getBoundingClientRect();
    if (event.clientX > bounds.right - 35) region.scrollLeft += 14;
    if (event.clientX < bounds.left + 35) region.scrollLeft -= 14;
    if (dropColumn) {
      event.preventDefault();
      event.dataTransfer.dropEffect = "move";
    }
  });

  workspace.addEventListener("drop", event => {
    if (!draggedCard) return;
    event.preventDefault();
    const stage = dropColumn?.dataset.pipelineStage;
    const form = draggedCard.querySelector("form");
    clearDrag();
    if (!stage || !form || saving) return;
    form.elements.stage.value = stage;
    form.requestSubmit();
  });

  workspace.addEventListener("submit", async event => {
    const form = event.target;
    if (event.defaultPrevented || form.method !== "post") return;
    event.preventDefault();
    if (saving) return;
    const stage = form.elements.stage.selectedOptions[0];
    const column = [...workspace.querySelectorAll("[data-pipeline-stage]")]
      .find(item => item.dataset.pipelineStage === stage.value);
    if (["won", "lost"].includes(column?.dataset.stageType) &&
        !window.confirm(`Move this deal to ${stage.textContent}?`)) return;

    const card = form.closest("[data-pipeline-card]");
    const cardId = card.dataset.pipelineCard;
    saving = true;
    card.classList.add("is-saving");
    announce("Moving deal…");
    let result = "";
    let failed = false;
    try {
      const response = await fetch(form.action, {
        method: "POST", body: new URLSearchParams(new FormData(form)), credentials: "same-origin",
      });
      const destination = new URL(response.url);
      if (destination.pathname === "/login" || destination.pathname === "/password") {
        throw new Error("Sign in again to move deals.");
      }
      if (destination.pathname !== location.pathname) {
        throw new Error(response.status === 403 ? "You don’t have access to move this deal." : "");
      }
      result = destination.searchParams.get("err") || destination.searchParams.get("ok") || "";
      if (!result) throw new Error();
      failed = destination.searchParams.has("err");
      const page = new DOMParser().parseFromString(await response.text(), "text/html");
      const next = page.querySelector("[data-pipeline-workspace]");
      if (response.ok && next) {
        const left = scrollRegion().scrollLeft;
        const top = window.scrollY;
        const restoreFocus = workspace.contains(document.activeElement);
        workspace.replaceChildren(...next.childNodes);
        const freshCard = [...workspace.querySelectorAll("[data-pipeline-card]")]
          .find(item => item.dataset.pipelineCard === cardId);
        if (restoreFocus) freshCard?.querySelector("a")?.focus({ preventScroll: true });
        const region = scrollRegion();
        if (region) {
          region.scrollLeft = left;
          if (restoreFocus && freshCard) {
            const oldBounds = region.getBoundingClientRect();
            const cardBounds = freshCard.getBoundingClientRect();
            if (cardBounds.right > oldBounds.right) region.scrollLeft += cardBounds.right - oldBounds.right + 12;
            if (cardBounds.left < oldBounds.left) region.scrollLeft -= oldBounds.left - cardBounds.left + 12;
          }
        }
        window.scrollTo({ top, behavior: "instant" });
      } else if (!failed) {
        result += " Reload to see the latest stages.";
      }
    } catch (error) {
      failed = true;
      result = error.message || "Couldn’t confirm the move. Try moving the same deal to the same stage again.";
    } finally {
      saving = false;
      card.classList.remove("is-saving");
      announce(result, failed);
    }
  });
})();
