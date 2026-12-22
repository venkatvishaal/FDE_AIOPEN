from __future__ import annotations

import argparse

from app.config import get_settings
from app.db.repo import mark_sample_ndrs


def main() -> None:
    parser = argparse.ArgumentParser(description="Mark sample NDRs and print chat links.")
    parser.add_argument("--tenant", default="sample", help="Label for seeded sample subset")
    parser.add_argument("--limit", type=int, default=30, help="Number of NDRs to mark as sample")
    args = parser.parse_args()

    settings = get_settings()
    base_url = settings.BASE_URL.rstrip("/")
    rows = mark_sample_ndrs(limit=args.limit)
    print(f"Marked {len(rows)} NDRs as sample (tenant label: {args.tenant})")
    for row in rows:
        print(f"{base_url}/c/{row['token']}")


if __name__ == "__main__":
    main()
