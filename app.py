import os
import re
import shutil
import tempfile
import uuid
from flask import Flask, request, jsonify, render_template, send_file
from dotenv import load_dotenv
from io import BytesIO

import requests
import yt_dlp
from yt_dlp.utils import DownloadError

from fishaudio import FishAudio
from fishaudio.types import ReferenceAudio
from fishaudio.exceptions import (
    APIConnectionError,
    APITimeoutError,
    AuthenticationError,
    BadRequestError,
    PaymentRequiredError,
    PermissionError as FishPermissionError,
    RateLimitError,
    ServerError,
)

load_dotenv()

app = Flask(__name__)
API_KEY = os.getenv("FISH_API_KEY")
# Key Groq miễn phí (không cần thẻ) để chuyển giọng nói trong video thành
# văn bản khi video không có phụ đề. Tạo tại console.groq.com (API Keys).
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_ASR_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
# Giới hạn cho tab lấy văn bản từ video: video tối đa 10 phút, file audio
# tối đa 24 MB (giới hạn upload miễn phí của Groq là 25 MB).
MAX_TRANSCRIPT_SECONDS = 600
MAX_TRANSCRIPT_AUDIO_BYTES = 24 * 1024 * 1024

# Model miễn phí của Fish Audio: cùng model S3 Pro, $0 theo fair-use
# (không cần thẻ). Đổi thành "s3-pro" khi trả phí.
FISH_MODEL = "s3-pro-free"

# Giới hạn file mẫu
MAX_AUDIO_BYTES = 10 * 1024 * 1024  # 10 MB
ALLOWED_EXTENSIONS = {"mp3", "wav", "m4a", "ogg", "flac", "webm"}
# Gói miễn phí của Fish Audio: tối đa 500 ký tự/lần tạo trên trang web,
# nhưng API chưa công bố giới hạn cụ thể — thử nới lên 2000 ký tự/lần
# để kiểm tra thực tế (xem README).
MAX_TEXT_CHARS = 2000
# Bản ghi lời của đoạn mẫu: Fish Audio không công bố giới hạn cụ thể,
# nới lên 5000 ký tự để đoạn mẫu dài (vài phút) vẫn ghi đủ lời.
MAX_REF_TEXT_CHARS = 5000

# Lưu tạm giọng mẫu của user (trong production nên dùng DB).
# Fish Audio clone + đọc trong 1 lần gọi, nên bước clone ở đây chỉ lưu
# file mẫu và bản ghi lời mẫu; tới lúc đọc mới gọi API.
user_voices = {}


def _fish_client():
    return FishAudio(api_key=API_KEY)


def _fish_error(exc):
    """Dịch lỗi Fish Audio sang tiếng Việt dễ hiểu + mã HTTP phù hợp."""
    if isinstance(exc, AuthenticationError):
        return "API key Fish Audio không đúng, kiểm tra lại FISH_API_KEY", 401
    if isinstance(exc, FishPermissionError):
        return "Key Fish Audio thiếu quyền cho chức năng này — tạo key mới loại Classic trên Fish Audio rồi dán lại vào Railway", 403
    if isinstance(exc, PaymentRequiredError):
        return "Gói miễn phí của Fish Audio đã hết hoặc model miễn phí không còn khả dụng, thử lại sau hoặc nâng cấp gói", 402
    if isinstance(exc, RateLimitError):
        return "Fish Audio đang giới hạn yêu cầu, đợi một lúc rồi thử lại", 429
    if isinstance(exc, BadRequestError):
        return f"Yêu cầu chưa hợp lệ: {exc}", 400
    if isinstance(exc, (APIConnectionError, APITimeoutError)):
        return "Không kết nối được tới Fish Audio, thử lại sau", 502
    if isinstance(exc, ServerError):
        return "Fish Audio đang lỗi, thử lại sau", 502
    return (str(exc) or "Fish Audio trả về lỗi không rõ"), 502


def _allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/health")
def health():
    return jsonify({"status": "ok", "api_configured": bool(API_KEY)})


