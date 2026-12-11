import os
import re
import shutil
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from flask import Flask, request, jsonify, render_template, send_file, send_from_directory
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

@app.after_request
def _add_cors(resp):
    # Cho phép app Video Editor (GitHub Pages) gọi API lấy danh sách âm thanh.
    if request.path.startswith("/api/"):
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return resp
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
# nhưng API chưa công bố giới hạn cụ thể — thử nới lên 5000 ký tự/lần.
# Lưu ý: gói miễn phí chỉ có 8.000 credits/tháng (~7 phút đọc). Văn bản
# 5000 ký tự ≈ 6 phút đọc, tức gần hết cả tháng — chỉ dùng cho bài dài,
# còn bài thường cứ để 2000 ký tự trở xuống cho đỡ tốn. 10.000 ký tự
# (~12 phút) vượt cả tháng nên sẽ lỗi hết quota giữa chừng, không nới
# lên 10.000 được khi còn dùng gói miễn phí.
MAX_TEXT_CHARS = 5000
# Bản ghi lời của đoạn mẫu: Fish Audio không công bố giới hạn cụ thể,
# nới lên 5000 ký tự để đoạn mẫu dài (vài phút) vẫn ghi đủ lời.
MAX_REF_TEXT_CHARS = 5000
# Data sản phẩm do người dùng tải lên (tab Dữ liệu sản phẩm): tối đa 12000
# ký tự để prompt AI không vượt giới hạn token miễn phí của Groq.
MAX_CUSTOM_DATA_CHARS = 12000
# Kho chung Supabase (đồng bộ giọng + data giữa các máy, gói miễn phí, không
# cần thẻ). Cần 2 biến môi trường trên Railway: SUPABASE_URL (dạng
# https://xxxx.supabase.co) và SUPABASE_SERVICE_KEY (key service_role trong
# Settings → API). Server giữ key, trình duyệt không bao giờ thấy key.
# Chưa có key thì app vẫn chạy bình thường, chỉ lưu ở từng máy.
SUPABASE_URL = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
# Trang Data API của Supabase hiển thị sẵn URL dạng .../rest/v1 — nếu dán
# nhầm dạng đó thay vì URL gốc của project thì mọi đường gọi API sẽ bị
# nhân đôi (/rest/v1/rest/v1/...) và PostgREST trả 404 PGRST125.
# Chuẩn hoá để cả hai dạng đều chạy.
if SUPABASE_URL.endswith("/rest/v1"):
    SUPABASE_URL = SUPABASE_URL[: -len("/rest/v1")].rstrip("/")
SUPABASE_SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_KEY")
SYNC_VOICES_BUCKET = "voices"
# Bucket riêng cho file giọng đọc gửi sang app Video Editor (riêng tư, chỉ
# mở bằng link ký có hiệu lực 24 giờ).
TTS_EXPORT_BUCKET = "tts-exports"
TTS_EXPORT_EXPIRES = 86400  # giây = 24 giờ
TTS_EXPORT_KEEP_DAYS = 3  # file giọng đọc trong kho chung tự xóa sau 3 ngày


def _sync_configured():
    return bool(SUPABASE_URL and SUPABASE_SERVICE_KEY)


def _sb_headers():
    # Accept-Profile / Content-Profile: ép PostgREST dùng schema public
    # (bảng voices/product_data nằm ở public). Một số project mới của
    # Supabase để schema mặc định là "api" nên không kèm header này sẽ
    # 404 PGRST205 "Could not find the table 'api.voices'".
    return {
        "apikey": SUPABASE_SERVICE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}",
        "Content-Type": "application/json",
        "Accept-Profile": "public",
        "Content-Profile": "public",
    }


def _sb_rest(method, path, params=None, json_body=None, prefer=None):
    """Gọi Supabase PostgREST. Trả về (status, data)."""
    headers = _sb_headers()
    if prefer:
        headers["Prefer"] = prefer
    resp = requests.request(
        method, f"{SUPABASE_URL}/rest/v1{path}",
        headers=headers, params=params, json=json_body, timeout=30,
    )
    try:
        data = resp.json()
    except ValueError:
        data = None
    if resp.status_code >= 400:
        # Ghi log để chẩn đoán (không ghi key). Thường gặp: 401 = key sai,
        # 404 = URL sai hoặc bảng chưa có, 403 = RLS chặn (key anon).
        print(f"[sync] rest {method} {resp.url} status={resp.status_code} "
              f"body={resp.text[:200]}", flush=True)
    return resp.status_code, data


def _sb_storage_upload(path, data, content_type, bucket=SYNC_VOICES_BUCKET):
    """Upload file lên Supabase Storage. Trả về True nếu thành công."""
    resp = requests.post(
        f"{SUPABASE_URL}/storage/v1/object/{bucket}/{path}",
        headers={"apikey": SUPABASE_SERVICE_KEY,
                 "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}",
                 "Content-Type": content_type,
                 "x-upsert": "true"},
        data=data, timeout=60,
    )
    if resp.status_code not in (200, 201):
        print(f"[sync] storage upload {bucket}/{path} status={resp.status_code} "
              f"body={resp.text[:200]}", flush=True)
    return resp.status_code in (200, 201)


def _sb_storage_create_bucket(bucket, public=False):
    """Tạo bucket nếu chưa có. Trả về True nếu bucket đã có/sẵn sàng."""
    resp = requests.post(
        f"{SUPABASE_URL}/storage/v1/bucket",
        headers={"apikey": SUPABASE_SERVICE_KEY,
                 "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}",
                 "Content-Type": "application/json"},
        json={"id": bucket, "name": bucket, "public": public},
        timeout=30,
    )
    if resp.status_code in (200, 201, 400, 409):
        # 400/409 = bucket đã tồn tại (hoặc trùng tên) -> coi như sẵn sàng
        return True
    print(f"[sync] storage create bucket {bucket} status={resp.status_code} "
          f"body={resp.text[:200]}", flush=True)
    return False


