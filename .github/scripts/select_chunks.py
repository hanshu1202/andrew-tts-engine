#!/usr/bin/env python3
"""Pick ONE verified copy of every audio chunk, the same way every time.

Why this exists: a chunk can be produced by more than one worker (slow runs, retries). Each worker
uploads its own artifact, so the same chunk_00055.mp3 can exist in several of them, and the copies
differ (different length, or cut short). Extracting them all into one folder lets the last one win
at random, and the merge job and the subtitle job can end up with different copies, which makes the
subtitles drift away from the audio.

This script is run by BOTH the merge job and the subtitle job on the same downloaded artifacts and
always makes the same choice, so audio and subtitles always use identical files.

Usage:
  select_chunks.py --src raw_chunks --dst output_chunks --total 154
    src: folder with one sub-folder per worker artifact (download WITHOUT merge-multiple)
    dst: folder that receives chunk_XXXXX.mp3 (+ chunk_XXXXX.json) and manifest.json
"""
import argparse, json, os, re, shutil, sys

BYTES_PER_MS = 6.0          # edge-tts mp3 is 48 kbps CBR = 6000 bytes per second
TRUNCATION_TOLERANCE_MS = 8000
NAME = re.compile(r"^chunk_(\d+)\.mp3$")


def worker_number(folder_name):
    m = re.search(r"(\d+)$", folder_name)
    return int(m.group(1)) if m else 10**9


def inspect(mp3_path):
    """Return (rank, size, info) for one copy.
    rank 2 = has timings and the audio covers all of them (best)
    rank 1 = no timings file, cannot be checked
    rank 0 = timings say the audio is cut short or does not match the file (worst)"""
    size = os.path.getsize(mp3_path)
    json_path = mp3_path[:-4] + ".json"
    if size <= 0:
        return -1, size, "empty file"
    if not os.path.exists(json_path):
        return 1, size, "no timings file"
    try:
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        events = data.get("events") or data.get("sentences") or []
        if not events:
            return 1, size, "timings file has no events"
        last_end = max(float(e["offset_ms"]) + float(e["duration_ms"]) for e in events)
        audio_ms = size / BYTES_PER_MS
        saved = data.get("audio_ms")
        if saved and abs(float(saved) - audio_ms) > max(0.01 * audio_ms, 100):
            return 0, size, f"file is {audio_ms/1000:.1f}s but timings were saved for {float(saved)/1000:.1f}s"
        if audio_ms + TRUNCATION_TOLERANCE_MS < last_end:
            return 0, size, f"audio {audio_ms/1000:.1f}s is shorter than its own timings {last_end/1000:.1f}s (cut short)"
        return 2, size, "ok"
    except Exception as e:
        return 1, size, f"timings unreadable ({e})"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True)
    ap.add_argument("--dst", required=True)
    ap.add_argument("--total", type=int, required=True)
    args = ap.parse_args()

    copies = {}   # idx -> list of (rank, size, worker_no, path, note)
    for root, _dirs, files in os.walk(args.src):
        for fn in files:
            m = NAME.match(fn)
            if not m:
                continue
            idx = int(m.group(1))
            path = os.path.join(root, fn)
            rank, size, note = inspect(path)
            wk = worker_number(os.path.basename(root))
            copies.setdefault(idx, []).append((rank, size, wk, path, note))

    os.makedirs(args.dst, exist_ok=True)
    manifest, dupes, bad_dropped, no_good = {}, 0, 0, []
    for idx in sorted(copies):
        options = copies[idx]
        # best rank, then biggest file, then lowest worker number: identical result on every run
        options.sort(key=lambda o: (-o[0], -o[1], o[2], o[3]))
        best = options[0]
        if len(options) > 1:
            dupes += 1
            for o in options[1:]:
                if o[0] < best[0] or o[1] < best[1]:
                    bad_dropped += 1
            sizes = ", ".join(f"worker {o[2]}: {o[1]/BYTES_PER_MS/1000:.1f}s [{o[4]}]" for o in options)
            print(f"  chunk {idx}: {len(options)} copies -> using worker {best[2]} ({sizes})")
        if best[0] <= 0:
            no_good.append(idx)
        dst_mp3 = os.path.join(args.dst, f"chunk_{idx:05d}.mp3")
        shutil.copyfile(best[3], dst_mp3)
        src_json = best[3][:-4] + ".json"
        dst_json = dst_mp3[:-4] + ".json"
        if os.path.exists(src_json):
            shutil.copyfile(src_json, dst_json)
        elif os.path.exists(dst_json):
            os.remove(dst_json)
        manifest[idx] = {"worker": best[2], "bytes": best[1], "rank": best[0], "copies": len(options)}

    with open(os.path.join(args.dst, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f)

    expected = set(range(args.total))
    present = set(manifest)
    missing = sorted(expected - present)
    # The workflow's chunk count can be one too high when the text length is an exact multiple of
    # 5000 (it counts the trailing newline); a missing very last index is then harmless.
    if missing == [args.total - 1] and len(present) == args.total - 1:
        print(f"  note: last chunk index {args.total - 1} not present (count rounding), continuing")
        missing = []
    extra = sorted(present - expected)

    print(f"Chunks selected: {len(present)} of {args.total} | chunks that had several copies: {dupes} "
          f"| worse copies discarded: {bad_dropped}")
    if extra:
        print(f"  note: chunk indexes beyond the expected total were found: {extra[:10]}")
    if no_good:
        print(f"::warning::{len(no_good)} chunk(s) only have a damaged/cut-short copy: {no_good[:20]}")
    if missing:
        print(f"::error::{len(missing)} chunk(s) are missing: {missing[:30]}{' ...' if len(missing) > 30 else ''}")
        sys.exit(2)


if __name__ == "__main__":
    main()
