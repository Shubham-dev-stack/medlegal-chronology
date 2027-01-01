import json
from decimal import Decimal
from pathlib import Path

import httpx
import respx

from medlegal_chronology import (
    InjuryIntake,
    OpenAICompatibleExtractor,
    RawDocument,
    build_chronology,
    extract_intake_from_transcript,
    load_documents,
)
from medlegal_chronology.cli import main as cli_main


def _build_text_pdf(pages: list[list[str]]) -> bytes:
    """Create a minimal valid multi-page PDF with extractable Helvetica text."""
    objects: list[bytes] = []
    # 1: Catalog, 2: Pages, 3: Font, then pairs of (Page, Content)
    page_ids: list[int] = []
    next_id = 4
    page_objs: list[tuple[int, int, bytes]] = []
    for lines in pages:
        page_id = next_id
        content_id = next_id + 1
        next_id += 2
        page_ids.append(page_id)
        cmds = ["BT", "/F1 12 Tf", "50 750 Td"]
        for i, line in enumerate(lines):
            escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            if i > 0:
                cmds.append("0 -16 Td")
            cmds.append(f"({escaped}) Tj")
        cmds.append("ET")
        stream = "\n".join(cmds).encode("latin-1")
        page_objs.append((page_id, content_id, stream))

    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects.append(b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
    objects.append(
        f"2 0 obj\n<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>\nendobj\n".encode(
            "ascii"
        )
    )
    objects.append(b"3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n")
    for page_id, content_id, stream in page_objs:
        objects.append(
            f"{page_id} 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>\n"
            "endobj\n".encode("ascii")
        )
        objects.append(
            f"{content_id} 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii")
            + stream
            + b"\nendstream\nendobj\n"
        )

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode(
            "ascii"
        )
    )
    return bytes(out)


async def test_build_chronology_dedupes_sorts_and_flags_gaps_missing_and_anomalies():
    er_doc = RawDocument(
        source_doc="01_er_fax.txt",
        text=(
            "FAX RECEIVED 08/15/2026\n"
            "Date of Service: 08/14/2026\n"
            "Facility: Bellevue Emergency Department\n"
            "Provider: Dr. Elena Vance, MD\n"
            "Specialty: Emergency\n"
            "Diagnosis: S13.4XXA, M54.50\n"
            "CPT: 99284, 72040\n"
            "Plan: Ordered MRI cervical spine; referred to physical therapy.\n"
            "Total Billed: $2,480.00\n"
        ),
    )
    pt_and_dup_doc = RawDocument(
        source_doc="02_pt_notes.txt",
        text=(
            "DOS: 2026-08-25\n"
            "Facility: Metro Physical Therapy\n"
            "Provider: Marcus Chen, DPT\n"
            "Specialty: Physical Therapy\n"
            "Diagnosis: M54.2, M54.50\n"
            "CPT: 97161\n"
            "Total Billed: $320.00\n"
            "--- PAGE 2 ---\n"
            "Date of Service: 08/14/2026\n"
            "Facility: Bellevue Emergency Department\n"
            "Provider: Dr. Elena Vance, MD\n"
            "Diagnosis: S13.4XXA, M54.50\n"
            "Total Billed: $2,480.00\n"
            "--- PAGE 3 ---\n"
            "Visit Date: October 12, 2026\n"
            "Facility: Downtown Spine & Ortho\n"
            "Provider: Dr. Priya Nair, DO\n"
            "Specialty: Orthopedics\n"
            "Diagnosis: M51.26, M54.2\n"
            "CPT: 99204\n"
            "Total Billed: $650.00\n"
        ),
    )
    pre_incident_doc = RawDocument(
        source_doc="00_prior.txt",
        text=(
            "DOS: 2026-05-01\nProvider: Dr. Prior PCP\nDiagnosis: M54.50\nTotal Billed: $150.00\n"
        ),
    )
    duplicate_charge_doc = RawDocument(
        source_doc="03_dup_bill.txt",
        text=(
            "DOS: 2026-08-25\n"
            "Provider: Metro PT Billing Dept\n"
            "Specialty: Physical Therapy\n"
            "Total Billed: $320.00\n"
        ),
    )
    intake = InjuryIntake(
        claimant_name="Jordan <script>Rivera",
        incident_date="2026-08-14",  # type: ignore[arg-type]
        mechanism_of_injury="Rear-end MVC",
        initial_symptoms=["neck stiffness"],
    )

    chronology = await build_chronology(
        [pt_and_dup_doc, er_doc, pre_incident_doc, duplicate_charge_doc],
        intake=intake,
    )

    assert [v.visit_date.isoformat() for v in chronology.visits] == [
        "2026-05-01",
        "2026-08-14",
        "2026-08-25",
        "2026-08-25",
        "2026-10-12",
    ]
    assert chronology.visits[0].pre_incident is True
    # Pre-incident $150.00 excluded from incident-related billed total
    assert chronology.total_billed_usd == Decimal("3770.00")
    assert chronology.unique_cpt_codes == ["72040", "97161", "99204", "99284"]
    assert len(chronology.treatment_gaps) == 1
    assert chronology.treatment_gaps[0].gap_days == 48
    assert chronology.treatment_gaps[0].severity == "critical"
    assert len(chronology.missing_records) == 1
    assert chronology.missing_records[0].referenced_record == "MRI / Imaging"

    anomaly_kinds = {a.kind for a in chronology.anomalies}
    assert anomaly_kinds == {"pre_incident_visit", "duplicate_charge"}

    html_report = chronology.to_html()
    assert "&lt;script&gt;Rivera" in html_report
    assert "<script>Rivera" not in html_report
    assert "$3,770.00" in html_report


