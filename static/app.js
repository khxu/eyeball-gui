const form = document.querySelector("#analysis-form");
const fileInput = document.querySelector("#document-input");
const dropZone = document.querySelector("#drop-zone");
const selectedFile = document.querySelector("#selected-file");
const selectedName = document.querySelector("#selected-name");
const selectedSize = document.querySelector("#selected-size");
const selectedType = document.querySelector("#selected-type");
const removeFile = document.querySelector("#remove-file");
const instructions = document.querySelector("#instructions");
const submitButton = document.querySelector("#submit-button");
const progressPanel = document.querySelector("#progress-panel");
const progressLabel = document.querySelector("#progress-label");
const progressTitle = document.querySelector("#progress-title");
const progressDetail = document.querySelector("#progress-detail");
const pageProgress = document.querySelector("#page-progress");
const elapsedTime = document.querySelector("#elapsed-time");
const percentProgress = document.querySelector("#percent-progress");
const progressFill = document.querySelector("#progress-fill");
const heartbeatText = document.querySelector("#heartbeat-text");
const activityFeed = document.querySelector("#activity-feed");
const resultPanel = document.querySelector("#result-panel");
const resultDetail = document.querySelector("#result-detail");
const downloadLink = document.querySelector("#download-link");
const errorPanel = document.querySelector("#error-panel");
const errorDetail = document.querySelector("#error-detail");
const startOver = document.querySelector("#start-over");
const tryAgain = document.querySelector("#try-again");
const systemState = document.querySelector("#system-state");

const allowedExtensions = new Set(["pdf", "doc", "docx", "rtf"]);
let currentFile = null;
let pollingTimer = null;

