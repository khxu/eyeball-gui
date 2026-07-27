from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import shutil
import sys
import time
import uuid
import zipfile
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from difflib import SequenceMatcher
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

ROOT = Path(__file__).resolve().parent
STATIC_DIR = ROOT / "static"
RUNS_DIR = ROOT / "runs"
PLUGIN_DIR = ROOT / "vendor" / "eyeball"
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
ALLOWED_EXTENSIONS = {".pdf", ".docx", ".doc", ".rtf"}
DEFAULT_INSTRUCTIONS = (
    "Summarize the document's key provisions, obligations, risks, and unusual terms."
)


@dataclass
class Job:
    id: str
    source_name: str
    source_path: Path
    output_path: Path
    instructions: str
    status: str = "queued"
    stage: str = "queued"
    detail: str = "Your document is queued for analysis."
    error: str | None = None
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    started_at: float = field(default_factory=time.monotonic)
    last_activity_at: float = field(default_factory=time.monotonic)
    current_page: int | None = None
    total_pages: int | None = None
    progress_percent: int = 5
    evidence_count: int = 0
    fallback_count: int = 0
    activities: list[dict[str, object]] = field(default_factory=list)

    def add_activity(self, message: str, *, active: bool = True) -> None:
        clean_message = " ".join(message.split())[:180]
        if not clean_message:
            return
        if self.activities and self.activities[-1]["message"] == clean_message:
            self.last_activity_at = time.monotonic()
            return
        if self.activities and self.activities[-1]["state"] == "active":
            self.activities[-1]["state"] = "complete"
        elapsed = max(0, round(time.monotonic() - self.started_at))
        self.activities.append(
            {
                "message": clean_message,
                "elapsed_seconds": elapsed,
                "state": "active" if active else "complete",
            }
        )
        self.activities = self.activities[-12:]
        self.last_activity_at = time.monotonic()

    def public(self) -> dict[str, object]:
        download_url = f"/api/jobs/{self.id}/download" if self.status == "complete" else None
        now = time.monotonic()
        return {
            "id": self.id,
            "source_name": self.source_name,
            "status": self.status,
            "stage": self.stage,
            "detail": self.detail,
            "error": self.error,
            "created_at": self.created_at,
            "download_url": download_url,
            "current_page": self.current_page,
            "total_pages": self.total_pages,
            "progress_percent": self.progress_percent,
            "evidence_count": self.evidence_count,
            "fallback_count": self.fallback_count,
            "elapsed_seconds": max(0, round(now - self.started_at)),
            "seconds_since_activity": max(0, round(now - self.last_activity_at)),
            "activities": self.activities[-8:],
        }



@asynccontextmanager
async def lifespan(_: FastAPI):
    _remove_stale_runs()
    _restore_completed_jobs()
    yield


app = FastAPI(
    title="Eyeball GUI",
    docs_url=None,
    redoc_url=None,
    lifespan=lifespan,
)
jobs: dict[str, Job] = {}


def _safe_filename(filename: str | None) -> str:
    name = Path(filename or "document").name
    return "".join(char for char in name if char.isalnum() or char in "._- ") or "document"


def _capabilities() -> dict[str, object]:
    core_packages = ("fitz", "PIL", "docx")
    core_ready = all(importlib.util.find_spec(package) is not None for package in core_packages)
    copilot_ready = shutil.which("copilot") is not None
    converter_ready = (
        Path("/Applications/Microsoft Word.app").exists()
        or shutil.which("libreoffice") is not None
        or shutil.which("soffice") is not None
    )
    playwright_ready = importlib.util.find_spec("playwright") is not None

    return {
        "ready": core_ready and copilot_ready and PLUGIN_DIR.exists(),
        "copilot": copilot_ready,
        "pdf": core_ready,
        "word": core_ready and converter_ready,
        "web": core_ready and playwright_ready,
    }


@app.get("/api/health")
async def health() -> dict[str, object]:
    return _capabilities()


def _pdf_page_count(path: Path) -> int | None:
    if path.suffix.lower() != ".pdf":
        return None
    try:
        import fitz

        with fitz.open(path) as document:
            return document.page_count
    except (OSError, RuntimeError, ValueError):
        return None