@app.route("/clone", methods=["POST"])
def clone_voice():
    if not API_KEY:
        return jsonify({"error": "Chưa cấu hình FISH_API_KEY trong file .env"}), 400

    if "audio" not in request.files:
        return jsonify({"error": "Vui lòng upload file audio"}), 400

    audio_file = request.files["audio"]
    if not audio_file.filename:
        return jsonify({"error": "Vui lòng chọn file audio"}), 400
    if not _allowed_file(audio_file.filename):
        return jsonify({"error": "Định dạng chưa hỗ trợ. Dùng mp3, wav, m4a, ogg, flac hoặc webm"}), 400

    audio_bytes = audio_file.read()
    if len(audio_bytes) > MAX_AUDIO_BYTES:
        return jsonify({"error": "File quá lớn, tối đa 10 MB"}), 400
    if len(audio_bytes) == 0:
        return jsonify({"error": "File audio rỗng"}), 400

    # Fish Audio bắt buộc có bản ghi lời của đoạn mẫu để clone đúng giọng
    ref_text = (request.form.get("ref_text") or "").strip()
    if not ref_text:
        return jsonify({"error": "Vui lòng nhập nội dung đoạn mẫu đã nói (để Fish Audio clone đúng giọng)"}), 400
    if len(ref_text) > MAX_REF_TEXT_CHARS:
        return jsonify({"error": f"Nội dung đoạn mẫu tối đa {MAX_REF_TEXT_CHARS} ký tự"}), 400

    voice_name = (request.form.get("name") or "My Clone").strip()[:100]

    session_id = str(uuid.uuid4())
    user_voices[session_id] = {
        "name": voice_name,
        "audio": audio_bytes,
        "ref_text": ref_text,
    }

    return jsonify({"session_id": session_id, "message": "Đã lưu giọng mẫu! Giờ nhập văn bản để đọc."})


@app.route("/speak", methods=["POST"])
def speak():
    if not API_KEY:
        return jsonify({"error": "Chưa cấu hình API Key"}), 400

    data = request.get_json(silent=True) or {}
    session_id = data.get("session_id")
    text = (data.get("text") or "").strip()

    if not session_id or session_id not in user_voices:
        return jsonify({"error": "Vui lòng clone giọng trước"}), 400
    if not text:
        return jsonify({"error": "Vui lòng nhập văn bản"}), 400
    if len(text) > MAX_TEXT_CHARS:
        return jsonify({"error": f"Văn bản tối đa {MAX_TEXT_CHARS} ký tự"}), 400

    session = user_voices[session_id]

    try:
        client = _fish_client()
        audio = client.tts.convert(
            text=text,
            model=FISH_MODEL,
            references=[ReferenceAudio(audio=session["audio"], text=session["ref_text"])],
        )
    except Exception as exc:
        message, status = _fish_error(exc)
        return jsonify({"error": message}), status

    if not audio:
        return jsonify({"error": "Fish Audio không trả về audio"}), 502

    return send_file(
        BytesIO(audio),
        mimetype="audio/mpeg",
        as_attachment=False,
        download_name="speech.mp3",
    )


# ---------- Lấy văn bản từ video (tab mới) ----------
# Cách 1 (miễn phí, không cần key): lấy phụ đề của video (YouTube có phụ đề
# tự động cho hầu hết video). Cách 2: tải audio rồi nhờ Groq Whisper
# (miễn phí, không cần thẻ, key GROQ_API_KEY) chuyển thành văn bản.

def _clean_vtt(vtt_text):
    """Gộp các cue trong file VTT thành một đoạn văn bản, bỏ timestamp,
    thẻ định dạng và phần lời bị lặp do phụ đề tự động chạy chồng lên nhau."""
    cues = []
    for block in vtt_text.split("\n\n"):
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        lines = [ln for ln in lines
                 if not re.match(r"^\d{2}:\d{2}:\d{2}\.\d{3}\s+-->", ln)
                 and not re.match(r"^\d+$", ln)
                 and not ln.startswith(("WEBVTT", "Kind:", "Language:"))]
        if not lines:
            continue
        cue = re.sub(r"<[^>]+>", "", " ".join(lines))
        cue = cue.replace("&nbsp;", " ").strip()
        if cue:
            cues.append(cue)
    # Nối các cue, bỏ phần từ bị lặp ở đầu cue mới (phụ đề tự động hay lặp).
    words = []
    for cue in cues:
        cue_words = cue.split()
        overlap = 0
        for n in range(min(8, len(cue_words), len(words)), 0, -1):
            if words[-n:] == cue_words[:n]:
                overlap = n
                break
        words.extend(cue_words[overlap:])
    return " ".join(words).strip()


