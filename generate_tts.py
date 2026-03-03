#!/usr/bin/env python3
"""
Generate natural-sounding TTS audio from talktrack.txt using OpenAI's TTS API.
Uses the tts-1-hd model for highest quality, with the 'onyx' voice (deep, confident presenter tone).

Features:
  - Keeps slide numbers in the voiceover (e.g. "Slide 1. The AI Illusion.")
  - Embeds chapter markers per slide into the final M4A file
  - Strips stage directions like (beat), (pause) and replaces with natural pauses

Usage:
    python3 generate_tts.py "My Output Name"
    python3 generate_tts.py                     # defaults to SKO_Talktrack_Neural
"""

import re
import subprocess
import sys
import tempfile
import os
from pathlib import Path

from openai import OpenAI
from pydub import AudioSegment

# ── Configuration ──────────────────────────────────────────────────────────────
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "YOUR_API_KEY_HERE")
INPUT_FILE = "talktrack.txt"
DEFAULT_NAME = "SKO_Talktrack_Neural"
OUTPUT_EXT = ".m4b"          # .m4b = audiobook — Apple shows chapters; .m4a = regular audio
MODEL = "tts-1-hd"          # highest quality model
VOICE = "onyx"              # deep, authoritative male — great for keynotes
                             # Other options: alloy, echo, fable, nova, shimmer
CHUNK_LIMIT = 4000           # API limit is 4096 chars; leave a small buffer
SPEED = 1.0                  # 0.25 to 4.0 — keep at 1.0 for natural pacing
SLIDE_PAUSE_MS = 1200        # pause between slides (ms)
# ───────────────────────────────────────────────────────────────────────────────


def parse_slides(raw: str) -> list[dict]:
    """
    Parse the talktrack into a list of slides, each with a title and cleaned body text.
    Returns: [{"number": "1", "title": "The AI Illusion", "text": "..."}, ...]
    """
    # Split on SLIDE headers
    slide_pattern = re.compile(r'^SLIDE\s+(\d+(?:[–\-]\d+)?)\s*$', re.MULTILINE)
    matches = list(slide_pattern.finditer(raw))

    slides = []
    for i, match in enumerate(matches):
        slide_num = match.group(1)
        start = match.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(raw)
        body = raw[start:end].strip()

        # The first non-empty line after SLIDE is the title
        lines = body.splitlines()
        title = ""
        body_lines = []
        found_title = False
        for line in lines:
            stripped = line.strip()
            if not found_title:
                if stripped:
                    title = stripped
                    found_title = True
                continue
            body_lines.append(stripped)

        slides.append({
            "number": slide_num,
            "title": title,
            "text": "\n".join(body_lines).strip(),
        })

    return slides


def clean_slide_text(text: str) -> str:
    """
    Clean slide body text: replace stage directions with natural pauses,
    keep spoken content intact.
    """
    lines = text.splitlines()
    cleaned = []
    for line in lines:
        stripped = line.strip()
        # Replace stage directions like (beat), (pause – slow) with ellipsis pause
        if stripped.startswith("(") and stripped.endswith(")"):
            cleaned.append("...")
            continue
        cleaned.append(stripped)
    return "\n".join(cleaned)


def build_slide_chunks(slides: list[dict], limit: int) -> list[dict]:
    """
    Build TTS chunks from slides. Each chunk gets a slide intro line.
    If a single slide exceeds the limit, it gets split across multiple chunks.
    Returns: [{"label": "Slide 1 – The AI Illusion", "text": "..."}, ...]
    """
    chunks = []

    for slide in slides:
        label = f"Slide {slide['number']}. {slide['title']}."
        body = clean_slide_text(slide["text"])
        full_text = f"{label}\n\n{body}"

        if len(full_text) <= limit:
            chunks.append({"label": label, "text": full_text})
        else:
            # Split long slides into sub-chunks at paragraph boundaries
            paragraphs = body.split("\n\n")
            current = f"{label}\n\n"
            part = 1
            for para in paragraphs:
                para = para.strip()
                if not para:
                    continue
                if len(current) + len(para) + 2 > limit:
                    if current.strip():
                        chunks.append({"label": f"{label} (part {part})", "text": current.strip()})
                        part += 1
                    current = para
                else:
                    current = current + "\n\n" + para if current.strip() else para
            if current.strip():
                chunks.append({"label": f"{label} (part {part})" if part > 1 else label, "text": current.strip()})

    return chunks