@app.post("/api/jobs", status_code=202)
async def create_job(
    document: UploadFile = File(...),
    instructions: str = Form(DEFAULT_INSTRUCTIONS),
) -> dict[str, object]:
    filename = _safe_filename(document.filename)
    extension = Path(filename).suffix.lower()
    if extension not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=415,
            detail="Choose a PDF, Word document (.doc or .docx), or RTF file.",
        )

    clean_instructions = instructions.strip()
    if not clean_instructions:
        raise HTTPException(status_code=422, detail="Describe what Eyeball should analyze.")
    if len(clean_instructions) > 4_000:
        raise HTTPException(status_code=422, detail="Analysis instructions are too long.")

    job_id = uuid.uuid4().hex
    job_dir = RUNS_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=False)
    source_path = job_dir / f"source{extension}"
    size = 0

    try:
        with source_path.open("wb") as destination:
            while chunk := await document.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail="The document is larger than the 50 MB limit.",
                    )
                destination.write(chunk)
    except Exception:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise
    finally:
        await document.close()

    if size == 0:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise HTTPException(status_code=422, detail="The selected document is empty.")

    job = Job(
        id=job_id,
        source_name=filename,
        source_path=source_path,
        output_path=job_dir / "eyeball-report.docx",
        instructions=clean_instructions,
        total_pages=_pdf_page_count(source_path),
    )
    job.add_activity("Upload complete")
    jobs[job_id] = job
    _write_job_metadata(job)
    asyncio.create_task(_run_job(job))
    return job.public()


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str) -> dict[str, object]:
    job = jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Analysis job not found.")
    return job.public()


@app.get("/api/jobs/{job_id}/download")
async def download_report(job_id: str) -> FileResponse:
    job = jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Analysis job not found.")
    if job.status != "complete" or not job.output_path.is_file():
        raise HTTPException(status_code=409, detail="The report is not ready yet.")
    valid, _, reason = _inspect_screenshot_report(job.output_path)
    if not valid:
        raise HTTPException(
            status_code=409,
            detail=f"The report failed screenshot verification: {reason}",
        )

    report_name = f"{Path(job.source_name).stem}-eyeball-report.docx"
    return FileResponse(
        job.output_path,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        filename=report_name,
    )


