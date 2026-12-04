"""Example: a fake nightly claims extract wrapped with relkit.

Run it from the repo root:  python examples/nightly_extract.py
Then check on it with:      relkit -c examples/relkit.yaml status
"""

from datetime import date, timedelta
from pathlib import Path

from relkit import run
from relkit.synthetic import write_extract

HERE = Path(__file__).parent

with run("nightly-extract", config=HERE / "relkit.yaml") as r:
    yesterday = date.today() - timedelta(days=1)
    r.rows = write_extract(
        HERE / "out" / "sableford-claims.csv", 400, seed=7, service_date=yesterday
    )

print(f"nightly-extract finished: {r.status}, {r.rows} rows")