def _sb_storage_sign(bucket, path, expires_in=TTS_EXPORT_EXPIRES):
    """Tạo link ký (signed URL) cho file trong bucket riêng tư.
    Trả về URL đầy đủ hoặc None."""
    resp = requests.post(
        f"{SUPABASE_URL}/storage/v1/object/sign/{bucket}/{path}",
        headers={"apikey": SUPABASE_SERVICE_KEY,
                 "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}",
                 "Content-Type": "application/json"},
        json={"expiresIn": expires_in},
        timeout=30,
    )
    if resp.status_code != 200:
        print(f"[sync] storage sign {bucket}/{path} status={resp.status_code} "
              f"body={resp.text[:200]}", flush=True)
        return None
    try:
        signed = resp.json().get("signedURL") or ""
    except ValueError:
        return None
    if not signed:
        return None
    return f"{SUPABASE_URL}/storage/v1{signed}"


def _sb_storage_list(bucket, limit=50):
    """Liệt kê file trong bucket (mới nhất trước). Trả về list dict hoặc None."""
    resp = requests.post(
        f"{SUPABASE_URL}/storage/v1/object/list/{bucket}",
        headers={"apikey": SUPABASE_SERVICE_KEY,
                 "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}",
                 "Content-Type": "application/json"},
        json={"prefix": "", "limit": limit, "offset": 0},
        timeout=30,
    )
    if resp.status_code != 200:
        print(f"[sync] storage list {bucket} status={resp.status_code} "
              f"body={resp.text[:200]}", flush=True)
        return None
    try:
        items = resp.json()
    except ValueError:
        return None
    if not isinstance(items, list):
        return None
    items.sort(key=lambda it: it.get("created_at") or "", reverse=True)
    return items


def _safe_export_name(raw):
    """Tên file an toàn từ đoạn văn bản (giữ chữ/số, tối đa 40 ký tự)."""
    s = (raw or "").strip().lower()
    s = re.sub(r"[^a-z0-9à-ỹ\s-]", "", s)
    s = re.sub(r"[\s]+", "-", s).strip("-")
    return s[:40] or "giong-doc"


def _sb_storage_download(path):
    """Tải file từ Supabase Storage. Trả về bytes hoặc None."""
    resp = requests.get(
        f"{SUPABASE_URL}/storage/v1/object/{SYNC_VOICES_BUCKET}/{path}",
        headers={"apikey": SUPABASE_SERVICE_KEY,
                 "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}"},
        timeout=60,
    )
    return resp.content if resp.status_code == 200 else None


def _sb_storage_delete(path, bucket=SYNC_VOICES_BUCKET):
    requests.delete(
        f"{SUPABASE_URL}/storage/v1/object/{bucket}/{path}",
        headers={"apikey": SUPABASE_SERVICE_KEY,
                 "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}"},
        timeout=30,
    )


def _cleanup_old_tts_exports():
    """Xóa file giọng đọc trong kho chung đã quá TTS_EXPORT_KEEP_DAYS ngày.
    Chạy mỗi khi có người lưu file mới hoặc mở danh sách (best-effort:
    lỗi dọn dẹp không làm hỏng request chính). Trả về số file đã xóa."""
    try:
        items = _sb_storage_list(TTS_EXPORT_BUCKET, limit=200)
        if not items:
            return 0
        cutoff = datetime.now(timezone.utc) - timedelta(days=TTS_EXPORT_KEEP_DAYS)
        deleted = 0
        for it in items:
            name = it.get("name") or ""
            if not name.lower().endswith(".mp3"):
                continue
            raw = (it.get("created_at") or "").strip()
            if not raw:
                continue
            try:
                created = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except ValueError:
                continue
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if created < cutoff:
                try:
                    _sb_storage_delete(name, bucket=TTS_EXPORT_BUCKET)
                    deleted += 1
                except Exception:
                    continue
        if deleted:
            print(f"[tts-exports] auto-deleted {deleted} file(s) older than "
                  f"{TTS_EXPORT_KEEP_DAYS} days", flush=True)
        return deleted
    except Exception as e:
        print(f"[tts-exports] cleanup failed: {e}", flush=True)
        return 0


def _detect_product_name(text):
    """Tìm tên sản phẩm được nhắc trong văn bản (dựa trên data sản phẩm
    có sẵn). Lấy sản phẩm xuất hiện sớm nhất; nếu trùng vị trí thì lấy
    tên dài hơn. Trả về tên chuẩn hoặc None."""
    if not text:
        return None
    names = _extract_product_names(PRODUCT_DATA)
    # Sản phẩm Ortiz hay viết kịch bản nhưng không có trong data rút gọn.
    for extra in ("Asáu", "Rylex"):
        names.setdefault(extra.lower(), extra)
    # Bỏ các dòng tiêu đề/ghi chú mà bộ tách tên nhận nhầm thành sản phẩm.
    for noise in ("lưu ý", "nguồn", "trên web", "vi sinh"):
        names.pop(noise, None)
    if not names:
        return None
    low = text.lower()
    best = None  # (vị trí, độ dài tên, tên chuẩn)
    for key, disp in names.items():
        m = re.search(r"\b" + re.escape(key) + r"\b", low)
        if not m:
            continue
        cand = (m.start(), len(key), disp)
        if best is None or cand[0] < best[0] or (cand[0] == best[0] and cand[1] > best[1]):
            best = cand
    return best[2] if best else None


def _product_entry_lines(data_text, product):
    """Lấy (các) dòng mô tả một sản phẩm trong data (dòng '- Tên: ...').
    Trả về list dòng (thường 1 dòng) hoặc [] nếu không có."""
    if not data_text or not product:
        return []
    out = []
    pat = re.compile(r"^\s*[-*•]\s*" + re.escape(product) + r"\s*[:\-–—]\s*(.+)$",
                     re.IGNORECASE | re.MULTILINE)
    for m in pat.finditer(data_text):
        out.append(f"- {product}: {m.group(1).strip()}")
    if out:
        return out
    # Dạng không có gạch đầu dòng: 'Tên: mô tả...' ở đầu dòng.
    pat2 = re.compile(r"^" + re.escape(product) + r"\s*[:\-–—]\s*(.+)$",
                      re.IGNORECASE | re.MULTILINE)
    for m in pat2.finditer(data_text):
        out.append(f"- {product}: {m.group(1).strip()}")
    return out