async def test_pdf_ingestion_and_multipage_extraction(tmp_path: Path):
    pdf_bytes = _build_text_pdf(
        [
            [
                "DOS: 2026-09-01",
                "Facility: City Radiology",
                "Provider: Dr. Ray Lee, MD",
                "Specialty: Radiology",
                "Diagnosis: M54.2",
                "CPT: 72141",
                "Total Billed: $1,200.00",
            ],
            [
                "DOS: 2026-09-25",
                "Facility: Spine Rehab",
                "Provider: Sara Kim, DPT",
                "Specialty: Physical Therapy",
                "Total Billed: $250.00",
            ],
        ]
    )
    pdf_path = tmp_path / "packet.pdf"
    pdf_path.write_bytes(pdf_bytes)

    docs = load_documents(pdf_path)
    assert len(docs) == 2
    assert [d.page_number for d in docs] == [1, 2]

    chronology = await build_chronology(docs)
    assert len(chronology.visits) == 2
    assert chronology.total_billed_usd == Decimal("1450.00")
    assert chronology.visits[0].cpt_codes == ["72141"]
    assert chronology.treatment_gaps[0].severity == "warning"


@respx.mock
async def test_openai_compatible_extractor_retries_and_preserves_order():
    route = respx.post("https://llm.test/v1/chat/completions")
    route.side_effect = [
        httpx.Response(429, json={"error": "rate limit"}),
        httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "visits": [
                                        {
                                            "visit_date": "2026-08-20",
                                            "provider": "Dr. LLM",
                                            "facility": "Clinic A",
                                            "specialty": "orthopedics",
                                            "icd10_codes": ["M54.2"],
                                            "cpt_codes": ["99214"],
                                            "procedures": ["Office visit"],
                                            "billed_amount_usd": "410.50",
                                            "summary": "Cervical follow-up",
                                        }
                                    ]
                                }
                            )
                        }
                    }
                ]
            },
        ),
        httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "visits": [
                                        {
                                            "visit_date": "2026-08-15",
                                            "provider": "Dr. First",
                                            "facility": "ER",
                                            "specialty": "emergency",
                                            "icd10_codes": ["S13.4XXA"],
                                            "cpt_codes": ["99284"],
                                            "procedures": ["ER eval"],
                                            "billed_amount_usd": "1900.00",
                                            "summary": "Initial ER visit",
                                        }
                                    ]
                                }
                            )
                        }
                    }
                ]
            },
        ),
    ]

    extractor = OpenAICompatibleExtractor(
        api_key="sk-test",
        base_url="https://llm.test/v1",
        max_retries=2,
    )
    docs = [
        RawDocument(source_doc="p2.pdf", text="later page", page_number=2),
        RawDocument(source_doc="p1.pdf", text="earlier page", page_number=1),
    ]
    chronology = await build_chronology(docs, extractor=extractor)
    assert route.call_count == 3
    assert [v.visit_date.isoformat() for v in chronology.visits] == ["2026-08-15", "2026-08-20"]
    assert all(v.extraction_source == "llm" for v in chronology.visits)
    assert chronology.total_billed_usd == Decimal("2310.50")


def test_transcript_intake_and_cli_end_to_end(tmp_path: Path):
    transcript = (
        "Caller: Jordan Rivera\n"
        "Date: August 14, 2026\n"
        "Accident: Rear-end motor vehicle collision\n"
        "Symptoms: neck pain, headache\n"
        "Police Report: Yes, filed at scene\n"
    )
    intake = extract_intake_from_transcript(transcript)
    assert intake.claimant_name == "Jordan Rivera"
    assert intake.incident_date.isoformat() == "2026-08-14"
    assert intake.initial_symptoms == ["neck pain", "headache"]
    assert intake.police_report_filed is True

    sample_dir = Path(__file__).resolve().parents[1] / "examples" / "sample_case"
    out_json = tmp_path / "out.json"
    out_md = tmp_path / "out.md"
    out_html = tmp_path / "out.html"

    exit_code = cli_main(
        [
            str(sample_dir),
            "--transcript",
            str(sample_dir / "intake_call.txt"),
            "--out",
            str(out_json),
            "--markdown",
            str(out_md),
            "--html",
            str(out_html),
        ]
    )
    assert exit_code == 0
    data = json.loads(out_json.read_text(encoding="utf-8"))
    assert len(data["visits"]) == 3
    assert data["total_billed_usd"] == "3450.00"
    assert "Medical-Legal Case Chronology" in out_md.read_text(encoding="utf-8")
    assert "<table>" in out_html.read_text(encoding="utf-8")
