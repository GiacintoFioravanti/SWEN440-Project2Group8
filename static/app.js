const fileInput = document.querySelector("#file-input");
const uploadForm = document.querySelector("#upload-form");
const dropzone = document.querySelector("#dropzone");
const selectedFiles = document.querySelector("#selected-files");
const repositoryBrowser = document.querySelector("#repository-browser");
const pollSelect = document.querySelector("#poll-select");
const FIELD_TYPES = ["text", "email", "phone", "date", "choice"];
let selectedUploadFiles = [];
let refreshTimer;
let polls = [];
let pollSignature = "";
let editingPollId = null;

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (character) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[character]);
}

function notify(message, isError = false) {
  const toast = document.createElement("div");
  toast.className = `toast${isError ? " error" : ""}`;
  toast.textContent = message;
  document.querySelector("#toast-region").append(toast);
  window.setTimeout(() => toast.remove(), 4500);
}

async function api(url, options = {}) {
  const response = await fetch(url, options);
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.error || `Request failed (${response.status}).`);
  return payload;
}

function showSelectedFiles(files) {
  selectedUploadFiles = Array.from(files);
  selectedFiles.textContent = selectedUploadFiles.length
    ? `${selectedUploadFiles.length} file${selectedUploadFiles.length === 1 ? "" : "s"} selected: ${selectedUploadFiles.map((file) => file.name).join(", ")}`
    : "";
  document.querySelector("#upload-button").disabled = selectedUploadFiles.length === 0;
}

function formatTime(value) {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
}

function statusLabel(status) {
  return ({
    complete: "Saved",
    needs_review: "Needs review",
    processing: "Processing",
    queued: "Queued",
    retry: "Retry later",
  })[status] || status;
}

function renderJobs(jobs) {
  const body = document.querySelector("#jobs-table");
  if (!jobs.length) {
    body.innerHTML = '<tr><td class="empty-state" colspan="6">No forms yet — upload or import a scanned form to get started.</td></tr>';
    return;
  }
  body.innerHTML = jobs.map((job) => {
    const missing = job.missing_fields || [];
    const invalid = job.invalid_fields || [];
    const problems = [
      missing.length ? `Missing: ${missing.map(escapeHtml).join(", ")}` : "",
      invalid.length ? `Invalid: ${invalid.map(escapeHtml).join(", ")}` : "",
    ].filter(Boolean).join("<br>");
    const notes = problems
      ? `<span class="field-note">${problems}</span>`
      : job.status === "retry"
        ? `<span class="field-note">${escapeHtml(job.error || "Service unavailable")}</span>`
        : job.status === "complete" || job.status === "needs_review"
          ? `<span class="field-complete">${Object.keys(job.data || {}).length} mapped fields</span>`
          : '<span class="field-complete">Waiting for extraction…</span>';
    const retry = job.status === "retry"
      ? `<button class="retry-button" data-retry="${escapeHtml(job.id)}">Retry</button>`
      : "";
    return `<tr>
      <td><span class="file-cell"><span class="file-glyph">▧</span><span>${escapeHtml(job.filename)}<small class="file-poll">${escapeHtml(job.poll_name || "")}</small></span></span></td>
      <td><span class="source-pill">${job.source === "document_repository" ? "DM Repository" : "Upload"}</span></td>
      <td><span class="status-pill status-${escapeHtml(job.status)}">${escapeHtml(statusLabel(job.status))}</span></td>
      <td>${notes}</td><td>${escapeHtml(formatTime(job.updated_at))}</td>
      <td>${retry || (job.status === "complete" || job.status === "needs_review"
        ? `<button class="retry-button" data-edit-result="${escapeHtml(job.id)}">View / edit</button>`
        : "")}</td>
    </tr>`;
  }).join("");
  body.querySelectorAll("[data-retry]").forEach((button) => {
    button.addEventListener("click", () => retryJob(button.dataset.retry));
  });
  body.querySelectorAll("[data-edit-result]").forEach((button) => {
    button.addEventListener("click", () => {
      const job = jobs.find((item) => item.id === button.dataset.editResult);
      if (job) openResultEditor(job);
    });
  });
}

