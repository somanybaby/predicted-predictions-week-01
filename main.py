#!/usr/bin/env python3
"""Copy the entry's PREDICTED.json into the competition output directory."""

import os
from pathlib import Path


def main() -> int:
    bot_dir = Path(
        os.environ.get("MAKEFUN_BOT_DIR") or os.path.dirname(os.path.abspath(__file__))
    )
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR") or "/output")

    src = bot_dir / "PREDICTED.json"
    dst = output_dir / "PREDICTED.json"

    data = src.read_bytes()
    output_dir.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(data)
    os.chmod(dst, 0o644)

    print(f"Copied {src} to {dst} ({len(data)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
