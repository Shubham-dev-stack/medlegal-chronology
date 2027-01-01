"""Pydantic models for medlegal intake, medical-record extraction, and chronologies."""

from __future__ import annotations

import html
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
    cpt_codes: list[str] = Field(default_factory=list)
    procedures: list[str] = Field(default_factory=list)
    billed_amount_usd: Decimal = Decimal("0.00")
    summary: str
    source_doc: str
    page_number: int = 1
    pre_incident: bool = False
    extraction_source: Literal["regex", "llm"] = "regex"


class TreatmentGap(BaseModel):
    start_date: date
    end_date: date
    gap_days: int
    severity: Literal["warning", "critical"]


class MissingRecordFlag(BaseModel):
    referenced_record: str
    source_doc: str
    visit_date: date


class CaseAnomaly(BaseModel):
    kind: Literal["pre_incident_visit", "duplicate_charge", "unitemized_bill"]
    message: str
    visit_date: date
    source_docs: list[str] = Field(default_factory=list)


class CaseChronology(BaseModel):
    intake: InjuryIntake | None = None
    visits: list[MedicalVisit] = Field(default_factory=list)
    total_billed_usd: Decimal = Decimal("0.00")
    unique_icd10_codes: list[str] = Field(default_factory=list)
    unique_cpt_codes: list[str] = Field(default_factory=list)
    treatment_gaps: list[TreatmentGap] = Field(default_factory=list)
    missing_records: list[MissingRecordFlag] = Field(default_factory=list)
    anomalies: list[CaseAnomaly] = Field(default_factory=list)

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
                f"- **CPT Codes:** {', '.join(self.unique_cpt_codes) or 'None'}",
                f"- **Treatment Gaps:** {len(self.treatment_gaps)}",
                f"- **Missing Record Flags:** {len(self.missing_records)}",
                f"- **Anomalies:** {len(self.anomalies)}",
                "",
                "## Timeline",
                "",
                "| Date | Provider / Facility | Specialty | ICD-10 | CPT | Billed | Source |",
                "|---|---|---|---|---|---|---|",
            ]
        )
        for v in self.visits:
            who = f"{v.provider} ({v.facility})" if v.facility else v.provider
            icd = ", ".join(v.icd10_codes) or "-"
            cpt = ", ".join(v.cpt_codes) or "-"
            tag = " *(pre-incident)*" if v.pre_incident else ""
            lines.append(
                f"| {v.visit_date.isoformat()}{tag} | {who} | {v.specialty} | "
                f"{icd} | {cpt} | ${v.billed_amount_usd:,.2f} | {v.source_doc} p.{v.page_number} |"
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
        if self.anomalies:
            lines.extend(["", "## Billing & Timeline Anomalies", ""])
            for a in self.anomalies:
                docs = ", ".join(a.source_docs)
                lines.append(f"- **{a.kind}** ({a.visit_date.isoformat()}): {a.message} [{docs}]")
        return "\n".join(lines) + "\n"

    def to_html(self) -> str:
        """Render a self-contained HTML chronology report for legal review."""
        esc = html.escape
        intake_block = ""
        if self.intake is not None:
            symptoms = ", ".join(esc(s) for s in self.intake.initial_symptoms) or "None"
            intake_block = (
                "<section class='card'>"
                f"<h2>{esc(self.intake.claimant_name)}</h2>"
                f"<p><strong>Incident Date:</strong> {esc(self.intake.incident_date.isoformat())} "
                f"&middot; <strong>Mechanism:</strong> {esc(self.intake.mechanism_of_injury)}</p>"
                f"<p><strong>Initial Symptoms:</strong> {symptoms}</p>"
                "</section>"
            )

        rows = []
        for v in self.visits:
            who = f"{v.provider} ({v.facility})" if v.facility else v.provider
            badge = "<span class='pill warn'>Pre-incident</span> " if v.pre_incident else ""
            rows.append(
                "<tr>"
                f"<td>{badge}{esc(v.visit_date.isoformat())}</td>"
                f"<td>{esc(who)}</td>"
                f"<td>{esc(v.specialty)}</td>"
                f"<td>{esc(', '.join(v.icd10_codes) or '-')}</td>"
                f"<td>{esc(', '.join(v.cpt_codes) or '-')}</td>"
                f"<td>${v.billed_amount_usd:,.2f}</td>"
                f"<td>{esc(v.source_doc)} p.{v.page_number}</td>"
                "</tr>"
            )

        flags: list[str] = []
        for g in self.treatment_gaps:
            flags.append(
                f"<li><strong>Gap ({esc(g.severity.upper())}):</strong> {g.gap_days} days "
                f"({esc(g.start_date.isoformat())} to {esc(g.end_date.isoformat())})</li>"
            )
        for m in self.missing_records:
            flags.append(
                f"<li><strong>Missing record:</strong> {esc(m.referenced_record)} "
                f"referenced in <code>{esc(m.source_doc)}</code></li>"
            )
        for a in self.anomalies:
            flags.append(
                f"<li><strong>{esc(a.kind)}:</strong> {esc(a.message)} "
                f"({esc(', '.join(a.source_docs))})</li>"
            )
        flags_html = (
            f"<section class='card'><h3>Audit Flags</h3><ul>{''.join(flags)}</ul></section>"
            if flags
            else ""
        )

        return (
            "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            "<title>Medlegal Case Chronology</title>"
            "<style>"
            "body{font-family:system-ui,-apple-system,sans-serif;max-width:1040px;"
            "margin:32px auto;padding:0 20px;color:#111827;background:#f9fafb;}"
            ".card{background:#fff;border:1px solid #e5e7eb;border-radius:10px;"
            "padding:18px 20px;margin-bottom:18px;}"
            ".stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));"
            "gap:12px;margin-bottom:18px;}"
            ".stat{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:14px;}"
            ".stat small{color:#6b7280;display:block;font-size:12px;}"
            ".stat strong{font-size:20px;}"
            "table{width:100%;border-collapse:collapse;background:#fff;border:1px solid #e5e7eb;}"
            "th,td{padding:10px 12px;border-bottom:1px solid #e5e7eb;"
            "text-align:left;font-size:14px;}"
            "th{background:#f3f4f6;font-weight:600;}"
            ".pill{display:inline-block;padding:2px 6px;border-radius:4px;font-size:11px;}"
            ".warn{background:#fef3c7;color:#92400e;}"
            "</style></head><body>"
            "<h1>Medical-Legal Case Chronology</h1>"
            f"{intake_block}"
            "<div class='stats'>"
            f"<div class='stat'><small>Visits</small><strong>{len(self.visits)}</strong></div>"
            f"<div class='stat'><small>Total Billed</small>"
            f"<strong>${self.total_billed_usd:,.2f}</strong></div>"
            f"<div class='stat'><small>Treatment Gaps</small>"
            f"<strong>{len(self.treatment_gaps)}</strong></div>"
            f"<div class='stat'><small>Missing / Anomalies</small>"
            f"<strong>{len(self.missing_records) + len(self.anomalies)}</strong></div>"
            "</div>"
            f"{flags_html}"
            "<table><thead><tr><th>Date</th><th>Provider / Facility</th><th>Specialty</th>"
            "<th>ICD-10</th><th>CPT</th><th>Billed</th><th>Source</th></tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table>"
            "</body></html>"
        )
