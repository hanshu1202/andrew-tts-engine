import asyncio, os, time, sys, re, json, bisect, glob, subprocess
import edge_tts

VOICE = "en-US-AndrewMultilingualNeural"
OUTPUT_SRT = "srt/subtitles.srt"
OUTPUT_DIR = "output_chunks"
INPUT_FILE = "input.txt"
AUDIO_DIR = "audio"

# Import shared chunking utility
sys.path.insert(0, os.path.dirname(__file__))
from chunk_utils import split_text_into_chunks, MAX_CHUNK_SIZE, MAX_EXTENSION
WORDS_PER_LINE = 8
LINES_PER_ENTRY = 2
CONCURRENCY = 8
MAX_RETRIES = 3
GAP_MS = 0
AVG_MS_PER_WORD = 385      # measured on real edge-tts audio (~155 words/min); last-resort guess only
MAX_PAUSE_MS = 700         # a pause longer than this always starts a new subtitle
MIN_ENTRY_MS = 500         # very short subtitles are held up to this long (never past the next one)
SCALE_TOLERANCE = 0.03     # per-chunk timing correction is only applied inside +/-3%
MERGED_TOLERANCE = 0.03    # merged-audio length is used to correct the clock when within +/-3%
BYTES_PER_MS_48K = 6.0     # 48 kbps CBR mp3 = 6000 bytes per second
# --- anchoring to the real audio ---
ANCHOR_ENABLED = True
ANCHOR_NOISE_DB = -38      # level below which the audio counts as silence
ANCHOR_MIN_PAUSE = 0.30    # shortest silence (seconds) that is detected
ANCHOR_CAND_GAP = 0.35     # a word after a gap this long (seconds) should start right after a silence
ANCHOR_BLOCK = 10          # words-after-pauses checked together (about 40-60 seconds of speech)
ANCHOR_WINDOW = 4.0        # how far (seconds) a block may move from the previous block's position
ANCHOR_TOL = 0.07          # a match must be within 70 ms

# Extra "pause weight" (in characters) that punctuation adds. Only used when we have
# sentence timings and must estimate where each word falls inside the sentence.
PAUSE_WEIGHT = {",": 3.0, ";": 4.0, ":": 4.0, "\u2014": 4.0, "\u2013": 2.0,
                "\u2026": 5.0, ".": 2.0, "!": 2.0, "?": 2.0}
ABBREVIATIONS = {"mr", "mrs", "ms", "dr", "st", "vs", "prof", "sr", "jr", "mt"}


def fmt_time(ms):
    ms = max(0, int(round(ms)))
    h = ms // 3_600_000; ms -= h * 3_600_000
    m = ms // 60_000; ms -= m * 60_000
    s = ms // 1_000; ms -= s * 1_000
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


_duration_problems = []


def _ffprobe_duration_ms(file_path):
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", file_path],
            capture_output=True, text=True, timeout=300)
        val = float(out.stdout.strip())
        if val > 0:
            return val * 1000.0
        raise ValueError(out.stderr.strip() or "empty ffprobe output")
    except Exception as e:
        _duration_problems.append(f"ffprobe: {e}")
        return None


def _pydub_duration_ms(file_path):
    try:
        from pydub import AudioSegment
        return float(len(AudioSegment.from_file(file_path)))
    except Exception as e:
        _duration_problems.append(f"pydub: {type(e).__name__}: {e}")
        return None


def get_real_duration_ms(file_path):
    """Length of a chunk exactly as it plays inside the merged audio.
    Tries ffprobe, then pydub, then file size (edge-tts audio is 48 kbps CBR mp3, so the size
    gives the exact length). Returns (milliseconds, method) or (None, None) if the file is missing.
    It never falls back to a word-count guess here, because that guess drifts."""
    if not os.path.exists(file_path):
        return None, None
    size_ms = os.path.getsize(file_path) / BYTES_PER_MS_48K
    d = _ffprobe_duration_ms(file_path)
    if d:
        method = "ffprobe"
    else:
        d = _pydub_duration_ms(file_path)
        method = "pydub" if d else None
    if d is None:
        return size_ms, "file size"
    if size_ms > 0 and abs(d - size_ms) / size_ms > 0.01:
        # The tools disagree with the file size by >1%: the file is not plain 48 kbps CBR
        # (or part of it could not be decoded). Keep the tool value but flag it.
        _duration_problems.append(
            f"{os.path.basename(file_path)}: {method} says {d/1000:.1f}s, file size says {size_ms/1000:.1f}s")
    return d, method