async def _run_job(job: Job) -> None:
    job.status = "analyzing"
    if not await _index_pdf(job):
        return

    job.stage = "starting"
    job.progress_percent = max(job.progress_percent, 25)
    job.detail = "Starting Copilot and preparing cited analysis."
    job.add_activity("Starting cited document analysis")

    sections_path = job.source_path.parent / "analysis-sections.json"
    prompt = f"""
Analyze the local document at "{job.source_path.name}" using Eyeball's strict citation
rules. The GUI backend, not you, will build the Word report.

The user's analysis request is delimited below:
<analysis-request>
{job.instructions}
</analysis-request>

You must:
1. Run the upstream extract-text command on the complete source before analyzing it:
   python "{PLUGIN_DIR / "skills/eyeball/tools/eyeball.py"}" extract-text --source "{job.source_path.name}"
2. Use accurate page and section references from that extracted text.
3. Select specific verbatim anchors that directly prove each factual claim.
4. Return a JSON array as your final response. Every array item must contain:
   "heading" (string), "analysis" (string), "anchors" (non-empty array of exact source
   phrases), and either "target_page" (positive integer) or "target_pages" (positive
   integer array). "context_padding" is optional.
5. Validate that the JSON parses and that every section has at least one anchor.

Do not create or modify any .docx file. Do not use python-docx. Do not substitute quoted
text for screenshot evidence. Your final response must contain only the JSON array with
no Markdown fence or commentary. The GUI will validate it, save "{sections_path.name}",
and pass it to the official Eyeball screenshot builder.
""".strip()

    command = [
        "copilot",
        "-p",
        prompt,
        "--allow-all-tools",
        "--available-tools",
        "bash",
        "--no-ask-user",
        "--silent",
        "--output-format",
        "json",
        "--stream",
        "on",
        "--attachment",
        str(job.source_path),
        "--no-color",
        "--no-remote",
        "--no-remote-export",
        "-C",
        str(job.source_path.parent),
    ]
    env = os.environ.copy()
    env.update({"NO_COLOR": "1", "PYTHONUNBUFFERED": "1"})

    final_messages: list[str] = []
    stderr_task: asyncio.Task[bytes] | None = None

    async def consume_events() -> None:
        assert process.stdout is not None
        while line := await process.stdout.readline():
            try:
                event = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            message = _apply_copilot_event(job, event)
            if message:
                final_messages.append(message)

    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            limit=10 * 1024 * 1024,
        )
        assert process.stderr is not None
        stderr_task = asyncio.create_task(process.stderr.read())
        await asyncio.wait_for(consume_events(), timeout=20 * 60)
        await process.wait()
        stderr = await stderr_task
    except TimeoutError:
        if "process" in locals() and process.returncode is None:
            process.kill()
            await process.wait()
        if stderr_task is not None:
            stderr_task.cancel()
        job.status = "failed"
        job.stage = "failed"
        job.detail = "Analysis timed out."
        job.error = "Copilot did not finish within 20 minutes. Try a smaller document."
        job.add_activity("Analysis timed out", active=False)
        return
    except FileNotFoundError:
        job.status = "failed"
        job.stage = "failed"
        job.detail = "Copilot CLI is unavailable."
        job.error = "Install and authenticate GitHub Copilot CLI, then try again."
        job.add_activity("Copilot CLI unavailable", active=False)
        return

    if process.returncode != 0:
        message = stderr.decode(errors="replace").strip()
        job.status = "failed"
        job.stage = "failed"
        job.detail = "Copilot could not complete the analysis."
        job.error = message[-2_000:] or "Copilot CLI exited with an error."
        job.add_activity("Copilot exited with an error", active=False)
        return

    if final_messages:
        (job.source_path.parent / "copilot-final.txt").write_text(
            "\n\n".join(final_messages),
            encoding="utf-8",
        )

    try:
        if sections_path.is_file():
            sections = _load_analysis_sections(sections_path, job.total_pages)
        else:
            sections = _parse_analysis_sections_response(final_messages, job.total_pages)
            sections_path.write_text(
                json.dumps(sections, indent=2),
                encoding="utf-8",
            )
    except (OSError, ValueError, json.JSONDecodeError) as error:
        response = "\n".join(final_messages).strip()
        job.status = "failed"
        job.stage = "failed"
        job.detail = "Copilot did not produce valid cited analysis data."
        job.error = f"{error} Copilot response: {response[-1_000:]}" if response else str(error)
        job.add_activity("Cited analysis validation failed", active=False)
        return

    sections, repaired_count, planned_fallbacks = _prepare_screenshot_sections(job, sections)
    sections_path.write_text(json.dumps(sections, indent=2), encoding="utf-8")
    if repaired_count:
        job.add_activity(f"Repaired {repaired_count} PDF text anchor mismatches")
    if planned_fallbacks:
        job.add_activity(
            f"Prepared {planned_fallbacks} full-page screenshot fallback"
            + ("s" if planned_fallbacks != 1 else "")
        )

    try:
        await _build_screenshot_report(job, sections)
    except (OSError, RuntimeError) as error:
        job.status = "failed"
        job.stage = "failed"
        job.detail = "Eyeball could not build the screenshot report."
        job.error = str(error)
        job.output_path.unlink(missing_ok=True)
        job.add_activity("Screenshot report build failed", active=False)
        return

    job.stage = "finalizing"
    job.progress_percent = 95
    job.detail = "Verifying inline screenshots for every analysis section."
    job.add_activity("Verifying inline screenshot evidence")

    valid, evidence_count, reason = _inspect_screenshot_report(
        job.output_path,
        expected_sections=len(sections),
    )
    if not valid:
        job.status = "failed"
        job.stage = "failed"
        job.detail = "The report did not pass screenshot verification."
        job.error = reason
        job.output_path.unlink(missing_ok=True)
        job.add_activity("Screenshot verification failed", active=False)
        return

    job.evidence_count = evidence_count
    job.fallback_count = _count_full_page_fallbacks(job.output_path)
    job.status = "complete"
    job.stage = "complete"
    job.progress_percent = 100
    fallback_note = (
        f", including {job.fallback_count} full-page fallback"
        + ("s" if job.fallback_count != 1 else "")
        if job.fallback_count
        else ""
    )
    job.detail = (
        f"Your report is ready with {evidence_count} verified inline screenshots"
        f"{fallback_note}."
    )
    job.add_activity(f"Verified {evidence_count} inline screenshots", active=False)
    _write_job_metadata(job)