function formatBytes(bytes) {
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function fileExtension(file) {
  return file.name.split(".").pop().toLowerCase();
}

function formatDuration(totalSeconds) {
  const seconds = Math.max(0, totalSeconds || 0);
  const minutes = Math.floor(seconds / 60);
  return `${minutes}:${String(seconds % 60).padStart(2, "0")}`;
}

function renderProgress(job) {
  const stageNames = {
    queued: "QUEUED",
    starting: "STARTING",
    preparing: "PREPARING",
    reading: "READING SOURCE",
    analyzing: "ANALYZING",
    building: "BUILDING REPORT",
    finalizing: "FINALIZING",
  };
  const stageTitles = {
    queued: "Getting the lens ready…",
    starting: "Loading Eyeball…",
    preparing: "Checking the workspace…",
    reading: job.current_page ? `Reading page ${job.current_page}…` : "Mapping every page…",
    analyzing: "Finding claims and evidence…",
    building: "Capturing the receipts…",
    finalizing: "Checking the finished report…",
  };

  progressLabel.textContent = stageNames[job.stage] || "ANALYZING";
  progressTitle.textContent = stageTitles[job.stage] || "Eyeball is working…";
  progressDetail.textContent = job.detail;
  elapsedTime.textContent = formatDuration(job.elapsed_seconds);
  percentProgress.textContent = `${job.progress_percent}%`;
  progressFill.style.width = `${job.progress_percent}%`;

  if (job.current_page && job.total_pages) {
    pageProgress.textContent = `${job.current_page} / ${job.total_pages}`;
  } else if (job.current_page) {
    pageProgress.textContent = String(job.current_page);
  } else if (job.total_pages) {
    pageProgress.textContent = `— / ${job.total_pages}`;
  } else {
    pageProgress.textContent = "Preparing";
  }

  heartbeatText.textContent =
    job.seconds_since_activity <= 5
      ? "Live · activity received just now"
      : `Process running · last activity ${job.seconds_since_activity}s ago`;

  activityFeed.replaceChildren();
  for (const activity of [...job.activities].reverse()) {
    const item = document.createElement("li");
    item.className = activity.state;

    const marker = document.createElement("span");
    marker.className = "activity-marker";
    marker.setAttribute("aria-hidden", "true");

    const message = document.createElement("span");
    message.className = "activity-message";
    message.textContent = activity.message;

    const when = document.createElement("time");
    when.textContent = formatDuration(activity.elapsed_seconds);

    item.append(marker, message, when);
    activityFeed.append(item);
  }
}

function showFile(file) {
  const extension = fileExtension(file);
  if (!allowedExtensions.has(extension)) {
    showError("Choose a PDF, Word document, or RTF file.");
    return;
  }
  if (file.size > 50 * 1024 * 1024) {
    showError("That document is larger than the 50 MB limit.");
    return;
  }

  currentFile = file;
  selectedName.textContent = file.name;
  selectedSize.textContent = `${formatBytes(file.size)} · Ready to analyze`;
  selectedType.textContent = extension.toUpperCase();
  dropZone.hidden = true;
  selectedFile.hidden = false;
  submitButton.disabled = false;
  errorPanel.hidden = true;
}

function clearFile() {
  currentFile = null;
  fileInput.value = "";
  selectedFile.hidden = true;
  dropZone.hidden = false;
  submitButton.disabled = true;
}

function resetWorkspace() {
  window.clearTimeout(pollingTimer);
  pollingTimer = null;
  form.reset();
  clearFile();
  form.hidden = false;
  progressPanel.hidden = true;
  resultPanel.hidden = true;
  errorPanel.hidden = true;
}

function showError(message) {
  form.hidden = true;
  progressPanel.hidden = true;
  resultPanel.hidden = true;
  errorDetail.textContent = message;
  errorPanel.hidden = false;
}

async function errorMessage(response) {
  try {
    const payload = await response.json();
    return payload.detail || "The request could not be completed.";
  } catch {
    return "The request could not be completed.";
  }
}

async function pollJob(jobId) {
  try {
    const response = await fetch(`/api/jobs/${jobId}`);
    if (!response.ok) throw new Error(await errorMessage(response));
    const job = await response.json();

    if (job.status === "complete") {
      progressPanel.hidden = true;
      resultDetail.textContent = job.detail;
      downloadLink.href = job.download_url;
      resultPanel.hidden = false;
      return;
    }

    if (job.status === "failed") {
      showError(job.error || job.detail);
      return;
    }

    renderProgress(job);
    pollingTimer = window.setTimeout(() => pollJob(jobId), 1400);
  } catch (error) {
    showError(error.message);
  }
}

dropZone.addEventListener("click", () => fileInput.click());
fileInput.addEventListener("change", () => {
  if (fileInput.files[0]) showFile(fileInput.files[0]);
});
removeFile.addEventListener("click", clearFile);
startOver.addEventListener("click", resetWorkspace);
tryAgain.addEventListener("click", resetWorkspace);

for (const eventName of ["dragenter", "dragover"]) {
  dropZone.addEventListener(eventName, (event) => {
    event.preventDefault();
    dropZone.classList.add("dragging");
  });
}

for (const eventName of ["dragleave", "drop"]) {
  dropZone.addEventListener(eventName, (event) => {
    event.preventDefault();
    dropZone.classList.remove("dragging");
  });
}

dropZone.addEventListener("drop", (event) => {
  const file = event.dataTransfer.files[0];
  if (file) showFile(file);
});

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!currentFile) return;

  const body = new FormData();
  body.append("document", currentFile);
  body.append(
    "instructions",
    instructions.value.trim() ||
      "Summarize the document's key provisions, obligations, risks, and unusual terms.",
  );

  form.hidden = true;
  errorPanel.hidden = true;
  progressPanel.hidden = false;
  progressTitle.textContent = "Uploading securely…";
  progressDetail.textContent = "Preparing your document for local analysis.";
  pageProgress.textContent = "Preparing";
  elapsedTime.textContent = "0:00";
  percentProgress.textContent = "5%";
  progressFill.style.width = "5%";
  heartbeatText.textContent = "Uploading document";
  activityFeed.replaceChildren();

  try {
    const response = await fetch("/api/jobs", { method: "POST", body });
    if (!response.ok) throw new Error(await errorMessage(response));
    const job = await response.json();
    pollJob(job.id);
  } catch (error) {
    showError(error.message);
  }
});

fetch("/api/health")
  .then((response) => response.json())
  .then((health) => {
    const label = systemState.querySelector("span:last-child");
    if (health.ready) {
      systemState.classList.add("ready");
      label.textContent = health.word ? "Ready · PDF & Word" : "Ready · PDF only";
    } else {
      systemState.classList.add("error");
      label.textContent = health.copilot ? "Setup incomplete" : "Copilot CLI required";
    }
  })
  .catch(() => {
    systemState.classList.add("error");
    systemState.querySelector("span:last-child").textContent = "App unavailable";
  });
