#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
YouTube Video Summarizer
Tom tat noi dung video YouTube theo cau truc y lon -> nho.
Uu tien lay transcript san; fallback sang tai audio + Whisper neu khong co.
"""

import sys
import io
import re
import os
import argparse
import anthropic
from youtube_transcript_api import YouTubeTranscriptApi
from youtube_transcript_api._errors import NoTranscriptFound, TranscriptsDisabled

# Fix encoding tren Windows
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")


# ── Helpers ───────────────────────────────────────────────────────────────────

def extract_video_id(url: str) -> str:
    """Lấy video ID từ các dạng URL YouTube."""
    patterns = [
        r"(?:v=|/v/|youtu\.be/|/embed/|/shorts/)([A-Za-z0-9_-]{11})",
    ]
    for p in patterns:
        m = re.search(p, url)
        if m:
            return m.group(1)
    raise ValueError(f"Không tìm được video ID từ URL: {url}")


def get_transcript_via_api(video_id: str) -> tuple[str, str]:
    """
    Lấy transcript từ YouTube (youtube-transcript-api >= 1.0).
    Trả về (text, language_code).
    Ưu tiên: vi > en > bất kỳ ngôn ngữ nào có sẵn.
    """
    ytt = YouTubeTranscriptApi()

    try:
        transcript_list = ytt.list(video_id)
    except TranscriptsDisabled:
        raise RuntimeError("Video này đã tắt transcript/phụ đề.")

    preferred = ["vi", "en", "en-US", "en-GB"]

    transcript_obj = None
    lang_used = None

    # Thử transcript thủ công trước (chính xác hơn auto-generated)
    for lang in preferred:
        try:
            transcript_obj = transcript_list.find_manually_created_transcript([lang])
            lang_used = lang
            break
        except Exception:
            pass

    # Thử auto-generated
    if transcript_obj is None:
        for lang in preferred:
            try:
                transcript_obj = transcript_list.find_generated_transcript([lang])
                lang_used = lang + " (auto)"
                break
            except Exception:
                pass

    # Lấy bất kỳ
    if transcript_obj is None:
        all_t = list(transcript_list)
        if not all_t:
            raise NoTranscriptFound(video_id, preferred, {})
        transcript_obj = all_t[0]
        lang_used = transcript_obj.language_code

    fetched = transcript_obj.fetch()
    text = " ".join(seg.text.strip() for seg in fetched if seg.text.strip())
    return text, lang_used


def get_transcript_via_whisper(url: str) -> tuple[str, str]:
    """
    Fallback: Tải audio bằng yt-dlp rồi dùng Whisper để transcribe.
    Yêu cầu: pip install openai-whisper
    """
    try:
        import whisper
    except ImportError:
        raise ImportError(
            "Không có transcript YouTube. Để xử lý video này cần cài Whisper:\n"
            "  pip install openai-whisper\n"
            "  pip install ffmpeg-python\n"
            "  (Cũng cần ffmpeg cài trên hệ thống)"
        )

    import yt_dlp
    import tempfile

    print("  → Đang tải audio từ YouTube...")
    with tempfile.TemporaryDirectory() as tmpdir:
        audio_path = os.path.join(tmpdir, "audio.mp3")
        ydl_opts = {
            "format": "bestaudio/best",
            "outtmpl": os.path.join(tmpdir, "audio.%(ext)s"),
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "128",
            }],
            "quiet": True,
            "no_warnings": True,
        }
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([url])

        # Tìm file audio đã tải
        for f in os.listdir(tmpdir):
            if f.endswith(".mp3"):
                audio_path = os.path.join(tmpdir, f)
                break

        print("  → Đang transcribe bằng Whisper (base model)...")
        model = whisper.load_model("base")
        result = model.transcribe(audio_path)
        return result["text"], f"whisper ({result.get('language', 'unknown')})"


def get_video_title(url: str) -> str:
    """Lấy tiêu đề video (dùng yt-dlp)."""
    try:
        import yt_dlp
        ydl_opts = {"quiet": True, "no_warnings": True, "skip_download": True}
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            return info.get("title", "Video YouTube")
    except Exception:
        return "Video YouTube"


# ── Summarize with Claude ─────────────────────────────────────────────────────

SYSTEM_PROMPT = """Bạn là chuyên gia tóm tắt nội dung video. Nhiệm vụ của bạn là phân tích transcript và tạo ra bản tóm tắt có cấu trúc rõ ràng theo thứ tự ý lớn → ý nhỏ → chi tiết.

