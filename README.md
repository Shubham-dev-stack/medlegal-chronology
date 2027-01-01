# medlegal-chronology

Async Python pipeline for turning messy OCR/faxed medical records and personal-injury intake data into structured case chronologies.

## What It Solves

Personal-injury and mass-tort packets arrive as multi-page faxes with inconsistent date formats, duplicate pages, scattered billing amounts, and unfulfilled referrals. `medlegal-chronology` normalizes and validates them into a single auditable timeline:

- Concurrent document extraction behind a pluggable `VisitExtractor` protocol (zero-dependency regex/heuristic parser included; drop in an async LLM extractor anytime)
- SHA-256 visit fingerprinting to drop duplicate faxed pages
- Chronological sorting, ICD-10 aggregation, and total billed calculation (`Decimal`)
- Treatment-gap detection (`warning` >= 21 days, `critical` >= 45 days)
- Missing-record flagging when notes reference an MRI or specialist referral absent from the packet
- JSON and Markdown chronology export via CLI or Python API

## Quickstart

```bash
uv sync --group dev --python python
uv run medlegal-chronology examples/sample_case --intake examples/sample_case/intake.json --markdown chronology.md
```

## Tests & Lint

```bash
uv run pytest -v
uv run ruff check .
```