def get_container_duration_ms(file_path):
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", file_path],
            capture_output=True, text=True, timeout=300)
        return float(out.stdout.strip()) * 1000.0
    except Exception:
        return None


def load_saved_events(idx):
    """Read the timings saved by process_chunks.py.
    Returns (mode, events, audio_ms) or None if missing/invalid.
    mode is "word" or "sentence"."""
    path = f"{OUTPUT_DIR}/chunk_{idx:05d}.json"
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if "events" in data:
            mode = data.get("mode", "sentence")
            events = data["events"]
        else:  # older format: sentence timings only
            mode = "sentence"
            events = data.get("sentences", [])
        if not events:
            return None
        for e in events:
            _ = e["offset_ms"], e["duration_ms"]
            if "text" not in e:
                e["text"] = e.get("tts_text", "")
        return mode, events, data.get("audio_ms")
    except Exception:
        return None


async def collect_live_events(text, semaphore, idx):
    """Fallback when no saved timings exist: ask edge-tts again (words first, then sentences)."""
    for boundary, mode in (("WordBoundary", "word"), ("SentenceBoundary", "sentence")):
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                async with semaphore:
                    events = []
                    communicate = edge_tts.Communicate(text, VOICE, boundary=boundary)
                    async for item in communicate.stream():
                        if item.get("type") == boundary:
                            events.append({
                                "offset_ms": item["offset"] / 10_000,
                                "duration_ms": item["duration"] / 10_000,
                                "text": item.get("text", "").strip(),
                            })
                if events:
                    return mode, events
                break  # service answered but sent no such events -> try next boundary type
            except Exception as e:
                if attempt == MAX_RETRIES:
                    print(f"  Warning: Chunk {idx+1} failed ({boundary}): {e}")
                    break
                await asyncio.sleep(2 ** attempt)
    return None, []


def segment_chars(raw):
    """Lower-cased letters/digits of `raw`, plus the pause weight that sits before each one."""
    chars, pauses, pending = [], [], 0.0
    for c in raw:
        if c.isalnum():
            lc = c.lower()
            chars.append(lc if len(lc) == 1 else c)
            pauses.append(pending)
            pending = 0.0
        else:
            pending += PAUSE_WEIGHT.get(c, 0.0)
    return "".join(chars), pauses


def build_char_times(events, use_weights):
    """Spread every event's time span over its characters -> start/end time of each character."""
    ev_norm, c_start, c_end = [], [], []
    for e in events:
        norm_s, pauses = segment_chars(e["text"])
        n = len(norm_s)
        if n == 0:
            continue
        w = [pauses[i] if use_weights else 0.0 for i in range(n)]
        total = sum(1.0 + x for x in w)
        t0 = float(e["offset_ms"])
        dur = max(float(e["duration_ms"]), 0.0)
        acc = 0.0
        for i in range(n):
            s = t0 + (acc + w[i]) / total * dur
            acc += 1.0 + w[i]
            ev_norm.append(norm_s[i])
            c_start.append(s)
            c_end.append(t0 + acc / total * dur)
    return "".join(ev_norm), c_start, c_end