def _compact_data_block(text, custom_data=None):
    """Data rút gọn gửi kèm cho AI: CHỈ thông tin của sản phẩm được nhắc
    trong văn bản + danh sách tên sản phẩm. Gửi cả data đầy đủ (6.500 ký tự)
    làm AI tốn hết token suy luận rồi trả về rỗng, nên phải rút gọn."""
    product = _detect_product_name(text)
    lines = []
    if product:
        if custom_data:
            lines += _product_entry_lines(custom_data, product)
        lines += _product_entry_lines(PRODUCT_DATA, product)
        if not lines:
            lines.append(f"- {product}: (sản phẩm có thật, chưa có chi tiết "
                         "trong data mặc định — giữ nguyên tên này, không đoán "
                         "thành phần)")
    names = _extract_product_names(PRODUCT_DATA)
    for extra in ("Asáu", "Rylex"):
        names.setdefault(extra.lower(), extra)
    for noise in ("lưu ý", "nguồn", "trên web", "vi sinh"):
        names.pop(noise, None)
    known = ", ".join(sorted(set(names.values())))
    block = ""
    if custom_data:
        block += ("DATA SẢN PHẨM DO NGƯỜI DÙNG CUNG CẤP (chính xác nhất, "
                  "chỉ phần liên quan):\n" + ("\n".join(lines) if lines else
                  "(không thấy sản phẩm này trong data bạn tải lên)") + "\n\n")
    block += ("DATA SẢN PHẨM MẶC ĐỊNH (chỉ phần liên quan):\n" +
              ("\n".join(lines) if lines else "(không thấy sản phẩm này "
               "trong data mặc định)") + "\n\n")
    block += f"Tên các sản phẩm đã biết: {known}."
    return block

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


# ---------- Sửa văn bản (tab mới) ----------
# Sửa chính tả + áp data sản phẩm Sinh Học Châu Á để văn bản hợp lý:
# 1) Quy tắc có sẵn (luôn chạy): bỏ "spp.", sửa các lỗi nghe nhầm thường gặp,
#    viết số bằng chữ để web đọc (TTS) nhận diện dễ.
# 2) AI Groq (khi có key): đọc lại toàn bộ văn bản theo data sản phẩm.

def _load_product_data():
    for candidate in (
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "sinhhocchaua-products.md"),
        "data/sinhhocchaua-products.md",
    ):
        try:
            with open(candidate, encoding="utf-8") as f:
                return f.read()
        except OSError:
            continue
    return ""


PRODUCT_DATA = _load_product_data()


def _load_product_data_all():
    """Bản rút gọn 124 sản phẩm 3 công ty (tên + thành phần + công dụng),
    dùng để tab Sửa văn bản đối chiếu tên/thành phần cho mọi sản phẩm,
    kể cả khi máy chưa tải data lên."""
    for candidate in (
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "products-all-compact.md"),
        "data/products-all-compact.md",
    ):
        try:
            with open(candidate, encoding="utf-8") as f:
                return f.read()
        except OSError:
            continue
    return ""


PRODUCT_DATA_ALL = _load_product_data_all()


def _relevant_product_lines(text):
    """Lấy các dòng data (tên + thành phần) của đúng sản phẩm được nhắc
    trong văn bản, để AI đối chiếu mà không cần nhét cả 124 sản phẩm
    vào prompt. Trả về "" nếu không nhắc sản phẩm nào."""
    if not PRODUCT_DATA_ALL or not text:
        return ""
    low = text.lower()
    hits = []
    for line in PRODUCT_DATA_ALL.splitlines():
        m = re.match(r"^- (.+?) \([^)]*\):", line)
        if not m:
            continue
        name = re.split(r"\s+[–—-]\s+", m.group(1), maxsplit=1)[0].strip()
        # Bỏ "(...)" ở cuối tên cho khớp với tên đã tách (vd "TRICHODERMA BT (lỏng)").
        name = re.sub(r"\s*\([^)]*\)\s*$", "", name).strip()
        if not name:
            continue
        if re.search(r"\b" + re.escape(name.lower()) + r"\b", low):
            hits.append(line)
    return "\n".join(hits)

_ONES = ["không", "một", "hai", "ba", "bốn", "năm", "sáu", "bảy", "tám", "chín"]
_SCALES = ["", "ngàn", "triệu", "tỷ", "ngàn tỷ", "triệu tỷ"]


def _read_3digits(v):
    """Đọc số 0-999 theo giọng miền Nam (mốt, lăm, lẻ)."""
    h, t, o = v // 100, (v // 10) % 10, v % 10
    parts = []
    if h:
        parts.append(f"{_ONES[h]} trăm")
    if t == 0 and o:
        parts.append(f"lẻ {_ONES[o]}" if h else _ONES[o])
    elif t == 1:
        parts.append("mười" + (" một" if o == 1 else " lăm" if o == 5 else f" {_ONES[o]}" if o else ""))
    elif t > 1:
        parts.append(f"{_ONES[t]} mươi" + (" mốt" if o == 1 else " lăm" if o == 5 else f" {_ONES[o]}" if o else ""))
    return " ".join(parts)


def _int_to_words(n):
    """Đọc số nguyên thành chữ (giọng miền Nam: ngàn, lẻ, mốt, lăm)."""
    if n == 0:
        return "không"
    groups = []
    while n:
        groups.append(n % 1000)
        n //= 1000
    highest = max(i for i, g in enumerate(groups) if g)
    pending = False
    out = []
    for i in range(highest, -1, -1):
        v = groups[i]
        if v == 0:
            if i and any(groups[j] for j in range(i)):
                pending = True
            continue
        need_kt = i != highest and v < 100
        prefix = "không trăm " if (pending or need_kt) else ""
        pending = False
        core = f"lẻ {_ONES[v]}" if (v < 10 and i != highest) else _read_3digits(v)
        out.append(prefix + core + (f" {_SCALES[i]}" if i else ""))
    return " ".join(out)


def _number_token_to_words(token):
    """Đọc một số trong văn bản: '1.350.000' -> 'một triệu ba trăm năm mươi ngàn',
    '6,5' -> 'sáu phẩy năm'. Dấu chấm là phân cách hàng ngàn, dấu phẩy là thập phân."""
    t = token
    t = re.sub(r"\.(?=\d{3}(\D|$))", "", t)  # bỏ dấu chấm phân cách hàng ngàn
    if "," in t or "." in t:
        sep = "," if "," in t else "."
        whole, frac = t.split(sep, 1)
        whole_words = _int_to_words(int(whole)) if whole else "không"
        frac_words = " ".join(_ONES[int(c)] for c in frac if c.isdigit())
        return f"{whole_words} phẩy {frac_words}" if frac_words else whole_words
    return _int_to_words(int(t))


