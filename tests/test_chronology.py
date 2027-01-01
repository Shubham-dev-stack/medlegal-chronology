import json
from decimal import Decimal
from pathlib import Path

from medlegal_chronology import (
    InjuryIntake,
    RawDocument,
    build_chronology,
)
from medlegal_chronology.cli import main as cli_main


async def test_build_chronology_dedupes_sorts_and_flags_gaps_and_missing():
    er_doc = RawDocument(
        source_doc="01_er_fax.txt",
        text=(
            "FAX RECEIVED 08/15/2026\n"
            "Date of Service: 08/14/2026\n"
            "Facility: Bellevue Emergency Department\n"
            "Provider: Dr. Elena Vance, MD\n"
            "Specialty: Emergency\n"
            "Diagnosis: S13.4XXA, M54.50\n"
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
            "Total Billed: $650.00\n"
        ),
    )
    intake = InjuryIntake(
        claimant_name="Jordan Rivera",
        incident_date="2026-08-14",  # type: ignore[arg-type]
        mechanism_of_injury="Rear-end MVC",
    )

    chronology = await build_chronology([pt_and_dup_doc, er_doc], intake=intake)

    assert len(chronology.visits) == 3
    assert [v.visit_date.isoformat() for v in chronology.visits] == [
        "2026-08-14",
        "2026-08-25",
        "2026-10-12",
    ]
    assert chronology.total_billed_usd == Decimal("3450.00")
    assert chronology.unique_icd10_codes == ["M51.26", "M54.2", "M54.50", "S13.4XXA"]

    assert len(chronology.treatment_gaps) == 1
    assert chronology.treatment_gaps[0].gap_days == 48
    assert chronology.treatment_gaps[0].severity == "critical"

    assert len(chronology.missing_records) == 1
    assert chronology.missing_records[0].referenced_record == "MRI / Imaging"

    md = chronology.to_markdown()
    assert "Jordan Rivera" in md
    assert "$3,450.00" in md
    assert "CRITICAL" in md
    assert "MRI / Imaging" in md


async def test_warning_gap_threshold():
    docs = [
        RawDocument(
            source_doc="a.txt",
            text="DOS: 2026-01-01\nProvider: Dr. A\nTotal Billed: $100.00\n",
        ),
        RawDocument(
            source_doc="b.txt",
            text="DOS: 2026-01-26\nProvider: Dr. B\nTotal Billed: $200.00\n",
        ),
    ]
    chronology = await build_chronology(docs, warning_gap_days=21, critical_gap_days=45)
    assert len(chronology.treatment_gaps) == 1
    assert chronology.treatment_gaps[0].gap_days == 25
    assert chronology.treatment_gaps[0].severity == "warning"


def test_cli_end_to_end(tmp_path: Path):
    sample_dir = Path(__file__).resolve().parents[1] / "examples" / "sample_case"
    out_json = tmp_path / "out.json"
    out_md = tmp_path / "out.md"

    exit_code = cli_main(
        [
            str(sample_dir),
            "--intake",
            str(sample_dir / "intake.json"),
            "--out",
            str(out_json),
            "--markdown",
            str(out_md),
        ]
    )
    assert exit_code == 0
    data = json.loads(out_json.read_text(encoding="utf-8"))
    assert len(data["visits"]) == 3
    assert data["total_billed_usd"] == "3450.00"
    assert "Medical-Legal Case Chronology" in out_md.read_text(encoding="utf-8")
