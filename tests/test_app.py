import asyncio
import json
from io import BytesIO

import app as app_module
from fastapi.testclient import TestClient

from app import (
    Job,
    _apply_copilot_event,
    _build_screenshot_report,
    _count_full_page_fallbacks,
    _index_pdf,
    _inspect_screenshot_report,
    _load_analysis_sections,
    _parse_analysis_sections_response,
    _prepare_screenshot_sections,
    _restore_completed_jobs,
    app,
)


client = TestClient(app)


def test_home_page_loads() -> None:
    response = client.get("/")

    assert response.status_code == 200
    assert "Don’t take the AI’s" in response.text


def test_health_reports_capabilities() -> None:
    response = client.get("/api/health")

    assert response.status_code == 200
    assert {"ready", "copilot", "pdf", "word", "web"} <= response.json().keys()


def test_rejects_unsupported_file_type() -> None:
    response = client.post(
        "/api/jobs",
        files={"document": ("notes.txt", BytesIO(b"hello"), "text/plain")},
        data={"instructions": "Summarize this."},
    )

    assert response.status_code == 415
    assert "PDF" in response.json()["detail"]


def test_rejects_empty_file() -> None:
    response = client.post(
        "/api/jobs",
        files={"document": ("empty.pdf", BytesIO(b""), "application/pdf")},
        data={"instructions": "Summarize this."},
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "The selected document is empty."


def test_tracks_page_extraction_progress(tmp_path) -> None:
    job = Job(
        id="progress-test",
        source_name="contract.pdf",
        source_path=tmp_path / "source.pdf",
        output_path=tmp_path / "report.docx",
        instructions="Find termination terms.",
        total_pages=12,
    )

    _apply_copilot_event(
        job,
        {
            "type": "tool.execution_start",
            "data": {
                "arguments": {
                    "command": "python eyeball.py extract-text --source source.pdf",
                    "description": "Extract source text",
                }
            },
        },
    )
    _apply_copilot_event(
        job,
        {
            "type": "tool.execution_partial_result",
            "data": {"partialOutput": "[PAGE 1]\nText\n[PAGE 2]\nMore text"},
        },
    )

    assert job.stage == "reading"
    assert job.current_page == 2
    assert job.total_pages == 12
    assert job.detail == "Reading page 2 of 12."
    assert job.progress_percent > 28


def test_tracks_report_build_step(tmp_path) -> None:
    job = Job(
        id="build-test",
        source_name="contract.pdf",
        source_path=tmp_path / "source.pdf",
        output_path=tmp_path / "report.docx",
        instructions="Summarize.",
    )

    _apply_copilot_event(
        job,
        {
            "type": "tool.execution_start",
            "data": {
                "arguments": {
                    "command": "python eyeball.py build --source source.pdf",
                    "description": "Build analysis",
                }
            },
        },
    )

    assert job.stage == "building"
    assert job.progress_percent == 78
    assert "assembling the Word report" in job.detail


def test_indexes_every_pdf_page(tmp_path) -> None:
    import fitz

    source = tmp_path / "source.pdf"
    with fitz.open() as document:
        for page_number in range(1, 4):
            page = document.new_page()
            page.insert_text((72, 72), f"Synthetic page {page_number}")
        document.save(source)

    job = Job(
        id="index-test",
        source_name="source.pdf",
        source_path=source,
        output_path=tmp_path / "report.docx",
        instructions="Summarize.",
    )

    assert asyncio.run(_index_pdf(job)) is True
    assert job.current_page == 3
    assert job.total_pages == 3
    assert job.detail == "Indexed all 3 pages."
    assert job.progress_percent == 24


def test_restores_completed_report_after_restart(tmp_path, monkeypatch) -> None:
    from docx import Document
    from docx.shared import Inches
    from PIL import Image

    run_dir = tmp_path / "runs" / "saved-job"
    run_dir.mkdir(parents=True)
    (run_dir / "source.pdf").write_bytes(b"source")
    image_path = tmp_path / "evidence.png"
    Image.new("RGB", (20, 20), "yellow").save(image_path)
    document = Document()
    document.add_picture(str(image_path), width=Inches(1))
    document.save(run_dir / "eyeball-report.docx")
    (run_dir / "job.json").write_text(
        '{"source_name": "agreement.pdf"}',
        encoding="utf-8",
    )

    monkeypatch.setattr(app_module, "RUNS_DIR", tmp_path / "runs")
    app_module.jobs.clear()
    _restore_completed_jobs()

    restored = app_module.jobs["saved-job"]
    assert restored.status == "complete"
    assert restored.source_name == "agreement.pdf"
    assert restored.public()["download_url"] == "/api/jobs/saved-job/download"
    app_module.jobs.clear()


def test_rejects_quote_only_word_report(tmp_path) -> None:
    from docx import Document

    report = tmp_path / "quote-only.docx"
    document = Document()
    document.add_paragraph('"A quote is not a screenshot."')
    document.save(report)

    valid, evidence_count, reason = _inspect_screenshot_report(report)

    assert valid is False
    assert evidence_count == 0
    assert reason == "The report contains no inline screenshots."


def test_validates_cited_analysis_sections(tmp_path) -> None:
    sections_path = tmp_path / "analysis-sections.json"
    sections_path.write_text(
        json.dumps(
            [
                {
                    "heading": "Payment",
                    "analysis": "Payment is due in thirty days.",
                    "anchors": ["within thirty days"],
                    "target_page": 1,
                }
            ]
        ),
        encoding="utf-8",
    )

    sections = _load_analysis_sections(sections_path, total_pages=1)

    assert sections[0]["anchors"] == ["within thirty days"]
    assert sections[0]["target_page"] == 1


def test_parses_cited_sections_from_copilot_response() -> None:
    sections = _parse_analysis_sections_response(
        [
            """```json
[
  {
    "heading": "Termination",
    "analysis": "The cure period is fifteen days.",
    "anchors": ["within fifteen (15) days"],
    "target_page": 2
  }
]
```"""
        ],
        total_pages=2,
    )

    assert sections[0]["heading"] == "Termination"
    assert sections[0]["target_page"] == 2


def test_builds_verified_inline_screenshot_report(tmp_path) -> None:
    import fitz

    source = tmp_path / "source.pdf"
    with fitz.open() as document:
        page = document.new_page()
        page.insert_text((72, 72), "Payment is due within thirty days.")
        document.save(source)

    job = Job(
        id="screenshot-build",
        source_name="agreement.pdf",
        source_path=source,
        output_path=tmp_path / "report.docx",
        instructions="Find payment terms.",
    )
    sections = [
        {
            "heading": "Payment",
            "analysis": "Payment is due within thirty days.",
            "anchors": ["Payment is due within thirty days."],
            "target_page": 1,
        }
    ]

    asyncio.run(_build_screenshot_report(job, sections))
    valid, evidence_count, reason = _inspect_screenshot_report(
        job.output_path,
        expected_sections=1,
    )

    assert valid is True, reason
    assert evidence_count == 1


def test_repairs_pdf_text_anchor_mismatch(tmp_path) -> None:
    import fitz

    source = tmp_path / "source.pdf"
    exact_line = "Payment is due within thirty (30) days after receipt."
    with fitz.open() as document:
        page = document.new_page()
        page.insert_text((72, 72), exact_line)
        document.save(source)

    job = Job(
        id="repair-test",
        source_name="agreement.pdf",
        source_path=source,
        output_path=tmp_path / "report.docx",
        instructions="Find payment terms.",
    )
    sections = [
        {
            "heading": "Payment",
            "analysis": "Payment is due in thirty days.",
            "anchors": ["Payment is due within thirty days after receipt."],
            "target_page": 1,
        }
    ]

    prepared, repaired_count, fallback_count = _prepare_screenshot_sections(job, sections)

    assert repaired_count == 1
    assert fallback_count == 0
    assert prepared[0]["anchors"] == [exact_line]
    assert prepared[0]["fallback_to_page"] is True


def test_uses_full_page_screenshot_when_anchor_cannot_be_repaired(tmp_path) -> None:
    import fitz

    source = tmp_path / "source.pdf"
    with fitz.open() as document:
        page = document.new_page()
        page.insert_text((72, 72), "Actual source text on the cited page.")
        document.save(source)

    job = Job(
        id="fallback-test",
        source_name="agreement.pdf",
        source_path=source,
        output_path=tmp_path / "report.docx",
        instructions="Analyze.",
    )
    sections = [
        {
            "heading": "Claim",
            "analysis": "Analysis requiring source review.",
            "anchors": ["Completely unrelated text that cannot match"],
            "target_page": 1,
            "fallback_to_page": True,
        }
    ]

    asyncio.run(_build_screenshot_report(job, sections))
    valid, evidence_count, reason = _inspect_screenshot_report(
        job.output_path,
        expected_sections=1,
    )

    assert valid is True, reason
    assert evidence_count == 1
    assert _count_full_page_fallbacks(job.output_path) == 1