def write_ogm_chapters(chapter_file: str, chapters: list[dict]):
    """Write an OGM-style chapter file for MP4Box (Apple-compatible QuickTime chapters)."""
    with open(chapter_file, "w") as f:
        for i, ch in enumerate(chapters):
            total_sec = ch["start_ms"] / 1000
            hrs = int(total_sec // 3600)
            mins = int((total_sec % 3600) // 60)
            secs = int(total_sec % 60)
            ms = int(ch["start_ms"] % 1000)
            f.write(f"CHAPTER{i:02d}={hrs:02d}:{mins:02d}:{secs:02d}.{ms:03d}\n")
            f.write(f"CHAPTER{i:02d}NAME={ch['title']}\n")


def main():
    # Parse output name from command line args
    if len(sys.argv) > 1:
        output_name = sys.argv[1]
    else:
        output_name = DEFAULT_NAME

    # Ensure proper extension
    if not output_name.endswith((".m4a", ".m4b")):
        output_name = f"{output_name}{OUTPUT_EXT}"

    client = OpenAI(api_key=OPENAI_API_KEY)
    base_dir = Path(__file__).parent

    # Read and parse the script into slides
    script_path = base_dir / INPUT_FILE
    raw_text = script_path.read_text(encoding="utf-8")
    slides = parse_slides(raw_text)

    print(f"📄 Read {len(raw_text)} chars from {INPUT_FILE}")
    print(f"🎯 Output: {output_name}")
    print(f"📑 Parsed {len(slides)} slides:")
    for s in slides:
        print(f"   Slide {s['number']}: {s['title']}")

    # Build TTS chunks (one per slide, split if too long)
    chunks = build_slide_chunks(slides, CHUNK_LIMIT)
    print(f"\n📦 {len(chunks)} TTS chunks to generate")

    # Generate audio for each chunk and track chapter timing
    audio_segments = []
    chapter_markers = []
    temp_files = []
    current_time_ms = 0

    for i, chunk in enumerate(chunks):
        print(f"\n🎙️  [{i+1}/{len(chunks)}] {chunk['label']} ({len(chunk['text'])} chars)")

        response = client.audio.speech.create(
            model=MODEL,
            voice=VOICE,
            input=chunk["text"],
            speed=SPEED,
            response_format="mp3",
        )

        # Save to temp file
        tmp = tempfile.NamedTemporaryFile(suffix=".mp3", delete=False)
        tmp.write(response.content)
        tmp.close()
        temp_files.append(tmp.name)

        segment = AudioSegment.from_mp3(tmp.name)
        audio_segments.append(segment)

        seg_duration_ms = len(segment)
        print(f"   ✅ {seg_duration_ms / 1000:.1f}s of audio")

        # Record chapter marker
        chapter_markers.append({
            "title": chunk["label"].rstrip("."),
            "start_ms": current_time_ms,
            "end_ms": current_time_ms + seg_duration_ms,
        })

        # Advance timeline (segment + inter-slide pause)
        current_time_ms += seg_duration_ms + SLIDE_PAUSE_MS

    # Concatenate all segments with a pause between slides
    print("\n🔗 Concatenating segments...")
    pause = AudioSegment.silent(duration=SLIDE_PAUSE_MS)
    final = audio_segments[0]
    for seg in audio_segments[1:]:
        final = final + pause + seg

    # Fix the last chapter end to match total duration
    chapter_markers[-1]["end_ms"] = len(final)

    # Export raw audio as temp mp3
    raw_mp3 = tempfile.NamedTemporaryFile(suffix=".mp3", delete=False)
    raw_mp3.close()
    temp_files.append(raw_mp3.name)
    final.export(raw_mp3.name, format="mp3", bitrate="192k")

    # Step 1: Convert to M4A with ffmpeg (no chapters yet)
    output_path = base_dir / output_name
    print("🔊 Encoding M4A with ffmpeg...")

    ffmpeg_cmd = [
        "ffmpeg", "-y",
        "-i", raw_mp3.name,
        "-c:a", "aac",
        "-b:a", "192k",
        str(output_path),
    ]
    result = subprocess.run(ffmpeg_cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print(f"⚠️  ffmpeg error:\n{result.stderr}")
        # Fallback: export as plain MP3 without chapters
        fallback = base_dir / output_name.replace(".m4a", ".mp3")
        final.export(str(fallback), format="mp3", bitrate="192k")
        print(f"   Saved fallback as {fallback.name}")
        return

    # Step 2: Write OGM chapter file for MP4Box
    chapter_file = tempfile.NamedTemporaryFile(suffix=".txt", delete=False, mode="w")
    chapter_file.close()
    temp_files.append(chapter_file.name)
    write_ogm_chapters(chapter_file.name, chapter_markers)

    # Step 3: Embed Apple-compatible QuickTime chapters with MP4Box
    print("📖 Embedding Apple-compatible chapters with MP4Box...")

    mp4box_cmd = [
        "mp4box",
        "-chap", chapter_file.name,
        str(output_path),
    ]
    result = subprocess.run(mp4box_cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print(f"⚠️  MP4Box chapter error:\n{result.stderr}")
        print("   File saved without chapters.")
    else:
        print("   ✅ QuickTime chapters embedded (visible in Apple Music, Podcasts, QuickTime)")

    duration_min = len(final) / 1000 / 60
    size_mb = output_path.stat().st_size / (1024 * 1024)

    print(f"\n🎉 Done! Generated: {output_name}")
    print(f"   Duration: {duration_min:.1f} minutes")
    print(f"   Size: {size_mb:.1f} MB")
    print(f"   Voice: {VOICE} | Model: {MODEL} | Speed: {SPEED}x")
    print(f"\n📖 Chapters:")
    for ch in chapter_markers:
        start_s = ch["start_ms"] / 1000
        mm, ss = divmod(int(start_s), 60)
        print(f"   {mm:02d}:{ss:02d}  {ch['title']}")

    # Cleanup temp files
    for f in temp_files:
        try:
            os.unlink(f)
        except OSError:
            pass


if __name__ == "__main__":
    main()
