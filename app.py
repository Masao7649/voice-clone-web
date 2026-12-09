import os
import uuid
from flask import Flask, request, jsonify, render_template, send_file
from dotenv import load_dotenv
from io import BytesIO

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
            # Thử chế độ latency thấp để tạo nhanh hơn (mặc định của SDK là
            # "balanced"). Gói miễn phí có thể không hỗ trợ "low" — nếu Fish
            # Audio từ chối thì lỗi sẽ được báo lại và cần quay về mặc định.
            latency="low",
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


if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    debug = os.getenv("FLASK_DEBUG", "false").lower() == "true"
    app.run(debug=debug, host="0.0.0.0", port=port)