def _load_analysis_sections(
    path: Path,
    total_pages: int | None = None,
) -> list[dict[str, object]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    return _validate_analysis_sections(payload, total_pages)


def _parse_analysis_sections_response(
    messages: list[str],
    total_pages: int | None = None,
) -> list[dict[str, object]]:
    if not messages:
        raise ValueError("Copilot returned no cited analysis data.")
    response = messages[-1].strip()
    if response.startswith("```") and response.endswith("```"):
        response = re.sub(r"^```(?:json)?\s*", "", response)
        response = re.sub(r"\s*```$", "", response)
    try:
        payload = json.loads(response)
    except json.JSONDecodeError:
        start = response.find("[")
        end = response.rfind("]")
        if start < 0 or end <= start:
            raise ValueError("Copilot's response did not contain a JSON array.") from None
        payload = json.loads(response[start : end + 1])
    return _validate_analysis_sections(payload, total_pages)


def _validate_analysis_sections(
    payload: object,
    total_pages: int | None = None,
) -> list[dict[str, object]]:
    if isinstance(payload, dict):
        payload = payload.get("sections")
    if not isinstance(payload, list) or not payload:
        raise ValueError("analysis-sections.json must contain a non-empty JSON array.")
    if len(payload) > 30:
        raise ValueError("The analysis contains too many sections.")

    sections: list[dict[str, object]] = []
    for index, raw_section in enumerate(payload, start=1):
        if not isinstance(raw_section, dict):
            raise ValueError(f"Analysis section {index} is not a JSON object.")
        heading = raw_section.get("heading")
        analysis = raw_section.get("analysis")
        anchors = raw_section.get("anchors")
        if not isinstance(heading, str) or not heading.strip():
            raise ValueError(f"Analysis section {index} has no heading.")
        if not isinstance(analysis, str) or not analysis.strip():
            raise ValueError(f"Analysis section {index} has no analysis text.")
        if (
            not isinstance(anchors, list)
            or not anchors
            or any(not isinstance(anchor, str) or not anchor.strip() for anchor in anchors)
        ):
            raise ValueError(f"Analysis section {index} has no valid screenshot anchors.")
        if len(anchors) > 10:
            raise ValueError(f"Analysis section {index} has too many screenshot anchors.")

        section: dict[str, object] = {
            "heading": heading.strip()[:300],
            "analysis": analysis.strip()[:8_000],
            "anchors": [anchor.strip()[:500] for anchor in anchors],
        }

        target_page = raw_section.get("target_page")
        target_pages = raw_section.get("target_pages")
        if target_page is not None:
            if type(target_page) is not int or target_page < 1:
                raise ValueError(f"Analysis section {index} has an invalid target page.")
            if total_pages and target_page > total_pages:
                raise ValueError(f"Analysis section {index} targets a page outside the source.")
            section["target_page"] = target_page
        elif target_pages is not None:
            if (
                not isinstance(target_pages, list)
                or not target_pages
                or any(type(page) is not int or page < 1 for page in target_pages)
            ):
                raise ValueError(f"Analysis section {index} has invalid target pages.")
            if total_pages and any(page > total_pages for page in target_pages):
                raise ValueError(f"Analysis section {index} targets a page outside the source.")
            section["target_pages"] = target_pages
        else:
            raise ValueError(f"Analysis section {index} has no target page for its screenshot.")

        padding = raw_section.get("context_padding")
        if padding is not None:
            if type(padding) is not int or not 0 <= padding <= 200:
                raise ValueError(f"Analysis section {index} has invalid context padding.")
            section["context_padding"] = padding
        sections.append(section)

    return sections


def _prepare_screenshot_sections(
    job: Job,
    sections: list[dict[str, object]],
) -> tuple[list[dict[str, object]], int, int]:
    prepared = [dict(section, fallback_to_page=True) for section in sections]
    if job.source_path.suffix.lower() != ".pdf":
        return prepared, 0, 0

    import fitz

    repaired_count = 0
    fallback_count = 0
    with fitz.open(job.source_path) as document:
        for section in prepared:
            page_numbers = section.get("target_pages") or [section.get("target_page")]
            pages = [
                document[page_number - 1]
                for page_number in page_numbers
                if isinstance(page_number, int) and 1 <= page_number <= document.page_count
            ]
            anchors = section["anchors"]
            exact_anchors = [
                anchor
                for anchor in anchors
                if any(page.search_for(anchor) for page in pages)
            ]
            if exact_anchors:
                section["anchors"] = exact_anchors
                continue

            best_candidate = None
            best_score = 0.0
            for page in pages:
                candidates = _page_line_candidates(page)
                for anchor in anchors:
                    normalized_anchor = _normalize_match_text(anchor)
                    for candidate in candidates:
                        score = SequenceMatcher(
                            None,
                            normalized_anchor,
                            _normalize_match_text(candidate),
                        ).ratio()
                        if score > best_score:
                            best_score = score
                            best_candidate = candidate

            if best_candidate is not None and best_score >= 0.65:
                section["anchors"] = [best_candidate]
                repaired_count += 1
            else:
                fallback_count += 1

    return prepared, repaired_count, fallback_count


def _page_line_candidates(page) -> list[str]:
    grouped_words: dict[tuple[int, int], list[tuple[float, str]]] = {}
    for word in page.get_text("words", sort=True):
        key = (int(word[5]), int(word[6]))
        grouped_words.setdefault(key, []).append((float(word[0]), str(word[4])))

    candidates = []
    for words in grouped_words.values():
        line = " ".join(text for _, text in sorted(words))
        if len(line) >= 12 and page.search_for(line):
            candidates.append(line)
    return candidates


def _normalize_match_text(value: object) -> str:
    return " ".join(str(value).lower().split())


async def _build_screenshot_report(
    job: Job,
    sections: list[dict[str, object]],
) -> None:
    job.stage = "building"
    job.progress_percent = 78
    job.detail = "Eyeball is capturing highlighted source regions and assembling the report."
    job.add_activity(f"Building {len(sections)} screenshot-backed analysis sections")
    job.output_path.unlink(missing_ok=True)

    tool_path = PLUGIN_DIR / "skills" / "eyeball" / "tools" / "eyeball.py"
    title = f"{Path(job.source_name).stem} — Eyeball Analysis"
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(tool_path),
        "build",
        "--source",
        str(job.source_path),
        "--output",
        str(job.output_path),
        "--sections",
        json.dumps(sections),
        "--title",
        title,
        "--subtitle",
        "Analysis with highlighted screenshots from the source document",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=5 * 60)
    except TimeoutError as error:
        process.kill()
        await process.wait()
        raise RuntimeError("Eyeball report assembly timed out.") from error

    if process.returncode != 0:
        message = stderr.decode(errors="replace").strip()
        raise RuntimeError(message[-2_000:] or "Eyeball report assembly failed.")
    if not job.output_path.is_file():
        message = stdout.decode(errors="replace").strip()
        raise RuntimeError(message[-2_000:] or "Eyeball did not create the report.")


