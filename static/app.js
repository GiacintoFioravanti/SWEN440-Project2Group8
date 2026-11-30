const fileInput = document.querySelector("#file-input");
const uploadForm = document.querySelector("#upload-form");
const dropzone = document.querySelector("#dropzone");
const selectedFiles = document.querySelector("#selected-files");
const repositoryBrowser = document.querySelector("#repository-browser");
let selectedUploadFiles = [];
let refreshTimer;

const resultFields = [
  ["first_name", "First Name"],
  ["last_name", "Last Name"],
  ["application_type", "Application Type"],
  ["address", "Address"],
  ["city", "City"],
  ["date", "Date"],
  ["email", "Email"],
  ["phone", "Phone"],
  ["description", "Description"],
];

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
    const notes = missing.length
      ? `<span class="field-note">Missing: ${missing.map(escapeHtml).join(", ")}</span>`
      : job.status === "retry"
        ? `<span class="field-note">${escapeHtml(job.error || "Service unavailable")}</span>`
        : job.status === "complete" || job.status === "needs_review"
          ? `<span class="field-complete">${Object.keys(job.data || {}).length} mapped fields</span>`
          : '<span class="field-complete">Waiting for extraction…</span>';
    const retry = job.status === "retry"
      ? `<button class="retry-button" data-retry="${escapeHtml(job.id)}">Retry</button>`
      : "";
    return `<tr>
      <td><span class="file-cell"><span class="file-glyph">▧</span>${escapeHtml(job.filename)}</span></td>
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
  document.querySelector("#result-editor-title").textContent = `Review extracted fields`;
  document.querySelector("#result-editor-filename").textContent = job.filename;
  document.querySelector("#result-fields").innerHTML = resultFields.map(([key, label]) => `
    <label class="result-field" for="result-field-${key}">
      <span>${label}</span>
      <input id="result-field-${key}" name="${key}" type="text" maxlength="2000"
        value="${escapeHtml(job.data?.[key] || "")}">
    </label>`).join("");
  document.querySelector("#result-edit-form").dataset.jobId = job.id;
  dialog.showModal();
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
    const missing = review.missing_fields.length
      ? `<div class="review-fields">Available: ${Object.keys(review.data).join(", ") || "No fields extracted"}</div>`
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
    const [jobs, results, reviews] = await Promise.all([
      api("/api/jobs"), api("/api/results"), api("/api/reviews"),
    ]);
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
      body: JSON.stringify({ filenames }),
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
