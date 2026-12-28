/**
 * ExamForge AI — Frontend Script
 * Stage 1: Health verification and dashboard navigation
 * Stage 2: PDF file selection, drag-and-drop upload, and text extraction preview
 * Stage 3: Demo MCQ engine integration (no answer keys exposed on client)
 * Stage 4: Examination interface, countdown timer, navigation, and answer state
 * Stage 5: Authoritative exam session start, backend grading, and results dashboard
 * Stage 6: Persistent SQLite history, session recovery, and performance analytics
 * Stage 7.4: Upload state retention, AI Mode selection, and Gemini exam workflow
 */

const HEALTH_ENDPOINT = "/api/health";
const UPLOAD_ENDPOINT = "/api/upload";
const EXAM_START_ENDPOINT = "/api/exams/start";
const EXAM_JOBS_ENDPOINT = "/api/exams/jobs";
const EXAM_SUBMIT_ENDPOINT = "/api/exams/submit";
const EXAM_HISTORY_ENDPOINT = "/api/exams/history";
const ANALYTICS_ENDPOINT = "/api/analytics";
const TOPIC_RENAME_ENDPOINT = "/api/analytics/topics/rename";
const TOPIC_MERGE_ENDPOINT = "/api/analytics/topics/merge";
const TOPIC_MAPPINGS_ENDPOINT = "/api/analytics/topics/mappings";
const TOPIC_SEARCH_ENDPOINT = "/api/analytics/topics/search";
const TOPIC_DELETE_ENDPOINT = "/api/analytics/topics";
const ACTIVE_EXAM_STORAGE_KEY = "examforge_active_exam_v1";
const PENDING_JOB_STORAGE_KEY = "examforge_pending_job_v1";
const JOB_POLL_INTERVAL_MS = 2000;
const JOB_POLL_HIDDEN_INTERVAL_MS = 4500;
const HISTORY_PAGE_SIZE = 10;
const MAX_FILE_SIZE_BYTES = 10 * 1024 * 1024; // 10 MB
const AI_MAX_INPUT_CHARS = 30000;

const SUPPORTED_DOCUMENT_FORMATS = {
    pdf: {
        extension: ".pdf",
        label: "PDF",
        statLabel: "Pages",
        unitSingular: "page",
        unitPlural: "pages",
        mimeTypes: new Set([
            "application/pdf",
            "application/x-pdf",
            "application/octet-stream",
        ]),
    },
    docx: {
        extension: ".docx",
        label: "DOCX",
        statLabel: "Sections (Approx.)",
        unitSingular: "section",
        unitPlural: "sections",
        mimeTypes: new Set([
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "application/octet-stream",
        ]),
    },
    pptx: {
        extension: ".pptx",
        label: "PPTX",
        statLabel: "Slides",
        unitSingular: "slide",
        unitPlural: "slides",
        mimeTypes: new Set([
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            "application/octet-stream",
        ]),
    },
    txt: {
        extension: ".txt",
        label: "TXT",
        statLabel: "Document",
        unitSingular: "document",
        unitPlural: "documents",
        mimeTypes: new Set([
            "text/plain",
            "application/octet-stream",
        ]),
    },
};

const DEMO_COUNT_OPTIONS = [
    { value: "5", label: "5 questions" },
    { value: "10", label: "10 questions" },
    { value: "16", label: "16 questions (full demo bank)" },
    { value: "20", label: "20 questions (test limit handling)" },
];

const AI_COUNT_OPTIONS = [
    { value: "5", label: "5 questions" },
    { value: "10", label: "10 questions" },
    { value: "15", label: "15 questions" },
    { value: "20", label: "20 questions" },
    { value: "30", label: "30 questions" },
    { value: "40", label: "40 questions" },
];

const pendingJobState = {
    jobId: null,
    timerId: null,
    isCancelling: false,
    durationMinutes: 10,
    pollToken: 0,
    consecutiveErrors: 0,
};

let selectedPdfFile = null;
let isUploading = false;
let isCheckingHealth = false;
let isLoadingAnalytics = false;
let isResettingHistory = false;
let isOrganisingTopics = false;
let historyOffset = 0;
let lastAnalyticsTopicsState = { topics: [], mappings: {}, hiddenTopics: [] };
let renameTopicSource = null;
let deleteTopicTarget = null;
const mergeSelectedTopics = new Set();
let mergeSearchTimer = null;
let mergeSearchSeq = 0;
let selectedExamMode = "demo";

const uploadState = {
    uploadId: null,
    filename: null,
    fileType: null,
    totalPages: 0,
    extractedCharacterCount: 0,
    wordCount: 0,
    extractionStatus: null,
    extractionWarnings: [],
    expiresAt: null,
};

let pendingAiRequest = {
    requestId: null,
    signature: null,
};

const examState = {
    examId: null,
    expiresAt: null,
    mode: "demo",
    isDemo: true,
    questions: [],
    answers: new Map(),
    currentIndex: 0,
    remainingSeconds: 0,
    timerId: null,
    isLoading: false,
    isSubmitting: false,
    isActive: false,
    isSubmitted: false,
    submissionReason: null,
};

/**
 * Format a byte count into a human-readable string.
 */
