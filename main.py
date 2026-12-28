import base64
import io
import json
import logging
import os
import random
import re
import unicodedata
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Optional

import qrcode
import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from PIL import Image
from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Logging & cấu hình môi trường (đọc file .env bằng python-dotenv)
# ---------------------------------------------------------------------------
logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger("aerocheck")

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip()
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "").strip()
AI_API_KEY = os.environ.get("AI_API_KEY", "").strip()
ADMIN_PIN = os.environ.get("ADMIN_PIN", "").strip()

# ---------------------------------------------------------------------------
# Khởi tạo kết nối Supabase an toàn (Fallback Mode nếu thiếu key)
# ---------------------------------------------------------------------------
supabase_client: Any = None
USE_SUPABASE = False

if SUPABASE_URL and SUPABASE_KEY:
    try:
        from supabase import create_client

        supabase_client = create_client(SUPABASE_URL, SUPABASE_KEY)
        USE_SUPABASE = True
        logger.info("Đã kết nối Supabase thành công.")
    except Exception as exc:
        logger.warning(
            "Không thể khởi tạo Supabase (%s). Tự động chuyển sang chế độ Demo (in-memory).",
            exc,
        )
else:
    logger.info(
        "Thiếu SUPABASE_URL/SUPABASE_KEY hoặc chưa có file .env. Chạy chế độ Demo (in-memory)."
    )

# ---------------------------------------------------------------------------
# Hằng số & Pydantic Schemas (tuân thủ tuyệt đối GEMINI.md)
# ---------------------------------------------------------------------------
BagStatus = Literal["CHECKED_IN", "SCREENING", "CAROUSEL", "DELIVERED"]
ScanLevel = Literal["GREEN", "YELLOW", "RED"]

MAX_PHOTO_BYTES = 200 * 1024  # 200KB


class ScanItemResponse(BaseModel):
    level: ScanLevel
    item_name: str
    reason: str


class BagCreateRequest(BaseModel):
    flight_no: str = Field(..., min_length=1, max_length=32)
    photo_base64: Optional[str] = None
    contact_phone: Optional[str] = None


class BagStatusUpdateRequest(BaseModel):
    status: BagStatus


class BagAlertRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=500)


class BagAlertRecord(BaseModel):
    id: str
    short_id: str
    message: str
    created_at: str
    resolved: bool = False


class BagSummaryAlert(BaseModel):
    id: str
    message: str
    created_at: str
    resolved: bool = False


class BagSummaryResponse(BaseModel):
    short_id: str
    flight_no: str
    status: BagStatus
    photo_base64: Optional[str] = None
    created_at: str
    has_contact_phone: bool = False
    contact_phone_masked: Optional[str] = None
    alerts: list[BagSummaryAlert] = Field(default_factory=list)


class BagResponse(BaseModel):
    id: str
    short_id: str
    flight_no: str
    status: BagStatus
    photo_base64: Optional[str] = None
    contact_phone: Optional[str] = None
    created_at: str
    qr_base64: str
    alerts: list[BagAlertRecord] = Field(default_factory=list)


class BagAlertResponse(BaseModel):
    success: bool
    short_id: str
    alert: BagAlertRecord
    message: str


class BagAlertResolveResponse(BaseModel):
    success: bool
    short_id: str
    resolved_count: int
    message: str


# ---------------------------------------------------------------------------
# Dữ liệu mẫu In-Memory (Fallback/Demo Mode - luôn có sẵn 3 vali mẫu)
# ---------------------------------------------------------------------------
def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


MOCK_BAGS: dict[str, dict[str, Any]] = {
    "LT-8892": {
        "id": "11111111-1111-4111-8111-111111118892",
        "short_id": "LT-8892",
        "flight_no": "VN-214",
        "status": "CHECKED_IN",
        "photo_base64": None,
        "created_at": "2026-12-28T01:30:00+00:00",
    },
    "LT-1024": {
        "id": "22222222-2222-4222-8222-222222221024",
        "short_id": "LT-1024",
        "flight_no": "VJ-156",
        "status": "SCREENING",
        "photo_base64": None,
        "created_at": "2026-12-28T01:45:00+00:00",
    },
    "LT-5501": {
        "id": "33333333-3333-4333-8333-333333335501",
        "short_id": "LT-5501",
        "flight_no": "QH-282",
        "status": "CAROUSEL",
        "photo_base64": None,
        "created_at": "2026-12-28T02:00:00+00:00",
    },
}

