# Voice Clone Web App

Website cho phép upload giọng nói mẫu và để AI đọc văn bản theo giọng đó
(ElevenLabs Instant Voice Clone + Text-to-Speech, model `eleven_multilingual_v2`).

## Tính năng

- Upload file audio mẫu (mp3, wav, m4a, ogg, flac, webm — tối đa 10 MB).
- Clone giọng qua ElevenLabs API, rồi nhập văn bản để AI đọc theo giọng đó.
- Nghe trực tiếp trên web và tải file mp3 xuống.
- Giới hạn văn bản 5.000 ký tự/lần.

## Chạy trên máy (local)

1. Đăng ký tài khoản miễn phí tại [ElevenLabs](https://elevenlabs.io) và lấy API Key.
2. Tạo file `.env` trong thư mục này với nội dung:
   ```
   ELEVENLABS_API_KEY=your_api_key_here
   ```
3. Cài đặt và chạy:
   ```bash
   pip install -r requirements.txt
   python app.py
   ```
4. Mở http://localhost:5000

## Đưa lên mạng (Render, miễn phí)

1. Đẩy code lên GitHub.
2. Vào [Render](https://render.com) → New → Web Service → chọn repo này
   (file `render.yaml` đã cấu hình sẵn).
3. Trong phần Environment Variables, thêm:
   - `ELEVENLABS_API_KEY` = API key ElevenLabs của bạn.
4. Bấm Deploy — xong sẽ có link dạng `https://voice-clone-web.onrender.com`.

Lưu ý: gói miễn phí của Render sẽ "ngủ" khi không ai dùng, lần mở đầu tiên
sau một lúc có thể mất ~30 giây để web tỉnh lại.

## Lưu ý quan trọng

- Phải có sự đồng ý của người sở hữu giọng nói.
- Audio mẫu càng sạch, rõ càng tốt (nên 10-30 giây).
- Không dùng để giả mạo hoặc lừa đảo.
- Không bao giờ đưa API key vào code hay commit lên GitHub — key chỉ nằm
  trong file `.env` (đã có trong `.gitignore`) hoặc biến môi trường của host.

## Cấu trúc

- `app.py` - Backend Flask + ElevenLabs
- `templates/index.html` - Giao diện
- `requirements.txt` - Thư viện cần thiết
- `render.yaml` / `Procfile` - Cấu hình deploy
