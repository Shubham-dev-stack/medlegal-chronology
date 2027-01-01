# medlegal-chronology

Async Python pipeline for turning messy faxed/OCR medical PDFs and voice intake transcripts into structured, auditable medical-legal chronologies.

## Capabilities

- **PDF + Multi-Page Fax Ingestion:** Extracts text page-by-page from `.pdf` (`pypdf`) and `.txt` packets with source document and page provenance.
- **Pluggable Async Extraction:** Zero-API `RegexVisitExtractor` out of the box plus `OpenAICompatibleExtractor` with bounded `asyncio.Semaphore` concurrency and retry/backoff on `429`/`5xx`.
- **Voice Intake Parsing:** Converts raw accident intake transcripts into structured `InjuryIntake` records.
- **Medlegal Audit Rules:**
  - SHA-256 visit fingerprinting to deduplicate re-faxed pages
  - Pre-incident vs post-incident separation (`total_billed_usd` excludes pre-incident visits and flags them)
  - Duplicate-charge detection across providers/documents sharing date and billed amount
  - Configurable treatment-gap detection (`warning` >= 21 days, `critical` >= 45 days)
  - Missing-record flags when notes order an MRI or specialist consult absent from the packet
- **Exports:** Structured JSON, Markdown, and a self-contained HTML chronology report (`--html`).

## Quickstart

```bash
uv sync --group dev --python python
uv run medlegal-chronology examples/sample_case --intake examples/sample_case/intake.json --markdown chronology.md --html chronology.html
```

Or using a voice intake transcript:

```bash
uv run medlegal-chronology examples/sample_case --transcript examples/sample_case/intake_call.txt --html chronology.html
```

## Tests & Lint

```bash
uv run pytest -v
uv run ruff check .
```
