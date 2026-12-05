#!/usr/bin/env python3
"""Check that the merged audio really contains every chunk.

The chunks are constant-bitrate mp3, so the merged length must equal (total bytes * 8 / bitrate).
If ffmpeg dropped or skipped part of a file, the merged audio is shorter and this exits with 1.

Usage: verify_merge.py MERGED.mp3 CHUNK_DIR
"""
import glob, os, subprocess, sys

TOLERANCE = 0.005   # 0.5%


def probe(path, entry):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", entry,
         "-of", "default=noprint_wrappers=1:nokey=1", path],
        capture_output=True, text=True, timeout=600)
    return out.stdout.strip()


def main():
    merged, chunk_dir = sys.argv[1], sys.argv[2]
    files = sorted(glob.glob(os.path.join(chunk_dir, "chunk_*.mp3")))
    if not files:
        print("::error::no chunk files to verify against")
        sys.exit(1)
    total_bytes = sum(os.path.getsize(f) for f in files)
    try:
        bitrate = float(probe(files[0], "format=bit_rate"))
    except ValueError:
        bitrate = 48000.0
    expected = total_bytes * 8 / bitrate
    try:
        actual = float(probe(merged, "format=duration"))
    except ValueError:
        print("::error::could not read the length of the merged audio")
        sys.exit(1)
    diff = actual - expected
    print(f"Merge check: {len(files)} chunks add up to {expected:.1f}s, merged audio is {actual:.1f}s "
          f"(difference {diff:+.1f}s)")
    if expected > 0 and abs(diff) / expected > TOLERANCE:
        print(f"::error::merged audio differs from the chunks by {diff:+.1f}s "
              f"({abs(diff)/expected*100:.2f}%), part of the audio is missing or duplicated")
        sys.exit(1)


if __name__ == "__main__":
    main()