MOCK_ALERTS: dict[str, list[dict[str, Any]]] = {}
MOCK_CONTACT_PHONES: dict[str, str] = {}


# ---------------------------------------------------------------------------
# Hàm tiện ích: QR Code (in-memory), nén ảnh JPEG <= 200KB, chuẩn hóa văn bản
# ---------------------------------------------------------------------------
def generate_qr_base64(short_id: str) -> str:
    """Tạo mã QR chỉ chứa short_id (không lưu file ra ổ cứng), trả data URI PNG."""
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=2,
    )
    qr.add_data(short_id)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#0F172A", back_color="#FFFFFF")

    buffer = io.BytesIO()
    img.save(buffer, format="PNG")
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def compress_photo_base64_if_needed(photo_base64: Optional[str]) -> Optional[str]:
    """Đảm bảo ảnh vali dạng JPEG nén <= 200KB nếu nhận được dữ liệu ảnh base64 lớn."""
    if not photo_base64 or not photo_base64.strip():
        return None

    raw = photo_base64.strip()
    b64_payload = raw.split(",", 1)[1] if "," in raw and raw.startswith("data:") else raw

    try:
        img_bytes = base64.b64decode(b64_payload, validate=False)
    except Exception:
        return raw

    if len(img_bytes) <= MAX_PHOTO_BYTES:
        return raw

    try:
        with Image.open(io.BytesIO(img_bytes)) as img:
            if img.mode in ("RGBA", "P", "LA"):
                img = img.convert("RGB")
            elif img.mode != "RGB":
                img = img.convert("RGB")

            quality = 80
            while True:
                out = io.BytesIO()
                img.save(out, format="JPEG", quality=quality, optimize=True)
                data = out.getvalue()
                if len(data) <= MAX_PHOTO_BYTES or (quality <= 25 and max(img.size) <= 480):
                    encoded = base64.b64encode(data).decode("ascii")
                    return f"data:image/jpeg;base64,{encoded}"
                if quality > 30:
                    quality -= 15
                else:
                    new_w = max(320, int(img.width * 0.75))
                    new_h = max(320, int(img.height * 0.75))
                    img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
    except Exception:
        return raw


def _normalize_text(text: str) -> str:
    """Bỏ dấu tiếng Việt và chuyển chữ thường để so khớp tên file linh hoạt."""
    replaced = text.replace("đ", "d").replace("Đ", "D")
    normalized = unicodedata.normalize("NFD", replaced)
    stripped = "".join(ch for ch in normalized if unicodedata.category(ch) != "Mn")
    return stripped.lower()


def _normalize_short_id(short_id: str) -> str:
    return short_id.strip().upper()


def _sanitize_and_validate_phone(contact_phone: Optional[str]) -> Optional[str]:
    """Chuẩn hóa & kiểm tra SĐT liên hệ: bỏ khoảng trắng, chỉ gồm số/+/-, <= 20 ký tự, >= 9 chữ số."""
    if contact_phone is None:
        return None
    cleaned = re.sub(r"\s+", "", contact_phone)
    if not cleaned:
        return None
    digit_count = sum(ch.isdigit() for ch in cleaned)
    if len(cleaned) > 20 or not re.fullmatch(r"[0-9+\-]+", cleaned) or digit_count < 9:
        raise HTTPException(
            status_code=400,
            detail="Số điện thoại liên hệ không hợp lệ (chỉ gồm số, +, -; tối thiểu 9 chữ số và tối đa 20 ký tự).",
        )
    return cleaned


def _mask_contact_phone(contact_phone: Optional[str]) -> Optional[str]:
    """Che SĐT trong danh sách tổng quan (VD: 09***678) để hạn chế lộ hàng loạt."""
    if not contact_phone:
        return None
    cleaned = contact_phone.strip()
    if len(cleaned) <= 5:
        return "***"
    return f"{cleaned[:2]}***{cleaned[-3:]}"


# ---------------------------------------------------------------------------
# Tầng truy xuất dữ liệu (Supabase hoặc In-Memory Fallback)
# ---------------------------------------------------------------------------
def _bag_exists(short_id: str) -> bool:
    if USE_SUPABASE and supabase_client is not None:
        res = (
            supabase_client.table("bags")
            .select("short_id")
            .eq("short_id", short_id)
            .limit(1)
            .execute()
        )
        return bool(res.data)
    return short_id in MOCK_BAGS