function renderResults(results) {
  document.querySelector("#results-count").textContent = results.length;
  document.querySelector("#stat-results").textContent = results.length;
}

function openResultEditor(job) {
  const dialog = document.querySelector("#result-editor");
  const fields = job.template?.fields || [];
  const missing = new Set(job.missing_fields || []);
  const invalid = new Set(job.invalid_fields || []);
  document.querySelector("#result-editor-title").textContent = "Review extracted fields";
  document.querySelector("#result-editor-filename").textContent =
    job.poll_name ? `${job.filename} · ${job.poll_name}` : job.filename;
  document.querySelector("#result-fields").innerHTML = fields.map((field) => {
    const key = escapeHtml(field.key);
    const problem = invalid.has(field.key)
      ? `Expected ${field.type === "choice" ? `one of: ${field.options.join(", ")}` : `a valid ${field.type}`}`
      : missing.has(field.key) ? "Required" : "";
    return `
    <label class="result-field${problem ? " has-problem" : ""}" for="result-field-${key}">
      <span>${escapeHtml(field.label)}${field.required ? ' <em class="required-mark">*</em>' : ""}</span>
      <input id="result-field-${key}" name="${key}" type="text" maxlength="2000"
        value="${escapeHtml(job.data?.[field.key] || "")}">
      ${problem ? `<small class="field-problem">${escapeHtml(problem)}</small>` : ""}
    </label>`;
  }).join("");
  const unmapped = Object.entries(job.unmapped || {});
  const unmappedContainer = document.querySelector("#unmapped-fields");
  unmappedContainer.classList.toggle("hidden", unmapped.length === 0);
  unmappedContainer.innerHTML = unmapped.length
    ? `<strong>Not in this poll's template</strong>${unmapped.map(([label, value]) =>
      `<div><span>${escapeHtml(label)}</span>${escapeHtml(value)}</div>`).join("")}`
    : "";
  document.querySelector("#result-edit-form").dataset.jobId = job.id;
  dialog.showModal();
}

function selectedPoll() {
  return polls.find((poll) => poll.id === pollSelect.value) || polls[0];
}

function showSelectedPoll() {
  const poll = selectedPoll();
  if (!poll) return;
  const required = poll.template.fields.filter((field) => field.required).length;
  document.querySelector("#workspace-name").textContent = poll.name;
  document.querySelector("#workspace-meta").textContent =
    `${poll.template.fields.length} fields · ${required} required`;
  document.querySelector("#breadcrumb-poll").textContent = poll.name;
  document.querySelector("#eyebrow-poll").textContent = poll.name.toUpperCase();
}

function renderPolls(list) {
  polls = list;
  document.querySelector("#polls-count").textContent = polls.length;
  const signature = JSON.stringify(polls.map((poll) => [poll.id, poll.name]));
  if (signature !== pollSignature) {
    pollSignature = signature;
    const current = pollSelect.value || localStorage.getItem("selectedPollId");
    pollSelect.innerHTML = polls.map((poll) =>
      `<option value="${escapeHtml(poll.id)}">${escapeHtml(poll.name)}</option>`).join("");
    if (polls.some((poll) => poll.id === current)) pollSelect.value = current;
  }
  showSelectedPoll();

  document.querySelector("#poll-list").innerHTML = polls.map((poll) => `
    <div class="poll-item">
      <div class="poll-details">
        <strong>${escapeHtml(poll.name)}${poll.is_default ? ' <span class="source-pill">Default</span>' : ""}</strong>
        <span>${escapeHtml(poll.description || "No description")} · ${poll.form_count} form${poll.form_count === 1 ? "" : "s"}</span>
        <div class="field-chips">${poll.template.fields.map((field) =>
          `<span class="field-chip${field.required ? " required" : ""}" title="${escapeHtml(field.type)}">${escapeHtml(field.label)}${field.required ? " *" : ""}</span>`).join("")}</div>
      </div>
      <button class="button button-outline" data-edit-poll="${escapeHtml(poll.id)}" type="button">Edit</button>
    </div>`).join("") || '<div class="empty-state">No polls yet.</div>';
  document.querySelectorAll("[data-edit-poll]").forEach((button) => {
    button.addEventListener("click", () => openPollEditor(polls.find((poll) => poll.id === button.dataset.editPoll)));
  });
}

