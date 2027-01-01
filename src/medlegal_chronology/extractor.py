"""Async extraction, PDF ingestion, deduplication, and audit checks for medlegal packets."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

import httpx
from pypdf import PdfReader

from medlegal_chronology.models import (
    CaseAnomaly,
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
_CPT_LINE_RE = re.compile(r"(?im)^(?:CPT|Procedures?|Procedure Codes?)\s*:\s*(.+)$")
_CPT_CODE_RE = re.compile(r"\b(\d{5})\b")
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


def _extract_cpt_codes(text: str) -> list[str]:
    codes: set[str] = set()
    for match in _CPT_LINE_RE.findall(text):
        codes.update(_CPT_CODE_RE.findall(match))
    return sorted(codes)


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


_CLINICAL_MARKER_RE = re.compile(
    r"(?im)\b(?:DOS|Date of Service|Visit Date|Exam Date|Provider|Physician|"
    r"Clinician|Attending|Facility|Clinic|Hospital|Diagnosis|Assessment|CPT)\b|\$"
)


class RegexVisitExtractor:
    """Fast, zero-API extractor for structured or messy OCR/faxed clinical notes."""

    async def extract_visits(self, doc: RawDocument) -> list[MedicalVisit]:
        pages = re.split(r"\f|^---+\s*PAGE\s+\d+\s*---+$", doc.text, flags=re.MULTILINE)
        visits: list[MedicalVisit] = []
        for idx, page_text in enumerate(pages, start=doc.page_number):
            cleaned = page_text.strip()
            if not cleaned or not _CLINICAL_MARKER_RE.search(cleaned):
                continue
            visit_date = _extract_visit_date(cleaned)
            if visit_date is None:
                continue
            provider_match = _PROVIDER_RE.search(cleaned)
            facility_match = _FACILITY_RE.search(cleaned)
            provider = provider_match.group(1).strip() if provider_match else "Unknown Provider"
            facility = facility_match.group(1).strip() if facility_match else None
            icd10 = sorted(set(_ICD10_RE.findall(cleaned)))
            cpt_codes = _extract_cpt_codes(cleaned)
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
                    cpt_codes=cpt_codes,
                    billed_amount_usd=billed,
                    summary=summary,
                    source_doc=doc.source_doc,
                    page_number=idx,
                    extraction_source="regex",
                )
            )
        return visits


class OpenAICompatibleExtractor:
    """Async LLM visit extractor with bounded concurrency and 429/5xx retries."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str = "gpt-4o-mini",
        concurrency: int = 4,
        max_retries: int = 2,
        timeout: float = 30.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        resolved_key = (api_key or os.environ.get("OPENAI_API_KEY", "")).strip()
        if not resolved_key:
            raise ValueError("OPENAI_API_KEY is required for OpenAICompatibleExtractor")
        resolved_base = (
            base_url or os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
        ).rstrip("/")
        self._api_key = resolved_key
        self._base_url = resolved_base
        self._model = model
        self._semaphore = asyncio.Semaphore(concurrency)
        self._max_retries = max_retries
        self._timeout = timeout
        self._external_client = http_client

    async def extract_visits(self, doc: RawDocument) -> list[MedicalVisit]:
        prompt = (
            "Extract medical encounters from this clinical record page as JSON: "
            '{"visits":[{"visit_date":"YYYY-MM-DD","provider":"...","facility":"...|null",'
            '"specialty":"...","icd10_codes":[],"cpt_codes":[],"procedures":[],'
            '"billed_amount_usd":"0.00","summary":"..."}]}. Return only valid JSON.\n\n'
            f"Source: {doc.source_doc} (page {doc.page_number})\n{doc.text}"
        )
        payload: dict[str, Any] = {
            "model": self._model,
            "response_format": {"type": "json_object"},
            "temperature": 0,
            "messages": [{"role": "user", "content": prompt}],
        }
        headers = {"Authorization": f"Bearer {self._api_key}"}

        async with self._semaphore:
            raw_json = await self._post_with_retry(payload, headers)

        parsed = json.loads(raw_json)
        rows = parsed.get("visits", []) if isinstance(parsed, dict) else []
        visits: list[MedicalVisit] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            visits.append(
                MedicalVisit.model_validate(
                    {
                        **row,
                        "source_doc": doc.source_doc,
                        "page_number": doc.page_number,
                        "extraction_source": "llm",
                    }
                )
            )
        return visits

    async def _post_with_retry(self, payload: dict[str, Any], headers: dict[str, str]) -> str:
        owns_client = self._external_client is None
        client = self._external_client or httpx.AsyncClient(timeout=self._timeout)
        try:
            for attempt in range(self._max_retries + 1):
                resp = await client.post(
                    f"{self._base_url}/chat/completions", json=payload, headers=headers
                )
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < self._max_retries:
                    await asyncio.sleep(0.05 * (2**attempt))
                    continue
                resp.raise_for_status()
                body = resp.json()
                return str(body["choices"][0]["message"]["content"])
            raise RuntimeError("Exhausted retries contacting LLM endpoint")
        finally:
            if owns_client:
                await client.aclose()


