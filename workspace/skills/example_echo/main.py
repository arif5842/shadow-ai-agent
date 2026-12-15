"""Reference SHADOW skill entrypoint (reads skill_input.json, emits skill_output.json + stdout)."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description="SHADOW example_echo skill")
    parser.add_argument("--input", default=os.environ.get("SHADOW_SKILL_INPUT_PATH", ""))
    args = parser.parse_args()

    payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
    text = str(payload.get("text", ""))
    result = {"echo": text, "length": len(text)}

    out_path = os.environ.get("SHADOW_SKILL_OUTPUT_PATH", "")
    if out_path:
        Path(out_path).write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")

    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
