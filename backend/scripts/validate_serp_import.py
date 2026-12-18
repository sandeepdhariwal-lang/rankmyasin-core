"""Validate a manual SERP import JSON file without writing to production."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from app.serp_import import parse_manual_serp_import
from app.serp_normalizer import SerpContractError


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate a manual organic SERP import.")
    parser.add_argument("--input", required=True, help="Path to a version-1 manual import JSON file")
    args = parser.parse_args()

    path = Path(args.input).expanduser()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        imported = parse_manual_serp_import(payload)
    except (OSError, json.JSONDecodeError, SerpContractError) as exc:
        print(json.dumps({"valid": False, "error": str(exc)}, indent=2))
        return 2

    snapshot = imported.snapshot
    output = {
        "valid": True,
        "persisted": False,
        "message": "Validated only. No database or production data was changed.",
        "source": snapshot.source,
        "source_reference": imported.source_reference,
        "import_checksum": imported.import_checksum,
        "keyword": snapshot.keyword,
        "marketplace": snapshot.marketplace,
        "captured_at": snapshot.captured_at.isoformat(),
        "search_location": imported.search_location,
        "language_code": imported.language_code,
        "device": imported.device,
        "pages_checked": list(snapshot.pages_checked),
        "organic_depth": snapshot.organic_depth,
        "ranks": {
            asin: {
                "organic_rank": rank.organic_rank,
                "presence": rank.presence,
            }
            for asin, rank in snapshot.ranks.items()
        },
    }
    print(json.dumps(output, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
