# Voice Clone Web App

Website cho phép upload giọng nói mẫu và để AI đọc văn bản theo giọng đó
(Fish Audio Instant Voice Clone + Text-to-Speech, model `s3-pro-free`
— miễn phí, không cần thẻ).

## Tính năng

- Upload file audio mẫu (mp3, wav, m4a, ogg, flac, webm — tối đa 10 MB).
- Nhập đúng lời trong đoạn mẫu (Fish Audio cần bản ghi lời để clone đúng giọng).
- Nhập văn bản để AI đọc theo giọng đó, nghe trực tiếp trên web và tải file mp3 xuống.
- Giới hạn văn bản 5000 ký tự/lần (gói miễn phí của Fish Audio ghi tối đa 500
  ký tự/lần trên trang web, nhưng API chưa công bố giới hạn cụ thể nên web
  thử nới lên 5000 — văn bản dài được chia thành đoạn 500 ký tự, tạo từng
  nhóm 4 đoạn một. Lưu ý: gói miễn phí chỉ có ~7 phút đọc/tháng, bài 5000
  ký tự ≈ 6 phút nên dùng gần hết cả tháng; 10.000 ký tự (~12 phút) vượt
  cả tháng nên không nới lên 10.000 được khi còn dùng gói miễn phí).
- **Giọng đã lưu:** sau khi clone, giọng (file mẫu + bản ghi lời) được lưu vào
  IndexedDB của trình duyệt và hiện trong mục "Giọng đã lưu" — lần sau mở web
  bấm "Dùng" là đọc luôn, không cần upload lại. Lưu ý: danh sách này nằm trên
  trình duyệt (mất khi xóa dữ liệu trình duyệt), không đồng bộ sang máy khác.
- **Tốc độ:** văn bản dài được chia thành từng đoạn ≤500 ký tự và gọi `/speak`
  song song (tối đa 4 đoạn), rồi nối các file mp3 lại thành một file để nghe
  và tải về. Gói miễn phí `s3-pro-free` vẫn xếp hàng khoảng 90-100 giây trước
  khi tạo (đã thử chế độ `latency="low"` ngày 09/12: không nhanh hơn, đã bỏ),
  nên đoạn ngắn vẫn chờ ~1,5 phút; đoạn dài nhờ chia đoạn song song mà nhanh
  hơn hẳn so với tạo một mạch.
- **Tab "Lấy văn bản từ video":** dán link video (YouTube, TikTok, X,
  Facebook...), web trả về văn bản trong video. Cách 1: lấy phụ đề của video
  (YouTube có phụ đề tự động cho hầu hết video) — miễn phí, không cần key.
  Cách 2: nếu không có phụ đề, web tải audio rồi nhờ Groq Whisper
  (`whisper-large-v3-turbo`, gói miễn phí, không cần thẻ) chuyển thành văn
  bản — cần biến `GROQ_API_KEY` trên Railway (tạo key miễn phí tại
  console.groq.com → API Keys, key bắt đầu bằng `gsk_`). Giới hạn: video tối
  đa 10 phút, file audio tối đa 24 MB. Văn bản lấy được có thể đưa sang ô lời
  mẫu hoặc ô văn bản đọc. Lưu ý: YouTube thỉnh thoảng giới hạn tải từ IP máy
  chủ (lỗi 429) — khi đó thử lại sau hoặc dùng link nền tảng khác.
- **Tab "Sửa văn bản":** dán lời thoại hoặc transcript vào, web sửa chính tả,
  sửa các từ nghe nhầm, sửa tên sản phẩm và cách dùng theo data Sinh Học Châu
  Á (`data/sinhhocchaua-products.md`, 32 sản phẩm), bỏ chữ "spp.", và viết số
  bằng chữ để web đọc (TTS) nhận diện dễ (6500 m² → sáu ngàn năm trăm mét
  vuông). Hai lớp: quy tắc có sẵn (từ điển lỗi nghe nhầm, chuyển số thành chữ
  giọng miền Nam: ngàn, lẻ, mốt, lăm) luôn chạy; AI Groq
  (`openai/gpt-oss-120b`, dự phòng `openai/gpt-oss-20b`, dùng key
  `GROQ_API_KEY` đã có, `reasoning_effort: low`, `max_tokens: 4000` — gpt-oss
  là model suy luận nên để max_tokens thấp sẽ trả về rỗng) sửa toàn bộ theo
  data khi được bật — nếu AI lỗi thì tự về quy tắc. Giới hạn 3000 ký tự/lần.
  Văn bản đã sửa đưa được sang ô đọc. Lưu ý: `llama-3.3-70b-versatile` đã bị
  Groq ngừng phục vụ gói Free từ 16/08/2026, đừng dùng lại model này.
- Hỗ trợ tiếng Việt (Fish Audio S3 Pro: tiếng Việt Tier-2 "Fluent").

## Chạy trên máy (local)

1. Đăng ký tài khoản miễn phí tại [Fish Audio](https://fish.audio) (chỉ cần email,
   không cần thẻ), rồi vào trang **Get Started** → bấm **Get your API key**
   (key chỉ hiện 1 lần, lưu lại ngay).
2. Tạo file `.env` trong thư mục này với nội dung:
   ```
   FISH_API_KEY=your_api_key_here
   ```
3. Cài đặt và chạy:
   ```bash
   pip install -r requirements.txt
   python app.py
   ```
4. Mở http://localhost:5000

## Đưa lên mạng (Railway, miễn phí)

1. Đẩy code lên GitHub.
2. Vào [Railway](https://railway.com) → New Project → Deploy from GitHub repo → chọn repo này.
3. Trong phần Variables của service, thêm:
   - `FISH_API_KEY` = API key Fish Audio của bạn.
4. Railway tự deploy — xong sẽ có link dạng `https://web-production-xxxx.up.railway.app`.

Lưu ý: gói miễn phí của Railway sẽ "ngủ" khi không ai dùng, lần mở đầu tiên
sau một lúc có thể mất vài giây để web tỉnh lại.

## Lưu ý quan trọng

- Phải có sự đồng ý của người sở hữu giọng nói.
- Audio mẫu càng sạch, rõ càng tốt (nên 10-30 giây).
- Không dùng để giả mạo hoặc lừa đảo.
- Không bao giờ đưa API key vào code hay commit lên GitHub — key chỉ nằm
  trong file `.env` (đã có trong `.gitignore`) hoặc biến môi trường của host.
- Model `s3-pro-free` là ưu đãi ra mắt của Fish Audio, không công bố hạn mức
  và ngày kết thúc — nếu sau này Fish Audio tắt model miễn phí, đổi hằng số
  `FISH_MODEL` trong `app.py` thành `"s3-pro"` (trả phí theo lượng dùng) hoặc
  dùng model miễn phí khác.

## Cấu trúc

- `app.py` - Backend Flask + Fish Audio (clone + đọc trong 1 lần gọi API)
- `templates/index.html` - Giao diện
- `requirements.txt` - Thư viện cần thiết
- `render.yaml` / `Procfile` / `gunicorn.conf.py` - Cấu hình deploy