_UNITS = {
    "m²": "mét vuông", "m2": "mét vuông", "m³": "mét khối", "m3": "mét khối",
    "km": "ki lô mét", "cm": "xen ti mét", "mm": "mi li mét",
    "ml": "mi li lít", "mg": "mi li gam", "kg": "ki lô gam",
    "ppm": "ppm", "nm": "na nô mét", "%": "phần trăm", "đ": "đồng",
    "g": "gam", "l": "lít", "m": "mét",
}
_UNIT_RE = r"(?:m²|m³|km|cm|mm|ml|mg|kg|ppm|nm|%|đ|g|l|m)"
_NUMBER_RE = re.compile(r"(\d+(?:[.,]\d+)*)([ \t]*" + _UNIT_RE + r")?(?![\wÀ-ỹ])")
_RANGE_RE = re.compile(r"(\d+(?:[.,]\d+)*)\s*[–—-]\s*(\d+(?:[.,]\d+)*)")


def _convert_numbers_in_text(text):
    """Viết mọi con số trong văn bản thành chữ (kèm đơn vị nếu có)."""
    placeholders = {}

    def letter_code(i):
        # Mã chỉ gồm chữ cái (không chứa số) để regex số không chạm vào được.
        code = ""
        i += 1
        while i:
            i, r = divmod(i - 1, 26)
            code = chr(65 + r) + code
        return code

    def protect(pattern, label):
        def repl(m):
            key = f"\x00{label}{letter_code(len(placeholders))}\x00"
            placeholders[key] = m.group(0)
            return key
        return re.sub(pattern, repl, text)

    # Bảo vệ tên sản phẩm có số và ký hiệu khoa học khỏi bị đổi thành chữ.
    text = protect(r"Super 888", "P")
    # Tên kiểu A6, BS06: chữ + số — không phải số lượng, giữ nguyên.
    text = protect(r"\b[A-Za-zÀ-ỹ]+\d[A-Za-zÀ-ỹ0-9]*\b", "P")
    text = protect(r"\d+\s*×\s*10[⁰¹²³⁴⁵⁶⁷⁸⁹]+", "S")
    text = protect(r"\d+\s*x\s*10\^\d+", "S")
    text = protect(r"\d+\s*/\s*\d+", "F")

    def range_repl(m):
        return f"{_number_token_to_words(m.group(1))} đến {_number_token_to_words(m.group(2))}"
    text = _RANGE_RE.sub(range_repl, text)

    def num_repl(m):
        words = _number_token_to_words(m.group(1))
        unit = (m.group(2) or "").strip()
        if unit:
            words += " " + _UNITS[unit]
        return words
    text = _NUMBER_RE.sub(num_repl, text)

    for key, val in placeholders.items():
        text = text.replace(key, val)
    return text


# Các lỗi nghe nhầm / viết sai thường gặp trong lời thoại và transcript.
_FIX_DICT = [
    ("cho to mi âm", "Chaetomium"),
    ("nắm đói kháng", "nấm đối kháng"),
    ("nắm bệnh", "nấm bệnh"),
    ("tứ góc", "tưới gốc"),
    ("thói rễ", "thối rễ"),
    ("thói cũ", "thối thân"),
    ("thói thân", "thối thân"),
    ("xẹo", "sẹo"),
    ("kích rỡi", "kích rễ"),
    ("tổng dư", "tồn dư"),
    ("gaha", "ra hoa"),
    ("giai đoạn gạ", "giai đoạn ra hoa"),
    ("tỷ lệ gạ", "tỷ lệ ra hoa"),
    ("cây gạ", "cây ra hoa"),
    ("chở giá", "trợ giá"),
    ("chỗ giá", "trợ giá"),
    ("vô hà", "giỏ hàng"),
    ("mà nhê", "magie"),
    ("bo kém", "bo, kẽm"),
    ("axit phân vít", "axit fulvic"),
    ("cách nha", "cách nhau"),
    ("chồng ra màu", "trồng rau màu"),
    ("dếp", "đắt"),
    ("nau nuôi", "Nano"),
    ("thù nhanh", "thấm nhanh"),
    ("đồng mìn", "đòng mình"),
    ("tháng thư", "thán thư"),
    ("tính bay", "tiêu diệt"),
    ("neora", "NEORA"),
    ("amium", "Amium"),
    ("super 888", "Super 888"),
    ("topcin", "Topcin+"),
    ("bash & sat", "Bash & Sat"),
    ("nano bạc", "Nano Bạc"),
    ("giáp đồng", "Giáp Đồng"),
    ("trichoderma", "Trichoderma"),
    ("triray", "TRIRAY"),
    ("metar", "Metar"),
    ("disa", "Disa"),
    ("fygo", "Fygo"),
    ("kila", "Kila"),
    ("kido", "Kido"),
    ("kira", "Kira"),
    ("kitox", "Kitox"),
    ("paver", "Paver"),
    ("mofi", "Mofi"),
    ("mela", "MELA"),
    ("flora", "FLORA"),
    ("stopa", "STOPA"),
    ("biota", "BIOTA"),
    ("butaa", "BUTAA"),
    ("doping", "Doping"),
    ("asia pro", "ASIA Pro"),
    ("xô vi sinh", "Xô vi sinh"),
    ("can vi sinh", "Can vi sinh"),
    # Whisper hay nghe nhầm tên Rylex.
    ("gai lét", "Rylex"),
    ("gai léc", "Rylex"),
    ("rai léc", "Rylex"),
    ("rai lét", "Rylex"),
    ("rylex", "Rylex"),
    # Whisper hay nghe nhầm "rước đòng trổ thoát" và "đòng" (bông lúa).
    ("gước đồng", "rước đòng"),
    ("rước đồng", "rước đòng"),
    ("nuôi đồng", "nuôi đòng"),
    ("tổ thoát", "trổ thoát"),
    ("đồng còn nhỏ", "đòng còn nhỏ"),
    ("lớn đồng", "lớn đòng"),
    ("đồng to", "đòng to"),
]