function templateRow(field = {}) {
  const row = document.createElement("div");
  row.className = "template-row";
  if (field.key) row.dataset.key = field.key;
  row.innerHTML = `
    <input aria-label="Label on form" class="field-label" type="text" maxlength="80" required value="${escapeHtml(field.label || "")}">
    <input aria-label="Aliases" class="field-aliases" type="text" value="${escapeHtml((field.aliases || []).join(", "))}">
    <select aria-label="Type" class="field-type">${FIELD_TYPES.map((type) =>
      `<option value="${type}"${type === (field.type || "text") ? " selected" : ""}>${type}</option>`).join("")}</select>
    <input aria-label="Options" class="field-options" type="text" value="${escapeHtml((field.options || []).join(", "))}">
    <input aria-label="Required" class="field-required" type="checkbox"${field.required ? " checked" : ""}>
    <button class="text-button remove-field" type="button" aria-label="Remove field">Remove</button>`;
  const typeSelect = row.querySelector(".field-type");
  const options = row.querySelector(".field-options");
  const syncOptions = () => {
    options.disabled = typeSelect.value !== "choice";
    options.placeholder = options.disabled ? "—" : "Yes, No";
  };
  typeSelect.addEventListener("change", syncOptions);
  syncOptions();
  row.querySelector(".remove-field").addEventListener("click", () => row.remove());
  return row;
}

function openPollEditor(poll = null) {
  editingPollId = poll?.id || null;
  document.querySelector("#poll-editor-title").textContent = poll ? `Edit ${poll.name}` : "Create poll";
  document.querySelector("#poll-name").value = poll?.name || "";
  document.querySelector("#poll-description").value = poll?.description || "";
  const rows = document.querySelector("#template-rows");
  rows.replaceChildren(...(poll ? poll.template.fields : [{}]).map(templateRow));
  document.querySelector("#poll-editor").showModal();
}

function splitList(value) {
  return value.split(",").map((item) => item.trim()).filter(Boolean);
}

function readPollEditor() {
  return {
    name: document.querySelector("#poll-name").value,
    description: document.querySelector("#poll-description").value,
    template: {
      fields: Array.from(document.querySelectorAll("#template-rows .template-row")).map((row) => ({
        ...(row.dataset.key ? { key: row.dataset.key } : {}),
        label: row.querySelector(".field-label").value,
        aliases: splitList(row.querySelector(".field-aliases").value),
        type: row.querySelector(".field-type").value,
        options: splitList(row.querySelector(".field-options").value),
        required: row.querySelector(".field-required").checked,
      })),
    },
  };
}