Quy tắc:
- Dùng tiếng Việt cho toàn bộ phần tóm tắt
- Cấu trúc phân cấp: # Ý chính → ## Ý phụ → - Chi tiết
- Mỗi cấp phải súc tích, không lan man
- Bắt đầu bằng 1 câu tóm tắt tổng quan (≤ 2 dòng)
- Cuối cùng có phần **Điểm cốt lõi** (3-5 bullet ngắn)"""


MODELS = {
    "haiku":  ("claude-haiku-4-5",  False),   # (model_id, supports_thinking)
    "sonnet": ("claude-sonnet-4-6", True),
    "opus":   ("claude-opus-4-6",   True),
}


def summarize_with_claude(transcript: str, title: str, lang: str, model_key: str = "haiku") -> None:
    """Gọi Claude API với streaming để tóm tắt transcript."""
    client = anthropic.Anthropic()

    model_id, supports_thinking = MODELS[model_key]

    # Giới hạn transcript nếu quá dài
    MAX_CHARS = 180_000
    if len(transcript) > MAX_CHARS:
        print(f"  [!] Transcript dài ({len(transcript):,} ky tu), cat bot con {MAX_CHARS:,} ky tu.")
        transcript = transcript[:MAX_CHARS] + "\n[... Transcript bi cat bot do qua dai ...]"

    user_message = f"""Hãy tóm tắt nội dung video YouTube sau đây.

**Tiêu đề video:** {title}
**Ngôn ngữ gốc:** {lang}

**Transcript:**
{transcript}

Tạo bản tóm tắt có cấu trúc phân cấp từ ý lớn đến ý nhỏ bằng tiếng Việt."""

    print("\n" + "═" * 60)
    print(f"Video: {title}")
    print(f"Model: {model_id}")
    print("═" * 60)
    print("Claude dang tom tat...\n")

    extra = {"thinking": {"type": "adaptive"}} if supports_thinking else {}

    with client.messages.stream(
        model=model_id,
        max_tokens=4096,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": user_message}],
        **extra,
    ) as stream:
        thinking_shown = False
        for event in stream:
            if event.type == "content_block_start":
                if getattr(event.content_block, "type", None) == "thinking" and not thinking_shown:
                    print("[Dang phan tich...]\n")
                    thinking_shown = True
            elif event.type == "content_block_delta":
                if event.delta.type == "text_delta":
                    print(event.delta.text, end="", flush=True)

    final = stream.get_final_message()
    print(f"\n\n{'─'*60}")
    print(f"Tokens: input={final.usage.input_tokens:,} | output={final.usage.output_tokens:,}")


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Tom tat video YouTube bang Claude AI",
        formatter_class=argparse.RawTextHelpFormatter,
    )
    parser.add_argument("url", help="Link YouTube")
    parser.add_argument(
        "--model", "-m",
        choices=["haiku", "sonnet", "opus"],
        default="haiku",
        help=(
            "Model su dung (mac dinh: haiku):\n"
            "  haiku  - Nhanh, re (~$0.001/lan) - video thong thuong\n"
            "  sonnet - Can bang chat luong/gia (~$0.01/lan)\n"
            "  opus   - Chat luong cao nhat (~$0.04/lan) - video phuc tap"
        ),
    )
    args = parser.parse_args()
    url = args.url.strip()

    # Kiểm tra API key
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("Thieu ANTHROPIC_API_KEY. Hay set bien moi truong:")
        print("  set ANTHROPIC_API_KEY=sk-ant-...")
        sys.exit(1)

    try:
        video_id = extract_video_id(url)
    except ValueError as e:
        print(f"❌ {e}")
        sys.exit(1)

    print(f"🔍 Video ID: {video_id}")

    # Lấy tiêu đề
    print("📌 Đang lấy thông tin video...")
    title = get_video_title(url)

    # Lấy transcript
    transcript = None
    lang = None

    print("📝 Đang lấy transcript...")
    try:
        transcript, lang = get_transcript_via_api(video_id)
        print(f"  ✓ Transcript OK ({lang}), {len(transcript):,} ký tự")
    except (NoTranscriptFound, TranscriptsDisabled, RuntimeError) as e:
        print(f"  ⚠ Không lấy được transcript từ YouTube: {e}")
        print("  → Thử tải audio + Whisper...")
        try:
            transcript, lang = get_transcript_via_whisper(url)
            print(f"  ✓ Whisper OK ({lang}), {len(transcript):,} ký tự")
        except ImportError as ie:
            print(f"\n❌ {ie}")
            sys.exit(1)
        except Exception as we:
            print(f"\n❌ Whisper thất bại: {we}")
            sys.exit(1)
    except Exception as e:
        print(f"❌ Lỗi không xác định: {e}")
        sys.exit(1)

    if not transcript or not transcript.strip():
        print("❌ Transcript trống, không thể tóm tắt.")
        sys.exit(1)

    # Tóm tắt với Claude
    summarize_with_claude(transcript, title, lang, args.model)


if __name__ == "__main__":
    main()
