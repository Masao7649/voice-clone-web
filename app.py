import os
import uuid
from flask import Flask, request, jsonify, render_template, send_file
import requests
from dotenv import load_dotenv
from io import BytesIO

load_dotenv()

app = Flask(__name__)
API_KEY = os.getenv("ELEVENLABS_API_KEY")
BASE_URL = "https://api.elevenlabs.io/v1"

# Giới hạn của ElevenLabs cho Instant Voice Clone
MAX_AUDIO_BYTES = 10 * 1024 * 1024  # 10 MB
ALLOWED_EXTENSIONS = {"mp3", "wav", "m4a", "ogg", "flac", "webm"}
MAX_TEXT_CHARS = 5000

# Lưu tạm voice_id của user (trong production nên dùng DB)
user_voices = {}


def _eleven_error(resp):
    """Trích thông báo lỗi đọc được từ ElevenLabs."""
    try:
        data = resp.json()
        detail = data.get("detail")
        if isinstance(detail, dict):
            return detail.get("message") or str(detail)
        if detail:
            return str(detail)
        return resp.text
    except Exception:
        return resp.text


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
        return jsonify({"error": "Chưa cấu hình ELEVENLABS_API_KEY trong file .env"}), 400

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

    voice_name = (request.form.get("name") or "My Clone").strip()[:100]

    # Gửi lên ElevenLabs để tạo Instant Voice Clone
    files = {"files": (audio_file.filename, BytesIO(audio_bytes), audio_file.content_type)}
    data = {"name": voice_name}

    try:
        response = requests.post(
            f"{BASE_URL}/voices/add",
            headers={"xi-api-key": API_KEY},
            files=files,
            data=data,
            timeout=120,
        )
    except requests.RequestException:
        return jsonify({"error": "Không kết nối được tới ElevenLabs, thử lại sau"}), 502

    if response.status_code != 200:
        return jsonify({"error": _eleven_error(response)}), response.status_code

    voice_id = response.json().get("voice_id")
    if not voice_id:
        return jsonify({"error": "ElevenLabs không trả về voice_id"}), 502

    session_id = str(uuid.uuid4())
    user_voices[session_id] = voice_id

    return jsonify({"session_id": session_id, "voice_id": voice_id, "message": "Clone giọng thành công!"})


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

    voice_id = user_voices[session_id]

    try:
        response = requests.post(
            f"{BASE_URL}/text-to-speech/{voice_id}",
            headers={
                "xi-api-key": API_KEY,
                "Content-Type": "application/json",
            },
            json={
                "text": text,
                "model_id": "eleven_multilingual_v2",
                "voice_settings": {
                    "stability": 0.5,
                    "similarity_boost": 0.75,
                },
            },
            timeout=120,
        )
    except requests.RequestException:
        return jsonify({"error": "Không kết nối được tới ElevenLabs, thử lại sau"}), 502

    if response.status_code != 200:
        return jsonify({"error": _eleven_error(response)}), response.status_code

    return send_file(
        BytesIO(response.content),
        mimetype="audio/mpeg",
        as_attachment=False,
        download_name="speech.mp3",
    )


if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    debug = os.getenv("FLASK_DEBUG", "false").lower() == "true"
    app.run(debug=debug, host="0.0.0.0", port=port)
