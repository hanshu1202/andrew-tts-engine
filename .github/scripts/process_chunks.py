import os, sys, time, requests, subprocess, asyncio, json
import edge_tts

# Environment variables passed from GH Actions
SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_SECRET_KEY = os.environ.get("SUPABASE_SECRET_KEY", "")
WORKER_ID = os.environ.get("WORKER_ID", "unknown")
VOICE = "en-US-AndrewMultilingualNeural"
BATCH_SIZE = 5
BATCH_PAUSE = 3

# Import shared chunking utility
sys.path.insert(0, os.path.dirname(__file__))
from chunk_utils import split_text_into_chunks, MAX_CHUNK_SIZE, MAX_EXTENSION

def supabase_rpc(function_name, payload):
    """Make a Supabase RPC call and return parsed JSON or None on failure."""
    if not SUPABASE_URL or not SUPABASE_SECRET_KEY:
        print("❌ Supabase URL or secret key not set")
        return None
    url = f"{SUPABASE_URL}/rest/v1/rpc/{function_name}"
    headers = {
        "apikey": SUPABASE_SECRET_KEY,
        "Content-Type": "application/json",
    }
    try:
        r = requests.post(url, headers=headers, json=payload, timeout=10)
        # Check if response is JSON
        if r.headers.get("content-type", "").startswith("application/json"):
            return r.json()
        else:
            # Not JSON, print status and first 150 chars of body
            print(f"❌ Supabase RPC {function_name} returned non-JSON: {r.status} {r.text[:150]}")
            return None
    except Exception as e:
        print(f"❌ Supabase RPC {function_name} request failed: {e}")
        return None

def claim_batch():
    """Claim a batch of chunks via Supabase RPC."""
    result = supabase_rpc("claim_batch", {"p_count": BATCH_SIZE})
    if result is None:
        return None
    # The RPC returns either:
    #   {"chunks": [...], "total": N}   -> normal batch
    #   {"done": true}                  -> no more work
    #   {"chunks": [], "total": N, "waiting": true} -> wait
    return result

def mark_done_batch(chunks):
    """Mark chunks as done via Supabase RPC."""
    supabase_rpc("done_batch", {"p_chunks": chunks})

def release_batch(chunks):
    """Release chunks back to the pool via Supabase RPC."""
    for c in chunks:
        supabase_rpc("release_chunk", {"p_chunk": c})

# Word-level timings are used when the voice supports them. If the service sends no
# WordBoundary events at all, we switch to sentence timings (and remember that).
USE_WORD_BOUNDARY = True

class NoWordBoundary(Exception):
    pass

async def stream_chunk(chunk_text, boundary, tmp_path):
    """Stream one chunk: write the mp3 and return (events, total_audio_bytes).
    Each event is {offset_ms, duration_ms, text}; offsets are on the real audio timeline."""
    events = []
    audio_bytes = 0
    communicate = edge_tts.Communicate(chunk_text, VOICE, boundary=boundary)
    with open(tmp_path, "wb") as f:
        async for item in communicate.stream():
            kind = item.get("type")
            if kind == "audio":
                f.write(item["data"])
                audio_bytes += len(item["data"])
            elif kind == boundary:
                events.append({
                    "offset_ms": round(item["offset"] / 10_000, 1),
                    "duration_ms": round(item["duration"] / 10_000, 1),
                    "text": item.get("text", "").strip(),
                })
    if audio_bytes == 0:
        raise RuntimeError("no audio received")
    if events:
        last_end = max(e["offset_ms"] + e["duration_ms"] for e in events)
        # audio is 48 kbps CBR = 6 bytes per millisecond. If it is much shorter than the speech
        # timings the stream was cut off: never accept that as a finished chunk.
        if audio_bytes / 6.0 + 8000 < last_end:
            raise RuntimeError(
                f"audio is cut short ({audio_bytes/6000:.0f}s of audio but timings run to {last_end/1000:.0f}s)")
    if boundary == "WordBoundary" and not events and any(c.isalnum() for c in chunk_text):
        raise NoWordBoundary()
    return events, audio_bytes