def _generate_unique_short_id() -> str:
    for _ in range(100):
        candidate = f"LT-{random.randint(1000, 9999)}"
        if not _bag_exists(candidate):
            return candidate
    raise HTTPException(status_code=500, detail="Không thể sinh mã hành lý mới.")


def _get_bag_record(short_id: str) -> Optional[dict[str, Any]]:
    code = _normalize_short_id(short_id)
    if USE_SUPABASE and supabase_client is not None:
        try:
            res = (
                supabase_client.table("bags")
                .select("id, short_id, flight_no, status, photo_base64, contact_phone, created_at")
                .eq("short_id", code)
                .limit(1)
                .execute()
            )
        except Exception:
            res = (
                supabase_client.table("bags")
                .select("id, short_id, flight_no, status, photo_base64, created_at")
                .eq("short_id", code)
                .limit(1)
                .execute()
            )
        if res.data:
            row = dict(res.data[0])
            if not row.get("contact_phone") and code in MOCK_CONTACT_PHONES:
                row["contact_phone"] = MOCK_CONTACT_PHONES[code]
            return row
        return None
    return MOCK_BAGS.get(code)


def _list_bag_records() -> list[dict[str, Any]]:
    if USE_SUPABASE and supabase_client is not None:
        try:
            res = (
                supabase_client.table("bags")
                .select("id, short_id, flight_no, status, photo_base64, contact_phone, created_at")
                .order("created_at", desc=True)
                .execute()
            )
        except Exception:
            res = (
                supabase_client.table("bags")
                .select("id, short_id, flight_no, status, photo_base64, created_at")
                .order("created_at", desc=True)
                .execute()
            )
        rows = []
        for item in (res.data or []):
            row = dict(item)
            code = row.get("short_id", "")
            if not row.get("contact_phone") and code in MOCK_CONTACT_PHONES:
                row["contact_phone"] = MOCK_CONTACT_PHONES[code]
            rows.append(row)
        return rows
    return sorted(MOCK_BAGS.values(), key=lambda b: b["created_at"], reverse=True)


def _insert_bag_record(record: dict[str, Any]) -> dict[str, Any]:
    phone = record.get("contact_phone")
    if phone:
        MOCK_CONTACT_PHONES[record["short_id"]] = phone

    if USE_SUPABASE and supabase_client is not None:
        try:
            res = supabase_client.table("bags").insert(record).execute()
            if res.data:
                saved = dict(res.data[0])
                if phone and not saved.get("contact_phone"):
                    saved["contact_phone"] = phone
                return saved
            return record
        except Exception:
            # Fallback nếu bảng bags trên Supabase chưa thêm cột contact_phone
            fallback_record = {k: v for k, v in record.items() if k != "contact_phone"}
            res = supabase_client.table("bags").insert(fallback_record).execute()
            saved = dict(res.data[0]) if res.data else dict(fallback_record)
            saved["contact_phone"] = phone
            return saved
    MOCK_BAGS[record["short_id"]] = record
    return record


def _update_bag_status_record(short_id: str, new_status: BagStatus) -> Optional[dict[str, Any]]:
    code = _normalize_short_id(short_id)
    if USE_SUPABASE and supabase_client is not None:
        res = (
            supabase_client.table("bags")
            .update({"status": new_status})
            .eq("short_id", code)
            .execute()
        )
        if res.data:
            return res.data[0]
        return None

    bag = MOCK_BAGS.get(code)
    if not bag:
        return None
    bag["status"] = new_status
    return bag


def _save_alert_record(short_id: str, message: str) -> dict[str, Any]:
    code = _normalize_short_id(short_id)
    alert = {
        "id": str(uuid.uuid4()),
        "short_id": code,
        "message": message.strip(),
        "created_at": _now_iso(),
        "resolved": False,
    }
    MOCK_ALERTS.setdefault(code, []).append(alert)

    if USE_SUPABASE and supabase_client is not None:
        try:
            supabase_client.table("alerts").insert(alert).execute()
        except Exception as exc:
            logger.warning("Không ghi được bảng alerts trên Supabase (đã lưu bộ nhớ): %s", exc)

    return alert