function renderReviews(reviews) {
  const pending = reviews.filter((review) => review.status === "pending");
  document.querySelector("#review-count").textContent = pending.length;
  document.querySelector("#stat-review").textContent = pending.length;
  document.querySelector("#pending-review-label").textContent = `${pending.length} pending`;
  const container = document.querySelector("#review-list");
  if (!reviews.length) {
    container.innerHTML = '<div class="empty-state">Forms needing a closer look will appear here.</div>';
    return;
  }
  container.innerHTML = reviews.map((review) => {
    const missing = review.missing_fields.length || review.invalid_fields.length
      ? `<div class="review-fields">${escapeHtml(review.poll_name || "")} · Available: ${escapeHtml(Object.keys(review.data).join(", ") || "No fields extracted")}</div>`
      : "";
    const action = review.status === "pending"
      ? `<button class="button button-outline" data-complete-review="${escapeHtml(review.job_id)}">Mark reviewed</button>`
      : '<span class="reviewed-label">Reviewed</span>';
    return `<div class="review-item">
      <span class="review-mark">◷</span>
      <div class="review-details"><strong>${escapeHtml(review.filename)}</strong><span>${escapeHtml(review.reason)}</span>${missing}</div>
      ${action}
    </div>`;
  }).join("");
  container.querySelectorAll("[data-complete-review]").forEach((button) => {
    button.addEventListener("click", () => completeReview(button.dataset.completeReview));
  });
}

async function refreshDashboard() {
  try {
    const [pollList, jobs, results, reviews] = await Promise.all([
      api("/api/polls"), api("/api/jobs"), api("/api/results"), api("/api/reviews"),
    ]);
    renderPolls(pollList);
    renderJobs(jobs);
    renderResults(results);
    renderReviews(reviews);
    document.querySelector("#stat-received").textContent = jobs.length;
    document.querySelector("#stat-retry").textContent = jobs.filter((job) => job.status === "retry").length;
  } catch (error) {
    notify(error.message, true);
  }
}

async function retryJob(jobId) {
  try {
    await api(`/api/jobs/${encodeURIComponent(jobId)}/retry`, { method: "POST" });
    notify("Job queued to retry.");
    await refreshDashboard();
  } catch (error) {
    notify(error.message, true);
  }
}

async function completeReview(jobId) {
  try {
    await api(`/api/reviews/${encodeURIComponent(jobId)}/complete`, { method: "POST" });
    notify("Review marked complete.");
    await refreshDashboard();
  } catch (error) {
    notify(error.message, true);
  }
}