def _try_subtitles(url, tmpdir):
    """Trả về (text, lang) nếu video có phụ đề tiếng Việt/Anh, ngược lại None."""
    opts = {
        "skip_download": True,
        "writesubtitles": True,
        "writeautomaticsub": True,
        "sublangs": ["vi", "en"],
        "subformat": "vtt",
        "outtmpl": os.path.join(tmpdir, "subs"),
        "quiet": True,
        "noplaylist": True,
        "socket_timeout": 30,
        "retries": 3,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.extract_info(url, download=True)
    for lang in ("vi", "en"):
        path = os.path.join(tmpdir, f"subs.{lang}.vtt")
        if os.path.exists(path):
            with open(path, encoding="utf-8", errors="ignore") as f:
                text = _clean_vtt(f.read())
            if len(text) > 20:
                return text, lang
    return None, None


def _transcribe_audio(url, tmpdir):
    """Tải audio gốc của video (không chuyển đổi, không cần ffmpeg) rồi gửi
    Groq Whisper chuyển thành văn bản."""
    with yt_dlp.YoutubeDL({"quiet": True, "noplaylist": True, "socket_timeout": 30, "retries": 3}) as ydl:
        info = ydl.extract_info(url, download=False)
    duration = info.get("duration") or 0
    if duration > MAX_TRANSCRIPT_SECONDS:
        raise ValueError(
            f"Video dài {duration // 60} phút, quá giới hạn 10 phút — gửi link video ngắn hơn nhé")

    opts = {
        "format": "bestaudio/best",
        "outtmpl": os.path.join(tmpdir, "audio.%(ext)s"),
        "quiet": True,
        "noplaylist": True,
        "socket_timeout": 60,
        "retries": 3,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])
    files = [f for f in os.listdir(tmpdir) if f.startswith("audio.")]
    if not files:
        raise RuntimeError("Không tải được audio từ link này")
    path = os.path.join(tmpdir, files[0])
    if os.path.getsize(path) > MAX_TRANSCRIPT_AUDIO_BYTES:
        raise ValueError("File audio quá 24 MB, gửi video ngắn hơn nhé")
    ext = os.path.splitext(path)[1].lstrip(".") or "mp3"
    with open(path, "rb") as f:
        resp = requests.post(
            GROQ_ASR_URL,
            headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
            files={"file": (f"audio.{ext}", f)},
            data={"model": "whisper-large-v3-turbo", "response_format": "json"},
            timeout=240,
        )
    if resp.status_code == 401:
        raise RuntimeError("Key Groq không đúng, kiểm tra lại GROQ_API_KEY trên Railway")
    if resp.status_code == 429:
        raise RuntimeError("Groq đang giới hạn yêu cầu, thử lại sau vài phút nhé")
    if resp.status_code != 200:
        raise RuntimeError(f"Groq trả lỗi {resp.status_code}, thử lại sau nhé")
    text = (resp.json().get("text") or "").strip()
    if not text:
        raise RuntimeError("Không nghe được lời nói trong video này")
    return text


def _transcript_error(exc):
    """Dịch lỗi của yt-dlp / Groq sang tiếng Việt dễ hiểu."""
    msg = str(exc)
    low = msg.lower()
    if "sign in to confirm" in low or "not a bot" in low:
        return ("YouTube đang chặn tải từ máy chủ, thử lại sau hoặc gửi link "
                "từ nền tảng khác nhé")
    if "private" in low:
        return "Video này đang ở chế độ riêng tư, không lấy được văn bản"
    if "unsupported url" in low or "no video" in low:
        return "Link này không phải video hoặc nền tảng chưa hỗ trợ, thử link YouTube / TikTok / X / Facebook nhé"
    if "timed out" in low or "timeout" in low:
        return "Tải video quá lâu, thử lại sau nhé"
    return msg or "Không lấy được văn bản từ video này"


@app.route("/transcript", methods=["POST"])
def transcript():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url or not re.match(r"^https?://", url):
        return jsonify({"error": "Dán link video bắt đầu bằng http:// hoặc https:// nhé"}), 400

    tmpdir = tempfile.mkdtemp(prefix="transcript-")
    try:
        try:
            text, lang = _try_subtitles(url, tmpdir)
        except DownloadError as exc:
            return jsonify({"error": _transcript_error(exc)}), 400
        if text:
            return jsonify({"text": text, "source": "subtitles", "language": lang})
        if not GROQ_API_KEY:
            return jsonify({"error": "NO_GROQ_KEY"}), 400
        try:
            text = _transcribe_audio(url, tmpdir)
        except DownloadError as exc:
            return jsonify({"error": _transcript_error(exc)}), 400
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 502
        return jsonify({"text": text, "source": "transcription"})
    except Exception as exc:
        return jsonify({"error": _transcript_error(exc)}), 502
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    debug = os.getenv("FLASK_DEBUG", "false").lower() == "true"
    app.run(debug=debug, host="0.0.0.0", port=port)
