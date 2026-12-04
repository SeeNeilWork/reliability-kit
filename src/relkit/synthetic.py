"""Synthetic claims rows for the fictional Sableford Family Medicine. No real people or PHI:
every identifier is obviously fake and generated from a fixed seed."""

from __future__ import annotations

import csv
import random
from datetime import date
from pathlib import Path

COLUMNS = [
    "claim_id",
    "patient_ref",
    "service_date",
    "provider_ref",
    "proc_code",
    "payer_id",
    "billed_amount",
    "claim_status",
]
_PROCS = ["DEMO-OV1", "DEMO-OV2", "DEMO-LAB", "DEMO-IMG", "DEMO-VAX"]
_PAYERS = ["PAYER-A", "PAYER-B", "PAYER-C", "PAYER-D", "PAYER-E"]


def generate_rows(count: int, seed: int, service_date: date) -> list[dict[str, str]]:
    rng = random.Random(seed)
    rows = []
    for i in range(1, count + 1):
        rows.append(
            {
                "claim_id": f"SFM-TEST-{seed:03d}-{i:05d}",
                "patient_ref": f"FAKE-PT-{rng.randint(1, 9999):04d}",
                "service_date": service_date.isoformat(),
                "provider_ref": f"FAKE-DR-{rng.randint(1, 12):02d}",
                "proc_code": rng.choice(_PROCS),
                # about 1% of rows have no payer yet, which is normal for this fake clinic
                "payer_id": "" if rng.random() < 0.01 else rng.choice(_PAYERS),
                "billed_amount": f"{rng.uniform(45, 650):.2f}",
                "claim_status": rng.choice(["ready", "ready", "ready", "hold"]),
            }
        )
    return rows


def write_extract(path: Path, count: int, seed: int, service_date: date) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = generate_rows(count, seed, service_date)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)
