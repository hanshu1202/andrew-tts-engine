#!/usr/bin/env python3
"""Calculate total chunks from input.txt using shared chunking utility.

Outputs JSON for GitHub Actions: {"total_chunks": N}
"""
import sys
import json
import os

sys.path.insert(0, os.path.dirname(__file__))
from chunk_utils import get_total_chunks

if __name__ == "__main__":
    if not os.path.exists("input.txt"):
        print("❌ input.txt not found", file=sys.stderr)
        sys.exit(1)

    with open("input.txt", "r", encoding="utf-8") as f:
        text = f.read().strip()

    total = get_total_chunks(text)
    print(json.dumps({"total_chunks": total}))