def _get_alerts_for_bag(short_id: str) -> list[dict[str, Any]]:
    code = _normalize_short_id(short_id)
    if USE_SUPABASE and supabase_client is not None:
        try:
            res = (
                supabase_client.table("alerts")
                .select("id, short_id, message, created_at, resolved")
                .eq("short_id", code)
                .order("created_at", desc=True)
                .execute()
            )
            if res.data is not None:
                return [
                    {**row, "resolved": bool(row.get("resolved", False))}
                    for row in res.data
                ]
        except Exception:
            pass
    return [
        {**a, "resolved": bool(a.get("resolved", False))}
        for a in MOCK_ALERTS.get(code, [])
    ]


def _resolve_alerts_for_bag(short_id: str) -> int:
    code = _normalize_short_id(short_id)
    resolved_count = 0

    for alert in MOCK_ALERTS.get(code, []):
        if not alert.get("resolved", False):
            alert["resolved"] = True
            resolved_count += 1

    if USE_SUPABASE and supabase_client is not None:
        try:
            res = (
                supabase_client.table("alerts")
                .update({"resolved": True})
                .eq("short_id", code)
                .eq("resolved", False)
                .execute()
            )
            if res.data is not None:
                resolved_count = max(resolved_count, len(res.data))
        except Exception as exc:
            logger.warning("Không cập nhật được resolved trên Supabase (đã cập nhật bộ nhớ): %s", exc)

    return resolved_count


def _to_bag_summary(record: dict[str, Any]) -> BagSummaryResponse:
    code = record["short_id"]
    raw_alerts = _get_alerts_for_bag(code)
    phone = record.get("contact_phone") or MOCK_CONTACT_PHONES.get(code)
    summary_alerts = [
        BagSummaryAlert(
            id=str(a["id"]),
            message=str(a["message"]),
            created_at=str(a["created_at"]),
            resolved=bool(a.get("resolved", False)),
        )
        for a in raw_alerts
    ]
    return BagSummaryResponse(
        short_id=code,
        flight_no=record["flight_no"],
        status=record["status"],
        photo_base64=record.get("photo_base64"),
        created_at=str(record["created_at"]),
        has_contact_phone=bool(phone),
        contact_phone_masked=_mask_contact_phone(phone),
        alerts=summary_alerts,
    )


def _to_bag_response(record: dict[str, Any]) -> BagResponse:
    code = record["short_id"]
    phone = record.get("contact_phone") or MOCK_CONTACT_PHONES.get(code)
    alerts = [BagAlertRecord(**a) for a in _get_alerts_for_bag(code)]
    return BagResponse(
        id=str(record["id"]),
        short_id=code,
        flight_no=record["flight_no"],
        status=record["status"],
        photo_base64=record.get("photo_base64"),
        contact_phone=phone,
        created_at=str(record["created_at"]),
        qr_base64=generate_qr_base64(code),
        alerts=alerts,
    )


# ---------------------------------------------------------------------------
# Logic Khâu 1: Quét đồ dùng AI (hoặc Mock theo tên file khi thiếu AI_API_KEY)
# ---------------------------------------------------------------------------
def _mock_scan_by_filename(filename: str) -> ScanItemResponse:
    norm = _normalize_text(filename or "")

    red_keywords = ("dao", "xang", "keo", "sung", "bat_lua", "bat-lua", "batlua", "chat_no")
    if any(kw in norm for kw in red_keywords):
        if "xang" in norm or "bat" in norm or "chat_no" in norm:
            return ScanItemResponse(
                level="RED",
                item_name="Chất dễ cháy / Xăng dầu",
                reason="Vật phẩm dễ cháy nổ bị cấm tuyệt đối mang theo cả hành lý xách tay lẫn ký gửi.",
            )
        return ScanItemResponse(
            level="RED",
            item_name="Vật sắc nhọn / Dao kéo",
            reason="Dao và vật sắc nhọn không được phép mang lên khoang hành khách; cần bỏ lại hoặc khai báo ký gửi đúng quy định.",
        )

    if "pin" in norm or "du_phong" in norm or "du-phong" in norm or "powerbank" in norm:
        return ScanItemResponse(
            level="YELLOW",
            item_name="Pin sạc dự phòng / Pin Lithium",
            reason="Không được để trong hành lý ký gửi. Chỉ mang theo hành lý xách tay nếu dung lượng không vượt quá 100Wh và cần nhân viên kiểm tra thông số.",
        )

    if "sac" in norm:
        return ScanItemResponse(
            level="GREEN",
            item_name="Củ sạc / Cáp sạc thông thường",
            reason="Phụ kiện sạc không chứa pin lithium được phép mang theo hành lý xách tay và ký gửi.",
        )

    return ScanItemResponse(
        level="YELLOW",
        item_name="Vật phẩm cần xác minh",
        reason="Chưa thể nhận diện chắc chắn từ ảnh tải lên. Vui lòng xuất trình để nhân viên an ninh kiểm tra trực tiếp.",
    )