_NAME_DENYLIST = {"sheet", "ngay tong hop", "tên sản phẩm", "link", "stt"}


def _extract_product_names(custom_data):
    """Lấy tên sản phẩm từ data người dùng tải lên để chuẩn hoá cách viết.
    Nhận dạng dòng kiểu 'NEORA: ...', '- NEORA: ...', 'NEORA - ...' và
    dòng bảng kiểu 'STT | Công ty | Nhóm | Tên sản phẩm | ...' (file tổng
    hợp 124 sản phẩm — cột thứ 4 là tên sản phẩm).
    Trả về dict {tên viết thường: tên chuẩn}."""
    names = {}
    if not custom_data:
        return names
    for line in custom_data.splitlines():
        line = line.strip().lstrip("-*•\t ").strip()
        if not line:
            continue
        # Dòng bảng: "1 | Sinh Học Châu Á | PHÒNG TRỪ BỆNH | Bash & Sat | ..."
        if "|" in line:
            cells = [c.strip() for c in line.split("|")]
            if len(cells) >= 4 and cells[0].isdigit():
                name = cells[3]
                # Tên kèm khẩu hiệu kiểu "Rylex – Rước đòng trổ thoát đều" -> "Rylex".
                name = re.split(r"\s+[–—-]\s+", name, maxsplit=1)[0].strip()
                if (2 <= len(name) <= 40 and len(name.split()) <= 5
                        and name.lower() not in _NAME_DENYLIST
                        and re.search(r"[A-ZÀ-Ỹ0-9]", name)):
                    names[name.lower()] = name
                continue
        m = re.match(r"^([A-Za-zÀ-ỹ0-9][A-Za-zÀ-ỹ0-9 .&+()/-]{0,60}?)\s*[:\-–—]\s+\S", line)
        if not m:
            continue
        name = m.group(1).strip()
        # Bỏ "(Công ty)" ở cuối tên kiểu "Super 888 (Sinh Học Châu Á)".
        name = re.sub(r"\s*\([^)]*\)\s*$", "", name).strip()
        # Tên sản phẩm thường có chữ hoa hoặc chữ số, bỏ các cụm câu dài.
        if len(name) < 2 or len(name.split()) > 5:
            continue
        if name.lower() in _NAME_DENYLIST:
            continue
        if not re.search(r"[A-ZÀ-Ỹ0-9]", name):
            continue
        names[name.lower()] = name
    return names


_CLOUD_PRODUCT_DATA_CACHE = {"text": "", "at": 0.0}
_CLOUD_PRODUCT_DATA_TTL = 600  # giây — tránh gọi Supabase mỗi lần sửa văn bản


def _load_cloud_product_data():
    """Lấy data sản phẩm trong kho chung (Supabase, bảng product_data id=1)
    để tab Sửa văn bản dùng khi máy này chưa lưu data tải lên. Trả về ""
    nếu kho chung chưa bật hoặc đọc lỗi — không bao giờ làm hỏng /fix-text."""
    if not _sync_configured():
        return ""
    import time
    now = time.monotonic()
    if (_CLOUD_PRODUCT_DATA_CACHE["text"]
            and now - _CLOUD_PRODUCT_DATA_CACHE["at"] < _CLOUD_PRODUCT_DATA_TTL):
        return _CLOUD_PRODUCT_DATA_CACHE["text"]
    try:
        status, data = _sb_rest(
            "GET", "/product_data",
            params={"select": "content,updated_at", "id": "eq.1"})
        text = ""
        if status == 200 and isinstance(data, list) and data:
            text = (data[0].get("content") or "").strip()[:MAX_CUSTOM_DATA_CHARS]
    except Exception:
        text = ""
    _CLOUD_PRODUCT_DATA_CACHE["text"] = text
    _CLOUD_PRODUCT_DATA_CACHE["at"] = now
    return text


def _apply_fix_rules(text, numbers_as_words=True, extra_names=None):
    """Áp quy tắc sửa có sẵn, trả về (text đã sửa, danh sách thay đổi)."""
    changes = []
    # Bỏ "spp." sau tên vi sinh vật (giữ dấu chấm cuối câu nếu có).
    new_text, n = re.subn(r"\s+spp\.$", ".", text)
    if n:
        text, changes = new_text, changes + ["đã bỏ chữ spp."]
    new_text, n = re.subn(r"\s+spp\.?(?=[,\s])", "", text)
    if n:
        text, changes = new_text, changes + ["đã bỏ chữ spp."]
    for wrong, right in _FIX_DICT:
        pattern = re.compile(r"\b" + re.escape(wrong) + r"\b", re.IGNORECASE)
        new_text, n = pattern.subn(right, text)
        if n:
            text = new_text
            changes.append(f"{wrong} → {right}")
    # Tên sản phẩm trong data người dùng tải lên được chuẩn hoá cách viết.
    if extra_names:
        for lower, canonical in extra_names.items():
            pattern = re.compile(r"\b" + re.escape(lower) + r"\b", re.IGNORECASE)
            new_text, n = pattern.subn(canonical, text)
            if n:
                text = new_text
                changes.append(f"tên sản phẩm {canonical}")
    if numbers_as_words:
        new_text = _convert_numbers_in_text(text)
        if new_text != text:
            text = new_text
            changes.append("số đã viết bằng chữ")
    return text, changes


GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"
# llama-3.3-70b-versatile đã bị Groq ngừng phục vụ gói Free từ 16/08/2026
# (trả 404 model_retired); model thay thế Groq chỉ định là gpt-oss.
# gpt-oss là model suy luận: nó viết suy nghĩ trước, suy nghĩ cũng tính vào
# max_tokens — để max_tokens thấp (1500) là nó dùng hết ngân sách để suy nghĩ
# rồi trả về content rỗng. Cần reasoning_effort low + max_tokens lớn (4000).
GROQ_FIX_MODELS = ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]


