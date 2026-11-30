/* ISycle release management UI. No build step; talks to the bridge API. */
(() => {
  "use strict";

  const MANAGER_ROLES = new Set(["po", "admin"]);
  const ROLE_STORAGE_KEY = "icycle.role";
  const ROUTE_RELEASE = /^#release\/([\w-]+)$/;

  const KNOWN_ROLES = new Set(["po", "admin", "viewer"]);
  const storedRole = localStorage.getItem(ROLE_STORAGE_KEY);

  const state = {
    role: KNOWN_ROLES.has(storedRole) ? storedRole : "po",
    releases: [],
    current: null,
    filter: "",
    lastRoute: null,
    loaded: false,
  };

  const $ = (id) => document.getElementById(id);

  const escapeHtml = (value) =>
    String(value ?? "").replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    }[ch]));

  const plural = (count, singular, pluralForm = `${singular}s`) =>
    `${count} ${count === 1 ? singular : pluralForm}`;

  const canManage = () => MANAGER_ROLES.has(state.role);

  const todayIso = () => {
    const now = new Date();
    const local = new Date(now.getTime() - now.getTimezoneOffset() * 60000);
    return local.toISOString().slice(0, 10);
  };

  async function api(path, options = {}) {
    const response = await fetch(path, {
      ...options,
      headers: {
        "Content-Type": "application/json",
        "X-ISycle-Role": state.role,
        ...(options.headers || {}),
      },
    });
    let data = {};
    try {
      data = await response.json();
    } catch {
      data = {};
    }
    if (!response.ok) {
      const error = new Error(data.error || `Request failed (${response.status})`);
      error.status = response.status;
      error.field = data.field || null;
      throw error;
    }
    return data;
  }

  function showToast(message, kind = "success") {
    const toast = document.createElement("div");
    toast.className = `toast${kind === "error" ? " toast--error" : ""}`;
    toast.textContent = message;
    toast.addEventListener("click", () => toast.remove());
    $("toasts").appendChild(toast);
    window.setTimeout(() => toast.remove(), 6000);
  }

  function statusClass(status) {
    return `status-pill status-pill--${String(status).toLowerCase()}`;
  }

  /* Release list ---------------------------------------------------------- */

  function statusCell(release) {
    const label = escapeHtml(release.status);
    if (release.status === "Deprecated" && release.note) {
      return `<span class="has-tooltip" tabindex="0" role="note"
                    aria-label="${escapeHtml(release.status)}: ${escapeHtml(release.note)}"
                    data-tooltip="${escapeHtml(release.note)}">${label}</span>`;
    }
    return label;
  }

  function releaseRow(release) {
    const deprecated = release.status === "Deprecated" ? " is-deprecated" : "";
    const deleteButton = canManage()
      ? `<button type="button" class="row-button row-button--danger"
                 data-action="delete" data-id="${escapeHtml(release.id)}"
                 aria-label="Delete release ${escapeHtml(release.name)}" title="Delete release">
           <svg viewBox="0 0 16 16" width="16" height="16" fill="none" aria-hidden="true">
             <path d="M3 4h10M6.5 4V2.8h3V4M4.2 4l.6 9.2h6.4L11.8 4M6.6 6.5v4.2M9.4 6.5v4.2"
                   stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"/>
           </svg>
         </button>`
      : "";
    return `
      <tr data-id="${escapeHtml(release.id)}" tabindex="0" class="${deprecated.trim()}">
        <td class="cell-name">
          <button type="button" class="cell-name-button" data-action="open"
                  data-id="${escapeHtml(release.id)}">${escapeHtml(release.name)}</button>
        </td>
        <td>${statusCell(release)}</td>
        <td>${escapeHtml(release.target_date_label)}</td>
        <td>${release.user_story_count}</td>
        <td class="cell-actions">
          <button type="button" class="row-button" data-action="open"
                  data-id="${escapeHtml(release.id)}"
                  aria-label="View release ${escapeHtml(release.name)}" title="View release">
            <svg viewBox="0 0 16 16" width="16" height="16" fill="none" aria-hidden="true">
              <path d="M1.8 8s2.2-3.6 6.2-3.6S14.2 8 14.2 8 12 11.6 8 11.6 1.8 8 1.8 8Z"
                    stroke="currentColor" stroke-width="1.2" stroke-linejoin="round"/>
              <circle cx="8" cy="8" r="1.7" stroke="currentColor" stroke-width="1.2"/>
            </svg>
          </button>
          ${deleteButton}
        </td>
      </tr>`;
  }

  function renderTable() {
    const query = state.filter.trim().toLowerCase();
    const rows = state.releases.filter((release) =>
      !query ||
      [release.name, release.status, release.target_date_label]
        .join(" ")
        .toLowerCase()
        .includes(query)
    );
    $("releaseRows").innerHTML = rows.map(releaseRow).join("");
    const empty = $("emptyState");
    empty.hidden = !state.loaded || rows.length > 0;
    empty.textContent = state.releases.length
      ? "No releases match your search."
      : "No releases yet. Create the first release to get started.";
  }

  function highlightRelease(id) {
    const row = $("releaseRows").querySelector(`tr[data-id="${id}"]`);
    if (!row) return;
    row.classList.add("is-new");
    row.scrollIntoView({ block: "nearest", behavior: "smooth" });
    window.setTimeout(() => row.classList.remove("is-new"), 3000);
  }

  async function loadReleases() {
    try {
      const data = await api("/api/releases");
      state.releases = data.items || [];
      state.loaded = true;
      $("loadingState").hidden = true;
      renderTable();
    } catch (error) {
      $("loadingState").textContent =
        `Could not load releases. ${error.message}`;
      showToast(`Could not load releases: ${error.message}`, "error");
    }
  }

  /* Detail view ----------------------------------------------------------- */

  function renderSprints(release) {
    const list = $("sprintList");
    if (!release.sprints.length) {
      list.innerHTML =
        '<li class="sprint-empty">No sprints are linked to this release yet.</li>';
    } else {
      list.innerHTML = release.sprints.map((sprint) => `
        <li>
          <span>
            <span class="sprint-list__name">${escapeHtml(sprint.name)}</span>
            <span class="sprint-list__meta">
              ${plural(sprint.user_story_count, "user story", "user stories")} ·
              ${sprint.closed_user_story_count} closed
            </span>
          </span>
          ${canManage() ? `
            <button type="button" class="button button--secondary"
                    data-action="remove-sprint" data-sprint-id="${escapeHtml(sprint.id)}">
              Remove
            </button>` : ""}
        </li>`).join("");
    }
    $("sprintHint").textContent = release.sprint_count
      ? `${plural(release.sprint_count, "sprint")} in this release`
      : "A release can exist without sprints, but release notes need one.";
  }

  function renderStories(release) {
    const tbody = $("storyRows");
    tbody.innerHTML = release.user_stories.map((story) => `
      <tr>
        <td>${escapeHtml(story.id)}</td>
        <td>${escapeHtml(story.title)}</td>
        <td>${escapeHtml(story.sprint_name)}</td>
        <td>
          <span class="state-pill${story.state === "closed" ? " state-pill--closed" : ""}">
            ${escapeHtml(story.state)}
          </span>
        </td>
      </tr>`).join("");
    $("storyEmpty").hidden = release.user_stories.length > 0;
    $("storyHint").textContent = release.user_story_count
      ? `${release.closed_user_story_count} of ${plural(release.user_story_count, "user story", "user stories")} closed`
      : "No user stories linked.";
  }

  function resetNotes() {
    $("notesActions").hidden = true;
    $("notesOutput").textContent = "";
    $("notesHint").classList.remove("field-error");
    $("notesHint").textContent =
      "Release notes include the closed user stories from the sprints in this release.";
  }

  async function refreshSprintOptions(release) {
    const select = $("sprintSelect");
    const addButton = $("addSprintButton");
    try {
      const data = await api("/api/sprints");
      if (!state.current || state.current.id !== release.id) return;
      const available = (data.items || []).filter((sprint) => !sprint.release_id);
      if (!available.length) {
        select.innerHTML = '<option value="">No unassigned sprints</option>';
        select.disabled = true;
        addButton.disabled = true;
        return;
      }
      select.innerHTML = available.map((sprint) => `
        <option value="${escapeHtml(sprint.id)}">
          ${escapeHtml(sprint.name)} (${sprint.closed_user_story_count}/${sprint.user_story_count} closed)
        </option>`).join("");
      select.disabled = false;
      addButton.disabled = false;
    } catch (error) {
      select.innerHTML = '<option value="">Could not load sprints</option>';
      select.disabled = true;
      addButton.disabled = true;
      showToast(`Could not load sprints: ${error.message}`, "error");
    }
    $("sprintAdd").hidden = !canManage();
  }

  function renderDetail(release) {
    state.current = release;
    $("detailName").textContent = release.name;
    $("detailStatus").className = statusClass(release.status);
    $("detailStatus").textContent = release.status;
    $("detailDate").textContent = `Target date: ${release.target_date_label}`;
    $("detailStoryCount").textContent =
      `${plural(release.user_story_count, "user story", "user stories")} (${release.closed_user_story_count} closed)`;
    $("detailDelete").hidden = !canManage();
    renderSprints(release);
    renderStories(release);
    resetNotes();
    refreshSprintOptions(release);
  }

  async function fetchRelease(id) {
    return api(`/api/releases/${encodeURIComponent(id)}`);
  }

  async function openRelease(id, { push = true } = {}) {
    try {
      const release = await fetchRelease(id);
      renderDetail(release);
      $("listView").hidden = true;
      $("detailView").hidden = false;
      document.title = `${release.name} · Release management · ISycle`;
      state.lastRoute = `#release/${id}`;
      if (push) history.pushState({ releaseId: id }, "", state.lastRoute);
      window.scrollTo({ top: 0, behavior: "auto" });
    } catch (error) {
      showToast(`Could not open release: ${error.message}`, "error");
      if (error.status === 404) navigateToList(true);
    }
  }

  async function refreshDetail() {
    if (!state.current) return;
    try {
      renderDetail(await fetchRelease(state.current.id));
    } catch (error) {
      showToast(`Could not refresh release: ${error.message}`, "error");
    }
  }

  function navigateToList(push) {
    $("detailView").hidden = true;
    $("listView").hidden = false;
    state.current = null;
    document.title = "Release management · ISycle";
    state.lastRoute = "";
    if (push) history.pushState({}, "", "/releases");
    loadReleases();
  }

  /* Confirmation dialog --------------------------------------------------- */

  function confirmAction({ title, message, confirmLabel, danger = true }) {
    return new Promise((resolve) => {
      const dialog = $("confirmDialog");
      $("confirmTitle").textContent = title;
      $("confirmMessage").textContent = message;
      const action = $("confirmAction");
      action.textContent = confirmLabel;
      action.className = `button ${danger ? "button--danger" : "button--primary"}`;
      dialog.returnValue = "";
      const onClose = () => {
        dialog.removeEventListener("close", onClose);
        resolve(dialog.returnValue === "confirm");
      };
      dialog.addEventListener("close", onClose);
      dialog.showModal();
    });
  }

  /* Create dialog --------------------------------------------------------- */

  function clearFieldErrors() {
    for (const [field, errorId] of [
      ["name", "nameError"],
      ["status", "statusError"],
      ["target_date", "dateError"],
    ]) {
      $(errorId).hidden = true;
      $(errorId).textContent = "";
      const input = field === "name" ? $("releaseName")
        : field === "status" ? $("releaseStatus") : $("releaseDate");
      input.removeAttribute("aria-invalid");
    }
    $("formError").hidden = true;
    $("formError").textContent = "";
  }

  function clearFieldError(inputId, errorId) {
    $(errorId).hidden = true;
    $(errorId).textContent = "";
    $(inputId).removeAttribute("aria-invalid");
  }

  function setFieldError(field, message) {
    const map = {
      name: ["releaseName", "nameError"],
      status: ["releaseStatus", "statusError"],
      target_date: ["releaseDate", "dateError"],
    };
    const entry = map[field];
    if (!entry) {
      $("formError").textContent = message;
      $("formError").hidden = false;
      return;
    }
    const [inputId, errorId] = entry;
    $(inputId).setAttribute("aria-invalid", "true");
    $(errorId).textContent = message;
    $(errorId).hidden = false;
  }

  function openCreateDialog() {
    if (!canManage()) return;
    $("createForm").reset();
    $("releaseStatus").value = "Draft";
    $("releaseDate").min = todayIso();
    clearFieldErrors();
    $("createDialog").showModal();
    $("releaseName").focus();
  }

  async function submitCreate(event) {
    event.preventDefault();
    clearFieldErrors();

    const name = $("releaseName").value.trim();
    const status = $("releaseStatus").value;
    const targetDate = $("releaseDate").value;
    let invalid = false;

    if (!name) {
      setFieldError("name", "Release name is required.");
      invalid = true;
    }
    if (!status) {
      setFieldError("status", "Status is required.");
      invalid = true;
    }
    if (!targetDate) {
      setFieldError("target_date", "Target date is required.");
      invalid = true;
    } else if (targetDate < todayIso()) {
      setFieldError("target_date", "Target date must be today or later.");
      invalid = true;
    }
    if (invalid) return;

    const submit = $("createSubmit");
    submit.disabled = true;
    try {
      const release = await api("/api/releases", {
        method: "POST",
        body: JSON.stringify({ name, status, target_date: targetDate }),
      });
      $("createDialog").close();
      showToast(`Release “${release.name}” created.`);
      await loadReleases();
      highlightRelease(release.id);
    } catch (error) {
      if (error.field) setFieldError(error.field, error.message);
      else {
        $("formError").textContent = error.message;
        $("formError").hidden = false;
      }
      showToast(`Could not create release: ${error.message}`, "error");
    } finally {
      submit.disabled = false;
    }
  }

  /* Actions --------------------------------------------------------------- */

  async function deleteRelease(release) {
    const confirmed = await confirmAction({
      title: "Delete release?",
      message:
        `Deleting “${release.name}” will unlink ` +
        `${plural(release.sprint_count, "sprint")} and ` +
        `${plural(release.user_story_count, "user story", "user stories")} ` +
        "from the release. The sprints and user stories themselves are not " +
        "deleted. This action cannot be undone.",
      confirmLabel: "Delete release",
    });
    if (!confirmed) return;
    try {
      const result = await api(
        `/api/releases/${encodeURIComponent(release.id)}`,
        { method: "DELETE" }
      );
      showToast(
        `Release “${result.name}” deleted. ` +
        `${plural(result.delinked_sprints, "sprint")} and ` +
        `${plural(result.delinked_user_stories, "user story", "user stories")} were unlinked.`
      );
      navigateToList(true);
    } catch (error) {
      showToast(`Could not delete release: ${error.message}`, "error");
    }
  }

  async function removeSprint(sprint) {
    const release = state.current;
    if (!release) return;
    const confirmed = await confirmAction({
      title: "Remove sprint from release?",
      message:
        `“${sprint.name}” will be unlinked from “${release.name}”. Its user ` +
        "stories will no longer appear in the release notes. The sprint itself " +
        "is not deleted.",
      confirmLabel: "Remove sprint",
      danger: false,
    });
    if (!confirmed) return;
    try {
      await api(
        `/api/releases/${encodeURIComponent(release.id)}/sprints/${encodeURIComponent(sprint.id)}`,
        { method: "DELETE" }
      );
      showToast(`“${sprint.name}” removed from the release.`);
      await refreshDetail();
    } catch (error) {
      showToast(`Could not remove sprint: ${error.message}`, "error");
    }
  }

  async function addSprint() {
    const release = state.current;
    if (!release) return;
    const sprintId = $("sprintSelect").value;
    if (!sprintId) {
      showToast("Choose a sprint to add.", "error");
      return;
    }
    const button = $("addSprintButton");
    button.disabled = true;
    try {
      await api(
        `/api/releases/${encodeURIComponent(release.id)}/sprints`,
        { method: "POST", body: JSON.stringify({ sprint_id: sprintId }) }
      );
      showToast("Sprint added to the release.");
      await refreshDetail();
    } catch (error) {
      showToast(`Could not add sprint: ${error.message}`, "error");
    } finally {
      button.disabled = false;
    }
  }

  async function generateNotes() {
    const release = state.current;
    if (!release) return;
    const button = $("notesButton");
    const hint = $("notesHint");
    button.disabled = true;
    try {
      const result = await api(
        `/api/releases/${encodeURIComponent(release.id)}/notes`
      );
      $("notesOutput").textContent = result.notes;
      $("notesActions").hidden = false;
      hint.classList.remove("field-error");
      hint.textContent =
        `Generated from ${plural(result.sprint_count, "sprint")} and ` +
        `${plural(result.user_story_count, "closed user story", "closed user stories")}.`;
      showToast("Release notes generated.");
    } catch (error) {
      hint.classList.add("field-error");
      hint.textContent = error.message;
      $("notesActions").hidden = true;
      showToast(`Could not generate release notes: ${error.message}`, "error");
    } finally {
      button.disabled = false;
    }
  }

  async function copyNotes() {
    const text = $("notesOutput").textContent;
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      showToast("Release notes copied to the clipboard.");
    } catch {
      showToast("Could not copy notes. Select the text and copy manually.", "error");
    }
  }

  /* Role switcher --------------------------------------------------------- */

  function applyRole() {
    localStorage.setItem(ROLE_STORAGE_KEY, state.role);
    const menu = $("accountMenu");
    for (const item of menu.querySelectorAll("[data-role]")) {
      item.setAttribute("aria-checked", String(item.dataset.role === state.role));
    }
    $("createButton").hidden = !canManage();
    $("detailDelete").hidden = !canManage();
    $("sprintAdd").hidden = !canManage();
    if (state.current) {
      renderSprints(state.current);
      renderStories(state.current);
    } else {
      renderTable();
    }
  }

  function toggleMenu(open) {
    const menu = $("accountMenu");
    const button = $("accountButton");
    const next = open ?? menu.hidden;
    menu.hidden = !next;
    button.setAttribute("aria-expanded", String(next));
  }

  /* Wiring ---------------------------------------------------------------- */

  function bindEvents() {
    $("searchInput").addEventListener("input", (event) => {
      state.filter = event.target.value;
      renderTable();
    });

    for (const [inputId, errorId] of [
      ["releaseName", "nameError"],
      ["releaseStatus", "statusError"],
      ["releaseDate", "dateError"],
    ]) {
      const clear = () => clearFieldError(inputId, errorId);
      $(inputId).addEventListener("input", clear);
      $(inputId).addEventListener("change", clear);
    }

    $("createButton").addEventListener("click", openCreateDialog);
    $("createForm").addEventListener("submit", submitCreate);
    $("notesButton").addEventListener("click", generateNotes);
    $("copyNotesButton").addEventListener("click", copyNotes);
    $("addSprintButton").addEventListener("click", addSprint);
    $("backLink").addEventListener("click", (event) => {
      event.preventDefault();
      navigateToList(true);
    });

    $("releaseRows").addEventListener("click", (event) => {
      const trigger = event.target.closest("[data-action]");
      if (!trigger) return;
      const id = trigger.dataset.id;
      if (trigger.dataset.action === "delete") {
        const release = state.releases.find((item) => item.id === id);
        if (release) deleteRelease(release);
      } else if (trigger.dataset.action === "open") {
        openRelease(id);
      }
    });

    $("releaseRows").addEventListener("keydown", (event) => {
      if (event.key !== "Enter" && event.key !== " ") return;
      if (event.target.closest("button")) return;
      const row = event.target.closest("tr[data-id]");
      if (!row) return;
      event.preventDefault();
      openRelease(row.dataset.id);
    });

    $("detailDelete").addEventListener("click", () => {
      if (state.current) deleteRelease(state.current);
    });

    $("sprintList").addEventListener("click", (event) => {
      const trigger = event.target.closest('[data-action="remove-sprint"]');
      if (!trigger || !state.current) return;
      const sprint = state.current.sprints.find(
        (item) => item.id === trigger.dataset.sprintId
      );
      if (sprint) removeSprint(sprint);
    });

    for (const button of document.querySelectorAll("[data-close]")) {
      button.addEventListener("click", () => {
        const dialog = button.closest("dialog");
        if (dialog) {
          dialog.returnValue = "cancel";
          dialog.close();
        }
      });
    }

    $("accountButton").addEventListener("click", (event) => {
      event.stopPropagation();
      toggleMenu();
    });
    $("accountMenu").addEventListener("click", (event) => {
      const item = event.target.closest("[data-role]");
      if (!item) return;
      state.role = item.dataset.role;
      applyRole();
      toggleMenu(false);
      loadReleases();
      showToast(
        `Viewing as ${item.textContent.trim()}` +
        (canManage() ? "." : ". Create and delete are disabled.")
      );
    });
    document.addEventListener("click", (event) => {
      if (!$("accountMenu").hidden && !event.target.closest(".account")) {
        toggleMenu(false);
      }
    });
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && !$("accountMenu").hidden) toggleMenu(false);
    });

    window.addEventListener("popstate", syncFromLocation);
    window.addEventListener("hashchange", syncFromLocation);
  }

  function syncFromLocation() {
    const route = location.hash || "";
    if (route === state.lastRoute) return;
    state.lastRoute = route;
    const match = ROUTE_RELEASE.exec(route);
    if (match) openRelease(match[1], { push: false });
    else navigateToList(false);
  }

  function init() {
    bindEvents();
    applyRole();
    loadReleases().then(() => {
      const match = ROUTE_RELEASE.exec(location.hash || "");
      if (match) {
        state.lastRoute = location.hash;
        openRelease(match[1], { push: false });
      }
    });
  }

  init();
})();