def _inspect_screenshot_report(
    path: Path,
    expected_sections: int | None = None,
) -> tuple[bool, int, str]:
    try:
        with zipfile.ZipFile(path) as archive:
            document_xml = archive.read("word/document.xml")
            media = [
                name
                for name in archive.namelist()
                if name.startswith("word/media/")
                and Path(name).suffix.lower() in {".png", ".jpg", ".jpeg"}
            ]
    except (OSError, KeyError, zipfile.BadZipFile):
        return False, 0, "The generated file is not a valid Word document."

    drawing_count = document_xml.count(b"<w:drawing")
    if b"Screenshot not available" in document_xml:
        return False, drawing_count, "One or more source anchors could not be screenshotted."
    if drawing_count == 0 or not media:
        return False, 0, "The report contains no inline screenshots."
    if expected_sections is not None and drawing_count < expected_sections:
        return (
            False,
            drawing_count,
            f"Only {drawing_count} of {expected_sections} analysis sections have screenshots.",
        )
    return True, drawing_count, ""


def _count_full_page_fallbacks(path: Path) -> int:
    try:
        with zipfile.ZipFile(path) as archive:
            return archive.read("word/document.xml").count(b"Full-page fallback")
    except (OSError, KeyError, zipfile.BadZipFile):
        return 0


