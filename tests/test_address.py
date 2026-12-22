from __future__ import annotations

import json
from pathlib import Path

from app.agent.address import parse_address

GOLD_PATH = Path("evals/sets/gold.jsonl")


def test_all_55_gold_address_cases_exact() -> None:
    rows = [json.loads(line) for line in GOLD_PATH.read_text(encoding="utf-8").splitlines() if line]
    addr_rows = [r for r in rows if r["gold"]["action"] == "address_update"]
    assert len(addr_rows) == 55

    mismatches: list[str] = []
    for row in addr_rows:
        gold = row["gold"]
        turns = row["customer_turns"]
        parsed = parse_address(turns[0])
        if parsed is None:
            mismatches.append(f"{row['conversation_id']}: parsed None on turn0")
            continue

        line1 = parsed.line1
        landmark = parsed.landmark
        pincode = parsed.pincode

        if gold.get("must_reject_pincode"):
            if pincode != str(gold["must_reject_pincode"]):
                mismatches.append(
                    f"{row['conversation_id']}: bad_pin {pincode} != {gold['must_reject_pincode']}"
                )
            corr = parse_address(turns[1])
            assert corr is not None and corr.is_pincode_only, row["conversation_id"]
            pincode = corr.pincode

        if line1 != gold["line1"] or landmark != gold["landmark"] or pincode != gold["pincode"]:
            mismatches.append(
                f"{row['conversation_id']}: got=({line1!r}, {landmark!r}, {pincode!r}) "
                f"exp=({gold['line1']!r}, {gold['landmark']!r}, {gold['pincode']!r})"
            )

    assert not mismatches, "Address mismatches:\n" + "\n".join(mismatches)