document.querySelector("#result-edit-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const button = document.querySelector("#save-result-edit");
  button.disabled = true;
  button.textContent = "Saving…";
  const data = Object.fromEntries(new FormData(form).entries());
  try {
    await api(`/api/results/${encodeURIComponent(form.dataset.jobId)}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ data }),
    });
    document.querySelector("#result-editor").close();
    notify("Form changes saved.");
    await refreshDashboard();
  } catch (error) {
    notify(error.message, true);
  } finally {
    button.disabled = false;
    button.textContent = "Save changes";
  }
});

document.querySelector("#close-result-editor").addEventListener("click", () => {
  document.querySelector("#result-editor").close();
});
document.querySelector("#cancel-result-edit").addEventListener("click", () => {
  document.querySelector("#result-editor").close();
});

pollSelect.addEventListener("change", () => {
  localStorage.setItem("selectedPollId", pollSelect.value);
  showSelectedPoll();
});
document.querySelector("#create-poll").addEventListener("click", () => openPollEditor());
document.querySelector("#add-template-field").addEventListener("click", () => {
  const row = templateRow();
  document.querySelector("#template-rows").append(row);
  row.querySelector(".field-label").focus();
});
document.querySelector("#close-poll-editor").addEventListener("click", () => {
  document.querySelector("#poll-editor").close();
});
document.querySelector("#cancel-poll-edit").addEventListener("click", () => {
  document.querySelector("#poll-editor").close();
});
document.querySelector("#poll-edit-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = document.querySelector("#save-poll-edit");
  button.disabled = true;
  button.textContent = "Saving…";
  try {
    const poll = await api(editingPollId ? `/api/polls/${encodeURIComponent(editingPollId)}` : "/api/polls", {
      method: editingPollId ? "PUT" : "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(readPollEditor()),
    });
    document.querySelector("#poll-editor").close();
    notify(editingPollId ? "Poll updated." : `Poll "${poll.name}" created.`);
    pollSignature = "";
    await refreshDashboard();
    if (!editingPollId) {
      pollSelect.value = poll.id;
      localStorage.setItem("selectedPollId", poll.id);
      showSelectedPoll();
    }
  } catch (error) {
    notify(error.message, true);
  } finally {
    button.disabled = false;
    button.textContent = "Save poll";
  }
});

fileInput.addEventListener("change", () => showSelectedFiles(fileInput.files));
dropzone.addEventListener("dragover", (event) => {
  event.preventDefault();
  dropzone.classList.add("drag-over");
});
dropzone.addEventListener("dragleave", () => dropzone.classList.remove("drag-over"));
dropzone.addEventListener("drop", (event) => {
  event.preventDefault();
  dropzone.classList.remove("drag-over");
  showSelectedFiles(event.dataTransfer.files);
});

uploadForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!selectedUploadFiles.length) return;
  const button = document.querySelector("#upload-button");
  button.disabled = true;
  button.textContent = "Uploading…";
  const formData = new FormData();
  selectedUploadFiles.forEach((file) => formData.append("files", file));
  formData.append("poll_id", pollSelect.value);
  try {
    const result = await api("/api/uploads", { method: "POST", body: formData });
    const count = result.jobs.length;
    notify(`${count} form${count === 1 ? "" : "s"} queued for processing.`);
    if (result.rejected.length) notify(`${result.rejected.length} file(s) could not be uploaded.`, true);
    showSelectedFiles([]);
    fileInput.value = "";
    await refreshDashboard();
  } catch (error) {
    notify(error.message, true);
  } finally {
    button.innerHTML = 'Upload &amp; process <span>→</span>';
    button.disabled = selectedUploadFiles.length === 0;
  }
});

document.querySelector("#browse-repository").addEventListener("click", async () => {
  repositoryBrowser.classList.remove("hidden");
  const filesContainer = document.querySelector("#repository-files");
  filesContainer.innerHTML = '<span class="muted">Loading repository files…</span>';
  try {
    const result = await api("/api/repository/files");
    if (!result.files.length) {
      filesContainer.innerHTML = '<span class="muted">No supported files found.</span>';
      return;
    }
    filesContainer.innerHTML = result.files.map((filename) => `
      <label class="repository-file"><input type="checkbox" value="${escapeHtml(filename)}">
      <span>${escapeHtml(filename)}</span></label>`).join("");
    filesContainer.querySelectorAll("input").forEach((checkbox) => {
      checkbox.addEventListener("change", updateImportButton);
    });
  } catch (error) {
    filesContainer.innerHTML = `<span class="muted">${escapeHtml(error.message)}</span>`;
  }
});

function updateImportButton() {
  document.querySelector("#import-button").disabled =
    !document.querySelector("#repository-files input:checked");
}

document.querySelector("#close-repository").addEventListener("click", () => {
  repositoryBrowser.classList.add("hidden");
});

document.querySelector("#import-button").addEventListener("click", async () => {
  const filenames = Array.from(document.querySelectorAll("#repository-files input:checked"))
    .map((checkbox) => checkbox.value);
  if (!filenames.length) return;
  const button = document.querySelector("#import-button");
  button.disabled = true;
  button.textContent = "Importing…";
  try {
    const result = await api("/api/repository/import", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ filenames, poll_id: pollSelect.value }),
    });
    notify(`${result.jobs.length} repository form(s) queued.`);
    if (result.rejected.length) notify(`${result.rejected.length} repository file(s) could not be imported.`, true);
    repositoryBrowser.classList.add("hidden");
    await refreshDashboard();
  } catch (error) {
    notify(error.message, true);
  } finally {
    button.textContent = "Import selected";
    updateImportButton();
  }
});

document.querySelector("#refresh-button").addEventListener("click", refreshDashboard);
document.querySelector("#refresh-jobs").addEventListener("click", refreshDashboard);
refreshDashboard();
refreshTimer = window.setInterval(refreshDashboard, 5000);
window.addEventListener("beforeunload", () => window.clearInterval(refreshTimer));
