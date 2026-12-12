#!/usr/bin/env python3
"""Shared text chunking utility — splits at word boundaries near max_chunk_size.

Used by:
- Workflow init job (calc_chunks.py) → total chunk count
- process_chunks.py → worker processes claimed chunks
- generate_srt.py → subtitle generation matches same chunk boundaries
"""

MAX_CHUNK_SIZE = 5000
MAX_EXTENSION = 100  # max extra chars to complete a word


def split_text_into_chunks(text: str, max_chunk_size: int = MAX_CHUNK_SIZE, max_extension: int = MAX_EXTENSION):
    """
    Split text into chunks at word boundaries near max_chunk_size.

    Args:
        text: Full input text
        max_chunk_size: Target chunk size (default 5000)
        max_extension: Max extra chars to extend to complete a word (default 100)

    Returns:
        List of dicts: {text, start_char, end_char, chunk_index}
    """
    chunks = []
    start = 0
    text_len = len(text)

    while start < text_len:
        # Target end position
        end = min(start + max_chunk_size, text_len)

        # If not at end of text, try to extend to word boundary
        if end < text_len:
            extended = end
            # Extend while we're in the middle of a word (not whitespace)
            while extended < text_len and not text[extended].isspace():
                extended += 1
                # Safety: don't extend beyond max_extension
                if extended - end >= max_extension:
                    break
            # Include trailing whitespace
            while extended < text_len and text[extended].isspace():
                extended += 1
            end = extended

        chunk_text = text[start:end]
        chunks.append({
            "text": chunk_text,
            "start_char": start,
            "end_char": end,
            "chunk_index": len(chunks)
        })
        start = end

    return chunks


def get_total_chunks(text: str, max_chunk_size: int = MAX_CHUNK_SIZE, max_extension: int = MAX_EXTENSION) -> int:
    """Quick count without building full chunk objects."""
    return len(split_text_into_chunks(text, max_chunk_size, max_extension))


if __name__ == "__main__":
    import sys
    import json

    # Read from input.txt or stdin
    if len(sys.argv) > 1:
        with open(sys.argv[1], "r", encoding="utf-8") as f:
            text = f.read()
    else:
        text = sys.stdin.read()

    chunks = split_text_into_chunks(text)
    print(json.dumps({
        "total_chunks": len(chunks),
        "chunks": chunks
    }))