def _call_ai_vision_scan(image_bytes: bytes, content_type: str) -> ScanItemResponse:
    """Gọi Gemini API (nếu có AI_API_KEY). Mọi lỗi hoặc ảnh mờ đều trả về YELLOW an toàn."""
    fallback = ScanItemResponse(
        level="YELLOW",
        item_name="Vật phẩm cần kiểm tra thủ công",
        reason="Ảnh chưa đủ rõ hoặc hệ thống AI không thể xác minh chắc chắn. Vui lòng kiểm tra tay tại quầy an ninh.",
    )

    if not image_bytes:
        return fallback

    mime_type = content_type if content_type and content_type.startswith("image/") else "image/jpeg"
    b64_image = base64.b64encode(image_bytes).decode("ascii")

    prompt = (
        "Bạn là chuyên viên an ninh hàng không sân bay quốc tế Long Thành. "
        "Hãy phân tích ảnh đồ dùng hành khách và trả về DUY NHẤT JSON hợp lệ với 3 trường: "
        '{"level": "GREEN"|"YELLOW"|"RED", "item_name": "<tên đồ dùng tiếng Việt ngắn gọn>", '
        '"reason": "<lý do tiếng Việt ngắn gọn, tự nhiên>"}. '
        "Quy tắc bắt buộc: GREEN = được phép mang; YELLOW = có điều kiện/cần kiểm tra tay (VD pin dự phòng, chất lỏng, ảnh mờ không chắc chắn); "
        "RED = vật phẩm cấm (dao, xăng, chất cháy nổ, vũ khí). "
        "Nếu ảnh mờ hoặc không chắc chắn, BẮT BUỘC trả level = YELLOW, tuyệt đối không đoán bừa."
    )

    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt},
                    {"inline_data": {"mime_type": mime_type, "data": b64_image}},
                ]
            }
        ],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1},
    }

    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"gemini-2.0-flash:generateContent?key={AI_API_KEY}"
    )
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        text = body["candidates"][0]["content"]["parts"][0]["text"]
        parsed = json.loads(text)
        level = str(parsed.get("level", "YELLOW")).upper()
        if level not in ("GREEN", "YELLOW", "RED"):
            level = "YELLOW"
        item_name = str(parsed.get("item_name") or "Vật phẩm chưa xác định").strip()
        reason = str(parsed.get("reason") or fallback.reason).strip()
        return ScanItemResponse(level=level, item_name=item_name, reason=reason)
    except (urllib.error.URLError, KeyError, IndexError, ValueError, Exception) as exc:
        logger.warning("AI scan thất bại (%s), trả về YELLOW an toàn.", exc)
        return fallback


