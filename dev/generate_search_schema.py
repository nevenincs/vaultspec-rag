"""Generate the JSON Schema of one served search hit from the result models.

The monitor generates its search result types from this file, so the result
shape has one definition: the models in ``vaultspec_rag.search._models``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from vaultspec_rag.search._models import search_hit_json_schema

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "src" / "vaultspec_rag" / "search" / "search_hit.schema.json"


def render() -> str:
    """The schema file's exact contents."""
    return json.dumps(search_hit_json_schema(), indent=2, sort_keys=True) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    expected = render()
    if args.check:
        current = OUTPUT.read_text(encoding="utf-8") if OUTPUT.exists() else None
        if current != expected:
            print(f"stale: {OUTPUT.relative_to(ROOT)}")
            return 1
        print(f"current: {OUTPUT.relative_to(ROOT)}")
        return 0
    OUTPUT.write_text(expected, encoding="utf-8", newline="\n")
    print(f"generated: {OUTPUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
