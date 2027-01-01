"""Pydantic models for medlegal intake and medical-record chronologies."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field


class InjuryIntake(BaseModel):
    claimant_name: str
    incident_date: date
    mechanism_of_injury: str
    initial_symptoms: list[str] = Field(default_factory=list)
    police_report_filed: bool = False
    fault_notes: str | None = None


class MedicalVisit(BaseModel):
    visit_date: date
    provider: str
    facility: str | None = None
    specialty: str = "general"
    icd10_codes: list[str] = Field(default_factory=list)
    procedures: list[str] = Field(default_factory=list)
    billed_amount_usd: Decimal = Decimal("0.00")
    summary: str
    source_doc: str
    page_number: int = 1


class TreatmentGap(BaseModel):
    start_date: date
    end_date: date
    gap_days: int
    severity: Literal["warning", "critical"]


class MissingRecordFlag(BaseModel):
    referenced_record: str
    source_doc: str
    visit_date: date


class CaseChronology(BaseModel):
    intake: InjuryIntake | None = None
    visits: list[MedicalVisit] = Field(default_factory=list)
    total_billed_usd: Decimal = Decimal("0.00")
    unique_icd10_codes: list[str] = Field(default_factory=list)
    treatment_gaps: list[TreatmentGap] = Field(default_factory=list)
    missing_records: list[MissingRecordFlag] = Field(default_factory=list)

    def to_markdown(self) -> str:
        lines: list[str] = ["# Medical-Legal Case Chronology", ""]
        if self.intake is not None:
            lines.extend(
                [
                    f"**Claimant:** {self.intake.claimant_name}  ",
                    f"**Incident Date:** {self.intake.incident_date.isoformat()}  ",
                    f"**Mechanism:** {self.intake.mechanism_of_injury}",
                    "",
                ]
            )
        lines.extend(
            [
                f"- **Total Visits:** {len(self.visits)}",
                f"- **Total Billed:** ${self.total_billed_usd:,.2f}",
                f"- **ICD-10 Codes:** {', '.join(self.unique_icd10_codes) or 'None'}",
                f"- **Treatment Gaps:** {len(self.treatment_gaps)}",
                f"- **Missing Record Flags:** {len(self.missing_records)}",
                "",
                "## Timeline",
                "",
                "| Date | Provider / Facility | Specialty | ICD-10 | Billed | Source |",
                "|---|---|---|---|---|---|",
            ]
        )
        for v in self.visits:
            who = f"{v.provider} ({v.facility})" if v.facility else v.provider
            codes = ", ".join(v.icd10_codes) or "-"
            lines.append(
                f"| {v.visit_date.isoformat()} | {who} | {v.specialty} | "
                f"{codes} | ${v.billed_amount_usd:,.2f} | {v.source_doc} p.{v.page_number} |"
            )
        if self.treatment_gaps:
            lines.extend(["", "## Treatment Gaps", ""])
            for g in self.treatment_gaps:
                lines.append(
                    f"- **{g.severity.upper()}**: {g.gap_days} days "
                    f"({g.start_date.isoformat()} to {g.end_date.isoformat()})"
                )
        if self.missing_records:
            lines.extend(["", "## Potential Missing Records", ""])
            for m in self.missing_records:
                lines.append(
                    f"- {m.referenced_record} (referenced in `{m.source_doc}` "
                    f"on {m.visit_date.isoformat()})"
                )
        return "\n".join(lines) + "\n"