def _fix_with_groq(text, custom_data=None, extra_data=None):
    """Nhờ AI Groq sửa văn bản theo data sản phẩm. Trả về (text, model).
    custom_data là data do người dùng tải lên — được ưu tiên hơn data mặc định.
    extra_data là các dòng data của đúng sản phẩm được nhắc trong văn bản."""
    if not GROQ_API_KEY:
        return None, None
    system = ("Bạn là biên tập viên chuyên sửa lời thoại bán hàng nông nghiệp "
              "giọng miền Tây. Chỉ trả về văn bản đã sửa, không giải thích, "
              "không thêm lời dẫn, không thêm tiêu đề.")
    # Chỉ gửi data LIÊN QUAN (vài trăm ký tự), KHÔNG gửi cả data mặc định
    # (6.500 ký tự) — gửi cả khối lớn làm AI tốn hết token suy luận rồi
    # trả về rỗng (finish_reason=length). Tên sản phẩm đã được quy tắc
    # sửa trước, nên AI chỉ cần data của đúng sản phẩm đó để đối chiếu.
    data_block = ""
    if custom_data:
        product = _detect_product_name(text)
        rel = _product_entry_lines(custom_data, product) if product else []
        if rel:
            data_block += ("DATA SẢN PHẨM DO NGƯỜI DÙNG CUNG CẤP (chính xác nhất, "
                           "chỉ phần liên quan):\n" + "\n".join(rel) + "\n\n")
        elif len(custom_data) <= 2000:
            data_block += ("DATA SẢN PHẨM DO NGƯỜI DÙNG CUNG CẤP (chính xác nhất):\n"
                           + custom_data + "\n\n")
    if extra_data:
        data_block += ("DATA SẢN PHẨM LIÊN QUAN (tên + thành phần chuẩn của các "
                       "sản phẩm được nhắc trong văn bản — dùng để đối chiếu, "
                       "không được đổi tên/thành phần khác với data này):\n"
                       + extra_data + "\n\n")
    if not data_block:
        names = _extract_product_names(PRODUCT_DATA)
        for extra in ("Asáu", "Rylex"):
            names.setdefault(extra.lower(), extra)
        for noise in ("lưu ý", "nguồn", "trên web", "vi sinh"):
            names.pop(noise, None)
        data_block = ("Tên các sản phẩm đã biết: " +
                      ", ".join(sorted(set(names.values()))) + ".\n\n")
    user = ("Sửa văn bản dưới đây theo DATA SẢN PHẨM đi kèm.\n"
            "1. Sửa lỗi chính tả tiếng Việt, lỗi nghe nhầm (do ghi âm/Whisper) "
            "và ngữ pháp.\n"
            "2. Tên sản phẩm và thành phần: ĐỐI CHIẾU với data và SỬA cho đúng "
            "tên chuẩn trong data — chỉ sửa khi văn bản gốc rõ ràng là nghe "
            "nhầm hoặc viết sai tên đó (ví dụ 'gai lét' hay 'Rai léc' là nghe "
            "nhầm của 'Rylex', 'A mi um' là 'Amium'). Nếu không chắc là tên "
            "nào thì GIỮ NGUYÊN, không được đoán. Không được đổi một từ thường "
            "thành tên sản phẩm (ví dụ chữ 'nano' trong thành phần thì giữ "
            "nguyên 'nano', không đổi thành 'Nano Bạc').\n"
            "3. Được gộp câu, viết lại câu và thêm từ nối cho câu văn trôi "
            "chảy, tự nhiên hơn — nhưng KHÔNG được bỏ bất kỳ chi tiết nào "
            "(liều lượng, số lượng, giá, khuyến mãi, tên sản phẩm, thành "
            "phần) và KHÔNG được thêm thông tin mới (công dụng, liều lượng, "
            "thành phần) không có trong văn bản gốc và data.\n"
            "Giữ giọng miền Tây tự nhiên, gần gũi, xưng hô em – anh chị – "
            "bà con. Giữ nguyên các số đã viết bằng chữ, không viết lại "
            "thành số. Bỏ chữ \"spp.\" sau tên vi sinh vật.\n\n"
            + data_block +
            f"VĂN BẢN CẦN SỬA:\n{text}")
    for model in GROQ_FIX_MODELS:
        payload = {"model": model,
                   "messages": [{"role": "system", "content": system},
                                {"role": "user", "content": user}],
                   "temperature": 0.1, "max_tokens": 4000}
        if "gpt-oss" in model:
            payload["reasoning_effort"] = "low"
        resp = requests.post(
            GROQ_CHAT_URL,
            headers={"Authorization": f"Bearer {GROQ_API_KEY}",
                     "Content-Type": "application/json"},
            json=payload,
            timeout=180,
        )
        if resp.status_code in (404, 413):
            print(f"[fix-text] groq model={model} status={resp.status_code} "
                  f"body={resp.text[:300]}", flush=True)
            continue  # thử model dự phòng
        if resp.status_code == 401:
            raise RuntimeError("Key Groq không đúng, kiểm tra lại GROQ_API_KEY trên Railway")
        if resp.status_code == 429:
            raise RuntimeError("Groq đang giới hạn yêu cầu, thử lại sau vài phút nhé")
        if resp.status_code != 200:
            print(f"[fix-text] groq model={model} status={resp.status_code} "
                  f"body={resp.text[:300]}", flush=True)
            raise RuntimeError(f"Groq trả lỗi {resp.status_code}, thử lại sau nhé")
        choice = resp.json()["choices"][0]
        message = choice.get("message") or {}
        content = (message.get("content") or "").strip()
        if not content:
            # gpt-oss đôi khi để cả đáp án trong kênh reasoning.
            content = (message.get("reasoning_content")
                       or message.get("reasoning") or "").strip()
            content = re.sub(r"</?think>", "", content).strip()
        content = re.sub(r"^```(?:\w+)?\s*", "", content)
        content = re.sub(r"\s*```$", "", content).strip()
        content = re.sub(r"^(đây là|văn bản đã sửa|bản sửa|kết quả)[^:\n]*:\s*", "",
                         content, flags=re.IGNORECASE)
        print(f"[fix-text] groq model={model} status={resp.status_code} "
              f"finish={choice.get('finish_reason')} content_len={len(content)}",
              flush=True)
        if not content:
            print(f"[fix-text] groq model={model} empty content, "
                  f"finish={choice.get('finish_reason')}, "
                  f"usage={resp.json().get('usage')}", flush=True)
            continue  # model trả về rỗng, thử model dự phòng
        return content, model
    raise RuntimeError("AI Groq trả về rỗng lúc này, thử lại sau nhé")