async def generate_with_timings(idx, chunk_text, out_path, json_path):
    """Stream the speech, save the mp3 AND the word (or sentence) timings.
    Returns True on success, False on any problem (caller then uses the old method)."""
    global USE_WORD_BOUNDARY
    tmp_path = out_path + ".tmp"
    try:
        mode = "word" if USE_WORD_BOUNDARY else "sentence"
        try:
            events, audio_bytes = await stream_chunk(
                chunk_text, "WordBoundary" if mode == "word" else "SentenceBoundary", tmp_path)
        except NoWordBoundary:
            print(f"  ⚠️  Chunk {idx}: no word timings from the service, using sentence timings")
            USE_WORD_BOUNDARY = False
            mode = "sentence"
            events, audio_bytes = await stream_chunk(chunk_text, "SentenceBoundary", tmp_path)
        os.replace(tmp_path, out_path)
    except Exception as e:
        print(f"  ⚠️  Chunk {idx}: timing method failed ({e}), using fallback")
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
        return False

    # Save timings. If this fails, the audio is still fine (subtitles will use the old method).
    try:
        if events:
            tmp_json = json_path + ".tmp"
            with open(tmp_json, "w", encoding="utf-8") as jf:
                json.dump({
                    "mode": mode,
                    "events": events,
                    # edge-tts audio is 48 kbps CBR mp3 -> 6 bytes per millisecond
                    "audio_ms": round(audio_bytes / 6.0, 1),
                }, jf)
            os.replace(tmp_json, json_path)
    except Exception as e:
        print(f"  ⚠️  Chunk {idx}: could not save timings: {e}")
    return True

async def process_chunk(idx, chunk_text):
    out_path = f"chunks/chunk_{str(idx).zfill(5)}.mp3"
    json_path = f"chunks/chunk_{str(idx).zfill(5)}.json"
    # Preferred method: checked (audio must cover all of its timings). Retried before giving up on it.
    for attempt in range(3):
        if await generate_with_timings(idx, chunk_text, out_path, json_path):
            return idx
        await asyncio.sleep(2 * (attempt + 1))

    # Last resort: the original command-line method (audio only, cannot be checked)
    for attempt in range(2):
        try:
            if os.path.exists(json_path):
                os.remove(json_path)   # never leave timings that belong to a different recording
            cmd = ["edge-tts", "--voice", VOICE, "--text", chunk_text, "--write-media", out_path]
            proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            await proc.communicate()
            if proc.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 0:
                return idx
        except Exception as e:
            print(f"  ❌ Chunk {idx} fallback attempt {attempt+1} failed: {e}")
        await asyncio.sleep(2)
    return None

async def main():
    if not os.path.exists("input.txt"):
        print("❌ input.txt not found")
        sys.exit(1)

    with open("input.txt", "r", encoding="utf-8") as f:
        text = f.read().strip()

    chunk_data = split_text_into_chunks(text)
    all_chunks = [c["text"] for c in chunk_data]

    print(f"👷 Worker {WORKER_ID} starting...")
    batch_count = 0

    while True:
        claim = claim_batch()
        if not claim:
            await asyncio.sleep(2)
            continue

        if claim.get("done"):
            print("🏁 All chunks claimed!")
            break

        chunk_ids = claim.get("chunks", [])
        if not chunk_ids:
            # Either waiting or empty batch; treat as no work and pause
            print("  ⏳ No chunks available (waiting or empty)")
            await asyncio.sleep(BATCH_PAUSE)
            continue

        batch_count += 1
        print(f"\n📦 Batch {batch_count}: claimed chunks {chunk_ids}")

        tasks = [process_chunk(idx, all_chunks[idx]) for idx in chunk_ids if idx < len(all_chunks)]
        results = await asyncio.gather(*tasks)

        successful = [r for r in results if r is not None]
        failed = [chunk_ids[i] for i, r in enumerate(results) if r is None]

        if successful:
            mark_done_batch(successful)
            print(f"  ✅ Done: {len(successful)} chunks")

        if failed:
            release_batch(failed)
            print(f"  ⚠️  Released {len(failed)} failed chunks back to pool")

        print(f"  ⏸️  Pausing {BATCH_PAUSE}s...")
        await asyncio.sleep(BATCH_PAUSE)

if __name__ == "__main__":
    asyncio.run(main())