def extract_intake_from_transcript(transcript: str) -> InjuryIntake:
    """Parse key accident-intake fields from a raw voice-call transcript."""
    name_match = re.search(
        r"(?im)(?:Caller|Claimant|Name)\s*:\s*([A-Za-z][A-Za-z .'-]+)", transcript
    )
    mech_match = re.search(r"(?im)(?:Accident|Incident|Mechanism)\s*:\s*(.+)", transcript)
    sym_match = re.search(r"(?im)(?:Symptoms|Pain|Injuries)\s*:\s*(.+)", transcript)
    incident_date = _extract_visit_date(transcript) or date.today()
    symptoms = (
        [s.strip() for s in re.split(r"[,;]", sym_match.group(1)) if s.strip()] if sym_match else []
    )
    police = bool(re.search(r"(?i)\bpolice\s+report\b.*\b(?:yes|filed|true)\b", transcript))
    return InjuryIntake(
        claimant_name=name_match.group(1).strip() if name_match else "Unknown Claimant",
        incident_date=incident_date,
        mechanism_of_injury=(
            mech_match.group(1).strip() if mech_match else "Reported personal injury"
        ),
        initial_symptoms=symptoms,
        police_report_filed=police,
    )


def _deduplicate_visits(visits: Sequence[MedicalVisit]) -> list[MedicalVisit]:
    by_fp: dict[str, MedicalVisit] = {}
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
        existing = by_fp.get(fingerprint)
        if existing is None:
            by_fp[fingerprint] = visit
            continue
        # Merge richer metadata when a re-faxed duplicate carries additional CPTs/specialty.
        by_fp[fingerprint] = existing.model_copy(
            update={
                "icd10_codes": sorted(set(existing.icd10_codes) | set(visit.icd10_codes)),
                "cpt_codes": sorted(set(existing.cpt_codes) | set(visit.cpt_codes)),
                "procedures": sorted(set(existing.procedures) | set(visit.procedures)),
                "specialty": (
                    visit.specialty
                    if existing.specialty == "general" and visit.specialty != "general"
                    else existing.specialty
                ),
                "summary": visit.summary
                if len(visit.summary) > len(existing.summary)
                else existing.summary,
            }
        )
    return list(by_fp.values())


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


def _detect_anomalies(
    visits: Sequence[MedicalVisit],
    intake: InjuryIntake | None,
) -> list[CaseAnomaly]:
    anomalies: list[CaseAnomaly] = []
    by_date_amount: dict[tuple[date, Decimal], list[MedicalVisit]] = defaultdict(list)

    for visit in visits:
        if intake is not None and visit.pre_incident:
            anomalies.append(
                CaseAnomaly(
                    kind="pre_incident_visit",
                    message=(
                        f"Visit with {visit.provider} occurred before incident date "
                        f"({intake.incident_date.isoformat()})"
                    ),
                    visit_date=visit.visit_date,
                    source_docs=[visit.source_doc],
                )
            )
        if visit.billed_amount_usd > Decimal("0.00"):
            by_date_amount[(visit.visit_date, visit.billed_amount_usd)].append(visit)

    for (visit_date, amount), group in sorted(by_date_amount.items()):
        if len(group) > 1:
            anomalies.append(
                CaseAnomaly(
                    kind="duplicate_charge",
                    message=(
                        f"{len(group)} visits share ${amount:,.2f} on {visit_date.isoformat()}; "
                        "verify for duplicate billing"
                    ),
                    visit_date=visit_date,
                    source_docs=sorted({v.source_doc for v in group}),
                )
            )
    return anomalies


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

    enriched: list[MedicalVisit] = []
    for visit in deduped:
        is_pre = intake is not None and visit.visit_date < intake.incident_date
        enriched.append(visit.model_copy(update={"pre_incident": is_pre}))

    ordered = sorted(enriched, key=lambda v: (v.visit_date, v.source_doc, v.page_number))

    post_incident = [v for v in ordered if not v.pre_incident]
    total_billed = sum((v.billed_amount_usd for v in post_incident), Decimal("0.00"))
    unique_codes = sorted({code for v in ordered for code in v.icd10_codes})
    unique_cpts = sorted({code for v in ordered for code in v.cpt_codes})
    gaps = _detect_gaps(
        post_incident, warning_days=warning_gap_days, critical_days=critical_gap_days
    )
    missing = _detect_missing_records(docs, post_incident)
    anomalies = _detect_anomalies(ordered, intake)

    return CaseChronology(
        intake=intake,
        visits=ordered,
        total_billed_usd=total_billed,
        unique_icd10_codes=unique_codes,
        unique_cpt_codes=unique_cpts,
        treatment_gaps=gaps,
        missing_records=missing,
        anomalies=anomalies,
    )


def _read_single_file(file: Path) -> list[RawDocument]:
    suffix = file.suffix.lower()
    if suffix == ".txt":
        return [RawDocument(source_doc=file.name, text=file.read_text(encoding="utf-8"))]
    if suffix == ".pdf":
        reader = PdfReader(str(file))
        return [
            RawDocument(
                source_doc=file.name,
                text=page.extract_text() or "",
                page_number=idx,
            )
            for idx, page in enumerate(reader.pages, start=1)
        ]
    return []


def load_documents(path: Path) -> list[RawDocument]:
    """Load `.txt` and `.pdf` medical records from a file or directory."""
    if path.is_file():
        docs = _read_single_file(path)
        if not docs:
            raise ValueError(f"Unsupported file type: {path.suffix}")
        return docs
    if path.is_dir():
        docs: list[RawDocument] = []
        for file in sorted(path.iterdir()):
            if file.is_file():
                docs.extend(_read_single_file(file))
        return docs
    raise FileNotFoundError(f"Input path does not exist: {path}")
