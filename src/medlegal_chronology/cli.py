"""CLI entrypoint for medlegal-chronology."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from medlegal_chronology.extractor import build_chronology, load_documents
from medlegal_chronology.models import InjuryIntake


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="medlegal-chronology",
        description="Build a structured medical-legal chronology from OCR/faxed records.",
    )
    parser.add_argument("input_path", type=Path, help="Path to a .txt record or folder of records")
    parser.add_argument("--intake", type=Path, default=None, help="Optional intake JSON file")
    parser.add_argument(
        "--gap-days", type=int, default=21, help="Warning threshold for treatment gaps"
    )
    parser.add_argument("--out", type=Path, default=None, help="Write JSON chronology to file")
    parser.add_argument("--markdown", type=Path, default=None, help="Write Markdown report to file")
    args = parser.parse_args(argv)

    docs = load_documents(args.input_path)
    intake = (
        InjuryIntake.model_validate_json(args.intake.read_text(encoding="utf-8"))
        if args.intake
        else None
    )
    chronology = asyncio.run(build_chronology(docs, intake=intake, warning_gap_days=args.gap_days))
    if args.out:
        args.out.write_text(chronology.model_dump_json(indent=2), encoding="utf-8")
    if args.markdown:
        args.markdown.write_text(chronology.to_markdown(), encoding="utf-8")
    if not args.out and not args.markdown:
        print(json.dumps(json.loads(chronology.model_dump_json()), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
