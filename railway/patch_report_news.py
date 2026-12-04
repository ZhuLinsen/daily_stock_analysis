"""Wire the report evidence helper into the pinned DSA v3.35 history service."""

import argparse
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()

    source = args.source.read_text(encoding="utf-8")
    anchor = "from src.services.run_diagnostics import build_run_diagnostic_summary\n"
    original = "            return self.get_news_intel(query_id=record.query_id, limit=limit)\n"
    replacement = (
        "            original = self.get_news_intel(query_id=record.query_id, limit=limit)\n"
        "            return merge_report_news(record, original, limit)\n"
    )
    if source.count(anchor) != 1 or source.count(original) != 2:
        raise SystemExit("The pinned DSA history news integration has changed")

    patched = source.replace(anchor, anchor + "from src.services.report_news import merge_report_news\n", 1)
    patched = patched.replace(original, replacement)
    compile(patched, str(args.source), "exec")
    args.output.write_text(patched, encoding="utf-8")


if __name__ == "__main__":
    main()