function formatFileSize(bytes) {
    if (bytes < 1024) {
        return `${bytes} B`;
    }
    if (bytes < 1024 * 1024) {
        return `${(bytes / 1024).toFixed(1)} KB`;
    }
    return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function setHeroHealthStatus(stateClass, message) {
    const container = document.getElementById("hero-health-status");
    const textEl = document.getElementById("hero-health-text");
    if (!container || !textEl) {
        return;
    }
    container.className = `hero-health-status ${stateClass}`;
    textEl.textContent = message;
    container.hidden = false;
}

/**
 * Update the status pill and health card with live data from the backend.
 */
function renderHealthOnline(data, showHeroFeedback = false) {
    const statusPill = document.getElementById("header-status-pill");
    const statusText = document.getElementById("header-status-text");
    const heroEnvStatus = document.getElementById("hero-env-status");
    const cardBadge = document.getElementById("card-health-badge");
    const checkedTime = new Date().toLocaleTimeString();

    if (statusPill) {
        statusPill.classList.remove("is-offline");
        statusPill.classList.add("is-online");
    }
    if (statusText) {
        statusText.textContent = "Backend: Online";
    }
    if (heroEnvStatus) {
        heroEnvStatus.textContent = "Connected";
    }
    if (cardBadge) {
        cardBadge.className = "badge badge-success";
        cardBadge.textContent = "Healthy";
    }

    const statusEl = document.getElementById("health-status");
    const serviceEl = document.getElementById("health-service");
    const stageEl = document.getElementById("health-stage");
    const messageEl = document.getElementById("health-message");
    const checkedAtEl = document.getElementById("health-checked-at");

    if (statusEl) {
        statusEl.textContent = data.status ?? "ok";
    }
    if (serviceEl) {
        serviceEl.textContent = data.service ?? "ExamForge AI";
    }
    if (stageEl) {
        stageEl.textContent = data.stage ?? "Active";
    }
    if (messageEl) {
        messageEl.textContent = data.message ?? "ExamForge AI backend is running.";
    }
    if (checkedAtEl) {
        checkedAtEl.textContent = checkedTime;
    }

    if (showHeroFeedback) {
        setHeroHealthStatus(
            "is-online",
            `Backend Online · ${data.message ?? "FastAPI server is running."} (Checked at ${checkedTime})`
        );
    }
}

/**
 * Display an explicit error state if the backend cannot be reached.
 */
function renderHealthOffline(errorMessage) {
    const statusPill = document.getElementById("header-status-pill");
    const statusText = document.getElementById("header-status-text");
    const heroEnvStatus = document.getElementById("hero-env-status");
    const cardBadge = document.getElementById("card-health-badge");
    const checkedTime = new Date().toLocaleTimeString();

    if (statusPill) {
        statusPill.classList.remove("is-online");
        statusPill.classList.add("is-offline");
    }
    if (statusText) {
        statusText.textContent = "Backend: Offline";
    }
    if (heroEnvStatus) {
        heroEnvStatus.textContent = "Disconnected";
    }
    if (cardBadge) {
        cardBadge.className = "badge badge-error";
        cardBadge.textContent = "Unavailable";
    }

    const statusEl = document.getElementById("health-status");
    const serviceEl = document.getElementById("health-service");
    const stageEl = document.getElementById("health-stage");
    const messageEl = document.getElementById("health-message");
    const checkedAtEl = document.getElementById("health-checked-at");

    if (statusEl) {
        statusEl.textContent = "error";
    }
    if (serviceEl) {
        serviceEl.textContent = "ExamForge AI";
    }
    if (stageEl) {
        stageEl.textContent = "Unavailable";
    }
    if (messageEl) {
        messageEl.textContent = errorMessage;
    }
    if (checkedAtEl) {
        checkedAtEl.textContent = checkedTime;
    }

    setHeroHealthStatus("is-error", `Backend Unavailable: ${errorMessage}`);
}

/**
 * Query GET /api/health, validate response, and update FastAPI health indicators.
 */
async function checkBackendHealth(triggerOrFlag = false) {
    if (isCheckingHealth) {
        return;
    }
    isCheckingHealth = true;

    const showHeroFeedback =
        triggerOrFlag === true ||
        (Boolean(triggerOrFlag) && typeof triggerOrFlag === "object" && "type" in triggerOrFlag);
    const checkBtn = document.getElementById("check-health-btn");

    if (checkBtn) {
        checkBtn.disabled = true;
        checkBtn.textContent = "Checking...";
    }
    if (showHeroFeedback) {
        setHeroHealthStatus("is-loading", "Checking backend health...");
    }

    try {
        let response;
        try {
            response = await fetch(HEALTH_ENDPOINT, {
                headers: { Accept: "application/json" },
                cache: "no-store",
            });
        } catch {
            throw new Error("Network error while contacting backend /api/health.");
        }

        if (!response.ok) {
            throw new Error(`Backend returned HTTP ${response.status} ${response.statusText}`.trim());
        }

        let data = null;
        try {
            data = await response.json();
        } catch {
            throw new Error("Invalid JSON returned by /api/health.");
        }

        if (!data || typeof data !== "object" || data.status !== "ok") {
            throw new Error("Unexpected health payload received from backend.");
        }

        renderHealthOnline(data, showHeroFeedback);
    } catch (error) {
        renderHealthOffline(error.message || "Unable to reach FastAPI backend.");
    } finally {
        isCheckingHealth = false;
        if (checkBtn) {
            checkBtn.disabled = false;
            checkBtn.textContent = "Verify Backend Health";
        }
    }
}

/**
 * Show a status banner under the upload controls.
 */
function setUploadStatus(type, message) {
    const statusEl = document.getElementById("upload-status");
    if (!statusEl) {
        return;
    }
    statusEl.className = `upload-status is-${type}`;
    statusEl.textContent = message;
    statusEl.hidden = false;
}

function clearUploadStatus() {
    const statusEl = document.getElementById("upload-status");
    if (statusEl) {
        statusEl.hidden = true;
        statusEl.textContent = "";
    }
}

/**
 * Document format detection, MIME normalization, and safe preview helpers.
 */
function normalizeMimeType(rawMimeType) {
    if (typeof rawMimeType !== "string" || !rawMimeType.trim()) {
        return "";
    }
    return rawMimeType.split(";", 1)[0].trim().toLowerCase();
}

function getFormatConfigFromFilename(filename) {
    if (typeof filename !== "string" || !filename.trim()) {
        return null;
    }
    const lower = filename.trim().toLowerCase();
    const dotIndex = lower.lastIndexOf(".");
    if (dotIndex < 0 || dotIndex === lower.length - 1) {
        return null;
    }
    const extKey = lower.slice(dotIndex + 1);
    const config = SUPPORTED_DOCUMENT_FORMATS[extKey];
    return config ? { fileType: extKey, ...config } : null;
}

function getFormatConfigByType(fileType) {
    const normalized = String(fileType || "pdf").trim().toLowerCase();
    const config = SUPPORTED_DOCUMENT_FORMATS[normalized] || SUPPORTED_DOCUMENT_FORMATS.pdf;
    return { fileType: normalized in SUPPORTED_DOCUMENT_FORMATS ? normalized : "pdf", ...config };
}

function formatExtractionUnits(fileType, count) {
    const numericCount = Number.isFinite(Number(count)) ? Number(count) : 0;
    const config = getFormatConfigByType(fileType);
    const label = numericCount === 1 ? config.unitSingular : config.unitPlural;
    return `${numericCount} ${label}`;
}

function renderSelectedFileTypeBadge(fileType) {
    const badgeEl = document.getElementById("selected-file-type-badge");
    if (!badgeEl) {
        return;
    }
    if (!fileType) {
        badgeEl.hidden = true;
        badgeEl.textContent = "";
        badgeEl.className = "format-pill";
        return;
    }
    const config = getFormatConfigByType(fileType);
    badgeEl.className = `format-pill format-${config.fileType}`;
    badgeEl.textContent = config.label;
    badgeEl.hidden = false;
}

function renderExtractionWarnings(warnings) {
    const warningsEl = document.getElementById("extraction-warnings");
    if (!warningsEl) {
        return;
    }
    warningsEl.replaceChildren();
    const cleaned = Array.isArray(warnings)
        ? warnings.map((item) => String(item || "").trim()).filter(Boolean)
        : [];
    if (cleaned.length === 0) {
        warningsEl.hidden = true;
        return;
    }

    const titleEl = document.createElement("p");
    titleEl.className = "extraction-warnings-title";
    titleEl.textContent = "Extraction Warnings";

    const listEl = document.createElement("ul");
    listEl.className = "extraction-warnings-list";
    cleaned.forEach((warningText) => {
        const li = document.createElement("li");
        li.textContent = warningText;
        listEl.appendChild(li);
    });

    warningsEl.appendChild(titleEl);
    warningsEl.appendChild(listEl);
    warningsEl.hidden = false;
}

function renderExtractionAdvisory(charCount, fileType, hasUploadId) {
    const advisoryEl = document.getElementById("extraction-advisory");
    if (!advisoryEl) {
        return;
    }
    if (!hasUploadId || charCount <= AI_MAX_INPUT_CHARS) {
        advisoryEl.hidden = true;
        advisoryEl.textContent = "";
        return;
    }

    const formatLabel = getFormatConfigByType(fileType).label;
    advisoryEl.textContent =
        `Advisory: This ${formatLabel} document extracted ${charCount.toLocaleString()} characters, ` +
        `which exceeds the ${AI_MAX_INPUT_CHARS.toLocaleString()}-character limit for Gemini AI exam generation. ` +
        "You can review the preview here or upload a shorter excerpt for AI Mode.";
    advisoryEl.hidden = false;
}

function resetUploadStateFields() {
    uploadState.uploadId = null;
    uploadState.filename = null;
    uploadState.fileType = null;
    uploadState.totalPages = 0;
    uploadState.extractedCharacterCount = 0;
    uploadState.wordCount = 0;
    uploadState.extractionStatus = null;
    uploadState.extractionWarnings = [];
    uploadState.expiresAt = null;
    pendingAiRequest = { requestId: null, signature: null };
}

/**
 * Update UI state when a file is selected or cleared.
 */
function isUploadExpired() {
    if (!uploadState.uploadId || !uploadState.expiresAt) {
        return false;
    }
    const expiryMs = Date.parse(uploadState.expiresAt);
    return Number.isFinite(expiryMs) && Date.now() >= expiryMs;
}

function clearUploadState() {
    resetUploadStateFields();
    syncExamModeUi();
}

function setSelectedFile(file) {
    const fileBar = document.getElementById("selected-file-bar");
    const fileNameEl = document.getElementById("selected-file-name");
    const fileSizeEl = document.getElementById("selected-file-size");
    const uploadBtn = document.getElementById("upload-btn");
    const fileInput = document.getElementById("pdf-file-input");

    clearUploadStatus();
    clearUploadState();

    if (!file) {
        selectedPdfFile = null;
        renderSelectedFileTypeBadge(null);
        fileBar.hidden = true;
        uploadBtn.disabled = true;
        if (fileInput) {
            fileInput.value = "";
        }
        return;
    }

    const formatConfig = getFormatConfigFromFilename(file.name);
    const normalizedMime = normalizeMimeType(file.type);
    const isMimeAllowed = Boolean(
        formatConfig && (!normalizedMime || formatConfig.mimeTypes.has(normalizedMime))
    );

    if (!formatConfig || !isMimeAllowed) {
        selectedPdfFile = null;
        renderSelectedFileTypeBadge(null);
        fileBar.hidden = true;
        uploadBtn.disabled = true;
        setUploadStatus(
            "error",
            "Unsupported file type. Please select a PDF (.pdf), Word (.docx), PowerPoint (.pptx), or Text (.txt) file."
        );
        return;
    }

    if (file.size === 0) {
        selectedPdfFile = null;
        renderSelectedFileTypeBadge(null);
        fileBar.hidden = true;
        uploadBtn.disabled = true;
        setUploadStatus("error", `The selected ${formatConfig.label} file is empty (0 bytes).`);
        return;
    }

    if (file.size > MAX_FILE_SIZE_BYTES) {
        selectedPdfFile = null;
        renderSelectedFileTypeBadge(null);
        fileBar.hidden = true;
        uploadBtn.disabled = true;
        setUploadStatus(
            "error",
            `File is too large (${formatFileSize(file.size)}). Maximum allowed size is 10 MB.`
        );
        return;
    }

    selectedPdfFile = file;
    renderSelectedFileTypeBadge(formatConfig.fileType);
    fileNameEl.textContent = file.name;
    fileSizeEl.textContent = formatFileSize(file.size);
    fileBar.hidden = false;
    uploadBtn.disabled = isUploading;
}

/**
 * Render the extraction response into the preview card.
 */
function renderExtractionResults(data) {
    const resultsCard = document.getElementById("extraction-results");
    const subtitleEl = document.getElementById("results-subtitle");
    const statusBadgeEl = document.getElementById("result-status-badge");
    const filenameEl = document.getElementById("result-filename");
    const fileTypeEl = document.getElementById("result-file-type");
    const unitsLabelEl = document.getElementById("result-units-label");
    const pagesEl = document.getElementById("result-pages");
    const charsEl = document.getElementById("result-chars");
    const wordsEl = document.getElementById("result-words");
    const previewEl = document.getElementById("extracted-text-preview");
    const copyBtn = document.getElementById("copy-text-btn");

    const fileType = String(data.file_type || "pdf").trim().toLowerCase();
    const formatConfig = getFormatConfigByType(fileType);
    const totalUnits = Number(data.total_pages_or_slides ?? data.total_pages ?? 0);
    const charCount = Number(data.character_count ?? data.extracted_character_count ?? 0);
    const wordCount = Number(data.word_count ?? 0);
    const extractionStatus = String(
        data.extraction_status || (data.success ? "success" : "empty")
    ).trim().toLowerCase();
    const warnings = Array.isArray(data.extraction_warnings)
        ? data.extraction_warnings.map((w) => String(w || "").trim()).filter(Boolean)
        : [];
    const displayFilename = data.filename || `study_material${formatConfig.extension}`;
    const unitSummary = formatExtractionUnits(formatConfig.fileType, totalUnits);

    if (filenameEl) {
        filenameEl.textContent = displayFilename;
    }
    if (fileTypeEl) {
        fileTypeEl.textContent = formatConfig.label;
    }
    if (unitsLabelEl) {
        unitsLabelEl.textContent = formatConfig.statLabel;
    }
    if (pagesEl) {
        pagesEl.textContent = String(totalUnits);
    }
    if (charsEl) {
        charsEl.textContent = charCount.toLocaleString();
    }
    if (wordsEl) {
        wordsEl.textContent = wordCount.toLocaleString();
    }

    if (statusBadgeEl) {
        statusBadgeEl.hidden = false;
        if (extractionStatus === "partial") {
            statusBadgeEl.className = "badge badge-warning";
            statusBadgeEl.textContent = "Partial Extraction";
        } else if (data.success && extractionStatus === "success") {
            statusBadgeEl.className = "badge badge-success";
            statusBadgeEl.textContent = "Extracted";
        } else {
            statusBadgeEl.className = "badge badge-warning";
            statusBadgeEl.textContent = "No Extractable Text";
        }
    }

    renderExtractionWarnings(warnings);

    if (data.success && data.extracted_text) {
        subtitleEl.textContent =
            extractionStatus === "partial"
                ? `Text partially extracted from your ${formatConfig.label} document`
                : `Text extracted cleanly from your ${formatConfig.label} document`;
        previewEl.textContent = data.extracted_text;
        copyBtn.disabled = false;

        if (data.upload_id) {
            uploadState.uploadId = data.upload_id;
            uploadState.filename = displayFilename;
            uploadState.fileType = formatConfig.fileType;
            uploadState.totalPages = totalUnits;
            uploadState.extractedCharacterCount = charCount;
            uploadState.wordCount = wordCount;
            uploadState.extractionStatus = extractionStatus;
            uploadState.extractionWarnings = warnings;
            uploadState.expiresAt = data.upload_expires_at ?? null;
            pendingAiRequest = { requestId: null, signature: null };
        } else {
            clearUploadState();
        }

        syncExamModeUi();
        renderExtractionAdvisory(charCount, formatConfig.fileType, Boolean(data.upload_id));

        if (data.upload_id) {
            const statusTone = extractionStatus === "partial" || warnings.length > 0 ? "warning" : "success";
            const statusSuffix = extractionStatus === "partial"
                ? "partially extracted with warnings; available for AI Mode."
                : "extracted and ready for AI Mode.";
            setUploadStatus(
                statusTone,
                `${displayFilename} (${formatConfig.label} · ${unitSummary}) ${statusSuffix}`
            );
        } else {
            setUploadStatus(
                "warning",
                data.message || `${displayFilename} extracted, but no AI upload session was created.`
            );
        }
    } else {
        clearUploadState();
        renderExtractionAdvisory(0, formatConfig.fileType, false);
        subtitleEl.textContent = `${formatConfig.label} opened, but no readable text was found`;
        previewEl.textContent =
            data.message ||
            `No extractable text was found in this ${formatConfig.label} file.`;
        copyBtn.disabled = true;
        setUploadStatus(
            "warning",
            data.message || `No extractable text found in the uploaded ${formatConfig.label} document.`
        );
    }

    resultsCard.hidden = false;
    resultsCard.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

/**
 * Toggle loading indicator and lock controls during upload to prevent duplicates.
 */
function setUploadingState(active) {
    isUploading = active;
    const uploadBtn = document.getElementById("upload-btn");
    const clearBtn = document.getElementById("clear-file-btn");
    const progressEl = document.getElementById("upload-progress");

    if (uploadBtn) {
        uploadBtn.disabled = active || !selectedPdfFile;
        uploadBtn.textContent = active ? "Extracting Text..." : "Upload & Extract Text";
    }
    if (clearBtn) {
        clearBtn.disabled = active;
    }
    if (progressEl) {
        progressEl.hidden = !active;
    }
}

/**
 * Upload the selected study document to POST /api/upload and handle the JSON response.
 */
async function handlePdfUpload() {
    if (isUploading || !selectedPdfFile) {
        return;
    }

    clearUploadStatus();
    clearUploadState();
    setUploadingState(true);

    const formData = new FormData();
    formData.append("file", selectedPdfFile);

    try {
        let response;
        try {
            response = await fetch(UPLOAD_ENDPOINT, {
                method: "POST",
                body: formData,
            });
        } catch {
            throw new Error("Network error while uploading the document. Please check your connection.");
        }

        let payload = null;
        try {
            payload = await response.json();
        } catch {
            payload = null;
        }

        if (!response.ok) {
            const errorMessage =
                payload?.detail ||
                payload?.message ||
                `Upload failed (HTTP ${response.status}).`;
            throw new Error(errorMessage);
        }

        renderExtractionResults(payload);
    } catch (error) {
        setUploadStatus("error", error.message || "An error occurred while uploading the document.");
    } finally {
        setUploadingState(false);
    }
}

/**
 * Set up file picker, drag-and-drop listeners, upload button, and copy action.
 */
function initializePdfUploader() {
    const dropZone = document.getElementById("drop-zone");
    const fileInput = document.getElementById("pdf-file-input");
    const clearBtn = document.getElementById("clear-file-btn");
    const uploadBtn = document.getElementById("upload-btn");
    const copyBtn = document.getElementById("copy-text-btn");

    if (!dropZone || !fileInput) {
        return;
    }

    dropZone.addEventListener("click", () => {
        if (!isUploading) {
            fileInput.click();
        }
    });

    dropZone.addEventListener("keydown", (event) => {
        if ((event.key === "Enter" || event.key === " ") && !isUploading) {
            event.preventDefault();
            fileInput.click();
        }
    });

    fileInput.addEventListener("change", () => {
        const file = fileInput.files?.[0] ?? null;
        setSelectedFile(file);
    });

    ["dragenter", "dragover"].forEach((eventName) => {
        dropZone.addEventListener(eventName, (event) => {
            event.preventDefault();
            event.stopPropagation();
            if (!isUploading) {
                dropZone.classList.add("is-dragover");
            }
        });
    });

    ["dragleave", "drop"].forEach((eventName) => {
        dropZone.addEventListener(eventName, (event) => {
            event.preventDefault();
            event.stopPropagation();
            dropZone.classList.remove("is-dragover");
        });
    });

    dropZone.addEventListener("drop", (event) => {
        if (isUploading) {
            return;
        }
        const droppedFile = event.dataTransfer?.files?.[0] ?? null;
        if (droppedFile) {
            setSelectedFile(droppedFile);
        }
    });

    if (clearBtn) {
        clearBtn.addEventListener("click", () => {
            if (!isUploading) {
                setSelectedFile(null);
            }
        });
    }

    if (uploadBtn) {
        uploadBtn.addEventListener("click", handlePdfUpload);
    }

    if (copyBtn) {
        copyBtn.addEventListener("click", async () => {
            const previewEl = document.getElementById("extracted-text-preview");
            if (!previewEl || !previewEl.textContent) {
                return;
            }
            try {
                await navigator.clipboard.writeText(previewEl.textContent);
                const originalText = copyBtn.textContent;
                copyBtn.textContent = "Copied!";
                setTimeout(() => {
                    copyBtn.textContent = originalText;
                }, 1500);
            } catch {
                setUploadStatus("warning", "Clipboard permission unavailable in this browser.");
            }
        });
    }
}

function saveActiveExamToStorage() {
    if (!examState.isActive || examState.isSubmitted || !examState.examId) {
        return;
    }
    try {
        sessionStorage.setItem(
            ACTIVE_EXAM_STORAGE_KEY,
            JSON.stringify({
                examId: examState.examId,
                mode: examState.mode,
                isDemo: examState.isDemo,
                currentIndex: examState.currentIndex,
                answers: Object.fromEntries(examState.answers),
            })
        );
    } catch {
        // Ignore storage quota/privacy restrictions gracefully.
    }
}

function clearActiveExamFromStorage() {
    try {
        sessionStorage.removeItem(ACTIVE_EXAM_STORAGE_KEY);
    } catch {
        // Ignore storage restrictions gracefully.
    }
}

function savePendingJobToStorage(jobId, durationMinutes, uploadId) {
    if (!jobId) {
        return;
    }
    try {
        sessionStorage.setItem(
            PENDING_JOB_STORAGE_KEY,
            JSON.stringify({
                jobId,
                durationMinutes,
                uploadId: uploadId || null,
                startedAt: Date.now(),
            })
        );
    } catch {
        // Ignore storage quota or private-mode errors safely.
    }
}

function loadPendingJobFromStorage() {
    try {
        const raw = sessionStorage.getItem(PENDING_JOB_STORAGE_KEY);
        if (!raw) {
            return null;
        }
        const parsed = JSON.parse(raw);
        if (!parsed || typeof parsed.jobId !== "string" || !parsed.jobId.trim()) {
            return null;
        }
        return parsed;
    } catch {
        return null;
    }
}

function clearPendingJobFromStorage() {
    try {
        sessionStorage.removeItem(PENDING_JOB_STORAGE_KEY);
    } catch {
        // Ignore storage restrictions gracefully.
    }
}

function formatDateTime(isoString) {
    if (!isoString) {
        return "—";
    }
    const parsed = new Date(isoString);
    if (Number.isNaN(parsed.getTime())) {
        return isoString;
    }
    return parsed.toLocaleString();
}

function setAnalyticsStatus(type, message) {
    const statusEl = document.getElementById("analytics-status");
    if (!statusEl) {
        return;
    }
    statusEl.className = `upload-status is-${type}`;
    statusEl.textContent = message;
    statusEl.hidden = false;
}

function clearAnalyticsStatus() {
    const statusEl = document.getElementById("analytics-status");
    if (statusEl) {
        statusEl.hidden = true;
        statusEl.textContent = "";
    }
}

function renderTopicPills(containerId, items, emptyMessage, badgeClass) {
    const container = document.getElementById(containerId);
    if (!container) {
        return;
    }
    container.replaceChildren();

    if (!Array.isArray(items) || items.length === 0) {
        const emptySpan = document.createElement("span");
        emptySpan.className = "card-subtitle";
        emptySpan.textContent = emptyMessage;
        container.appendChild(emptySpan);
        return;
    }

    items.forEach((item) => {
        const pill = document.createElement("span");
        pill.className = `badge ${badgeClass}`;
        pill.textContent = `${item.topic}: ${item.accuracy}%`;
        container.appendChild(pill);
    });
}

function renderAnalyticsDashboard(data) {
    const overview = data.overview ?? {};
    document.getElementById("analytics-exams-completed").textContent = String(
        overview.exams_completed ?? 0
    );
    document.getElementById("analytics-avg-percentage").textContent =
        `${overview.average_percentage ?? 0}%`;
    document.getElementById("analytics-highest-score").textContent = String(
        overview.highest_score ?? 0
    );
    document.getElementById("analytics-overall-accuracy").textContent =
        `${overview.overall_accuracy ?? 0}%`;

    // Performance trends chart (pure HTML/CSS bars)
    const trendsEl = document.getElementById("analytics-trends-chart");
    if (trendsEl) {
        trendsEl.replaceChildren();
        const trends = Array.isArray(data.trends) ? data.trends : [];

        if (trends.length === 0) {
            const emptyBox = document.createElement("div");
            emptyBox.className = "empty-state-box";
            emptyBox.textContent = "Complete an examination to view score trends over time.";
            trendsEl.appendChild(emptyBox);
        } else {
            const barsWrap = document.createElement("div");
            barsWrap.className = "trends-bars";

            trends.forEach((point) => {
                const col = document.createElement("div");
                col.className = "trend-col";
                col.title = `${point.exam_id}: ${point.score}/${point.total_marks} (${point.percentage}%)`;

                const pctLabel = document.createElement("span");
                pctLabel.className = "trend-pct-label";
                pctLabel.textContent = `${point.percentage}%`;

                const track = document.createElement("div");
                track.className = "trend-bar-track";

                const fill = document.createElement("div");
                fill.className = "trend-bar-fill";
                const clamped = Math.max(0, Math.min(100, Number(point.percentage ?? 0)));
                fill.style.height = `${clamped}%`;
                track.appendChild(fill);

                const examLabel = document.createElement("span");
                examLabel.className = "trend-exam-label";
                examLabel.textContent = `Exam ${point.exam_number}`;

                col.append(pctLabel, track, examLabel);
                barsWrap.appendChild(col);
            });

            trendsEl.appendChild(barsWrap);
        }
    }

    renderTopicPills(
        "strongest-topics-list",
        data.strongest_topics,
        "No attempted topics yet.",
        "badge-success"
    );
    renderTopicPills(
        "weakest-topics-list",
        data.weakest_topics,
        "No attempted topics yet.",
        "badge-warning"
    );

    const topicsEl = document.getElementById("analytics-topics-list");
    if (topicsEl) {
        topicsEl.replaceChildren();
        const topics = Array.isArray(data.topic_analysis) ? data.topic_analysis : [];

        if (topics.length === 0) {
            const emptyBox = document.createElement("div");
            emptyBox.className = "empty-state-box";
            emptyBox.textContent = "Topic performance will appear after your first completed exam.";
            topicsEl.appendChild(emptyBox);
        } else {
            topics.forEach((topicItem) => {
                const card = document.createElement("article");
                card.className = "topic-card";

                const topRow = document.createElement("div");
                topRow.className = "topic-card-top";

                const nameSpan = document.createElement("span");
                nameSpan.className = "topic-name";
                nameSpan.textContent = topicItem.topic ?? "General";

                const accSpan = document.createElement("span");
                accSpan.className = "topic-accuracy";
                accSpan.textContent = `${topicItem.accuracy ?? 0}%`;

                topRow.append(nameSpan, accSpan);

                const countsEl = document.createElement("div");
                countsEl.className = "topic-counts";
                countsEl.textContent = `${topicItem.correct_answers ?? 0} correct · ${topicItem.attempted_questions ?? 0} attempted (${topicItem.total_questions ?? 0} total)`;

                const barTrack = document.createElement("div");
                barTrack.className = "topic-bar-track";
                const barFill = document.createElement("div");
                barFill.className = "topic-bar-fill";
                const clampedPct = Math.max(0, Math.min(100, Number(topicItem.accuracy ?? 0)));
                barFill.style.width = `${clampedPct}%`;
                barTrack.appendChild(barFill);

                card.append(topRow, countsEl, barTrack);

                const sources = Array.isArray(topicItem.source_topics) ? topicItem.source_topics : [];
                if (sources.length > 1 || (sources.length === 1 && sources[0] !== topicItem.topic)) {
                    const sourceNote = document.createElement("div");
                    sourceNote.className = "topic-source-note";
                    sourceNote.textContent = sources.length > 1
                        ? `Merged from: ${sources.join(", ")}`
                        : `Renamed from: ${sources[0]}`;
                    card.appendChild(sourceNote);
                }

                const cardActions = document.createElement("div");
                cardActions.className = "topic-card-actions";

                const renameCardBtn = document.createElement("button");
                renameCardBtn.type = "button";
                renameCardBtn.className = "btn btn-secondary btn-xs topic-rename-btn";
                renameCardBtn.dataset.topic = topicItem.topic ?? "";
                renameCardBtn.textContent = "Rename";

                const deleteCardBtn = document.createElement("button");
                deleteCardBtn.type = "button";
                deleteCardBtn.className = "btn btn-danger-outline btn-xs topic-delete-btn";
                deleteCardBtn.dataset.topic = topicItem.topic ?? "";
                deleteCardBtn.textContent = "Delete";

                cardActions.append(renameCardBtn, deleteCardBtn);
                card.appendChild(cardActions);

                topicsEl.appendChild(card);
            });
        }
    }

    const organizedTopics = Array.isArray(data.topic_analysis) ? data.topic_analysis : [];
    const topicMappings = data.topic_mappings ?? {};
    const hiddenTopics = Array.isArray(data.hidden_topics) ? data.hidden_topics : [];
    lastAnalyticsTopicsState = {
        topics: organizedTopics,
        mappings: topicMappings,
        hiddenTopics,
    };
    renderTopicOrganiserControls(organizedTopics, topicMappings, hiddenTopics);
}

function renderTopicOrganiserControls(topics, topicMappings, hiddenTopics = []) {
    const searchInput = document.getElementById("merge-initial-search-input");
    const openMergeBtn = document.getElementById("open-merge-selector-btn");
    const restoreBtn = document.getElementById("restore-topics-btn");
    const hintEl = document.getElementById("topic-organiser-hint");

    const hasTopics = Array.isArray(topics) && topics.length > 0;
    const canMerge = Array.isArray(topics) && topics.length >= 2;
    const hasCustomRules =
        Boolean(topicMappings && Object.keys(topicMappings).length > 0) ||
        (Array.isArray(hiddenTopics) && hiddenTopics.length > 0);

    if (restoreBtn) {
        restoreBtn.hidden = !hasCustomRules;
        restoreBtn.disabled = isOrganisingTopics || !hasCustomRules;
    }

    if (searchInput) {
        searchInput.disabled = !canMerge || isOrganisingTopics;
        if (!canMerge) {
            searchInput.value = "";
        }
    }
    if (openMergeBtn) {
        openMergeBtn.disabled = !canMerge || isOrganisingTopics;
    }

    if (hintEl) {
        if (!hasTopics) {
            hintEl.textContent = hasCustomRules
                ? "All current topics are hidden or deleted. Restore original topics above to view them again."
                : "Complete an examination to unlock topic organisation.";
        } else if (!canMerge) {
            hintEl.textContent = "Use Rename or Delete on the topic card above. At least two topics are required to merge.";
        } else {
            hintEl.textContent = "Use Rename or Delete on individual topic cards, or search to merge topics without modifying stored question snapshots.";
        }
    }
}

function renderExamHistory(historyData) {
    const container = document.getElementById("exam-history-container");
    const paginationEl = document.getElementById("history-pagination");
    const prevBtn = document.getElementById("history-prev-btn");
    const nextBtn = document.getElementById("history-next-btn");
    const pageInfo = document.getElementById("history-page-info");

    if (!container) {
        return;
    }

    container.replaceChildren();
    const exams = Array.isArray(historyData.exams) ? historyData.exams : [];
    const totalCount = Number(historyData.total_count ?? 0);
    const limit = Number(historyData.limit ?? HISTORY_PAGE_SIZE);
    const offset = Number(historyData.offset ?? 0);

    if (exams.length === 0) {
        const emptyBox = document.createElement("div");
        emptyBox.className = "empty-state-box";
        emptyBox.textContent =
            "No examinations recorded yet. Start an examination above to build your history.";
        container.appendChild(emptyBox);
        if (paginationEl) {
            paginationEl.hidden = true;
        }
        return;
    }

    const wrap = document.createElement("div");
    wrap.className = "history-table-wrap";

    const table = document.createElement("table");
    table.className = "history-table";

    const thead = document.createElement("thead");
    const headRow = document.createElement("tr");
    ["Exam ID", "Date & Time", "Questions", "Score", "Percentage", "C / I / U", "Status", "Action"].forEach(
        (label) => {
            const th = document.createElement("th");
            th.textContent = label;
            headRow.appendChild(th);
        }
    );
    thead.appendChild(headRow);

    const tbody = document.createElement("tbody");
    exams.forEach((row) => {
        const tr = document.createElement("tr");

        const idCell = document.createElement("td");
        const idCode = document.createElement("code");
        idCode.textContent = row.exam_id ?? "";
        idCell.appendChild(idCode);

        const dateCell = document.createElement("td");
        dateCell.textContent = formatDateTime(row.submitted_at || row.started_at);

        const countCell = document.createElement("td");
        countCell.textContent = String(row.total_questions ?? 0);

        const scoreCell = document.createElement("td");
        scoreCell.textContent =
            row.status === "submitted"
                ? `${row.score ?? 0} / ${row.total_marks ?? row.total_questions ?? 0}`
                : "—";

        const pctCell = document.createElement("td");
        pctCell.textContent = row.status === "submitted" ? `${row.percentage ?? 0}%` : "—";

        const breakdownCell = document.createElement("td");
        breakdownCell.textContent =
            row.status === "submitted"
                ? `${row.correct_count ?? 0} / ${row.incorrect_count ?? 0} / ${row.unanswered_count ?? 0}`
                : "—";

        const statusCell = document.createElement("td");
        const statusBadge = document.createElement("span");
        if (row.status === "submitted") {
            statusBadge.className = "badge badge-success";
            statusBadge.textContent = "Submitted";
        } else if (row.status === "expired") {
            statusBadge.className = "badge badge-error";
            statusBadge.textContent = "Expired";
        } else {
            statusBadge.className = "badge badge-warning";
            statusBadge.textContent = "Active";
        }
        statusCell.appendChild(statusBadge);

        const actionCell = document.createElement("td");
        if (row.status === "submitted") {
            const viewBtn = document.createElement("button");
            viewBtn.type = "button";
            viewBtn.className = "btn btn-secondary btn-sm history-view-btn";
            viewBtn.dataset.examId = row.exam_id;
            viewBtn.textContent = "View Results";
            actionCell.appendChild(viewBtn);
        } else {
            actionCell.textContent = "—";
        }

        tr.append(idCell, dateCell, countCell, scoreCell, pctCell, breakdownCell, statusCell, actionCell);
        tbody.appendChild(tr);
    });

    table.append(thead, tbody);
    wrap.appendChild(table);
    container.appendChild(wrap);

    if (paginationEl && prevBtn && nextBtn && pageInfo) {
        const currentPage = Math.floor(offset / limit) + 1;
        const totalPages = Math.max(1, Math.ceil(totalCount / limit));
        paginationEl.hidden = totalPages <= 1;
        pageInfo.textContent = `Page ${currentPage} of ${totalPages}`;
        prevBtn.disabled = offset <= 0;
        nextBtn.disabled = offset + limit >= totalCount;
    }
}

async function loadAnalyticsAndHistory() {
    if (isLoadingAnalytics) {
        return;
    }
    isLoadingAnalytics = true;
    clearAnalyticsStatus();

    const refreshBtn = document.getElementById("refresh-analytics-btn");
    if (refreshBtn) {
        refreshBtn.disabled = true;
        refreshBtn.textContent = "Refreshing...";
    }

    try {
        let analyticsRes;
        let historyRes;
        try {
            [analyticsRes, historyRes] = await Promise.all([
                fetch(ANALYTICS_ENDPOINT, { headers: { Accept: "application/json" } }),
                fetch(
                    `${EXAM_HISTORY_ENDPOINT}?limit=${HISTORY_PAGE_SIZE}&offset=${historyOffset}`,
                    { headers: { Accept: "application/json" } }
                ),
            ]);
        } catch {
            throw new Error("Network error while loading performance analytics and history.");
        }

        if (!analyticsRes.ok) {
            throw new Error(`Analytics request failed (HTTP ${analyticsRes.status}).`);
        }
        if (!historyRes.ok) {
            throw new Error(`History request failed (HTTP ${historyRes.status}).`);
        }

        let analyticsData;
        let historyData;
        try {
            analyticsData = await analyticsRes.json();
            historyData = await historyRes.json();
        } catch {
            throw new Error("Invalid JSON response received for analytics or history.");
        }

        renderAnalyticsDashboard(analyticsData);
        renderExamHistory(historyData);
    } catch (error) {
        setAnalyticsStatus(
            "error",
            error.message || "Unable to load performance analytics and history."
        );
    } finally {
        isLoadingAnalytics = false;
        if (refreshBtn) {
            refreshBtn.disabled = false;
            refreshBtn.textContent = "Refresh";
        }
    }
}

async function openHistoricalExamResult(examId) {
    if (!examId) {
        return;
    }
    if (examState.isActive && !examState.isSubmitted) {
        setAnalyticsStatus(
            "warning",
            "Finish or submit your active examination before opening historical results."
        );
        return;
    }

    clearAnalyticsStatus();
    clearExamStatus();

    try {
        let response;
        try {
            response = await fetch(
                `${EXAM_HISTORY_ENDPOINT}/${encodeURIComponent(examId)}`,
                { headers: { Accept: "application/json" } }
            );
        } catch {
            throw new Error("Network error while retrieving historical examination results.");
        }

        let payload = null;
        try {
            payload = await response.json();
        } catch {
            payload = null;
        }

        if (!response.ok) {
            throw new Error(payload?.detail || `Unable to load exam ${examId} (HTTP ${response.status}).`);
        }
        if (!payload || typeof payload !== "object") {
            throw new Error("Invalid examination result payload returned by the server.");
        }

        const setupPanel = document.getElementById("exam-setup-panel");
        const activePanel = document.getElementById("exam-active-panel");
        const submittedPanel = document.getElementById("exam-submitted-panel");

        if (setupPanel) {
            setupPanel.hidden = true;
        }
        if (activePanel) {
            activePanel.hidden = true;
        }
        renderExamResults(payload);
        if (submittedPanel) {
            submittedPanel.hidden = false;
            submittedPanel.scrollIntoView({ behavior: "smooth", block: "start" });
        }
        setExamStatus("success", `Viewing historical results for ${examId}.`);
    } catch (error) {
        setAnalyticsStatus("error", error.message || "Failed to load historical results.");
    }
}

async function tryRecoverActiveExamination() {
    let savedRaw = null;
    try {
        savedRaw = sessionStorage.getItem(ACTIVE_EXAM_STORAGE_KEY);
    } catch {
        savedRaw = null;
    }
    if (!savedRaw) {
        await tryRecoverPendingGenerationJob();
        return;
    }

    let saved = null;
    try {
        saved = JSON.parse(savedRaw);
    } catch {
        clearActiveExamFromStorage();
        await tryRecoverPendingGenerationJob();
        return;
    }

    if (!saved?.examId) {
        clearActiveExamFromStorage();
        await tryRecoverPendingGenerationJob();
        return;
    }

    try {
        const response = await fetch(
            `/api/exams/${encodeURIComponent(saved.examId)}/recover`,
            { headers: { Accept: "application/json" } }
        );
        if (!response.ok) {
            clearActiveExamFromStorage();
            await tryRecoverPendingGenerationJob();
            return;
        }
        const payload = await response.json();
        const questions = Array.isArray(payload?.questions) ? payload.questions : [];
        if (questions.length === 0) {
            clearActiveExamFromStorage();
            await tryRecoverPendingGenerationJob();
            return;
        }

        examState.examId = payload.exam_id;
        examState.expiresAt = payload.expires_at;
        examState.mode = payload.mode ?? saved.mode ?? "demo";
        examState.isDemo = payload.is_demo ?? saved.isDemo ?? true;
        examState.questions = questions;
        examState.answers.clear();

        const validIds = new Set(questions.map((q) => String(q.id)));
        if (saved.answers && typeof saved.answers === "object") {
            Object.entries(saved.answers).forEach(([qid, val]) => {
                if (validIds.has(qid) && typeof val === "string" && val) {
                    examState.answers.set(qid, val);
                }
            });
        }

        const idx = Number(saved.currentIndex ?? 0);
        examState.currentIndex =
            Number.isInteger(idx) && idx >= 0 && idx < questions.length ? idx : 0;
        examState.isSubmitting = false;
        examState.isActive = true;
        examState.isSubmitted = false;
        examState.submissionReason = null;

        document.getElementById("exam-setup-panel").hidden = true;
        document.getElementById("exam-submitted-panel").hidden = true;
        document.getElementById("exam-active-panel").hidden = false;

        updateExamTypeBadges(examState.isDemo, examState.mode);
        renderQuestionPalette();
        renderCurrentQuestion();
        startExamTimer(payload.duration_minutes, payload.expires_at);
        setExamStatus("warning", `Recovered active examination session (${payload.exam_id}).`);
    } catch {
        // Leave setup intact if backend is unreachable on initial load.
    }
}

async function tryRecoverPendingGenerationJob() {
    const savedJob = loadPendingJobFromStorage();
    if (!savedJob) {
        return;
    }

    const durationMinutes = Number(savedJob.durationMinutes || 10);
    try {
        const response = await fetch(
            `${EXAM_JOBS_ENDPOINT}/${encodeURIComponent(savedJob.jobId)}`,
            { headers: { Accept: "application/json" } }
        );
        if (!response.ok) {
            clearPendingJobFromStorage();
            return;
        }
        const job = await response.json();
        if (job.status === "completed" && job.exam_id) {
            clearPendingJobFromStorage();
            await attachCompletedJobExam(job.exam_id, durationMinutes);
            return;
        }
        if (job.status === "queued" || job.status === "processing") {
            selectedExamMode = "ai";
            syncExamModeUi();
            setExamLoading(true, "Generating your examination with Gemini AI...", true);
            updateJobProgressDisplay(job);
            startJobPolling(job.job_id, durationMinutes);
            return;
        }
        clearPendingJobFromStorage();
        if (job.status === "failed") {
            setExamStatus(
                "error",
                formatExamStartError(job.error_code || 500, job.error_message || "", "ai")
            );
        } else if (job.status === "cancelled") {
            setExamStatus(
                "warning",
                job.error_message || "Previous AI examination generation was cancelled."
            );
        }
    } catch {
        // Keep pending job key untouched on temporary startup network error.
    }
}

function showResetHistoryStep1() {
    const step1 = document.getElementById("reset-step-1");
    const step2 = document.getElementById("reset-step-2");
    if (step1) {
        step1.hidden = false;
    }
    if (step2) {
        step2.hidden = true;
    }
}

function showResetHistoryStep2() {
    const step1 = document.getElementById("reset-step-1");
    const step2 = document.getElementById("reset-step-2");
    if (step1) {
        step1.hidden = true;
    }
    if (step2) {
        step2.hidden = false;
    }
}

function openResetHistoryDialog() {
    if (isResettingHistory) {
        return;
    }
    showResetHistoryStep1();
    const activeWarn = document.getElementById("reset-active-exam-warning");
    if (activeWarn) {
        activeWarn.hidden = !(examState.isActive && !examState.isSubmitted);
    }

    const dialog = document.getElementById("reset-history-dialog");
    if (dialog) {
        if (typeof dialog.showModal === "function") {
            if (!dialog.open) {
                dialog.showModal();
            }
        } else {
            dialog.setAttribute("open", "");
        }
    }
}

function closeResetHistoryDialog() {
    const dialog = document.getElementById("reset-history-dialog");
    if (dialog) {
        if (typeof dialog.close === "function" && dialog.open) {
            dialog.close();
        } else {
            dialog.removeAttribute("open");
        }
    }
    showResetHistoryStep1();
}

async function executeResetExamHistory() {
    if (isResettingHistory) {
        return;
    }
    isResettingHistory = true;
    clearAnalyticsStatus();

    const confirmBtn = document.getElementById("reset-confirm-btn");
    const backBtn = document.getElementById("reset-back-btn");
    const cancelBtn = document.getElementById("reset-cancel-step2-btn");

    if (confirmBtn) {
        confirmBtn.disabled = true;
        confirmBtn.textContent = "Deleting...";
    }
    if (backBtn) {
        backBtn.disabled = true;
    }
    if (cancelBtn) {
        cancelBtn.disabled = true;
    }

    try {
        let response;
        try {
            response = await fetch(EXAM_HISTORY_ENDPOINT, {
                method: "DELETE",
                headers: { Accept: "application/json" },
            });
        } catch {
            throw new Error("Network error while resetting examination history. Please try again.");
        }

        let payload = null;
        try {
            payload = await response.json();
        } catch {
            payload = null;
        }

        if (!response.ok) {
            throw new Error(
                payload?.detail || `Failed to reset examination history (HTTP ${response.status}).`
            );
        }

        closeResetHistoryDialog();
        historyOffset = 0;

        // Clear any stale active or historical review UI in the examination workspace.
        resetToExamSetup();
        await loadAnalyticsAndHistory();

        setAnalyticsStatus(
            "success",
            payload?.message || "Examination history and analytics cleared successfully."
        );
    } catch (error) {
        closeResetHistoryDialog();
        setAnalyticsStatus(
            "error",
            error.message || "Unable to reset examination history."
        );
    } finally {
        isResettingHistory = false;
        if (confirmBtn) {
            confirmBtn.disabled = false;
            confirmBtn.textContent = "Permanently Delete History";
        }
        if (backBtn) {
            backBtn.disabled = false;
        }
        if (cancelBtn) {
            cancelBtn.disabled = false;
        }
    }
}

async function sendTopicOrganisationRequest(url, method, bodyObj) {
    if (isOrganisingTopics) {
        return null;
    }
    isOrganisingTopics = true;
    clearAnalyticsStatus();
    renderTopicOrganiserControls(
        lastAnalyticsTopicsState.topics,
        lastAnalyticsTopicsState.mappings,
        lastAnalyticsTopicsState.hiddenTopics
    );

    try {
        let response;
        try {
            response = await fetch(url, {
                method,
                headers: {
                    "Content-Type": "application/json",
                    Accept: "application/json",
                },
                body: bodyObj ? JSON.stringify(bodyObj) : undefined,
            });
        } catch {
            throw new Error("Network error while updating topic organisation.");
        }

        let payload = null;
        try {
            payload = await response.json();
        } catch {
            payload = null;
        }

        if (!response.ok) {
            throw new Error(
                payload?.detail || `Failed to update topic organisation (HTTP ${response.status}).`
            );
        }

        isOrganisingTopics = false;
        renderAnalyticsDashboard(payload);
        setAnalyticsStatus(
            "success",
            payload?.message || "Topic organisation updated successfully."
        );
        return payload;
    } catch (error) {
        setAnalyticsStatus(
            "error",
            error.message || "Unable to update topic organisation."
        );
        throw error;
    } finally {
        isOrganisingTopics = false;
        renderTopicOrganiserControls(
            lastAnalyticsTopicsState.topics,
            lastAnalyticsTopicsState.mappings,
            lastAnalyticsTopicsState.hiddenTopics
        );
    }
}

function showDialogElement(dialogEl) {
    if (!dialogEl) {
        return;
    }
    if (typeof dialogEl.showModal === "function") {
        if (!dialogEl.open) {
            dialogEl.showModal();
        }
    } else {
        dialogEl.setAttribute("open", "");
    }
}

function closeDialogElement(dialogEl) {
    if (!dialogEl) {
        return;
    }
    if (typeof dialogEl.close === "function" && dialogEl.open) {
        dialogEl.close();
    } else {
        dialogEl.removeAttribute("open");
    }
}

function setDialogInlineError(elId, message) {
    const el = document.getElementById(elId);
    if (!el) {
        return;
    }
    if (message) {
        el.textContent = message;
        el.hidden = false;
    } else {
        el.textContent = "";
        el.hidden = true;
    }
}

function openRenameTopicDialog(topicName) {
    if (!topicName || isOrganisingTopics) {
        return;
    }
    renameTopicSource = topicName;
    const displayEl = document.getElementById("rename-topic-current-display");
    const inputEl = document.getElementById("rename-topic-modal-input");
    if (displayEl) {
        displayEl.textContent = topicName;
    }
    if (inputEl) {
        inputEl.value = topicName;
    }
    setDialogInlineError("rename-topic-error", "");
    showDialogElement(document.getElementById("rename-topic-dialog"));
    if (inputEl) {
        inputEl.focus();
        inputEl.select();
    }
}

function closeRenameTopicDialog() {
    renameTopicSource = null;
    setDialogInlineError("rename-topic-error", "");
    closeDialogElement(document.getElementById("rename-topic-dialog"));
}

async function confirmRenameTopic() {
    const sourceTopic = renameTopicSource;
    const inputEl = document.getElementById("rename-topic-modal-input");
    const targetTopic = inputEl?.value?.trim() || "";
    const confirmBtn = document.getElementById("rename-topic-confirm-btn");

    if (!sourceTopic) {
        closeRenameTopicDialog();
        return;
    }
    if (!targetTopic) {
        setDialogInlineError("rename-topic-error", "Enter a new topic label before saving.");
        return;
    }
    if (targetTopic === sourceTopic) {
        setDialogInlineError("rename-topic-error", "New topic label must differ from the current label.");
        return;
    }

    setDialogInlineError("rename-topic-error", "");
    if (confirmBtn) {
        confirmBtn.disabled = true;
        confirmBtn.textContent = "Saving...";
    }

    try {
        await sendTopicOrganisationRequest(TOPIC_RENAME_ENDPOINT, "PUT", {
            source_topic: sourceTopic,
            target_topic: targetTopic,
        });
        closeRenameTopicDialog();
    } catch (error) {
        setDialogInlineError(
            "rename-topic-error",
            error.message || "Unable to rename topic."
        );
    } finally {
        if (confirmBtn) {
            confirmBtn.disabled = false;
            confirmBtn.textContent = "Save New Name";
        }
    }
}

function openDeleteTopicDialog(topicName) {
    if (!topicName || isOrganisingTopics) {
        return;
    }
    deleteTopicTarget = topicName;
    const topicItem = lastAnalyticsTopicsState.topics.find((t) => t.topic === topicName);
    const nameEl = document.getElementById("delete-topic-name-display");
    const impactEl = document.getElementById("delete-topic-impact-summary");

    if (nameEl) {
        nameEl.textContent = topicName;
    }
    if (impactEl) {
        const examsCount = Number(topicItem?.exam_count ?? 0);
        const questionsCount = Number(topicItem?.total_questions ?? 0);
        impactEl.textContent =
            `Referenced in ${examsCount} exam attempt(s) (${questionsCount} question(s)). ` +
            "Removing it hides this topic from your topic breakdown without altering exam history.";
    }
    setDialogInlineError("delete-topic-error", "");
    showDialogElement(document.getElementById("delete-topic-dialog"));
}

function closeDeleteTopicDialog() {
    deleteTopicTarget = null;
    setDialogInlineError("delete-topic-error", "");
    closeDialogElement(document.getElementById("delete-topic-dialog"));
}

async function confirmDeleteTopic() {
    const targetTopic = deleteTopicTarget;
    const confirmBtn = document.getElementById("delete-topic-confirm-btn");
    if (!targetTopic) {
        closeDeleteTopicDialog();
        return;
    }

    setDialogInlineError("delete-topic-error", "");
    if (confirmBtn) {
        confirmBtn.disabled = true;
        confirmBtn.textContent = "Deleting...";
    }

    try {
        await sendTopicOrganisationRequest(
            `${TOPIC_DELETE_ENDPOINT}?topic=${encodeURIComponent(targetTopic)}`,
            "DELETE",
            null
        );
        mergeSelectedTopics.delete(targetTopic);
        closeDeleteTopicDialog();
    } catch (error) {
        setDialogInlineError(
            "delete-topic-error",
            error.message || "Unable to delete topic."
        );
    } finally {
        if (confirmBtn) {
            confirmBtn.disabled = false;
            confirmBtn.textContent = "Delete Topic";
        }
    }
}

function showMergeStep(stepNumber) {
    [1, 2, 3].forEach((step) => {
        const el = document.getElementById(`merge-step-${step}`);
        if (el) {
            el.hidden = step !== stepNumber;
        }
    });
}

function renderMergeSelectedList() {
    const listEl = document.getElementById("merge-selected-list");
    const countEl = document.getElementById("merge-selected-count");
    const continueBtn = document.getElementById("merge-continue-btn");

    const selected = Array.from(mergeSelectedTopics);
    if (countEl) {
        countEl.textContent = `${selected.length} selected`;
    }
    if (continueBtn) {
        continueBtn.disabled = selected.length < 2;
    }
    if (!listEl) {
        return;
    }

    listEl.replaceChildren();
    if (selected.length === 0) {
        const emptySpan = document.createElement("span");
        emptySpan.className = "card-subtitle";
        emptySpan.textContent = "No topics selected yet. Search above and check at least two topics.";
        listEl.appendChild(emptySpan);
        return;
    }

    selected.forEach((topicName) => {
        const pill = document.createElement("span");
        pill.className = "merge-selected-pill";

        const labelSpan = document.createElement("span");
        labelSpan.textContent = topicName;

        const removeBtn = document.createElement("button");
        removeBtn.type = "button";
        removeBtn.className = "merge-remove-pill-btn";
        removeBtn.dataset.topic = topicName;
        removeBtn.setAttribute("aria-label", `Remove ${topicName} from selection`);
        removeBtn.textContent = "\u00d7";

        pill.append(labelSpan, removeBtn);
        listEl.appendChild(pill);
    });
}

function renderMergeSearchResults(matches, rawQuery) {
    const resultsEl = document.getElementById("merge-search-results");
    if (!resultsEl) {
        return;
    }
    resultsEl.replaceChildren();

    const trimmed = (rawQuery || "").trim();
    if (!trimmed) {
        const promptSpan = document.createElement("span");
        promptSpan.className = "card-subtitle";
        promptSpan.textContent =
            "Enter a topic keyword above to search. All topics stay hidden until you search.";
        resultsEl.appendChild(promptSpan);
        return;
    }

    if (!Array.isArray(matches) || matches.length === 0) {
        const emptySpan = document.createElement("span");
        emptySpan.className = "card-subtitle";
        emptySpan.textContent = `No active topics matched "${trimmed}".`;
        resultsEl.appendChild(emptySpan);
        return;
    }

    matches.forEach((item) => {
        const topicName = String(item.topic ?? "");
        const rowLabel = document.createElement("label");
        rowLabel.className = "merge-result-row";

        const leftDiv = document.createElement("div");
        leftDiv.className = "merge-result-row-left";

        const checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.className = "merge-search-checkbox";
        checkbox.value = topicName;
        checkbox.checked = mergeSelectedTopics.has(topicName);

        const titleSpan = document.createElement("span");
        titleSpan.textContent = topicName;

        leftDiv.append(checkbox, titleSpan);

        const metaSpan = document.createElement("span");
        metaSpan.className = "merge-result-meta";
        metaSpan.textContent = `${item.total_questions ?? 0} Qs · ${item.accuracy ?? 0}%`;

        rowLabel.append(leftDiv, metaSpan);
        resultsEl.appendChild(rowLabel);
    });
}

async function performMergeTopicSearch(query) {
    const trimmed = (query || "").trim();
    const loadingEl = document.getElementById("merge-search-loading");
    setDialogInlineError("merge-step1-error", "");

    if (!trimmed) {
        if (loadingEl) {
            loadingEl.hidden = true;
        }
        renderMergeSearchResults([], "");
        return;
    }

    const requestSeq = ++mergeSearchSeq;
    if (loadingEl) {
        loadingEl.hidden = false;
    }

    try {
        let response;
        try {
            response = await fetch(
                `${TOPIC_SEARCH_ENDPOINT}?q=${encodeURIComponent(trimmed)}`,
                { headers: { Accept: "application/json" } }
            );
        } catch {
            throw new Error("Network error while searching topics.");
        }

        let payload = null;
        try {
            payload = await response.json();
        } catch {
            payload = null;
        }

        if (requestSeq !== mergeSearchSeq) {
            return;
        }

        if (!response.ok) {
            throw new Error(payload?.detail || `Search failed (HTTP ${response.status}).`);
        }

        renderMergeSearchResults(Array.isArray(payload?.topics) ? payload.topics : [], trimmed);
    } catch (error) {
        if (requestSeq === mergeSearchSeq) {
            setDialogInlineError("merge-step1-error", error.message || "Unable to search topics.");
        }
    } finally {
        if (requestSeq === mergeSearchSeq && loadingEl) {
            loadingEl.hidden = true;
        }
    }
}

function renderMergeStep2Preview() {
    const targetInput = document.getElementById("merge-target-name-input");
    const previewEl = document.getElementById("merge-preview-box");
    const reviewBtn = document.getElementById("merge-review-confirm-btn");
    const targetName = targetInput?.value?.trim() || "";
    const selected = Array.from(mergeSelectedTopics);

    if (reviewBtn) {
        reviewBtn.disabled = selected.length < 2 || !targetName;
    }
    if (!previewEl) {
        return;
    }

    let totalQuestions = 0;
    let totalAttempted = 0;
    let totalCorrect = 0;
    selected.forEach((name) => {
        const item = lastAnalyticsTopicsState.topics.find((t) => t.topic === name);
        if (item) {
            totalQuestions += Number(item.total_questions ?? 0);
            totalAttempted += Number(item.attempted_questions ?? 0);
            totalCorrect += Number(item.correct_answers ?? 0);
        }
    });
    const combinedAccuracy = totalAttempted > 0
        ? Math.round((totalCorrect / totalAttempted) * 10000) / 100
        : 0;

    previewEl.replaceChildren();
    const heading = document.createElement("strong");
    heading.textContent = targetName
        ? `Preview: Merging ${selected.length} topic(s) into "${targetName}"`
        : "Enter or select a final topic name to preview merged totals.";

    const sourcesLine = document.createElement("div");
    sourcesLine.textContent = `Selected topics: ${selected.join(", ")}`;

    const metricsLine = document.createElement("div");
    metricsLine.textContent =
        `Combined analytics: ${totalQuestions} question(s) · ${totalCorrect}/${totalAttempted} correct (${combinedAccuracy}% accuracy)`;

    previewEl.append(heading, sourcesLine, metricsLine);
}

function openMergeTopicsDialog() {
    if (isOrganisingTopics || lastAnalyticsTopicsState.topics.length < 2) {
        return;
    }
    mergeSelectedTopics.clear();
    const initialSearchEl = document.getElementById("merge-initial-search-input");
    const selectorSearchEl = document.getElementById("merge-selector-search-input");
    const targetInputEl = document.getElementById("merge-target-name-input");
    const initialQuery = initialSearchEl?.value?.trim() || "";

    if (selectorSearchEl) {
        selectorSearchEl.value = initialQuery;
    }
    if (targetInputEl) {
        targetInputEl.value = "";
    }
    setDialogInlineError("merge-step1-error", "");
    setDialogInlineError("merge-step2-error", "");
    setDialogInlineError("merge-step3-error", "");
    showMergeStep(1);
    renderMergeSelectedList();
    performMergeTopicSearch(initialQuery);
    showDialogElement(document.getElementById("merge-topics-dialog"));
    if (selectorSearchEl) {
        selectorSearchEl.focus();
    }
}

function closeMergeTopicsDialog() {
    if (mergeSearchTimer !== null) {
        clearTimeout(mergeSearchTimer);
        mergeSearchTimer = null;
    }
    mergeSelectedTopics.clear();
    showMergeStep(1);
    setDialogInlineError("merge-step1-error", "");
    setDialogInlineError("merge-step2-error", "");
    setDialogInlineError("merge-step3-error", "");
    closeDialogElement(document.getElementById("merge-topics-dialog"));
}

function goToMergeStep2() {
    if (mergeSelectedTopics.size < 2) {
        setDialogInlineError("merge-step1-error", "Select at least two topics before continuing.");
        return;
    }
    setDialogInlineError("merge-step1-error", "");
    setDialogInlineError("merge-step2-error", "");

    const suggestionsEl = document.getElementById("merge-target-suggestions");
    const targetInput = document.getElementById("merge-target-name-input");
    if (suggestionsEl) {
        suggestionsEl.replaceChildren();
        Array.from(mergeSelectedTopics).forEach((topicName) => {
            const chip = document.createElement("button");
            chip.type = "button";
            chip.className = "merge-suggestion-chip";
            chip.dataset.target = topicName;
            chip.textContent = topicName;
            suggestionsEl.appendChild(chip);
        });
    }

    renderMergeStep2Preview();
    showMergeStep(2);
    if (targetInput) {
        targetInput.focus();
    }
}

function goToMergeStep3() {
    const targetName = document.getElementById("merge-target-name-input")?.value?.trim() || "";
    const selected = Array.from(mergeSelectedTopics);
    if (selected.length < 2) {
        showMergeStep(1);
        return;
    }
    if (!targetName) {
        setDialogInlineError("merge-step2-error", "Enter a final topic label before continuing.");
        return;
    }

    setDialogInlineError("merge-step2-error", "");
    setDialogInlineError("merge-step3-error", "");

    const summaryEl = document.getElementById("merge-confirm-summary");
    if (summaryEl) {
        summaryEl.textContent = `Confirm merging [${selected.join(", ")}] into "${targetName}".`;
    }
    showMergeStep(3);
}

async function confirmApplyTopicMerge() {
    const selected = Array.from(mergeSelectedTopics);
    const targetName = document.getElementById("merge-target-name-input")?.value?.trim() || "";
    const applyBtn = document.getElementById("merge-apply-confirm-btn");

    if (selected.length < 2 || !targetName) {
        setDialogInlineError("merge-step3-error", "Missing selected topics or target label.");
        return;
    }

    setDialogInlineError("merge-step3-error", "");
    if (applyBtn) {
        applyBtn.disabled = true;
        applyBtn.textContent = "Merging...";
    }

    try {
        await sendTopicOrganisationRequest(TOPIC_MERGE_ENDPOINT, "POST", {
            source_topics: selected,
            target_topic: targetName,
        });
        const initialSearchEl = document.getElementById("merge-initial-search-input");
        if (initialSearchEl) {
            initialSearchEl.value = "";
        }
        closeMergeTopicsDialog();
    } catch (error) {
        setDialogInlineError(
            "merge-step3-error",
            error.message || "Unable to merge selected topics."
        );
    } finally {
        if (applyBtn) {
            applyBtn.disabled = false;
            applyBtn.textContent = "Confirm Merge";
        }
    }
}

async function handleRestoreTopics() {
    await sendTopicOrganisationRequest(TOPIC_MAPPINGS_ENDPOINT, "DELETE", null);
}

function initializeAnalyticsAndHistory() {
    const refreshBtn = document.getElementById("refresh-analytics-btn");
    const resetHistoryBtn = document.getElementById("reset-history-btn");
    const resetCancelStep1Btn = document.getElementById("reset-cancel-step1-btn");
    const resetContinueBtn = document.getElementById("reset-continue-btn");
    const resetBackBtn = document.getElementById("reset-back-btn");
    const resetCancelStep2Btn = document.getElementById("reset-cancel-step2-btn");
    const resetConfirmBtn = document.getElementById("reset-confirm-btn");
    const restoreTopicsBtn = document.getElementById("restore-topics-btn");
    const topicsListEl = document.getElementById("analytics-topics-list");

    const renameCancelBtn = document.getElementById("rename-topic-cancel-btn");
    const renameConfirmBtn = document.getElementById("rename-topic-confirm-btn");
    const deleteCancelBtn = document.getElementById("delete-topic-cancel-btn");
    const deleteConfirmBtn = document.getElementById("delete-topic-confirm-btn");

    const openMergeBtn = document.getElementById("open-merge-selector-btn");
    const mergeDialog = document.getElementById("merge-topics-dialog");
    const mergeInitialInput = document.getElementById("merge-initial-search-input");
    const mergeSearchInput = document.getElementById("merge-selector-search-input");
    const mergeSearchResults = document.getElementById("merge-search-results");
    const mergeSelectedList = document.getElementById("merge-selected-list");
    const mergeCancelStep1Btn = document.getElementById("merge-cancel-step1-btn");
    const mergeContinueBtn = document.getElementById("merge-continue-btn");
    const mergeTargetInput = document.getElementById("merge-target-name-input");
    const mergeSuggestionsEl = document.getElementById("merge-target-suggestions");
    const mergeBackStep2Btn = document.getElementById("merge-back-step2-btn");
    const mergeCancelStep2Btn = document.getElementById("merge-cancel-step2-btn");
    const mergeReviewConfirmBtn = document.getElementById("merge-review-confirm-btn");
    const mergeBackStep3Btn = document.getElementById("merge-back-step3-btn");
    const mergeCancelStep3Btn = document.getElementById("merge-cancel-step3-btn");
    const mergeApplyConfirmBtn = document.getElementById("merge-apply-confirm-btn");

    const historyContainer = document.getElementById("exam-history-container");
    const prevBtn = document.getElementById("history-prev-btn");
    const nextBtn = document.getElementById("history-next-btn");

    if (refreshBtn) {
        refreshBtn.addEventListener("click", loadAnalyticsAndHistory);
    }
    if (resetHistoryBtn) {
        resetHistoryBtn.addEventListener("click", openResetHistoryDialog);
    }
    if (resetCancelStep1Btn) {
        resetCancelStep1Btn.addEventListener("click", closeResetHistoryDialog);
    }
    if (resetContinueBtn) {
        resetContinueBtn.addEventListener("click", showResetHistoryStep2);
    }
    if (resetBackBtn) {
        resetBackBtn.addEventListener("click", showResetHistoryStep1);
    }
    if (resetCancelStep2Btn) {
        resetCancelStep2Btn.addEventListener("click", closeResetHistoryDialog);
    }
    if (resetConfirmBtn) {
        resetConfirmBtn.addEventListener("click", executeResetExamHistory);
    }
    if (restoreTopicsBtn) {
        restoreTopicsBtn.addEventListener("click", handleRestoreTopics);
    }
    if (topicsListEl) {
        topicsListEl.addEventListener("click", (event) => {
            const target = event.target instanceof Element ? event.target : null;
            if (!target) {
                return;
            }
            const renameBtn = target.closest(".topic-rename-btn");
            if (renameBtn) {
                openRenameTopicDialog(renameBtn.dataset.topic || "");
                return;
            }
            const deleteBtn = target.closest(".topic-delete-btn");
            if (deleteBtn) {
                openDeleteTopicDialog(deleteBtn.dataset.topic || "");
            }
        });
    }
    if (renameCancelBtn) {
        renameCancelBtn.addEventListener("click", closeRenameTopicDialog);
    }
    if (renameConfirmBtn) {
        renameConfirmBtn.addEventListener("click", confirmRenameTopic);
    }
    if (deleteCancelBtn) {
        deleteCancelBtn.addEventListener("click", closeDeleteTopicDialog);
    }
    if (deleteConfirmBtn) {
        deleteConfirmBtn.addEventListener("click", confirmDeleteTopic);
    }
    if (openMergeBtn) {
        openMergeBtn.addEventListener("click", openMergeTopicsDialog);
    }
    if (mergeInitialInput) {
        mergeInitialInput.addEventListener("keydown", (event) => {
            if (event.key === "Enter") {
                event.preventDefault();
                openMergeTopicsDialog();
            }
        });
    }
    if (mergeSearchInput) {
        mergeSearchInput.addEventListener("input", () => {
            if (mergeSearchTimer !== null) {
                clearTimeout(mergeSearchTimer);
            }
            const queryVal = mergeSearchInput.value;
            mergeSearchTimer = setTimeout(() => {
                performMergeTopicSearch(queryVal);
            }, 150);
        });
    }
    if (mergeSearchResults) {
        mergeSearchResults.addEventListener("change", (event) => {
            const target = event.target;
            if (!(target instanceof HTMLInputElement) || !target.classList.contains("merge-search-checkbox")) {
                return;
            }
            if (target.checked) {
                mergeSelectedTopics.add(target.value);
            } else {
                mergeSelectedTopics.delete(target.value);
            }
            renderMergeSelectedList();
        });
    }
    if (mergeSelectedList) {
        mergeSelectedList.addEventListener("click", (event) => {
            const removeBtn = event.target instanceof Element
                ? event.target.closest(".merge-remove-pill-btn")
                : null;
            if (!removeBtn) {
                return;
            }
            const topicToRemove = removeBtn.dataset.topic || "";
            mergeSelectedTopics.delete(topicToRemove);
            renderMergeSelectedList();
            if (mergeSearchResults) {
                mergeSearchResults.querySelectorAll(".merge-search-checkbox").forEach((cb) => {
                    if (cb.value === topicToRemove) {
                        cb.checked = false;
                    }
                });
            }
        });
    }
    if (mergeCancelStep1Btn) {
        mergeCancelStep1Btn.addEventListener("click", closeMergeTopicsDialog);
    }
    if (mergeContinueBtn) {
        mergeContinueBtn.addEventListener("click", goToMergeStep2);
    }
    if (mergeTargetInput) {
        mergeTargetInput.addEventListener("input", renderMergeStep2Preview);
    }
    if (mergeSuggestionsEl) {
        mergeSuggestionsEl.addEventListener("click", (event) => {
            const chip = event.target instanceof Element
                ? event.target.closest(".merge-suggestion-chip")
                : null;
            if (!chip || !mergeTargetInput) {
                return;
            }
            mergeTargetInput.value = chip.dataset.target || "";
            renderMergeStep2Preview();
        });
    }
    if (mergeBackStep2Btn) {
        mergeBackStep2Btn.addEventListener("click", () => showMergeStep(1));
    }
    if (mergeCancelStep2Btn) {
        mergeCancelStep2Btn.addEventListener("click", closeMergeTopicsDialog);
    }
    if (mergeReviewConfirmBtn) {
        mergeReviewConfirmBtn.addEventListener("click", goToMergeStep3);
    }
    if (mergeBackStep3Btn) {
        mergeBackStep3Btn.addEventListener("click", () => showMergeStep(2));
    }
    if (mergeCancelStep3Btn) {
        mergeCancelStep3Btn.addEventListener("click", closeMergeTopicsDialog);
    }
    if (mergeApplyConfirmBtn) {
        mergeApplyConfirmBtn.addEventListener("click", confirmApplyTopicMerge);
    }
    if (mergeDialog) {
        mergeDialog.addEventListener("cancel", () => {
            closeMergeTopicsDialog();
        });
    }
    if (prevBtn) {
        prevBtn.addEventListener("click", () => {
            historyOffset = Math.max(0, historyOffset - HISTORY_PAGE_SIZE);
            loadAnalyticsAndHistory();
        });
    }
    if (nextBtn) {
        nextBtn.addEventListener("click", () => {
            historyOffset += HISTORY_PAGE_SIZE;
            loadAnalyticsAndHistory();
        });
    }
    if (historyContainer) {
        historyContainer.addEventListener("click", (event) => {
            const btn = event.target instanceof Element
                ? event.target.closest(".history-view-btn")
                : null;
            if (!btn) {
                return;
            }
            openHistoricalExamResult(btn.dataset.examId);
        });
    }
}

/**
 * Update the status banner for the Stage 4 examination workspace.
 */
function setExamStatus(type, message) {
    const statusEl = document.getElementById("exam-status");
    if (!statusEl) {
        return;
    }
    statusEl.className = `upload-status is-${type}`;
    statusEl.textContent = message;
    statusEl.hidden = false;
}

function clearExamStatus() {
    const statusEl = document.getElementById("exam-status");
    if (statusEl) {
        statusEl.hidden = true;
        statusEl.textContent = "";
    }
}

function updateExamTypeBadges(isDemo, mode) {
    const isAi = isDemo === false || mode === "ai";
    const label = isAi ? "AI-GENERATED EXAM" : "DEMO EXAM";
    const badgeClass = isAi ? "badge badge-ai" : "badge badge-demo";

    const activeBadge = document.getElementById("active-exam-type-badge");
    if (activeBadge) {
        activeBadge.className = badgeClass;
        activeBadge.textContent = label;
    }

    const submittedBadge = document.getElementById("submitted-exam-type-badge");
    if (submittedBadge) {
        submittedBadge.className = badgeClass;
        submittedBadge.textContent = label;
    }
}

function updateQuestionCountOptionsForMode(mode) {
    const countSelect = document.getElementById("exam-question-count");
    if (!countSelect) {
        return;
    }

    const options = mode === "ai" ? AI_COUNT_OPTIONS : DEMO_COUNT_OPTIONS;
    const previousValue = countSelect.value;
    const desiredModeKey = mode === "ai" ? "ai" : "demo";

    if (countSelect.dataset.mode === desiredModeKey) {
        return;
    }

    countSelect.dataset.mode = desiredModeKey;
    countSelect.replaceChildren();

    options.forEach((opt) => {
        const optionEl = document.createElement("option");
        optionEl.value = opt.value;
        optionEl.textContent = opt.label;
        countSelect.appendChild(optionEl);
    });

    const stillAvailable = options.some((opt) => opt.value === previousValue);
    countSelect.value = stillAvailable ? previousValue : "10";
}

function syncExamModeUi() {
    const demoRadio = document.getElementById("exam-mode-demo");
    const aiRadio = document.getElementById("exam-mode-ai");
    const demoCard = document.getElementById("mode-card-demo");
    const aiCard = document.getElementById("mode-card-ai");
    const aiNoteEl = document.getElementById("ai-mode-status-note");
    const aiContextEl = document.getElementById("ai-upload-context");
    const aiContextTextEl = document.getElementById("ai-upload-context-text");
    const difficultyGroup = document.getElementById("ai-difficulty-group");
    const setupGrid = document.getElementById("exam-setup-grid");
    const headerBadge = document.getElementById("exam-mode-badge");
    const modeNotice = document.getElementById("exam-mode-notice");

    if (isUploadExpired()) {
        resetUploadStateFields();
        if (selectedExamMode === "ai") {
            setExamStatus(
                "error",
                "Your uploaded study material session has expired. Please upload your document again to use AI Mode."
            );
        }
    }

    const hasValidUpload = Boolean(uploadState.uploadId);

    if (aiRadio) {
        aiRadio.disabled = examState.isLoading || !hasValidUpload;
    }
    if (demoRadio) {
        demoRadio.disabled = examState.isLoading;
    }

    if (aiCard) {
        aiCard.classList.toggle("is-disabled", !hasValidUpload);
        aiCard.classList.toggle("is-ready", hasValidUpload);
        aiCard.classList.toggle("is-selected", selectedExamMode === "ai");
        aiCard.classList.add("is-ai-card");
    }
    if (demoCard) {
        demoCard.classList.toggle("is-selected", selectedExamMode === "demo");
    }

    if (demoRadio && aiRadio) {
        demoRadio.checked = selectedExamMode === "demo";
        aiRadio.checked = selectedExamMode === "ai";
    }

    const activeFormatLabel = uploadState.fileType
        ? getFormatConfigByType(uploadState.fileType).label
        : "Document";
    const activeUnitSummary = formatExtractionUnits(uploadState.fileType, uploadState.totalPages);

    if (aiNoteEl) {
        if (hasValidUpload) {
            aiNoteEl.textContent = `Ready: ${uploadState.filename} (${activeFormatLabel} · ${activeUnitSummary})`;
        } else {
            aiNoteEl.textContent = "Upload a PDF, DOCX, PPTX, or TXT file above to enable AI Mode.";
        }
    }

    if (aiContextEl && aiContextTextEl) {
        if (hasValidUpload) {
            aiContextEl.hidden = false;
            const exceedsAiLimit = uploadState.extractedCharacterCount > AI_MAX_INPUT_CHARS;
            const limitSuffix = exceedsAiLimit
                ? ` · Exceeds ${AI_MAX_INPUT_CHARS.toLocaleString()}-char AI limit`
                : "";
            aiContextTextEl.textContent =
                `Uploaded ${activeFormatLabel}: ${uploadState.filename} · ${activeUnitSummary} · ` +
                `${uploadState.extractedCharacterCount.toLocaleString()} chars (${uploadState.wordCount.toLocaleString()} words)${limitSuffix}`;
        } else {
            aiContextEl.hidden = true;
            aiContextTextEl.textContent = "";
        }
    }

    const isAiSelected = selectedExamMode === "ai";
    updateQuestionCountOptionsForMode(selectedExamMode);

    if (difficultyGroup) {
        difficultyGroup.hidden = !isAiSelected;
    }
    if (setupGrid) {
        setupGrid.classList.toggle("is-ai-mode", isAiSelected);
    }

    if (headerBadge) {
        headerBadge.className = isAiSelected ? "badge badge-ai" : "badge badge-demo";
        headerBadge.textContent = isAiSelected ? "AI MODE" : "DEMO MODE";
    }

    if (modeNotice) {
        modeNotice.replaceChildren();
        modeNotice.className = isAiSelected ? "demo-notice is-ai-notice" : "demo-notice";
        const strong = document.createElement("strong");
        strong.textContent = isAiSelected ? "AI MODE: " : "DEMO MODE: ";
        modeNotice.appendChild(strong);

        if (isAiSelected) {
            const docDetail = hasValidUpload
                ? ` from your uploaded ${activeFormatLabel} (${uploadState.filename}, ${activeUnitSummary}).`
                : " once a supported study document is uploaded above (current upload missing or expired).";
            modeNotice.appendChild(
                document.createTextNode(
                    `Examination questions will be generated by Gemini AI strictly${docDetail}`
                )
            );
        } else {
            modeNotice.appendChild(
                document.createTextNode(
                    "Examination questions are loaded from the built-in demo question bank. They are not generated from your uploaded study material."
                )
            );
        }
    }
}

function setExamLoading(
    active,
    loadingMessage = "Loading examination questions...",
    isBackgroundJob = false
) {
    examState.isLoading = active;
    const startBtn = document.getElementById("start-exam-btn");
    const countSelect = document.getElementById("exam-question-count");
    const durationSelect = document.getElementById("exam-duration-select");
    const difficultySelect = document.getElementById("exam-difficulty-select");
    const demoRadio = document.getElementById("exam-mode-demo");
    const aiRadio = document.getElementById("exam-mode-ai");
    const progressEl = document.getElementById("exam-loading-progress");
    const progressTextEl = document.getElementById("exam-loading-text");
    const jobProgressMeta = document.getElementById("exam-job-progress-meta");
    const progressBarEl = document.getElementById("exam-job-progressbar");
    const progressFillEl = document.getElementById("exam-job-progress-fill");
    const jobDetailEl = document.getElementById("exam-job-detail");
    const cancelJobBtn = document.getElementById("cancel-job-btn");

    if (startBtn) {
        startBtn.disabled = active;
        startBtn.textContent = active
            ? (selectedExamMode === "ai" ? "Generating AI Exam..." : "Starting...")
            : "Start Examination";
    }
    if (countSelect) {
        countSelect.disabled = active;
    }
    if (durationSelect) {
        durationSelect.disabled = active;
    }
    if (difficultySelect) {
        difficultySelect.disabled = active;
    }
    if (demoRadio) {
        demoRadio.disabled = active;
    }
    if (aiRadio) {
        aiRadio.disabled = active || !uploadState.uploadId;
    }
    if (progressTextEl) {
        progressTextEl.textContent = loadingMessage;
    }
    if (jobProgressMeta) {
        jobProgressMeta.hidden = !(active && isBackgroundJob);
    }
    if (cancelJobBtn) {
        cancelJobBtn.hidden = !(active && isBackgroundJob);
        if (!active) {
            cancelJobBtn.disabled = false;
            cancelJobBtn.textContent = "Cancel Generation";
        }
    }
    if (!active) {
        if (progressBarEl) {
            progressBarEl.setAttribute("aria-valuenow", "0");
        }
        if (progressFillEl) {
            progressFillEl.style.width = "0%";
        }
        if (jobDetailEl) {
            jobDetailEl.textContent = "Preparing batches...";
        }
    }
    if (progressEl) {
        progressEl.hidden = !active;
    }
}

function updateJobProgressDisplay(job) {
    if (!job) {
        return;
    }
    const generated = Number(job.generated_questions ?? 0);
    const total = Number(job.total_questions ?? 0);
    const completedBatches = Number(job.completed_batches ?? 0);
    const totalBatches = Number(job.total_batches ?? 0);
    const rawPct = Number(job.progress_percent ?? 0);
    const pct = Math.max(0, Math.min(100, Number.isFinite(rawPct) ? rawPct : 0));

    const progressTextEl = document.getElementById("exam-loading-text");
    const progressMetaEl = document.getElementById("exam-job-progress-meta");
    const progressBarEl = document.getElementById("exam-job-progressbar");
    const progressFillEl = document.getElementById("exam-job-progress-fill");
    const jobDetailEl = document.getElementById("exam-job-detail");
    const cancelJobBtn = document.getElementById("cancel-job-btn");

    if (progressTextEl) {
        if (job.cancel_requested) {
            progressTextEl.textContent = "Cancelling AI examination generation...";
        } else if (job.status === "queued") {
            progressTextEl.textContent = "Generating your examination with Gemini AI... (Queued)";
        } else {
            progressTextEl.textContent = `Generating your examination with Gemini AI... ${generated} of ${total} questions`;
        }
    }
    if (progressMetaEl) {
        progressMetaEl.hidden = false;
    }
    if (progressBarEl) {
        progressBarEl.setAttribute("aria-valuenow", String(pct));
    }
    if (progressFillEl) {
        progressFillEl.style.width = `${pct}%`;
    }
    if (jobDetailEl) {
        const displayBatch = totalBatches > 0
            ? Math.min(totalBatches, completedBatches + (job.status === "processing" ? 1 : 0))
            : 0;
        if (job.cancel_requested) {
            jobDetailEl.textContent = `Cancellation requested (${completedBatches} of ${totalBatches} batch(es) completed)`;
        } else if (job.status === "queued") {
            jobDetailEl.textContent = `Queued (${totalBatches} sequential batch(es) scheduled)`;
        } else {
            jobDetailEl.textContent = `Batch ${displayBatch} of ${totalBatches} (${pct}%)`;
        }
    }
    if (cancelJobBtn) {
        cancelJobBtn.hidden = false;
        if (job.cancel_requested || pendingJobState.isCancelling) {
            cancelJobBtn.disabled = true;
            cancelJobBtn.textContent = "Cancelling...";
        }
    }
}

function stopJobPolling() {
    pendingJobState.pollToken += 1;
    if (pendingJobState.timerId !== null) {
        clearTimeout(pendingJobState.timerId);
        pendingJobState.timerId = null;
    }
    pendingJobState.jobId = null;
    pendingJobState.isCancelling = false;
    pendingJobState.consecutiveErrors = 0;
}

function setExamSubmittingLoading(active) {
    examState.isSubmitting = active;
    const progressEl = document.getElementById("exam-loading-progress");
    const progressTextEl = document.getElementById("exam-loading-text");

    if (progressTextEl) {
        progressTextEl.textContent = active
            ? "Submitting and grading examination..."
            : "Loading examination questions...";
    }
    if (progressEl) {
        progressEl.hidden = !active;
    }
    updateProgressIndicators();
    updatePaletteStates();
}

/**
 * Format seconds as MM:SS without allowing negative values.
 */
function formatTimer(totalSeconds) {
    const clamped = Math.max(0, Math.floor(totalSeconds));
    const minutes = String(Math.floor(clamped / 60)).padStart(2, "0");
    const seconds = String(clamped % 60).padStart(2, "0");
    return `${minutes}:${seconds}`;
}

function stopExamTimer() {
    if (examState.timerId !== null) {
        clearInterval(examState.timerId);
        examState.timerId = null;
    }
}

function renderExamTimer() {
    const timerDisplay = document.getElementById("exam-timer-display");
    const timerBox = document.getElementById("exam-timer-box");

    if (timerDisplay) {
        timerDisplay.textContent = formatTimer(examState.remainingSeconds);
    }
    if (timerBox) {
        timerBox.classList.toggle("is-warning", examState.remainingSeconds <= 60);
    }
}

function startExamTimer(durationMinutes, expiresAtIso) {
    stopExamTimer();

    let initialSeconds = Math.round((Math.max(1, Number(durationMinutes) || 10)) * 60);
    if (expiresAtIso) {
        const msUntilExpiry = Date.parse(expiresAtIso) - Date.now();
        if (Number.isFinite(msUntilExpiry) && msUntilExpiry > 0) {
            initialSeconds = Math.min(initialSeconds, Math.max(1, Math.floor(msUntilExpiry / 1000)));
        }
    }

    examState.remainingSeconds = initialSeconds;
    renderExamTimer();

    examState.timerId = setInterval(() => {
        if (!examState.isActive || examState.isSubmitted || examState.isSubmitting) {
            stopExamTimer();
            return;
        }

        examState.remainingSeconds = Math.max(0, examState.remainingSeconds - 1);
        renderExamTimer();

        if (examState.remainingSeconds <= 0) {
            stopExamTimer();
            submitExamination("timeout");
        }
    }, 1000);
}

function countAnsweredQuestions() {
    return examState.questions.reduce((count, question, idx) => {
        const qId = String(question.id ?? `exam-q-${idx + 1}`);
        return examState.answers.has(qId) ? count + 1 : count;
    }, 0);
}

function updateProgressIndicators() {
    const total = examState.questions.length;
    const currentNumber = total > 0 ? examState.currentIndex + 1 : 0;
    const answered = countAnsweredQuestions();

    const progressText = document.getElementById("exam-progress-text");
    const answeredSummary = document.getElementById("exam-answered-summary");
    const prevBtn = document.getElementById("prev-question-btn");
    const nextBtn = document.getElementById("next-question-btn");
    const submitBtn = document.getElementById("submit-exam-btn");

    const locked = !examState.isActive || examState.isSubmitted || examState.isSubmitting;

    if (progressText) {
        progressText.textContent = `Question ${currentNumber} of ${total}`;
    }
    if (answeredSummary) {
        answeredSummary.textContent = `${answered} of ${total} answered`;
    }
    if (prevBtn) {
        prevBtn.disabled = locked || examState.currentIndex <= 0;
    }
    if (nextBtn) {
        nextBtn.disabled = locked || examState.currentIndex >= total - 1;
    }
    if (submitBtn) {
        submitBtn.disabled = locked;
    }
}

function renderQuestionPalette() {
    const paletteEl = document.getElementById("question-palette");
    if (!paletteEl) {
        return;
    }

    paletteEl.replaceChildren();

    examState.questions.forEach((question, index) => {
        const qId = String(question.id ?? `exam-q-${index + 1}`);
        const isCurrent = index === examState.currentIndex;
        const isAnswered = examState.answers.has(qId);

        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "palette-btn";
        if (isAnswered) {
            btn.classList.add("is-answered");
        }
        if (isCurrent) {
            btn.classList.add("is-current");
        }
        btn.dataset.index = String(index);
        btn.disabled = !examState.isActive || examState.isSubmitted || examState.isSubmitting;
        btn.textContent = String(index + 1);
        btn.setAttribute(
            "aria-label",
            `Question ${index + 1}${isCurrent ? ", current" : ""}${isAnswered ? ", answered" : ", unanswered"}`
        );
        if (isCurrent) {
            btn.setAttribute("aria-current", "step");
        }

        paletteEl.appendChild(btn);
    });
}

function updatePaletteStates() {
    const paletteEl = document.getElementById("question-palette");
    if (!paletteEl) {
        return;
    }

    const buttons = paletteEl.querySelectorAll(".palette-btn");
    buttons.forEach((btn) => {
        const index = Number(btn.dataset.index);
        const question = examState.questions[index];
        if (!question) {
            return;
        }
        const qId = String(question.id ?? `exam-q-${index + 1}`);
        const isCurrent = index === examState.currentIndex;
        const isAnswered = examState.answers.has(qId);

        btn.classList.toggle("is-current", isCurrent);
        btn.classList.toggle("is-answered", isAnswered);
        btn.disabled = !examState.isActive || examState.isSubmitted || examState.isSubmitting;

        if (isCurrent) {
            btn.setAttribute("aria-current", "step");
        } else {
            btn.removeAttribute("aria-current");
        }
        btn.setAttribute(
            "aria-label",
            `Question ${index + 1}${isCurrent ? ", current" : ""}${isAnswered ? ", answered" : ", unanswered"}`
        );
    });
}

/**
 * Render the active question card and restore any saved selection for that question.
 */
function renderCurrentQuestion() {
    const stageEl = document.getElementById("exam-question-stage");
    if (!stageEl) {
        return;
    }

    stageEl.replaceChildren();

    const item = examState.questions[examState.currentIndex];
    if (!item) {
        return;
    }

    const questionNumber = examState.currentIndex + 1;
    const totalQuestions = examState.questions.length;
    const questionId = String(item.id ?? `exam-q-${questionNumber}`);
    const radioGroupName = `exam-choice-${questionId}`;
    const savedAnswer = examState.answers.get(questionId);
    const optionLetters = ["A", "B", "C", "D"];

    const card = document.createElement("article");
    card.className = "question-item";
    card.dataset.questionId = questionId;

    const header = document.createElement("div");
    header.className = "question-item-header";

    const numberSpan = document.createElement("span");
    numberSpan.className = "question-number";
    numberSpan.textContent = `Question ${questionNumber} of ${totalQuestions} · ${questionId}`;

    const metaDiv = document.createElement("div");
    metaDiv.className = "question-meta";

    const topicBadge = document.createElement("span");
    topicBadge.className = "badge badge-neutral";
    topicBadge.textContent = item.topic ?? "General";

    const difficulty = (item.difficulty ?? "medium").toLowerCase();
    const difficultyBadge = document.createElement("span");
    difficultyBadge.className = `badge difficulty-${difficulty}`;
    difficultyBadge.textContent = difficulty.charAt(0).toUpperCase() + difficulty.slice(1);

    metaDiv.append(topicBadge, difficultyBadge);
    header.append(numberSpan, metaDiv);

    const promptEl = document.createElement("p");
    promptEl.className = "question-prompt";
    promptEl.textContent = item.question ?? "";

    const fieldset = document.createElement("fieldset");
    fieldset.className = "question-options-group";

    const legend = document.createElement("legend");
    legend.className = "sr-only";
    legend.textContent = `Options for Question ${questionNumber}`;
    fieldset.appendChild(legend);

    const optionsList = document.createElement("ul");
    optionsList.className = "options-list";

    const options = Array.isArray(item.options) ? item.options : [];
    options.forEach((optionText, optIndex) => {
        const optionValue = String(optionText);
        const isSelected = savedAnswer !== undefined && savedAnswer === optionValue;

        const optionWrapper = document.createElement("li");
        optionWrapper.className = "option-item-wrapper";

        const optionLabel = document.createElement("label");
        optionLabel.className = "option-item";
        if (isSelected) {
            optionLabel.classList.add("is-selected");
        }

        const radioInput = document.createElement("input");
        radioInput.type = "radio";
        radioInput.className = "option-radio";
        radioInput.name = radioGroupName;
        radioInput.value = optionValue;
        radioInput.dataset.questionId = questionId;
        radioInput.checked = isSelected;
        radioInput.disabled = examState.isSubmitted || !examState.isActive || examState.isSubmitting;

        const letterSpan = document.createElement("span");
        letterSpan.className = "option-letter";
        letterSpan.textContent = `${optionLetters[optIndex] ?? optIndex + 1}.`;

        const textSpan = document.createElement("span");
        textSpan.className = "option-text";
        textSpan.textContent = optionValue;

        optionLabel.append(radioInput, letterSpan, textSpan);
        optionWrapper.appendChild(optionLabel);
        optionsList.appendChild(optionWrapper);
    });

    fieldset.appendChild(optionsList);
    card.append(header, promptEl, fieldset);
    stageEl.appendChild(card);

    updateProgressIndicators();
    updatePaletteStates();
}

/**
 * Handle delegated radio selection changes in the active question view.
 */
function handleExamOptionChange(event) {
    if (!examState.isActive || examState.isSubmitted || examState.isSubmitting) {
        return;
    }

    const target = event.target;
    if (
        !(target instanceof HTMLInputElement) ||
        target.type !== "radio" ||
        !target.classList.contains("option-radio")
    ) {
        return;
    }

    const questionId = target.dataset.questionId;
    if (!questionId) {
        return;
    }

    examState.answers.set(questionId, target.value);

    const optionsList = target.closest(".options-list");
    if (optionsList) {
        optionsList.querySelectorAll(".option-item").forEach((label) => {
            label.classList.remove("is-selected");
        });
    }

    const selectedLabel = target.closest(".option-item");
    if (selectedLabel) {
        selectedLabel.classList.add("is-selected");
    }

    updateProgressIndicators();
    updatePaletteStates();
    saveActiveExamToStorage();
}

function goToQuestion(targetIndex) {
    if (!examState.isActive || examState.isSubmitted || examState.isSubmitting) {
        return;
    }
    if (targetIndex < 0 || targetIndex >= examState.questions.length) {
        return;
    }
    examState.currentIndex = targetIndex;
    renderCurrentQuestion();
    saveActiveExamToStorage();
}

function openSubmitConfirmation() {
    if (!examState.isActive || examState.isSubmitted) {
        return;
    }

    const dialog = document.getElementById("submit-confirm-dialog");
    const total = examState.questions.length;
    const answered = countAnsweredQuestions();
    const unanswered = total - answered;

    document.getElementById("confirm-total-count").textContent = String(total);
    document.getElementById("confirm-answered-count").textContent = String(answered);
    document.getElementById("confirm-unanswered-count").textContent = String(unanswered);

    const warningEl = document.getElementById("confirm-unanswered-warning");
    if (warningEl) {
        if (unanswered > 0) {
            warningEl.textContent = `You still have ${unanswered} unanswered question(s).`;
            warningEl.hidden = false;
        } else {
            warningEl.hidden = true;
            warningEl.textContent = "";
        }
    }

    if (dialog) {
        if (typeof dialog.showModal === "function") {
            if (!dialog.open) {
                dialog.showModal();
            }
        } else {
            dialog.setAttribute("open", "");
        }
    }
}

function closeSubmitConfirmation() {
    const dialog = document.getElementById("submit-confirm-dialog");
    if (dialog) {
        if (typeof dialog.close === "function" && dialog.open) {
            dialog.close();
        } else {
            dialog.removeAttribute("open");
        }
    }
}

/**
 * Render the backend grading summary, topic-wise breakdown, and question review.
 */
function renderExamResults(result) {
    const summary = result.summary ?? {};
    const isTimeout = result.submission_reason === "timeout";

    updateExamTypeBadges(result.is_demo, result.mode);

    const modeBadge = document.getElementById("submitted-mode-badge");
    if (modeBadge) {
        modeBadge.className = isTimeout ? "badge badge-warning" : "badge badge-success";
        modeBadge.textContent = isTimeout ? "Auto-Submitted (Timeout)" : "Graded";
    }

    document.getElementById("submitted-title").textContent = isTimeout
        ? "Time Expired — Examination Results"
        : "Examination Results";
    document.getElementById("submitted-subtitle").textContent = isTimeout
        ? "Your examination reached 00:00 and was automatically submitted and graded on the server."
        : "Evaluated securely on the backend. Review your score, topic breakdown, and explanations below.";

    document.getElementById("result-total-questions").textContent = String(
        summary.total_questions ?? 0
    );
    document.getElementById("result-correct-answers").textContent = String(
        summary.correct_answers ?? 0
    );
    document.getElementById("result-incorrect-answers").textContent = String(
        summary.incorrect_answers ?? 0
    );
    document.getElementById("result-unanswered-questions").textContent = String(
        summary.unanswered_questions ?? 0
    );
    document.getElementById("result-marks-obtained").textContent =
        `${summary.marks_obtained ?? 0} / ${summary.total_marks ?? 0}`;
    document.getElementById("result-percentage").textContent = `${summary.percentage ?? 0}%`;
    document.getElementById("result-accuracy").textContent = `${summary.accuracy ?? 0}%`;

    // Topic-wise analysis
    const topicListEl = document.getElementById("topic-analysis-list");
    if (topicListEl) {
        topicListEl.replaceChildren();
        const topics = Array.isArray(result.topic_analysis) ? result.topic_analysis : [];

        topics.forEach((topicItem) => {
            const card = document.createElement("article");
            card.className = "topic-card";

            const topRow = document.createElement("div");
            topRow.className = "topic-card-top";

            const nameSpan = document.createElement("span");
            nameSpan.className = "topic-name";
            nameSpan.textContent = topicItem.topic ?? "General";

            const accSpan = document.createElement("span");
            accSpan.className = "topic-accuracy";
            accSpan.textContent = `${topicItem.accuracy ?? 0}%`;

            topRow.append(nameSpan, accSpan);

            const countsEl = document.createElement("div");
            countsEl.className = "topic-counts";
            countsEl.textContent = `${topicItem.correct_answers ?? 0} of ${topicItem.total_questions ?? 0} correct`;

            const barTrack = document.createElement("div");
            barTrack.className = "topic-bar-track";
            const barFill = document.createElement("div");
            barFill.className = "topic-bar-fill";
            const clampedPct = Math.max(0, Math.min(100, Number(topicItem.accuracy ?? 0)));
            barFill.style.width = `${clampedPct}%`;
            barTrack.appendChild(barFill);

            card.append(topRow, countsEl, barTrack);
            topicListEl.appendChild(card);
        });
    }

    // Question-wise review
    const reviewListEl = document.getElementById("question-review-list");
    if (reviewListEl) {
        reviewListEl.replaceChildren();
        const reviews = Array.isArray(result.question_review) ? result.question_review : [];

        reviews.forEach((item) => {
            const status = item.status ?? "unanswered";
            const card = document.createElement("article");
            card.className = `review-card is-${status}`;

            const header = document.createElement("div");
            header.className = "question-item-header";

            const numberSpan = document.createElement("span");
            numberSpan.className = "question-number";
            numberSpan.textContent = `Question ${item.question_number ?? ""} · ${item.id ?? ""}`;

            const metaDiv = document.createElement("div");
            metaDiv.className = "question-meta";

            const topicBadge = document.createElement("span");
            topicBadge.className = "badge badge-neutral";
            topicBadge.textContent = item.topic ?? "General";

            const difficulty = (item.difficulty ?? "medium").toLowerCase();
            const difficultyBadge = document.createElement("span");
            difficultyBadge.className = `badge difficulty-${difficulty}`;
            difficultyBadge.textContent = difficulty.charAt(0).toUpperCase() + difficulty.slice(1);

            const statusBadge = document.createElement("span");
            if (status === "correct") {
                statusBadge.className = "badge badge-success";
                statusBadge.textContent = "Correct";
            } else if (status === "incorrect") {
                statusBadge.className = "badge badge-error";
                statusBadge.textContent = "Incorrect";
            } else {
                statusBadge.className = "badge badge-warning";
                statusBadge.textContent = "Unanswered";
            }

            metaDiv.append(topicBadge, difficultyBadge, statusBadge);
            header.append(numberSpan, metaDiv);

            const promptEl = document.createElement("p");
            promptEl.className = "question-prompt";
            promptEl.textContent = item.question ?? "";

            const answersGrid = document.createElement("div");
            answersGrid.className = "review-answers-grid";

            const userBox = document.createElement("div");
            userBox.className = "review-answer-box";
            const userLabel = document.createElement("span");
            userLabel.className = "review-answer-label";
            userLabel.textContent = "Your Answer";
            const userValue = document.createElement("span");
            userValue.className = "review-answer-value";
            if (item.selected_answer) {
                userValue.textContent = item.selected_answer;
            } else {
                userValue.classList.add("is-unanswered-text");
                userValue.textContent = "Not answered";
            }
            userBox.append(userLabel, userValue);

            const correctBox = document.createElement("div");
            correctBox.className = "review-answer-box";
            const correctLabel = document.createElement("span");
            correctLabel.className = "review-answer-label";
            correctLabel.textContent = "Correct Answer";
            const correctValue = document.createElement("span");
            correctValue.className = "review-answer-value";
            correctValue.textContent = item.correct_answer ?? "";
            correctBox.append(correctLabel, correctValue);

            answersGrid.append(userBox, correctBox);

            const explanationEl = document.createElement("p");
            explanationEl.className = "review-explanation";
            const expStrong = document.createElement("strong");
            expStrong.textContent = "Explanation: ";
            explanationEl.append(expStrong, document.createTextNode(item.explanation ?? ""));

            card.append(header, promptEl, answersGrid, explanationEl);
            reviewListEl.appendChild(card);
        });
    }
}

/**
 * Submit answers to POST /api/exams/submit, lock UI, and render graded results.
 */
async function submitExamination(reason = "manual") {
    if (!examState.isActive || examState.isSubmitted || examState.isSubmitting) {
        return;
    }

    stopExamTimer();
    closeSubmitConfirmation();
    clearExamStatus();

    const stageEl = document.getElementById("exam-question-stage");
    if (stageEl) {
        stageEl.querySelectorAll("input").forEach((input) => {
            input.disabled = true;
        });
    }
    setExamSubmittingLoading(true);

    try {
        let response;
        try {
            response = await fetch(EXAM_SUBMIT_ENDPOINT, {
                method: "POST",
                headers: {
                    "Content-Type": "application/json",
                    Accept: "application/json",
                },
                body: JSON.stringify({
                    exam_id: examState.examId,
                    answers: Object.fromEntries(examState.answers),
                    submission_reason: reason,
                }),
            });
        } catch {
            throw new Error("Network error while submitting your examination. Please try again.");
        }

        let payload = null;
        try {
            payload = await response.json();
        } catch {
            payload = null;
        }

        if (!response.ok) {
            const errorMessage =
                payload?.detail ||
                payload?.message ||
                `Failed to submit examination (HTTP ${response.status}).`;
            throw new Error(errorMessage);
        }

        examState.isSubmitted = true;
        examState.isActive = false;
        examState.submissionReason = payload.submission_reason ?? reason;
        clearActiveExamFromStorage();

        const activePanel = document.getElementById("exam-active-panel");
        const submittedPanel = document.getElementById("exam-submitted-panel");
        if (activePanel) {
            activePanel.hidden = true;
        }

        renderExamResults(payload);
        if (submittedPanel) {
            submittedPanel.hidden = false;
        }

        historyOffset = 0;
        loadAnalyticsAndHistory();

        const isTimeout = examState.submissionReason === "timeout";
        setExamStatus(
            isTimeout ? "warning" : "success",
            isTimeout
                ? "Time expired. Examination submitted and graded."
                : "Examination submitted and graded successfully."
        );
    } catch (error) {
        const message = error.message || "An error occurred while submitting the examination.";
        setExamStatus("error", message);

        // If not expired/submitted, re-enable radio inputs so user can retry submission.
        if (stageEl && !examState.isSubmitted) {
            stageEl.querySelectorAll("input").forEach((input) => {
                input.disabled = false;
            });
        }
    } finally {
        setExamSubmittingLoading(false);
    }
}

function resetToExamSetup() {
    stopExamTimer();
    closeSubmitConfirmation();
    clearActiveExamFromStorage();

    examState.examId = null;
    examState.expiresAt = null;
    examState.mode = selectedExamMode;
    examState.isDemo = selectedExamMode !== "ai";
    examState.questions = [];
    examState.answers.clear();
    examState.currentIndex = 0;
    examState.remainingSeconds = 0;
    examState.isSubmitting = false;
    examState.isActive = false;
    examState.isSubmitted = false;
    examState.submissionReason = null;

    const setupPanel = document.getElementById("exam-setup-panel");
    const activePanel = document.getElementById("exam-active-panel");
    const submittedPanel = document.getElementById("exam-submitted-panel");
    const stageEl = document.getElementById("exam-question-stage");
    const paletteEl = document.getElementById("question-palette");
    const topicListEl = document.getElementById("topic-analysis-list");
    const reviewListEl = document.getElementById("question-review-list");

    if (stageEl) {
        stageEl.replaceChildren();
    }
    if (paletteEl) {
        paletteEl.replaceChildren();
    }
    if (topicListEl) {
        topicListEl.replaceChildren();
    }
    if (reviewListEl) {
        reviewListEl.replaceChildren();
    }
    if (activePanel) {
        activePanel.hidden = true;
    }
    if (submittedPanel) {
        submittedPanel.hidden = true;
    }
    if (setupPanel) {
        setupPanel.hidden = false;
    }
    pendingAiRequest = { requestId: null, signature: null };
    syncExamModeUi();
    clearExamStatus();
}

function createUniqueRequestId() {
    if (window.crypto && typeof window.crypto.randomUUID === "function") {
        return `req-${window.crypto.randomUUID()}`;
    }
    return `req-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
}

function getOrCreateAiRequestId(signature) {
    if (pendingAiRequest.requestId && pendingAiRequest.signature === signature) {
        return pendingAiRequest.requestId;
    }
    const newId = createUniqueRequestId();
    pendingAiRequest = { requestId: newId, signature };
    return newId;
}

function formatExamStartError(statusCode, rawDetail, mode) {
    const detail = (rawDetail || "").trim();
    const lower = detail.toLowerCase();

    if (mode === "ai") {
        if (statusCode === 410 || lower.includes("expired")) {
            clearUploadState();
            return "Your uploaded study material session has expired. Please upload your document again before starting an AI examination.";
        }
        if (
            statusCode === 404
            || (statusCode === 400 && (lower.includes("upload_id") || lower.includes("not found")))
        ) {
            clearUploadState();
            return detail
                ? `${detail} Please upload your document again.`
                : "Your uploaded study material could not be found. Please upload your document again.";
        }
        if (statusCode === 429 || lower.includes("quota") || lower.includes("rate limit")) {
            return "Gemini API quota or rate limit exceeded. Please wait a moment and try again.";
        }
        if (
            (statusCode === 504 && !lower.includes("network error while connecting"))
            || lower.includes("timed out")
            || lower.includes("timeout")
        ) {
            return "Gemini AI request timed out while generating your examination. Please try again.";
        }
        if (statusCode === 504) {
            return detail || "Network error while connecting to the Gemini API. Please try again.";
        }
        if (
            statusCode === 502
            && (lower.includes("malformed") || lower.includes("invalid") || lower.includes("expected"))
        ) {
            return detail || "Gemini returned invalid or incomplete questions. Please try again.";
        }
    }

    if (statusCode >= 500) {
        return detail || `Server error while starting the examination (HTTP ${statusCode}).`;
    }
    return detail || `Failed to start examination (HTTP ${statusCode}).`;
}

function activateExamFromPayload(payload, requestedMode, durationMinutes) {
    const questions = Array.isArray(payload?.questions) ? payload.questions : [];
    if (questions.length === 0 || !payload?.exam_id) {
        throw new Error("Invalid examination session returned by the server.");
    }

    if (requestedMode === "ai" && payload.is_demo) {
        throw new Error(
            "Unexpected Demo Mode response received for an AI examination request."
        );
    }

    pendingAiRequest = { requestId: null, signature: null };
    clearPendingJobFromStorage();

    examState.examId = payload.exam_id;
    examState.expiresAt = payload.expires_at ?? null;
    examState.mode = payload.mode ?? requestedMode;
    examState.isDemo = payload.is_demo ?? (requestedMode !== "ai");
    examState.questions = questions;
    examState.answers.clear();
    examState.currentIndex = 0;
    examState.isSubmitting = false;
    examState.isActive = true;
    examState.isSubmitted = false;
    examState.submissionReason = null;

    const setupPanel = document.getElementById("exam-setup-panel");
    const activePanel = document.getElementById("exam-active-panel");
    const submittedPanel = document.getElementById("exam-submitted-panel");

    if (setupPanel) {
        setupPanel.hidden = true;
    }
    if (submittedPanel) {
        submittedPanel.hidden = true;
    }
    if (activePanel) {
        activePanel.hidden = false;
    }

    updateExamTypeBadges(examState.isDemo, examState.mode);

    if (payload.truncated) {
        setExamStatus("warning", `${payload.notice} ${payload.message}`);
    } else {
        clearExamStatus();
    }

    renderQuestionPalette();
    renderCurrentQuestion();
    saveActiveExamToStorage();
    const resolvedDuration = Number(payload.duration_minutes ?? durationMinutes ?? 10);
    startExamTimer(resolvedDuration, payload.expires_at);
}

async function attachCompletedJobExam(examId, durationMinutes) {
    const response = await fetch(
        `/api/exams/${encodeURIComponent(examId)}/recover`,
        { headers: { Accept: "application/json" } }
    );
    let payload = null;
    try {
        payload = await response.json();
    } catch {
        payload = null;
    }
    if (!response.ok || !payload) {
        const detail = payload?.detail || payload?.message || "Failed to load generated examination.";
        throw new Error(detail);
    }
    activateExamFromPayload(payload, "ai", durationMinutes);
}

async function handleCancelExaminationJob() {
    const jobId = pendingJobState.jobId;
    if (!jobId || pendingJobState.isCancelling) {
        return;
    }

    pendingJobState.isCancelling = true;
    const cancelBtn = document.getElementById("cancel-job-btn");
    const progressTextEl = document.getElementById("exam-loading-text");
    if (cancelBtn) {
        cancelBtn.disabled = true;
        cancelBtn.textContent = "Cancelling...";
    }
    if (progressTextEl) {
        progressTextEl.textContent = "Cancelling AI examination generation...";
    }

    try {
        const response = await fetch(
            `${EXAM_JOBS_ENDPOINT}/${encodeURIComponent(jobId)}/cancel`,
            {
                method: "POST",
                headers: { Accept: "application/json" },
            }
        );
        let payload = null;
        try {
            payload = await response.json();
        } catch {
            payload = null;
        }
        if (response.ok && payload) {
            updateJobProgressDisplay(payload);
            if (payload.status === "cancelled") {
                stopJobPolling();
                clearPendingJobFromStorage();
                pendingAiRequest = { requestId: null, signature: null };
                setExamLoading(false);
                syncExamModeUi();
                setExamStatus("warning", "AI examination generation was cancelled.");
            }
        }
    } catch {
        // Polling loop will pick up final state or allow retry if still active.
        pendingJobState.isCancelling = false;
        if (cancelBtn) {
            cancelBtn.disabled = false;
            cancelBtn.textContent = "Cancel Generation";
        }
    }
}

function startJobPolling(jobId, durationMinutes) {
    stopJobPolling();
    const myToken = pendingJobState.pollToken;
    pendingJobState.jobId = jobId;
    pendingJobState.durationMinutes = durationMinutes;
    pendingJobState.consecutiveErrors = 0;

    async function pollOnce() {
        if (pendingJobState.pollToken !== myToken || pendingJobState.jobId !== jobId) {
            return;
        }

        try {
            const response = await fetch(
                `${EXAM_JOBS_ENDPOINT}/${encodeURIComponent(jobId)}`,
                { headers: { Accept: "application/json" } }
            );
            if (pendingJobState.pollToken !== myToken) {
                return;
            }

            let payload = null;
            try {
                payload = await response.json();
            } catch {
                payload = null;
            }

            if (!response.ok) {
                const detail = payload?.detail || payload?.message || "";
                if (response.status === 404 || response.status === 410) {
                    stopJobPolling();
                    clearPendingJobFromStorage();
                    pendingAiRequest = { requestId: null, signature: null };
                    setExamLoading(false);
                    syncExamModeUi();
                    setExamStatus(
                        "error",
                        detail || "Examination generation job is no longer available. Please start again."
                    );
                    return;
                }
                throw new Error(detail || `Status check failed (HTTP ${response.status}).`);
            }

            pendingJobState.consecutiveErrors = 0;
            updateJobProgressDisplay(payload);

            if (payload.status === "completed" && payload.exam_id) {
                stopJobPolling();
                try {
                    await attachCompletedJobExam(payload.exam_id, durationMinutes);
                } catch (attachErr) {
                    clearPendingJobFromStorage();
                    setExamStatus(
                        "error",
                        attachErr.message || "Generated examination could not be loaded."
                    );
                } finally {
                    setExamLoading(false);
                    syncExamModeUi();
                }
                return;
            }

            if (payload.status === "failed") {
                stopJobPolling();
                clearPendingJobFromStorage();
                pendingAiRequest = { requestId: null, signature: null };
                setExamLoading(false);
                syncExamModeUi();
                setExamStatus(
                    "error",
                    formatExamStartError(
                        payload.error_code || 500,
                        payload.error_message || "",
                        "ai"
                    )
                );
                return;
            }

            if (payload.status === "cancelled") {
                stopJobPolling();
                clearPendingJobFromStorage();
                pendingAiRequest = { requestId: null, signature: null };
                setExamLoading(false);
                syncExamModeUi();
                setExamStatus(
                    "warning",
                    payload.error_message || "AI examination generation was cancelled."
                );
                return;
            }
        } catch (pollErr) {
            pendingJobState.consecutiveErrors += 1;
            if (pendingJobState.consecutiveErrors >= 3) {
                stopJobPolling();
                setExamLoading(false);
                syncExamModeUi();
                setExamStatus(
                    "error",
                    pollErr.message || "Lost connection while checking AI generation progress."
                );
                return;
            }
        }

        if (pendingJobState.pollToken === myToken && pendingJobState.jobId === jobId) {
            const nextDelay = document.hidden ? JOB_POLL_HIDDEN_INTERVAL_MS : JOB_POLL_INTERVAL_MS;
            pendingJobState.timerId = window.setTimeout(pollOnce, nextDelay);
        }
    }

    pendingJobState.timerId = window.setTimeout(pollOnce, JOB_POLL_INTERVAL_MS);
}

/**
 * Start an authoritative backend exam session (Demo synchronous or AI background job).
 */
async function handleStartExamination() {
    if (examState.isLoading || examState.isSubmitting || pendingJobState.jobId) {
        return;
    }

    const countSelect = document.getElementById("exam-question-count");
    const durationSelect = document.getElementById("exam-duration-select");
    const difficultySelect = document.getElementById("exam-difficulty-select");
    const requestedCount = Number(countSelect?.value || 10);
    const durationMinutes = Number(durationSelect?.value || 10);
    const difficulty = String(difficultySelect?.value || "mixed");
    const mode = selectedExamMode === "ai" ? "ai" : "demo";

    if (mode === "ai") {
        if (isUploadExpired()) {
            clearUploadState();
            setExamStatus(
                "error",
                "Your uploaded study material session has expired. Please upload your document again before starting an AI examination."
            );
            return;
        }
        if (!uploadState.uploadId) {
            setExamStatus(
                "error",
                "No uploaded study document is available. Please upload a PDF, DOCX, PPTX, or TXT file above before starting an AI examination."
            );
            return;
        }
    }

    stopExamTimer();
    stopJobPolling();
    clearExamStatus();

    const loadingMsg = mode === "ai"
        ? "Generating your examination with Gemini AI..."
        : "Loading examination questions...";
    setExamLoading(true, loadingMsg, mode === "ai");

    if (mode === "ai") {
        const jobRequestBody = {
            upload_id: uploadState.uploadId,
            question_count: requestedCount,
            duration_minutes: durationMinutes,
            difficulty,
            request_id: getOrCreateAiRequestId(
                `${uploadState.uploadId}|${requestedCount}|${durationMinutes}|${difficulty}`
            ),
        };

        try {
            let response;
            try {
                response = await fetch(EXAM_JOBS_ENDPOINT, {
                    method: "POST",
                    headers: {
                        "Content-Type": "application/json",
                        Accept: "application/json",
                    },
                    body: JSON.stringify(jobRequestBody),
                });
            } catch {
                throw new Error(
                    "Network error while contacting the server. Check your connection and try again."
                );
            }

            let jobPayload = null;
            try {
                jobPayload = await response.json();
            } catch {
                jobPayload = null;
            }

            if (!response.ok) {
                const rawDetail = jobPayload?.detail || jobPayload?.message || "";
                throw new Error(formatExamStartError(response.status, rawDetail, "ai"));
            }

            if (!jobPayload?.job_id) {
                throw new Error("Invalid background job response returned by the server.");
            }

            if (jobPayload.status === "completed" && jobPayload.exam_id) {
                await attachCompletedJobExam(jobPayload.exam_id, durationMinutes);
                setExamLoading(false);
                syncExamModeUi();
                return;
            }
            if (jobPayload.status === "failed") {
                throw new Error(
                    formatExamStartError(
                        jobPayload.error_code || 500,
                        jobPayload.error_message || "",
                        "ai"
                    )
                );
            }
            if (jobPayload.status === "cancelled") {
                setExamLoading(false);
                syncExamModeUi();
                setExamStatus("warning", "AI examination generation was cancelled.");
                return;
            }

            savePendingJobToStorage(jobPayload.job_id, durationMinutes, uploadState.uploadId);
            updateJobProgressDisplay(jobPayload);
            startJobPolling(jobPayload.job_id, durationMinutes);
            return;
        } catch (error) {
            clearPendingJobFromStorage();
            examState.examId = null;
            examState.expiresAt = null;
            examState.questions = [];
            examState.answers.clear();
            examState.isActive = false;
            setExamStatus(
                "error",
                error.message || "An error occurred while starting the AI examination."
            );
            setExamLoading(false);
            syncExamModeUi();
            return;
        }
    }

    const requestBody = {
        question_count: requestedCount,
        duration_minutes: durationMinutes,
    };

    try {
        let response;
        try {
            response = await fetch(EXAM_START_ENDPOINT, {
                method: "POST",
                headers: {
                    "Content-Type": "application/json",
                    Accept: "application/json",
                },
                body: JSON.stringify(requestBody),
            });
        } catch {
            throw new Error(
                "Network error while contacting the server. Check your connection and try again."
            );
        }

        let payload = null;
        try {
            payload = await response.json();
        } catch {
            payload = null;
        }

        if (!response.ok) {
            const rawDetail = payload?.detail || payload?.message || "";
            throw new Error(formatExamStartError(response.status, rawDetail, mode));
        }

        activateExamFromPayload(payload, mode, durationMinutes);
    } catch (error) {
        examState.examId = null;
        examState.expiresAt = null;
        examState.questions = [];
        examState.answers.clear();
        examState.isActive = false;
        setExamStatus(
            "error",
            error.message || "An error occurred while starting the examination."
        );
    } finally {
        setExamLoading(false);
        syncExamModeUi();
    }
}

function initializeExaminationInterface() {
    const demoRadio = document.getElementById("exam-mode-demo");
    const aiRadio = document.getElementById("exam-mode-ai");
    const startBtn = document.getElementById("start-exam-btn");
    const cancelJobBtn = document.getElementById("cancel-job-btn");
    const prevBtn = document.getElementById("prev-question-btn");
    const nextBtn = document.getElementById("next-question-btn");
    const submitBtn = document.getElementById("submit-exam-btn");
    const cancelSubmitBtn = document.getElementById("cancel-submit-btn");
    const confirmSubmitBtn = document.getElementById("confirm-submit-btn");
    const newExamBtn = document.getElementById("new-exam-btn");
    const stageEl = document.getElementById("exam-question-stage");
    const paletteEl = document.getElementById("question-palette");

    [demoRadio, aiRadio].forEach((radioEl) => {
        if (!radioEl) {
            return;
        }
        radioEl.addEventListener("change", () => {
            if (radioEl.checked) {
                if (radioEl.value === "ai" && (!uploadState.uploadId || isUploadExpired())) {
                    syncExamModeUi();
                    setExamStatus(
                        "error",
                        "Upload a PDF, DOCX, PPTX, or TXT document above to enable AI Mode."
                    );
                    return;
                }
                selectedExamMode = radioEl.value === "ai" ? "ai" : "demo";
                clearExamStatus();
                syncExamModeUi();
            }
        });
    });

    if (startBtn) {
        startBtn.addEventListener("click", handleStartExamination);
    }
    if (cancelJobBtn) {
        cancelJobBtn.addEventListener("click", handleCancelExaminationJob);
    }
    window.addEventListener("beforeunload", () => {
        if (pendingJobState.timerId !== null) {
            clearTimeout(pendingJobState.timerId);
            pendingJobState.timerId = null;
        }
    });
    if (prevBtn) {
        prevBtn.addEventListener("click", () => goToQuestion(examState.currentIndex - 1));
    }
    if (nextBtn) {
        nextBtn.addEventListener("click", () => goToQuestion(examState.currentIndex + 1));
    }
    if (submitBtn) {
        submitBtn.addEventListener("click", openSubmitConfirmation);
    }
    if (cancelSubmitBtn) {
        cancelSubmitBtn.addEventListener("click", closeSubmitConfirmation);
    }
    if (confirmSubmitBtn) {
        confirmSubmitBtn.addEventListener("click", () => submitExamination("manual"));
    }
    if (newExamBtn) {
        newExamBtn.addEventListener("click", resetToExamSetup);
    }
    if (stageEl) {
        stageEl.addEventListener("change", handleExamOptionChange);
    }
    if (paletteEl) {
        paletteEl.addEventListener("click", (event) => {
            const targetBtn = event.target instanceof Element
                ? event.target.closest(".palette-btn")
                : null;
            if (!targetBtn) {
                return;
            }
            const index = Number(targetBtn.dataset.index);
            if (!Number.isNaN(index)) {
                goToQuestion(index);
            }
        });
    }

    syncExamModeUi();
}

/**
 * Wire up the Get Started panel, health button, navigation, and PDF uploader.
 */
function initializeDashboard() {
    const getStartedBtn = document.getElementById("get-started-btn");
    const checkHealthBtn = document.getElementById("check-health-btn");
    const onboardingPanel = document.getElementById("onboarding-panel");
    const closeOnboardingBtn = document.getElementById("close-onboarding-btn");
    const uploadSection = document.getElementById("pdf-upload");
    const navLinks = document.querySelectorAll(".nav-link");

    if (getStartedBtn) {
        getStartedBtn.addEventListener("click", () => {
            if (onboardingPanel) {
                onboardingPanel.hidden = false;
            }
            if (uploadSection) {
                uploadSection.scrollIntoView({ behavior: "smooth", block: "start" });
            }
        });
    }

    if (closeOnboardingBtn && onboardingPanel) {
        closeOnboardingBtn.addEventListener("click", () => {
            onboardingPanel.hidden = true;
        });
    }

    if (checkHealthBtn) {
        checkHealthBtn.addEventListener("click", checkBackendHealth);
    }

    navLinks.forEach((link) => {
        link.addEventListener("click", () => {
            navLinks.forEach((item) => item.classList.remove("is-active"));
            link.classList.add("is-active");
        });
    });

    initializePdfUploader();
    initializeExaminationInterface();
    initializeAnalyticsAndHistory();
    checkBackendHealth();
    tryRecoverActiveExamination();
    loadAnalyticsAndHistory();
}

if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initializeDashboard);
} else {
    initializeDashboard();
}
