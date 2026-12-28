# Quy tắc dự án: AeroCheck Long Thành (MVP)

## 1. Mục tiêu & Kiến trúc

- **Mục tiêu:** Bản Demo MVP web app cho cuộc thi _Sáng kiến Sinh viên vì Đồng Nai_ (hạn 04/01/2027).
- **Cấu trúc file bắt buộc:**
  - `main.py`: Backend **FastAPI** (cổng 8000, bật CORS `*` cho frontend gọi local).
  - `index.html`: Giao diện **Hành khách** (100% mobile-first, max-width 480px căn giữa trên desktop).
  - `admin.html`: Giao diện **Admin Dashboard** (desktop/tablet, tách riêng hoàn toàn với `index.html`).
  - `.env.example`: Chứa `SUPABASE_URL`, `SUPABASE_KEY`, `AI_API_KEY` (không hardcode key trong code).

## 2. Database Schema & API Contract (TUYỆT ĐỐI KHÔNG TỰ ĐỔI TÊN)

- **Bảng `bags`:** `id` (UUID), `short_id` (text, VD: `LT-8892`), `flight_no` (text), `status` (enum), `photo_base64` (text, JPEG nén <= 200KB), `created_at`.
- **Enum `status` cố định (4 chặng):**
  - `CHECKED_IN` (Đã ký gửi)
  - `SCREENING` (Đang soi chiếu)
  - `CAROUSEL` (Đang ra băng chuyền)
  - `DELIVERED` (Đã nhận đúng chủ)
- **Endpoints chuẩn:**
  - `POST /api/scan-item` (nhận ảnh đồ dùng -> trả `{"level": "GREEN"|"YELLOW"|"RED", "item_name": "...", "reason": "..."}`).
  - `POST /api/bags` (tạo hành lý mới, sinh `short_id` & ảnh QR).
  - `GET /api/bags/{short_id}` (lấy thông tin & trạng thái hành lý).
  - `PATCH /api/bags/{short_id}/status` (Admin đổi chặng hành lý).
  - `POST /api/bags/{short_id}/alert` (báo lấy nhầm / mất dấu).

## 3. Ràng buộc nghiệp vụ & Bảo mật

- **Khâu 1 (Quét AI):** Bắt buộc chỉ trả 3 mức `GREEN`, `YELLOW`, `RED`. Ảnh mờ/không chắc chắn -> mặc định trả `YELLOW` (kiểm tra tay), không đoán bừa.
- **Khâu 2 (QR & Offline):** Payload QR chỉ chứa `short_id` (VD: `LT-8892`), **CẤM** chứa tên, SĐT, số hộ chiếu. Ảnh vali gốc nén JPEG `<= 200KB` và lưu vào **`localStorage`** để mất mạng vẫn hiển thị.
- **Khâu 4 (Fallback/Demo Mode):** Nếu thiếu key Supabase/AI trong `.env`, backend tự động chạy in-memory dictionary/mock có sẵn 3 vali mẫu (`LT-8892`, `LT-1024`, `LT-5501`) để demo không bao giờ bị sập.

## 4. Design System (Đồng nhất giữa `index.html` và `admin.html`)

- **Màu sắc:** Nền `#F8FAFC` | Thẻ `#FFFFFF` | Chữ chính `#0F172A` | Chủ đạo `#0B3C6D`.
- **Trạng thái:** Xanh `#16A34A` | Vàng `#D97706` | Đỏ `#DC2626`.
- **Phong cách:** Sáng sủa, tối giản, nút bấm lớn dễ chạm cho người lớn tuổi. **CẤM** dùng nền tối neon kiểu AI đại trà.
- **Ngôn ngữ:** 100% tiếng Việt tự nhiên, ngắn gọn.

## 5. Kỷ luật sửa code

- Chỉ sửa đúng file/hàm được yêu cầu. Không tự ý đổi tên biến API, không xóa logic đang chạy ổn.
- Không thêm thư viện ngoài danh sách đã cài (`fastapi`, `uvicorn`, `supabase`, `python-multipart`, `qrcode[pil]`, `pillow`) nếu chưa hỏi.
