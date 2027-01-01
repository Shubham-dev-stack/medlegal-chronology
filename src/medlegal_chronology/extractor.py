"""Async extraction, deduplication, and chronology analysis for medlegal packets."""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Protocol

from medlegal_chronology.models import (
    CaseChronology,
    InjuryIntake,
    MedicalVisit,
    MissingRecordFlag,
    TreatmentGap,
)

_DATE_PATTERNS = (
    (re.compile(r"\b(\d{4}-\d{2}-\d{2})\b"), "%Y-%m-%d"),
    (re.compile(r"\b(\d{1,2}/\d{1,2}/\d{4})\b"), "%m/%d/%Y"),
    (re.compile(r"\b([A-Za-z]{3,9}\s+\d{1,2},\s+\d{4})\b"), None),
)
_ICD10_RE = re.compile(r"\b([A-TV-Z][0-9]{2}(?:\.[0-9A-TV-Z]{1,4})?)\b")
_AMOUNT_RE = re.compile(r"\$\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{2})?)")
_PROVIDER_RE = re.compile(r"(?im)^(?:Provider|Physician|Clinician|Attending)\s*:\s*(.+)$")
_FACILITY_RE = re.compile(r"(?im)^(?:Facility|Clinic|Hospital)\s*:\s*(.+)$")
_SPECIALTY_RE = re.compile(r"(?im)^(?:Specialty|Department)\s*:\s*(.+)$")
_REFERRAL_PATTERNS = (
    ("MRI / Imaging", re.compile(r"(?i)\b(?:ordered|order(?:ed)?\s+for)\s+(?:an?\s+)?MRI\b")),
    ("Orthopedic consult", re.compile(r"(?i)\brefer(?:red)?\s+to\s+orthopedic(?:s)?\b")),
    ("Physical therapy", re.compile(r"(?i)\brefer(?:red)?\s+to\s+physical\s+therapy\b")),
    ("Neurology consult", re.compile(r"(?i)\brefer(?:red)?\s+to\s+neurolog(?:y|ist)\b")),
)


@dataclass(frozen=True)
class RawDocument:
    source_doc: str
    text: str
    page_number: int = 1


class VisitExtractor(Protocol):
    """Pluggable async extractor (deterministic regex default or LLM-backed)."""

    async def extract_visits(self, doc: RawDocument) -> list[MedicalVisit]: ...


def _parse_date(raw: str) -> date | None:
    text = raw.strip()
    for pattern, fmt in _DATE_PATTERNS:
        m = pattern.search(text)
        if not m:
            continue
        token = m.group(1)
        if fmt is not None:
            try:
                return datetime.strptime(token, fmt).date()
            except ValueError:
                continue
        for month_fmt in ("%b %d, %Y", "%B %d, %Y"):
            try:
                return datetime.strptime(token, month_fmt).date()
            except ValueError:
                continue
    return None


def _extract_visit_date(text: str) -> date | None:
    for line in text.splitlines():
        if re.search(r"(?i)\b(?:DOS|Date of Service|Visit Date|Exam Date|Date)\b", line):
            parsed = _parse_date(line)
            if parsed is not None:
                return parsed
    return _parse_date(text)


def _extract_billed(text: str) -> Decimal:
    for line in text.splitlines():
        if re.search(r"(?i)\b(?:Total Billed|Billed|Charges|Amount Due)\b", line):
            m = _AMOUNT_RE.search(line)
            if m:
                return Decimal(m.group(1).replace(",", ""))
    amounts = [Decimal(m.replace(",", "")) for m in _AMOUNT_RE.findall(text)]
    return max(amounts) if amounts else Decimal("0.00")


def _infer_specialty(text: str) -> str:
    m = _SPECIALTY_RE.search(text)
    if m:
        return m.group(1).strip().lower()
    lower = text.lower()
    for keyword, label in (
        ("emergency", "emergency"),
        ("radiology", "imaging"),
        ("mri", "imaging"),
        ("orthopedic", "orthopedics"),
        ("physical therapy", "physical therapy"),
        ("chiropractic", "chiropractic"),
        ("neurology", "neurology"),
    ):
        if keyword in lower:
            return label
    return "general"


