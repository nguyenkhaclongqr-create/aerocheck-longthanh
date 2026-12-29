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
- Không thêm thư viện ngoài danh sách đã cài (`fastapi`, `uvicorn`, `supabase`, `python-dotenv`, `python-multipart`, `qrcode[pil]`, `pillow`) nếu chưa hỏi.

## 6. Tính năng mở rộng, Kiến trúc Hybrid & Chuẩn giao diện (Cơ sở thuyết minh sản phẩm)

- **Hệ thống Hãng bay & 3 cách kiểm tra đồ dùng (`main.py` + `index.html`):**
  - `AIRLINE_RULES` & `GET /api/airlines`: gồm 5 hãng Việt Nam (`VN`, `VJ`, `QH`, `VU`, `BL` — `region: "VN"`), 9 hãng quốc tế (`SQ`, `KE`, `OZ`, `AK`, `CX`, `BR`, `CI`, `NH`, `TG` — `region: "INTL"`) và `OTHER`. Dropdown trên `index.html` re-render động bằng JS (không dùng `display: none`/`hidden`) theo chặng **Nội địa** (`VN + OTHER`) hoặc **Quốc tế** (`INTL + OTHER`), tự reset về `OTHER` nếu đổi chặng làm hãng cũ không hợp lệ.
  - `POST /api/scan-item`: nhận thêm `airline` và `flight_type`, chuẩn hóa `.upper()`, fallback an toàn về `"OTHER"` / `"DOMESTIC"` nếu gặp giá trị lạ; tách rõ **Quy định an ninh chung (CAAV)** và **Lưu ý riêng theo hãng/chặng** (nhấn mạnh chất lỏng `≤ 100ml/chai, tổng ≤ 1L` và pin `100Wh–160Wh` cho chặng Quốc tế), kèm ghi chú tham khảo hạng Phổ thông tiêu chuẩn.
  - **3 cách tra cứu nhanh cho hành khách:** (1) Quét ảnh AI tách 2 input riêng **Chụp ảnh** (`capture="environment"`) & **Chọn từ thư viện** (`stopPropagation()`), (2) **Quick Check 4 tag** (Pin dự phòng, Chất lỏng / Mỹ phẩm, Kéo / Dao cạo, Laptop) tự đồng bộ theo hãng/chặng, (3) **Bảng tra cứu quy định CAAV** thu gọn mặc định, tìm tiếng Việt không dấu (`normalize("NFD")`) & lọc đa nhóm theo mảng `categories`.
- **Kiến trúc Lịch bay trực quan Hybrid (`Hybrid Flight Adapter`):**
  - `get_flight_info(flight_no)` ưu tiên gọi Live Flight API khi có `FLIGHT_API_KEY`; nếu chưa cấu hình hoặc lỗi/timeout thì tự động fallback sang Supabase bảng `flights` hoặc `DEFAULT_FLIGHTS` in-memory cho Sân bay Long Thành (`VN123`, `VJ456`, `SQ178`, `KE472`, `QH204`).
  - Toàn bộ mốc thời gian (`scheduled_time`, `estimated_time`, `created_at`, `updated_at`, `alerts`) lưu chuẩn **ISO 8601 UTC** ở backend và định dạng **GMT+7 (`Asia/Ho_Chi_Minh`)** qua `formatTimeVN()` ở frontend.
  - Endpoints bổ sung: `GET /api/flights`, `GET /api/flights/{flight_no}`, `PATCH /api/flights/{flight_no}/schedule` (bắt buộc `X-Admin-Pin`; khi đổi sang `LANDED` kèm `sync_bags_to_carousel: true` sẽ tự động chuyển toàn bộ vali chưa `DELIVERED` sang `CAROUSEL`, giữ nguyên `alerts`, ghi `updated_by = "ADMIN"` và trả về `updated_bags_count`), `PATCH /api/flights/{flight_no}/status` (cập nhật chặng hàng loạt theo chuyến bay).
- **Bảo mật, Assisted Check-in & Lưu trữ bền vững:**
  - Khóa quyền quản trị qua header `X-Admin-Pin` so sánh bằng `hmac.compare_digest` (`GET /api/admin/verify` có rate-limit chống brute-force 5 lần sai / 60 giây → HTTP `429`). Hành khách không có PIN chỉ được xác nhận 1 chiều `CAROUSEL → DELIVERED` (`updated_by = "PASSENGER"`).
  - Hỗ trợ **Assisted Check-in** (`contact_phone` tùy chọn, ẩn danh trên `GET /api/bags`, chỉ trả đầy đủ khi có PIN hợp lệ, tuyệt đối không đưa vào QR hay phiếu in giấy), **In phiếu giấy (`@media print`)**, và **Quét QR bằng Camera (`html5-qrcode`)** trên `admin.html`.
  - Chống XSS tuyệt đối: toàn bộ dữ liệu động trên `index.html` và `admin.html` render bằng `textContent` / `escapeHtml()`, không dùng `innerHTML`, `alert()`, `confirm()`, `prompt()`.
- **Chuẩn giao diện `frontend-design`:**
  - Áp dụng tiêu chuẩn **Modern SaaS (Linear / Vercel / Stripe), Korean Minimalist & Apple UI**: header sáng kính mờ (`backdrop-filter`), viền hairline `1px`, tránh thẻ lồng thẻ cạnh tranh viền, 1 màu nhấn chủ đạo `#0B3C6D`, touch target tối thiểu `44px`, font `Be Vietnam Pro` + `Plus Jakarta Sans`, responsive **Mobile 1 cột** (`< 768px`, bottom nav kính mờ) và **Desktop 960px 2 cột** (`>= 768px`, tab bar gọn ngay dưới header).