def detect_silence_ends(audio_path):
    """Times (seconds) where speech starts again after a pause, measured on the real merged audio."""
    try:
        proc = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostats", "-vn", "-i", audio_path, "-af",
             f"silencedetect=noise={ANCHOR_NOISE_DB}dB:d={ANCHOR_MIN_PAUSE}", "-f", "null", "-"],
            capture_output=True, text=True, timeout=3 * 3600)
        ends = [float(m.group(1)) for m in re.finditer(r"silence_end:\s*([0-9.]+)", proc.stderr)]
        return sorted(ends)
    except Exception as e:
        print(f"  Warning: silence detection failed: {e}")
        return []


def _block_shift(cands, ends, pred, window, step=0.01, tol=ANCHOR_TOL):
    """Find the shift (seconds) that lines most of `cands` up with real silence ends."""
    n = len(cands)
    nsteps = int(round(2 * window / step)) + 1
    base = pred - window
    scores = [0] * nsteps
    for c in cands:
        i = bisect.bisect_left(ends, c + base - tol)
        hi = c + pred + window + tol
        while i < len(ends) and ends[i] <= hi:
            centre = ends[i] - c
            k0 = max(int(round((centre - base - tol) / step)), 0)
            k1 = min(int(round((centre - base + tol) / step)), nsteps - 1)
            for k in range(k0, k1 + 1):
                scores[k] += 1
            i += 1
    best = max(scores)
    kb = min((k for k, s in enumerate(scores) if s == best),
             key=lambda k: abs(base + k * step - pred))
    d_best = base + kb * step
    far = [s for k, s in enumerate(scores) if abs((k - kb) * step) > 0.4]
    second = max(far) if far else 0
    ok = best >= 0.5 * n and best >= 1.8 * max(second, 1)
    return d_best, best, ok


def track_shifts(cands, ends):
    """cands: sorted word start times (seconds). Returns breakpoints [(time, shift_seconds), ...]
    and (confident_blocks, total_blocks)."""
    pred, out, good, total = 0.0, [], 0, 0
    for i in range(0, len(cands), ANCHOR_BLOCK):
        blk = cands[i:i + ANCHOR_BLOCK]
        total += 1
        if len(blk) >= 8:
            d, _, ok = _block_shift(blk, ends, pred, ANCHOR_WINDOW)
            if ok:
                pred = d
                good += 1
        out.append((blk[0], pred))
    return out, (good, total)


def align_words(orig_words, events, use_weights):
    """Give every original word (with its punctuation) a start/end time on the chunk's audio timeline.
    Works on letters/digits only, so differences in punctuation, spacing or how the service
    splits words never matter. Returns (list of (start, end) or None, exact_match)."""
    ev_norm, c_start, c_end = build_char_times(events, use_weights)
    spans, parts, pos = [], [], 0
    for w in orig_words:
        n, _ = segment_chars(w)
        if n:
            spans.append((pos, pos + len(n)))
            parts.append(n)
            pos += len(n)
        else:
            spans.append(None)
    orig_norm = "".join(parts)
    lo, le = len(orig_norm), len(ev_norm)
    if le == 0:
        return [None] * len(orig_words), False

    if orig_norm == ev_norm:
        exact = True
        mapper = lambda p: p
    else:
        exact = False
        m = min(lo, le)
        cp = 0
        while cp < m and orig_norm[cp] == ev_norm[cp]:
            cp += 1
        cs = 0
        while cs < m - cp and orig_norm[lo - 1 - cs] == ev_norm[le - 1 - cs]:
            cs += 1
        lo_mid, le_mid = lo - cp - cs, le - cp - cs

        def mapper(p):
            if p < cp:
                return p
            if p >= lo - cs:
                return le - (lo - p)
            if lo_mid <= 0:
                return cp
            return cp + int((p - cp) * le_mid / lo_mid)

    out = []
    for sp in spans:
        if sp is None:
            out.append(None)
            continue
        a, b = sp
        pa = min(max(mapper(a), 0), le - 1)
        pb = min(max(mapper(b - 1), pa), le - 1)
        out.append((c_start[pa], max(c_end[pb], c_start[pa])))
    return out, exact


def ends_sentence(word):
    s = word.rstrip("\"'\u201d\u2019)]\u00bb*_")
    if not s or s[-1] not in ".!?\u2026":
        return False
    if s[-1] == "." and s[:-1].lower() in ABBREVIATIONS:
        return False
    return True