async def _index_pdf(job: Job) -> bool:
    if job.source_path.suffix.lower() != ".pdf":
        return True

    import fitz

    job.stage = "reading"
    job.progress_percent = 10
    job.detail = "Opening the PDF and mapping its pages."
    job.add_activity("Opening PDF and checking page structure")

    try:
        with fitz.open(job.source_path) as document:
            if document.needs_pass:
                raise ValueError("The PDF is password-protected.")
            job.total_pages = document.page_count
            activity_interval = max(1, document.page_count // 5)
            for index, page in enumerate(document, start=1):
                page.get_text()
                job.current_page = index
                fraction = index / max(1, document.page_count)
                job.progress_percent = round(10 + (fraction * 12))
                job.detail = f"Indexing page {index} of {document.page_count}."
                if (
                    index == 1
                    or index == document.page_count
                    or index % activity_interval == 0
                ):
                    job.add_activity(job.detail)
                await asyncio.sleep(0)
    except (fitz.FileDataError, OSError, RuntimeError, ValueError) as error:
        job.status = "failed"
        job.stage = "failed"
        job.detail = "The PDF could not be read."
        job.error = str(error)
        job.add_activity("PDF indexing failed", active=False)
        return False

    job.progress_percent = 24
    job.detail = f"Indexed all {job.total_pages} pages."
    job.add_activity(job.detail)
    return True


def _apply_copilot_event(job: Job, event: dict[str, object]) -> str | None:
    event_type = event.get("type")
    data = event.get("data")
    if not isinstance(data, dict):
        return None

    job.last_activity_at = time.monotonic()

    if event_type == "assistant.turn_start" and job.stage == "starting":
        job.stage = "analyzing"
        job.progress_percent = max(job.progress_percent, 20)
        job.detail = "Copilot is planning the analysis and locating relevant sections."
        job.add_activity("Planning the document analysis")

    if event_type == "model.call_start" and job.stage not in {"reading", "building"}:
        job.stage = "analyzing"
        job.progress_percent = max(job.progress_percent, 55 if job.current_page else 22)
        job.detail = "Copilot is reasoning over the source and selecting supporting citations."

    if event_type == "tool.execution_start":
        arguments = data.get("arguments")
        arguments = arguments if isinstance(arguments, dict) else {}
        command = str(arguments.get("command", ""))
        description = str(arguments.get("description", "Running an Eyeball step"))
        description_lower = description.lower()

        if "extract-text" in command:
            job.stage = "reading"
            job.progress_percent = max(job.progress_percent, 28)
            page_suffix = f" across {job.total_pages} pages" if job.total_pages else ""
            job.detail = f"Eyeball is extracting the source text{page_suffix}."
            job.add_activity("Extracting text and mapping page structure")
        elif re.search(r"\bbuild\b", command) and "eyeball.py" in command:
            job.stage = "building"
            job.progress_percent = max(job.progress_percent, 78)
            job.detail = "Eyeball is capturing highlighted evidence and assembling the Word report."
            job.add_activity("Capturing evidence and building the Word report")
        elif "setup-check" in command:
            job.stage = "preparing"
            job.progress_percent = max(job.progress_percent, 15)
            job.detail = "Checking document and screenshot support."
            job.add_activity("Checking Eyeball dependencies")
        elif any(word in description_lower for word in ("page", "pdf text", "source text")):
            job.stage = "reading"
            job.progress_percent = max(job.progress_percent, 38)
            job.detail = description
            job.add_activity(description)
        elif (
            any(word in description_lower for word in ("build", "generate", "assemble"))
            and any(word in description_lower for word in ("report", "word", "document"))
        ):
            job.stage = "building"
            job.progress_percent = max(job.progress_percent, 78)
            job.detail = description
            job.add_activity(description)
        elif (
            any(word in description_lower for word in ("verify", "validate", "confirm"))
            and "report" in description_lower
        ):
            job.stage = "finalizing"
            job.progress_percent = max(job.progress_percent, 90)
            job.detail = description
            job.add_activity(description)
        else:
            job.detail = description
            job.add_activity(description)

    if event_type == "tool.execution_partial_result":
        partial_output = str(data.get("partialOutput", ""))
        pages = [int(page) for page in re.findall(r"\[PAGE (\d+)\]", partial_output)]
        if pages:
            page = max(pages)
            if job.current_page is None or page > job.current_page:
                job.current_page = page
                if job.total_pages:
                    fraction = min(1.0, page / job.total_pages)
                    job.progress_percent = max(job.progress_percent, round(28 + (fraction * 20)))
                    job.detail = f"Reading page {page} of {job.total_pages}."
                else:
                    job.progress_percent = max(job.progress_percent, min(47, 28 + page))
                    job.detail = f"Reading page {page}."
                job.add_activity(job.detail)

    if event_type == "tool.execution_complete" and job.stage == "reading":
        if job.total_pages is None:
            job.total_pages = job.current_page
        page_label = f" {job.current_page} pages" if job.current_page else " the document"
        job.stage = "analyzing"
        job.progress_percent = max(job.progress_percent, 52)
        job.detail = "Copilot is comparing the relevant passages and drafting the analysis."
        job.add_activity(f"Finished reading{page_label}")

    if event_type == "assistant.message":
        content = data.get("content")
        phase = data.get("phase")
        if phase == "final_answer" and isinstance(content, str):
            return content

    return None


def _remove_stale_runs() -> None:
    RUNS_DIR.mkdir(exist_ok=True)
    cutoff = time.time() - (24 * 60 * 60)
    for path in RUNS_DIR.iterdir():
        if path.is_dir() and path.stat().st_mtime < cutoff:
            shutil.rmtree(path, ignore_errors=True)


def _write_job_metadata(job: Job) -> None:
    (job.source_path.parent / "job.json").write_text(
        json.dumps(
            {
                "source_name": job.source_name,
                "evidence_count": job.evidence_count,
                "fallback_count": job.fallback_count,
            }
        ),
        encoding="utf-8",
    )


def _restore_completed_jobs() -> None:
    for job_dir in RUNS_DIR.iterdir():
        if not job_dir.is_dir():
            continue
        output_path = job_dir / "eyeball-report.docx"
        source_paths = list(job_dir.glob("source.*"))
        if not output_path.is_file() or len(source_paths) != 1:
            continue
        valid, evidence_count, _ = _inspect_screenshot_report(output_path)
        if not valid:
            continue

        source_name = f"document{source_paths[0].suffix}"
        metadata_path = job_dir / "job.json"
        if metadata_path.is_file():
            try:
                metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
                source_name = str(metadata.get("source_name") or source_name)
            except (json.JSONDecodeError, OSError):
                pass

        restored = Job(
            id=job_dir.name,
            source_name=source_name,
            source_path=source_paths[0],
            output_path=output_path,
            instructions="",
            status="complete",
            stage="complete",
            detail="Your evidence-backed Word report is ready.",
            total_pages=_pdf_page_count(source_paths[0]),
            progress_percent=100,
            evidence_count=evidence_count,
            fallback_count=_count_full_page_fallbacks(output_path),
        )
        restored.current_page = restored.total_pages
        restored.add_activity("Report ready to download", active=False)
        jobs[restored.id] = restored


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")


def main() -> None:
    import uvicorn

    uvicorn.run("app:app", host="127.0.0.1", port=8000)


if __name__ == "__main__":
    main()