class RegexVisitExtractor:
    """Fast, zero-dependency extractor for structured or messy OCR/faxed clinical notes."""

    async def extract_visits(self, doc: RawDocument) -> list[MedicalVisit]:
        # Split multi-page packets by form-feed or explicit fax page markers.
        pages = re.split(r"\f|^---+\s*PAGE\s+\d+\s*---+$", doc.text, flags=re.MULTILINE)
        visits: list[MedicalVisit] = []
        for idx, page_text in enumerate(pages, start=doc.page_number):
            cleaned = page_text.strip()
            if not cleaned:
                continue
            visit_date = _extract_visit_date(cleaned)
            if visit_date is None:
                continue
            provider_match = _PROVIDER_RE.search(cleaned)
            facility_match = _FACILITY_RE.search(cleaned)
            provider = provider_match.group(1).strip() if provider_match else "Unknown Provider"
            facility = facility_match.group(1).strip() if facility_match else None
            icd10 = sorted(set(_ICD10_RE.findall(cleaned)))
            billed = _extract_billed(cleaned)
            specialty = _infer_specialty(cleaned)
            summary_lines = [
                ln.strip()
                for ln in cleaned.splitlines()
                if ln.strip() and not ln.strip().upper().startswith("FAX ")
            ]
            summary = " ".join(summary_lines[:4])[:280]
            visits.append(
                MedicalVisit(
                    visit_date=visit_date,
                    provider=provider,
                    facility=facility,
                    specialty=specialty,
                    icd10_codes=icd10,
                    billed_amount_usd=billed,
                    summary=summary,
                    source_doc=doc.source_doc,
                    page_number=idx,
                )
            )
        return visits


def _deduplicate_visits(visits: Sequence[MedicalVisit]) -> list[MedicalVisit]:
    seen: set[str] = set()
    unique: list[MedicalVisit] = []
    for visit in visits:
        fingerprint = hashlib.sha256(
            "|".join(
                [
                    visit.visit_date.isoformat(),
                    visit.provider.lower(),
                    (visit.facility or "").lower(),
                    str(visit.billed_amount_usd),
                    ",".join(visit.icd10_codes),
                ]
            ).encode("utf-8")
        ).hexdigest()
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        unique.append(visit)
    return unique


def _detect_gaps(
    visits: Sequence[MedicalVisit],
    *,
    warning_days: int = 21,
    critical_days: int = 45,
) -> list[TreatmentGap]:
    gaps: list[TreatmentGap] = []
    for prev, curr in zip(visits, visits[1:]):
        delta = (curr.visit_date - prev.visit_date).days
        if delta >= critical_days:
            gaps.append(
                TreatmentGap(
                    start_date=prev.visit_date,
                    end_date=curr.visit_date,
                    gap_days=delta,
                    severity="critical",
                )
            )
        elif delta >= warning_days:
            gaps.append(
                TreatmentGap(
                    start_date=prev.visit_date,
                    end_date=curr.visit_date,
                    gap_days=delta,
                    severity="warning",
                )
            )
    return gaps


def _detect_missing_records(
    docs: Sequence[RawDocument],
    visits: Sequence[MedicalVisit],
) -> list[MissingRecordFlag]:
    present_specialties = {v.specialty.lower() for v in visits}
    flags: list[MissingRecordFlag] = []
    seen: set[str] = set()
    for doc in docs:
        doc_date = _extract_visit_date(doc.text) or (
            visits[0].visit_date if visits else date.today()
        )
        for label, pattern in _REFERRAL_PATTERNS:
            if not pattern.search(doc.text):
                continue
            expected_specialty = {
                "MRI / Imaging": "imaging",
                "Orthopedic consult": "orthopedics",
                "Physical therapy": "physical therapy",
                "Neurology consult": "neurology",
            }[label]
            if expected_specialty not in present_specialties and label not in seen:
                seen.add(label)
                flags.append(
                    MissingRecordFlag(
                        referenced_record=label,
                        source_doc=doc.source_doc,
                        visit_date=doc_date,
                    )
                )
    return flags


async def build_chronology(
    docs: Sequence[RawDocument],
    *,
    intake: InjuryIntake | None = None,
    extractor: VisitExtractor | None = None,
    warning_gap_days: int = 21,
    critical_gap_days: int = 45,
) -> CaseChronology:
    """Extract visits concurrently across documents and assemble a deduplicated chronology."""
    worker = extractor or RegexVisitExtractor()
    batches = await asyncio.gather(*(worker.extract_visits(doc) for doc in docs))
    raw_visits = [visit for batch in batches for visit in batch]
    deduped = _deduplicate_visits(raw_visits)
    ordered = sorted(deduped, key=lambda v: (v.visit_date, v.source_doc, v.page_number))

    total_billed = sum((v.billed_amount_usd for v in ordered), Decimal("0.00"))
    unique_codes = sorted({code for v in ordered for code in v.icd10_codes})
    gaps = _detect_gaps(ordered, warning_days=warning_gap_days, critical_days=critical_gap_days)
    missing = _detect_missing_records(docs, ordered)

    return CaseChronology(
        intake=intake,
        visits=ordered,
        total_billed_usd=total_billed,
        unique_icd10_codes=unique_codes,
        treatment_gaps=gaps,
        missing_records=missing,
    )


def load_documents(path: Path) -> list[RawDocument]:
    if path.is_file():
        return [RawDocument(source_doc=path.name, text=path.read_text(encoding="utf-8"))]
    if path.is_dir():
        docs: list[RawDocument] = []
        for file in sorted(path.glob("*.txt")):
            docs.append(RawDocument(source_doc=file.name, text=file.read_text(encoding="utf-8")))
        return docs
    raise FileNotFoundError(f"Input path does not exist: {path}")
