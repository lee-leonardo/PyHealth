"""Fetch 18 public PTB-XL 1.0.3 ECGs for the HeartLang CLI smoke test.

This label-selected subset exercises all ten folds and five outputs. Never use
it to estimate performance. Source: https://physionet.org/content/ptb-xl/1.0.3/
"""

import argparse
import csv
import io
import re
from pathlib import Path
from urllib.request import urlopen

MIRROR = "https://physionet-open.s3.amazonaws.com/ptb-xl/1.0.3/"
# One ECG per training fold, then one per superclass in validation and test.
ECGS = (96, 319, 1, 22, 154, 750, 594, 12, 41, 30, 8, 10, 26, 65, 1219, 63, 9, 116)


def fetch(name: str) -> bytes:
    with urlopen(MIRROR + name, timeout=60) as response:
        return response.read()


def prepare(root: Path) -> None:
    """Write a subset to a new directory, never over an existing cohort."""
    root.mkdir(parents=True, exist_ok=False)
    reader = csv.DictReader(io.StringIO(fetch("ptbxl_database.csv").decode()))
    records = {int(row["ecg_id"]): row for row in reader if int(row["ecg_id"]) in ECGS}
    (root / "scp_statements.csv").write_bytes(fetch("scp_statements.csv"))
    for ecg in ECGS:
        name = records[ecg]["filename_lr"]
        if not re.fullmatch(r"records100/[0-9]+/[0-9]+_lr", name):
            raise ValueError("Unexpected PTB-XL record path")
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        for ext in (".hea", ".dat"):
            (root / (name + ext)).write_bytes(fetch(name + ext))
    with (root / "ptbxl_database.csv").open(
        "w", newline="", encoding="utf-8"
    ) as stream:
        writer = csv.DictWriter(stream, fieldnames=reader.fieldnames)
        writer.writeheader()
        writer.writerows(records[ecg] for ecg in ECGS)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    prepare(parser.parse_args().destination)
