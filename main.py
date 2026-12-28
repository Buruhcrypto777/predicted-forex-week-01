#!/usr/bin/env python3
"""Offline sandbox entrypoint for the Muara FX Trend entry.

The grader runs this file with no network access. Its single job is to
hand over the bind receipt: copy PREDICTED.json, byte for byte, from the
mounted bot directory to the output directory. The live trading program
lives in python/bot.py and is never imported here.
"""

import json
import os
import sys
import tempfile
from pathlib import Path

MAX_RECEIPT_BYTES = 16_384


def find_receipt() -> Path:
    """Locate the bind receipt in the places the sandbox may put it."""
    candidates = [
        Path("/bot/PREDICTED.json"),
        Path(__file__).resolve().parent / "PREDICTED.json",
        Path.cwd() / "PREDICTED.json",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        "PREDICTED.json not found in /bot, beside main.py, or in the "
        "working directory"
    )


def output_path() -> Path:
    override = os.environ.get("OUTPUT_DIR", "").strip()
    directory = Path(override) if override else Path("/output")
    return directory / "PREDICTED.json"


def main() -> int:
    source = find_receipt()
    raw = source.read_bytes()
    if len(raw) > MAX_RECEIPT_BYTES:
        raise ValueError(
            f"PREDICTED.json is {len(raw)} bytes, over the "
            f"{MAX_RECEIPT_BYTES}-byte cap"
        )
    # Parse only to prove the receipt is well-formed JSON; the bytes
    # themselves are copied untouched so the output stays identical.
    json.loads(raw.decode("utf-8"))

    destination = output_path()
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Write to a sibling temp file and rename over the destination, so
    # a reader never sees a half-written receipt and a rerun always
    # lands on exactly the same bytes.
    handle, tmp_name = tempfile.mkstemp(
        dir=destination.parent, prefix=".PREDICTED.", suffix=".tmp"
    )
    try:
        with os.fdopen(handle, "wb") as tmp_file:
            tmp_file.write(raw)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        # mkstemp creates the temp file mode 0600; the grader needs
        # the handed-over receipt world-readable (0644).
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, destination)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # keep the sandbox log to one clear line
        print(f"main.py: {exc}", file=sys.stderr)
        raise SystemExit(1)