def split_lines(words):
    n = len(words)
    n_lines = max(1, -(-n // WORDS_PER_LINE))
    per_line = -(-n // n_lines)
    return "\n".join(" ".join(words[i:i + per_line]) for i in range(0, n, per_line))


def build_entries(words):
    """words: list of dicts {text, s, e} in playback order -> subtitle entries."""
    max_words = WORDS_PER_LINE * LINES_PER_ENTRY
    groups, cur = [], []
    for w in words:
        if cur and not any(c.isalnum() for c in w["text"]):
            cur.append(w)  # a lone "..." or quote mark always stays with the words before it
            continue
        if cur:
            gap = w["s"] - cur[-1]["e"]
            if len(cur) >= max_words or gap > MAX_PAUSE_MS or ends_sentence(cur[-1]["text"]):
                groups.append(cur)
                cur = []
        cur.append(w)
    if cur:
        groups.append(cur)

    entries = []
    for g in groups:
        text = split_lines([w["text"] for w in g])
        if re.sub(r"[\W_]+", "", text) == "":
            continue  # punctuation only
        entries.append({"start": g[0]["s"], "end": g[-1]["e"], "text": text})

    # Hold very short subtitles a little longer, but never into the next one; never overlap.
    for i, en in enumerate(entries):
        nxt = entries[i + 1]["start"] if i + 1 < len(entries) else None
        if en["end"] - en["start"] < MIN_ENTRY_MS:
            en["end"] = en["start"] + MIN_ENTRY_MS
        if nxt is not None and en["end"] > nxt:
            en["end"] = max(nxt, en["start"] + 1)
    return entries


async def main():
    t0 = time.time()

    print("  Reading input text and chunks...")
    if not os.path.exists(INPUT_FILE):
        print(f"  ERROR: {INPUT_FILE} not found")
        sys.exit(1)
    with open(INPUT_FILE, "r", encoding="utf-8") as f:
        full_text = f.read().strip()

    # Use shared chunking utility (matches process_chunks.py)
    chunk_data = split_text_into_chunks(full_text)
    all_chunks_text = [c["text"] for c in chunk_data]

    chunks = []
    if not os.path.exists(OUTPUT_DIR):
        print(f"  ERROR: Directory {OUTPUT_DIR} not found")
        sys.exit(1)
    for f in sorted(os.listdir(OUTPUT_DIR)):
        if f.startswith("chunk_") and f.endswith(".mp3"):
            idx = int(f.split("_")[1].split(".")[0])
            if idx < len(all_chunks_text):
                chunks.append((idx, all_chunks_text[idx]))
            else:
                print(f"  Warning: Chunk index {idx} out of range for input text")
    chunks.sort(key=lambda x: x[0])

    if not chunks:
        print("  ERROR: No chunk files found")
        sys.exit(1)

    total = len(chunks)
    semaphore = asyncio.Semaphore(CONCURRENCY)
    done = 0
    from_saved = 0
    results = []

    async def tracked(chunk):
        nonlocal done, from_saved
        idx, text = chunk
        saved = load_saved_events(idx)
        if saved is not None:
            mode, events, audio_ms = saved
            from_saved += 1
        else:
            mode, events = await collect_live_events(text, semaphore, idx)
            audio_ms = None
        done += 1
        pct = done / total
        bar_len = 20
        filled = int(bar_len * pct)
        bar = "#" * filled + "." * (bar_len - filled)
        sys.stdout.write(f"\r  [{bar}] {done}/{total}  {pct*100:.1f}%")
        sys.stdout.flush()
        results.append((idx, mode, events, audio_ms, text))

    await asyncio.gather(*[tracked(c) for c in chunks])
    print()
    print(f"  Timings: {from_saved} chunks from saved files, {total - from_saved} regenerated")
    results.sort(key=lambda x: x[0])

    # Real length of every chunk (this is what the merged audio really plays)
    real_ms = {}
    methods = {}
    for idx, mode, events, audio_ms, text in results:
        d, method = get_real_duration_ms(f"{OUTPUT_DIR}/chunk_{idx:05d}.mp3")
        if d is None:
            if events:
                d = max(float(e["offset_ms"]) + float(e["duration_ms"]) for e in events)
                method = "timings"
            else:
                d = float(max(len(text.split()) * AVG_MS_PER_WORD, 500))
                method = "estimate"
            print(f"  Warning: Chunk {idx}: audio file unreadable - length taken from {method}")
        real_ms[idx] = d
        methods[method] = methods.get(method, 0) + 1
    print("  Chunk lengths read by: " + ", ".join(f"{k} x{v}" for k, v in sorted(methods.items())))
    if _duration_problems:
        print(f"  Note: {len(_duration_problems)} problem(s) reading lengths; first: {_duration_problems[0]}")

    # The merged audio is the real timeline. Compare it with the sum of the chunks and, if they
    # differ slightly, spread the difference over all chunks so the END of the video lines up too.
    step_scale = 1.0
    merged_files = sorted(glob.glob(os.path.join(AUDIO_DIR, "*.mp3")))
    sum_ms = sum(real_ms.values()) + GAP_MS * total
    if merged_files:
        merged_ms = get_container_duration_ms(merged_files[0])
        if merged_ms:
            diff = merged_ms - sum_ms
            print(f"  Audio check: merged {merged_ms/1000:.2f}s vs chunks {sum_ms/1000:.2f}s "
                  f"(difference {diff/1000:+.3f}s over {total} chunks)")
            ratio = merged_ms / sum_ms if sum_ms > 0 else 1.0
            if abs(ratio - 1.0) <= MERGED_TOLERANCE:
                step_scale = ratio
            else:
                print("  WARNING: chunks and merged audio differ by more than "
                      f"{MERGED_TOLERANCE*100:.0f}% - subtitle clock NOT corrected, check the audio step")

    if ANCHOR_ENABLED and merged_files and step_scale != 1.0:
        # The real audio is used to place the words (see "Audio anchoring" below), so the overall
        # stretch is not needed and would only distort the clock inside each block.
        step_scale = 1.0

    # Place every word on the final timeline
    words = []
    clock_ms = 0.0
    approx_chunks = 0
    prev_idx = set()
    for idx, mode, events, audio_ms, text in results:
        real = real_ms[idx]
        orig_words = text.split()
        if not events:
            # No timings at all: spread the words over the audio by length (better than no subtitles)
            events = [{"offset_ms": 0.0, "duration_ms": real, "text": text}]
            mode = "sentence"
            approx_chunks += 1
        use_weights = (mode != "word")

        expected = float(audio_ms) if audio_ms else max(
            float(e["offset_ms"]) + float(e["duration_ms"]) for e in events)
        scale = 1.0
        if expected > 0 and not audio_ms:
            # Only stretch when the timings carry no length of their own; the saved length
            # comes from the same stream as the audio, so then no stretching is needed.
            ratio = real / expected
            if abs(ratio - 1.0) <= SCALE_TOLERANCE:
                scale = ratio
            else:
                print(f"  Warning: Chunk {idx}: timings differ from audio by {abs(ratio-1)*100:.1f}% - not stretching")

        last_event_end = max(float(e["offset_ms"]) + float(e["duration_ms"]) for e in events)
        if last_event_end > real + 8000:
            print(f"  WARNING: chunk {idx} audio ({real/1000:.0f}s) is shorter than its speech timings "
                  f"({last_event_end/1000:.0f}s) - this chunk's audio looks cut short")
        elif audio_ms and abs(real - float(audio_ms)) > max(0.01 * float(audio_ms), 500):
            print(f"  WARNING: chunk {idx} file is {real/1000:.1f}s but its timings were saved for "
                  f"{float(audio_ms)/1000:.1f}s - the audio file and timings may be from different recordings")

        times, exact = align_words(orig_words, events, use_weights)
        if not exact:
            approx_chunks += 1
        chunk_words = []
        for w, t in zip(orig_words, times):
            if t is None:
                chunk_words.append({"text": w, "s": None, "e": None})
            else:
                chunk_words.append({"text": w, "s": clock_ms + t[0] * scale, "e": clock_ms + t[1] * scale})
        # Use the shared splitter's actual boundary; exceptionally long words can still be split.
        cut = chunk_data[idx]["start_char"]
        if (idx > 0 and idx - 1 in prev_idx and chunk_words and words
                and 0 < cut < len(full_text) and not full_text[cut - 1].isspace()
                and not full_text[cut].isspace()):
            head = chunk_words.pop(0)
            words[-1]["text"] += head["text"]
            if head["e"] is not None:
                words[-1]["e"] = head["e"]
                if words[-1]["s"] is None:
                    words[-1]["s"] = head["s"]
        words.extend(chunk_words)
        prev_idx = {idx}
        clock_ms += (real + GAP_MS) * step_scale

    # Words with no sound of their own (e.g. a lone dash) borrow a neighbour's time
    last_end = None
    for w in words:
        if w["s"] is None:
            w["s"] = w["e"] = last_end
        else:
            last_end = w["e"]
    first_known = next((w["s"] for w in words if w["s"] is not None), 0.0)
    for w in words:
        if w["s"] is None:
            w["s"] = w["e"] = first_known
        else:
            break

    # Line the subtitles up with the REAL audio. Chunk lengths and the speech service's offsets
    # can be off by up to a few seconds in places, so check against the actual pauses in the
    # merged audio and correct the position of the words block by block.
    if ANCHOR_ENABLED and merged_files:
        ends = detect_silence_ends(merged_files[0])
        cands = []
        for i in range(1, len(words)):
            if words[i]["s"] - words[i - 1]["e"] >= ANCHOR_CAND_GAP * 1000:
                cands.append(words[i]["s"] / 1000.0)
        if len(ends) >= 50 and len(cands) >= 20:
            breakpoints, (good, nblocks) = track_shifts(cands, ends)
            bp_times = [b[0] for b in breakpoints]
            shifts_ms = [b[1] * 1000.0 for b in breakpoints]
            prev_s = 0.0
            for w in words:
                k = bisect.bisect_right(bp_times, w["s"] / 1000.0) - 1
                sh = shifts_ms[max(k, 0)]
                dur = max(w["e"] - w["s"], 0.0)
                w["s"] = max(w["s"] + sh, prev_s)
                w["e"] = w["s"] + dur
                prev_s = w["s"]
            print(f"  Audio anchoring: {len(ends)} pauses found; {good}/{nblocks} blocks matched confidently; "
                  f"correction range {min(shifts_ms)/1000:+.2f}s to {max(shifts_ms)/1000:+.2f}s")
            if good < 0.5 * nblocks:
                print("  WARNING: fewer than half of the blocks matched the audio - sync may be unreliable")
        else:
            print(f"  Audio anchoring skipped (pauses found: {len(ends)}, anchor words: {len(cands)})")

    entries_raw = build_entries(words)
    if not entries_raw:
        print("  ERROR: No subtitle entries generated")
        sys.exit(1)

    entries = []
    for i, cur in enumerate(entries_raw):
        entries.append(
            f"{i+1}\n{fmt_time(cur['start'])} --> {fmt_time(cur['end'])}\n{cur['text']}\n"
        )

    os.makedirs(os.path.dirname(OUTPUT_SRT) or ".", exist_ok=True)
    with open(OUTPUT_SRT, "w", encoding="utf-8") as f:
        f.write("\n".join(entries))
    elapsed = time.time() - t0
    print(f"  Done in {elapsed:.1f}s | {len(entries)} entries")
    if approx_chunks:
        print(f"  Note: {approx_chunks} chunks used approximate timing")


if __name__ == "__main__":
    asyncio.run(main())