# ---------------------------------------------------------------------------
# Khởi tạo FastAPI App & CORS
# ---------------------------------------------------------------------------
app = FastAPI(
    title="AeroCheck Long Thành API",
    description="Backend MVP hỗ trợ kiểm tra đồ dùng và theo dõi hành lý sân bay Long Thành.",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/")
def serve_passenger_app():
    """Trả về giao diện Hành khách (index.html)."""
    index_file = BASE_DIR / "index.html"
    if index_file.is_file():
        return FileResponse(index_file)
    return {
        "service": "AeroCheck Long Thành API",
        "mode": "supabase" if USE_SUPABASE else "demo_in_memory",
        "ai_mode": "live" if AI_API_KEY else "mock",
    }


@app.get("/admin")
def serve_admin_app():
    """Trả về giao diện Admin Dashboard (admin.html) nếu file đã tồn tại."""
    admin_file = BASE_DIR / "admin.html"
    if admin_file.is_file():
        return FileResponse(admin_file)
    return HTMLResponse(
        content="<h3>Trang Admin (admin.html) chưa được tạo.</h3>",
        status_code=404,
    )


@app.get("/api/health")
def health_check() -> dict[str, Any]:
    return {
        "service": "AeroCheck Long Thành API",
        "mode": "supabase" if USE_SUPABASE else "demo_in_memory",
        "ai_mode": "live" if AI_API_KEY else "mock",
    }


@app.get("/api/bags", response_model=list[BagSummaryResponse])
def list_bags() -> list[BagSummaryResponse]:
    """Lấy danh sách tổng quan hành lý (không kèm qr_base64 nặng) cho Admin Dashboard."""
    return [_to_bag_summary(record) for record in _list_bag_records()]


@app.patch("/api/bags/{short_id}/alerts/resolve", response_model=BagAlertResolveResponse)
def resolve_bag_alerts(short_id: str) -> BagAlertResolveResponse:
    """Admin: Đánh dấu đã xử lý toàn bộ cảnh báo đỏ của hành lý."""
    record = _get_bag_record(short_id)
    if not record:
        raise HTTPException(
            status_code=404,
            detail=f"Không tìm thấy hành lý với mã '{_normalize_short_id(short_id)}'.",
        )
    count = _resolve_alerts_for_bag(record["short_id"])
    return BagAlertResolveResponse(
        success=True,
        short_id=record["short_id"],
        resolved_count=count,
        message="Đã đánh dấu xử lý cảnh báo hành lý thành công.",
    )


# ---------------------------------------------------------------------------
# 5 Endpoints chuẩn theo GEMINI.md
# ---------------------------------------------------------------------------
@app.post("/api/scan-item", response_model=ScanItemResponse)
async def scan_item(file: UploadFile = File(...)) -> ScanItemResponse:
    """Khâu 1: Quét ảnh đồ dùng và phân loại GREEN / YELLOW / RED."""
    image_bytes = await file.read()

    if not AI_API_KEY:
        return _mock_scan_by_filename(file.filename or "")

    return _call_ai_vision_scan(image_bytes, file.content_type or "image/jpeg")


@app.post("/api/bags", response_model=BagResponse, status_code=201)
def create_bag(payload: BagCreateRequest) -> BagResponse:
    """Khâu 2: Đăng ký hành lý mới, sinh short_id không trùng và mã QR in-memory."""
    flight_no = payload.flight_no.strip().upper()
    if not flight_no:
        raise HTTPException(status_code=422, detail="Mã chuyến bay không được để trống.")

    validated_phone = _sanitize_and_validate_phone(payload.contact_phone)
    short_id = _generate_unique_short_id()
    compressed_photo = compress_photo_base64_if_needed(payload.photo_base64)

    record = {
        "id": str(uuid.uuid4()),
        "short_id": short_id,
        "flight_no": flight_no,
        "status": "CHECKED_IN",
        "photo_base64": compressed_photo,
        "contact_phone": validated_phone,
        "created_at": _now_iso(),
    }
    saved = _insert_bag_record(record)
    return _to_bag_response(saved)


@app.get("/api/bags/{short_id}", response_model=BagResponse)
def get_bag(short_id: str) -> BagResponse:
    """Khâu 3: Tra cứu thông tin, trạng thái và mã QR của hành lý theo short_id."""
    record = _get_bag_record(short_id)
    if not record:
        raise HTTPException(
            status_code=404,
            detail=f"Không tìm thấy hành lý với mã '{_normalize_short_id(short_id)}'.",
        )
    return _to_bag_response(record)


@app.patch("/api/bags/{short_id}/status", response_model=BagResponse)
def update_bag_status(short_id: str, payload: BagStatusUpdateRequest) -> BagResponse:
    """Admin: Cập nhật trạng thái chặng hành lý (4 chặng cố định)."""
    updated = _update_bag_status_record(short_id, payload.status)
    if not updated:
        raise HTTPException(
            status_code=404,
            detail=f"Không tìm thấy hành lý với mã '{_normalize_short_id(short_id)}'.",
        )
    return _to_bag_response(updated)


@app.post("/api/bags/{short_id}/alert", response_model=BagAlertResponse)
def create_bag_alert(short_id: str, payload: BagAlertRequest) -> BagAlertResponse:
    """Khâu 3/Admin: Báo lấy nhầm hoặc mất dấu hành lý."""
    record = _get_bag_record(short_id)
    if not record:
        raise HTTPException(
            status_code=404,
            detail=f"Không tìm thấy hành lý với mã '{_normalize_short_id(short_id)}'.",
        )
    alert_dict = _save_alert_record(record["short_id"], payload.message)
    alert = BagAlertRecord(**alert_dict)
    return BagAlertResponse(
        success=True,
        short_id=record["short_id"],
        alert=alert,
        message="Đã ghi nhận cảnh báo hành lý thành công.",
    )


if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