@app.route("/product-data", methods=["GET"])
def product_data():
    """Trả về data sản phẩm mặc định để người dùng xem/sửa rồi tải lên."""
    return jsonify({"data": PRODUCT_DATA})


# ---------- Kho chung Supabase: đồng bộ giọng + data giữa các máy ----------
@app.route("/api/sync-status", methods=["GET"])
def sync_status():
    return jsonify({"configured": _sync_configured()})


@app.route("/api/voices", methods=["GET"])
def sync_list_voices():
    if not _sync_configured():
        return jsonify({"error": "SYNC_NOT_CONFIGURED"}), 503
    status, data = _sb_rest(
        "GET", "/voices",
        params={"select": "id,name,ref_text,file_name,created_at",
                "order": "created_at.desc"})
    if status != 200 or not isinstance(data, list):
        return jsonify({"error": "Không đọc được kho chung lúc này"}), 502
    return jsonify({"voices": data})


@app.route("/api/voices", methods=["POST"])
def sync_upload_voice():
    if not _sync_configured():
        return jsonify({"error": "SYNC_NOT_CONFIGURED"}), 503
    if "audio" not in request.files:
        return jsonify({"error": "Vui lòng upload file audio"}), 400
    audio_file = request.files["audio"]
    if not audio_file.filename or not _allowed_file(audio_file.filename):
        return jsonify({"error": "File audio không đúng định dạng"}), 400
    audio_bytes = audio_file.read()
    if len(audio_bytes) > MAX_AUDIO_BYTES:
        return jsonify({"error": "File audio tối đa 10 MB"}), 400
    name = (request.form.get("name") or "Giọng mẫu").strip()[:100]
    ref_text = (request.form.get("ref_text") or "").strip()[:MAX_REF_TEXT_CHARS]
    ext = audio_file.filename.rsplit(".", 1)[1].lower()
    storage_path = f"{uuid.uuid4().hex}.{ext}"
    content_type = audio_file.mimetype or "audio/mpeg"
    if not _sb_storage_upload(storage_path, audio_bytes, content_type):
        return jsonify({"error": "Không tải file audio lên kho chung được"}), 502
    status, data = _sb_rest(
        "POST", "/voices",
        json_body={"name": name, "ref_text": ref_text,
                   "file_name": audio_file.filename,
                   "storage_path": storage_path},
        prefer="return=representation")
    if status not in (200, 201) or not data:
        _sb_storage_delete(storage_path)
        return jsonify({"error": "Không lưu được giọng vào kho chung"}), 502
    row = data[0] if isinstance(data, list) else data
    return jsonify({"voice": {
        "id": row.get("id"), "name": row.get("name"),
        "ref_text": row.get("ref_text"), "file_name": row.get("file_name"),
        "created_at": row.get("created_at")}})


@app.route("/api/voices/<voice_id>", methods=["DELETE"])
def sync_delete_voice(voice_id):
    if not _sync_configured():
        return jsonify({"error": "SYNC_NOT_CONFIGURED"}), 503
    status, data = _sb_rest(
        "GET", "/voices",
        params={"select": "storage_path", "id": f"eq.{voice_id}"})
    if status == 200 and isinstance(data, list) and data:
        _sb_storage_delete(data[0].get("storage_path") or "")
    _sb_rest("DELETE", "/voices", params={"id": f"eq.{voice_id}"})
    return jsonify({"ok": True})


@app.route("/api/voices/<voice_id>/audio", methods=["GET"])
def sync_voice_audio(voice_id):
    if not _sync_configured():
        return jsonify({"error": "SYNC_NOT_CONFIGURED"}), 503
    status, data = _sb_rest(
        "GET", "/voices",
        params={"select": "storage_path,file_name", "id": f"eq.{voice_id}"})
    if status != 200 or not isinstance(data, list) or not data:
        return jsonify({"error": "Không tìm thấy giọng này trong kho chung"}), 404
    audio = _sb_storage_download(data[0].get("storage_path") or "")
    if audio is None:
        return jsonify({"error": "Không tải được file audio từ kho chung"}), 502
    return send_file(BytesIO(audio),
                     mimetype="audio/mpeg",
                     as_attachment=False,
                     download_name=data[0].get("file_name") or "voice.mp3")


@app.route("/api/tts-handoff", methods=["POST"])
def tts_handoff():
    """Nhận file mp3 giọng đọc vừa tạo, đưa lên kho Supabase rồi trả về
    link ký (có hiệu lực 24 giờ) để app Video Editor mở và nhập làm nhạc nền.
    File nằm trong bucket riêng tư, chỉ ai có link mới tải được."""
    if not _sync_configured():
        return jsonify({"error": "SYNC_NOT_CONFIGURED"}), 503
    if "audio" not in request.files:
        return jsonify({"error": "Vui lòng gửi file audio"}), 400
    audio_file = request.files["audio"]
    audio_bytes = audio_file.read()
    if not audio_bytes:
        return jsonify({"error": "File audio rỗng"}), 400
    if len(audio_bytes) > 20 * 1024 * 1024:
        return jsonify({"error": "File audio tối đa 20 MB"}), 400
    # Dọn file cũ quá 3 ngày trước khi lưu file mới (best-effort).
    _cleanup_old_tts_exports()
    # Đặt tên file theo sản phẩm được nhắc trong văn bản (vd: amium-xxxxxxxx.mp3);
    # không thấy sản phẩm thì dùng đầu văn bản như trước.
    text = request.form.get("text", "") or ""
    product = _detect_product_name(text)
    base = _safe_export_name(product) if product else _safe_export_name(request.form.get("name", ""))
    storage_path = f"{base}-{uuid.uuid4().hex[:8]}.mp3"
    _sb_storage_create_bucket(TTS_EXPORT_BUCKET)
    if not _sb_storage_upload(storage_path, audio_bytes, "audio/mpeg",
                              bucket=TTS_EXPORT_BUCKET):
        return jsonify({"error": "Không tải file audio lên kho chung được"}), 502
    url = _sb_storage_sign(TTS_EXPORT_BUCKET, storage_path)
    if not url:
        return jsonify({"error": "Không tạo được link cho file audio"}), 502
    return jsonify({"url": url, "expires_in": TTS_EXPORT_EXPIRES,
                    "name": storage_path})


@app.route("/api/tts-exports", methods=["GET"])
def tts_exports():
    """Liệt kê các file giọng đọc đã lưu trong kho chung (mới nhất trước),
    mỗi file kèm link ký mới (24 giờ) để app Video Editor tải về làm nhạc nền."""
    if not _sync_configured():
        return jsonify({"error": "SYNC_NOT_CONFIGURED"}), 503
    # Dọn file cũ quá 3 ngày trước khi liệt kê (best-effort).
    _cleanup_old_tts_exports()
    items = _sb_storage_list(TTS_EXPORT_BUCKET, limit=50)
    if items is None:
        return jsonify({"error": "Không đọc được kho chung lúc này"}), 502
    out = []
    for it in items:
        name = it.get("name") or ""
        if not name.lower().endswith(".mp3"):
            continue
        url = _sb_storage_sign(TTS_EXPORT_BUCKET, name)
        if not url:
            continue
        out.append({"name": name, "created_at": it.get("created_at") or "",
                    "url": url})
    return jsonify({"items": out})


@app.route("/api/product-data", methods=["GET"])
def sync_get_product_data():
    if not _sync_configured():
        return jsonify({"error": "SYNC_NOT_CONFIGURED"}), 503
    status, data = _sb_rest(
        "GET", "/product_data",
        params={"select": "content,updated_at", "id": "eq.1"})
    if status != 200 or not isinstance(data, list):
        return jsonify({"error": "Không đọc được kho chung lúc này"}), 502
    return jsonify({"data": data[0].get("content", "") if data else ""})


@app.route("/api/product-data", methods=["PUT"])
def sync_put_product_data():
    if not _sync_configured():
        return jsonify({"error": "SYNC_NOT_CONFIGURED"}), 503
    body = request.get_json(silent=True) or {}
    content = (body.get("data") or "").strip()
    if len(content) > MAX_CUSTOM_DATA_CHARS:
        return jsonify({"error": f"Data tối đa {MAX_CUSTOM_DATA_CHARS} ký tự"}), 400
    from datetime import datetime, timezone
    status, _data = _sb_rest(
        "POST", "/product_data",
        json_body={"id": 1, "content": content,
                   "updated_at": datetime.now(timezone.utc).isoformat()},
        prefer="resolution=merge-duplicates")
    if status not in (200, 201):
        return jsonify({"error": "Không lưu được data lên kho chung"}), 502
    return jsonify({"ok": True})


@app.route("/sw.js")
def service_worker():
    """Service worker phải nằm ở gốc (/) để quản lý toàn bộ web."""
    resp = send_from_directory(app.static_folder, "sw.js",
                               mimetype="application/javascript")
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/fix-text", methods=["POST"])
def fix_text():
    data = request.get_json(silent=True) or {}
    text = (data.get("text") or "").strip()
    if not text:
        return jsonify({"error": "Vui lòng nhập văn bản cần sửa"}), 400
    if len(text) > 3000:
        return jsonify({"error": "Văn bản tối đa 3000 ký tự, chia nhỏ ra sửa từng đoạn nhé"}), 400
    use_ai = data.get("use_ai", True)
    numbers_as_words = data.get("numbers_as_words", True)
    custom_data = (data.get("custom_data") or "").strip()
    if len(custom_data) > MAX_CUSTOM_DATA_CHARS:
        return jsonify({"error": f"Data tải lên tối đa {MAX_CUSTOM_DATA_CHARS} ký tự, rút gọn lại nhé"}), 400
    # Máy này chưa lưu data tải lên thì đọc data sản phẩm trong kho chung
    # (124 sản phẩm) để tab Sửa văn bản vẫn đối chiếu được tên/thành phần.
    used_cloud_data = False
    if not custom_data:
        custom_data = _load_cloud_product_data()
        used_cloud_data = bool(custom_data)
    data_note = (" (đã dùng data bạn tải lên)" if data.get("custom_data")
                 else " (đã dùng data sản phẩm trong kho chung)" if used_cloud_data
                 else "")
    # Tên sản phẩm để chuẩn hoá cách viết: lấy từ data 124 sản phẩm +
    # data mặc định trước, data người dùng tải lên (hoặc kho chung) đè lên
    # sau vì là chính xác nhất.
    extra_names = _extract_product_names(PRODUCT_DATA_ALL)
    extra_names.update(_extract_product_names(PRODUCT_DATA))
    extra_names.update(_extract_product_names(custom_data))

    method = "rules"
    note = ""
    # Quy tắc chạy TRƯỚC để AI nhận văn bản sạch (ít phải đoán, ít bỏ sót),
    # rồi chạy lại SAU để ép lại số bằng chữ, spp., từ điển.
    fixed, changes = _apply_fix_rules(text, numbers_as_words=numbers_as_words,
                                      extra_names=extra_names)
    if use_ai:
        try:
            ai_text, _model = _fix_with_groq(
                fixed, custom_data=custom_data or None,
                extra_data=_relevant_product_lines(fixed) or None)
            if ai_text:
                fixed = ai_text
                method = "ai"
        except RuntimeError as exc:
            note = str(exc) + " — đã sửa bằng quy tắc có sẵn."
        except Exception:
            note = "Không gọi được AI lúc này — đã sửa bằng quy tắc có sẵn."
    fixed, changes2 = _apply_fix_rules(fixed, numbers_as_words=numbers_as_words,
                                       extra_names=extra_names)
    changes = changes + [c for c in changes2 if c not in changes]
    if method == "ai" and not note:
        note = "Đã sửa bằng AI (Groq) theo data sản phẩm Sinh Học Châu Á." + data_note
    elif method == "rules" and not note:
        note = ("Đã sửa bằng quy tắc có sẵn."
                + ("" if GROQ_API_KEY else " (Chưa có key Groq nên chưa dùng AI.)")
                + data_note)
    return jsonify({"text": fixed, "method": method, "changes": changes, "note": note})


if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    debug = os.getenv("FLASK_DEBUG", "false").lower() == "true"
    app.run(debug=debug, host="0.0.0.0", port=port)
