import base64
import hmac
import io
import json
import logging
import os
import random
import re
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal, Optional

import qrcode
import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Header, Request, UploadFile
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

SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip()
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "").strip()
AI_API_KEY = (os.getenv("AI_API_KEY") or os.getenv("GEMINI_API_KEY") or "").strip()
AI_VISION_MODEL = (os.getenv("AI_VISION_MODEL") or "gemini-2.5-flash").strip()
AI_CHAT_API_KEY = os.getenv("AI_CHAT_API_KEY", "").strip()
FLIGHT_API_KEY = os.getenv("FLIGHT_API_KEY", "").strip()

logger.info(
    "Trạng thái khóa môi trường | AI_API_KEY=%s | AI_CHAT_API_KEY=%s | FLIGHT_API_KEY=%s | AI_VISION_MODEL=%s",
    "SET" if AI_API_KEY else "MISSING",
    "SET" if AI_CHAT_API_KEY else "MISSING",
    "SET" if FLIGHT_API_KEY else "MISSING",
    AI_VISION_MODEL,
)

_raw_admin_pin = os.getenv("ADMIN_PIN", "").strip()
if not _raw_admin_pin:
    logger.warning(
        "CẢNH BÁO: Không tìm thấy ADMIN_PIN trong biến môi trường, tạm dùng mã mặc định '2027'."
    )
    ADMIN_PIN = "2027"
else:
    ADMIN_PIN = _raw_admin_pin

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
        logger.info("Đã kết nối Supabase thành công (lưu trữ bền vững bảng bags).")
    except Exception as exc:
        logger.warning(
            "CẢNH BÁO: Không thể khởi tạo Supabase (%s). Tự động fallback sang in-memory dict.",
            exc,
        )
else:
    logger.warning(
        "CẢNH BÁO: Thiếu SUPABASE_URL/SUPABASE_KEY. Đang chạy in-memory fallback (dữ liệu chỉ lưu tạm trong RAM)."
    )

# ---------------------------------------------------------------------------
# Hằng số & Pydantic Schemas (tuân thủ tuyệt đối GEMINI.md)
# ---------------------------------------------------------------------------
BagStatus = Literal["CHECKED_IN", "SCREENING", "CAROUSEL", "DELIVERED"]
FlightStatus = Literal["ON_TIME", "DELAYED", "BOARDING", "LANDED", "CANCELLED"]
ScanLevel = Literal["GREEN", "YELLOW", "RED"]

MAX_PHOTO_BYTES = 200 * 1024  # 200KB


class ScanItemResponse(BaseModel):
    level: ScanLevel
    item_name: str
    reason: str
    security_rule: str = ""
    airline_note: str = ""
    airline: str = "OTHER"
    flight_type: str = "DOMESTIC"


class AirlineRuleItem(BaseModel):
    code: str
    name: str
    region: str
    supports_domestic: bool
    summary: str
    carry_on_summary: str
    security_note: str
    disclaimer: str


class FlightResponse(BaseModel):
    flight_no: str
    airline_code: str
    origin_or_dest: str
    scheduled_time: str
    estimated_time: str
    gate: str
    belt: str
    status: FlightStatus
    updated_at: Optional[str] = None
    source: str = "internal"


class FlightScheduleUpdateRequest(BaseModel):
    status: Optional[FlightStatus] = None
    gate: Optional[str] = Field(default=None, max_length=16)
    belt: Optional[str] = Field(default=None, max_length=16)
    estimated_time: Optional[str] = None
    sync_bags_to_carousel: bool = False


class FlightScheduleUpdateResponse(FlightResponse):
    updated_bags_count: int = 0


class ChatRequest(BaseModel):
    message: str = Field(..., max_length=500)
    airline: Optional[str] = "OTHER"
    flight_type: Optional[str] = "DOMESTIC"


class ChatResponse(BaseModel):
    reply: str
    mode: Literal["ai", "rule"]
    matched_topics: list[str] = Field(default_factory=list)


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
    updated_by: Optional[str] = None
    created_at: str
    updated_at: Optional[str] = None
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
    updated_by: Optional[str] = None
    created_at: str
    updated_at: Optional[str] = None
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


class FlightStatusUpdateRequest(BaseModel):
    status: BagStatus
    include_delivered: bool = False


class FlightStatusUpdateResponse(BaseModel):
    flight_no: str
    new_status: BagStatus
    updated_count: int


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
        "contact_phone": None,
        "status": "CHECKED_IN",
        "photo_base64": None,
        "qr_base64": None,
        "alerts": [],
        "updated_by": None,
        "created_at": "2026-12-28T01:30:00+00:00",
        "updated_at": "2026-12-28T01:30:00+00:00",
    },
    "LT-1024": {
        "id": "22222222-2222-4222-8222-222222221024",
        "short_id": "LT-1024",
        "flight_no": "VJ-156",
        "contact_phone": None,
        "status": "SCREENING",
        "photo_base64": None,
        "qr_base64": None,
        "alerts": [],
        "updated_by": None,
        "created_at": "2026-12-28T01:45:00+00:00",
        "updated_at": "2026-12-28T01:45:00+00:00",
    },
    "LT-5501": {
        "id": "33333333-3333-4333-8333-333333335501",
        "short_id": "LT-5501",
        "flight_no": "QH-282",
        "contact_phone": None,
        "status": "CAROUSEL",
        "photo_base64": None,
        "qr_base64": None,
        "alerts": [],
        "updated_by": None,
        "created_at": "2026-12-28T02:00:00+00:00",
        "updated_at": "2026-12-28T02:00:00+00:00",
    },
}

# Theo dõi thử sai PIN theo IP (chống brute-force cho /api/admin/verify)
PIN_FAIL_WINDOW_SECONDS = 60
PIN_MAX_FAILURES = 5
PIN_FAILED_ATTEMPTS: dict[str, list[float]] = {}


def _is_valid_admin_pin(x_admin_pin: Optional[str]) -> bool:
    """So sánh mã PIN bằng hmac.compare_digest để chống timing attack."""
    if not x_admin_pin or not isinstance(x_admin_pin, str):
        return False
    return hmac.compare_digest(x_admin_pin.strip(), ADMIN_PIN)


def _require_admin_pin(x_admin_pin: Optional[str]) -> None:
    if not _is_valid_admin_pin(x_admin_pin):
        raise HTTPException(status_code=401, detail="Mã PIN nhân viên không đúng")


def _get_client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    if forwarded:
        return forwarded
    return request.client.host if request.client else "unknown"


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
# Tầng truy xuất dữ liệu (Supabase bảng bags hoặc In-Memory Fallback)
# ---------------------------------------------------------------------------
SUPABASE_SUMMARY_COLUMNS = (
    "short_id, flight_no, contact_phone, status, photo_base64, alerts, updated_by, created_at, updated_at"
)
SUPABASE_DETAIL_COLUMNS = (
    "short_id, flight_no, contact_phone, status, photo_base64, qr_base64, alerts, updated_by, created_at, updated_at"
)


def _raise_supabase_503(action: str, exc: Exception) -> None:
    logger.error("Lỗi Supabase khi %s: %s", action, exc)
    err_text = str(exc).lower()
    if "42501" in err_text or "permission denied" in err_text:
        raise HTTPException(
            status_code=503,
            detail="Lỗi quyền truy cập cơ sở dữ liệu Supabase (mã 42501: bảng bags chưa được cấp quyền cho service_role). Vui lòng cấp quyền trên Supabase SQL Editor.",
        )
    raise HTTPException(
        status_code=503,
        detail="Hệ thống cơ sở dữ liệu tạm thời gián đoạn hoặc quá thời gian chờ, vui lòng thử lại sau.",
    )


def _normalize_alerts_list(raw_alerts: Any, short_id: str) -> list[dict[str, Any]]:
    if not isinstance(raw_alerts, list):
        return []
    result: list[dict[str, Any]] = []
    for item in raw_alerts:
        if not isinstance(item, dict):
            continue
        result.append(
            {
                "id": str(item.get("id") or uuid.uuid4()),
                "short_id": str(item.get("short_id") or short_id),
                "message": str(item.get("message") or ""),
                "created_at": str(item.get("created_at") or _now_iso()),
                "resolved": bool(item.get("resolved", False)),
            }
        )
    return result


def _bag_exists(short_id: str) -> bool:
    if USE_SUPABASE and supabase_client is not None:
        try:
            res = (
                supabase_client.table("bags")
                .select("short_id")
                .eq("short_id", short_id)
                .limit(1)
                .execute()
            )
            return bool(res.data)
        except Exception as exc:
            _raise_supabase_503("kiểm tra mã hành lý", exc)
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
                .select(SUPABASE_DETAIL_COLUMNS)
                .eq("short_id", code)
                .limit(1)
                .execute()
            )
            if res.data:
                return dict(res.data[0])
            return None
        except Exception as exc:
            _raise_supabase_503(f"đọc hành lý {code}", exc)
    return MOCK_BAGS.get(code)


def _list_bag_records() -> list[dict[str, Any]]:
    if USE_SUPABASE and supabase_client is not None:
        try:
            res = (
                supabase_client.table("bags")
                .select(SUPABASE_SUMMARY_COLUMNS)
                .order("created_at", desc=True)
                .execute()
            )
            return [dict(item) for item in (res.data or [])]
        except Exception as exc:
            _raise_supabase_503("tải danh sách hành lý", exc)
    return sorted(MOCK_BAGS.values(), key=lambda b: b["created_at"], reverse=True)


def _insert_bag_record(record: dict[str, Any]) -> dict[str, Any]:
    if USE_SUPABASE and supabase_client is not None:
        db_row = {
            "short_id": record["short_id"],
            "flight_no": record["flight_no"],
            "contact_phone": record.get("contact_phone"),
            "status": record["status"],
            "photo_base64": record.get("photo_base64"),
            "qr_base64": record.get("qr_base64"),
            "alerts": record.get("alerts") or [],
            "updated_by": record.get("updated_by"),
            "created_at": record["created_at"],
            "updated_at": record["updated_at"],
        }
        try:
            res = supabase_client.table("bags").insert(db_row).execute()
            if res.data:
                return dict(res.data[0])
            return db_row
        except Exception as exc:
            _raise_supabase_503(f"tạo hành lý {record['short_id']}", exc)
    MOCK_BAGS[record["short_id"]] = record
    return record


def _update_bag_status_record(
    short_id: str, new_status: BagStatus, updated_by: str
) -> Optional[dict[str, Any]]:
    code = _normalize_short_id(short_id)
    now_iso = _now_iso()
    if USE_SUPABASE and supabase_client is not None:
        try:
            res = (
                supabase_client.table("bags")
                .update(
                    {
                        "status": new_status,
                        "updated_by": updated_by,
                        "updated_at": now_iso,
                    }
                )
                .eq("short_id", code)
                .execute()
            )
            if res.data:
                return dict(res.data[0])
            return None
        except Exception as exc:
            _raise_supabase_503(f"cập nhật trạng thái {code}", exc)

    bag = MOCK_BAGS.get(code)
    if not bag:
        return None
    bag["status"] = new_status
    bag["updated_by"] = updated_by
    bag["updated_at"] = now_iso
    return bag


def _bulk_update_flight_status(
    flight_no: str, new_status: BagStatus, include_delivered: bool = False
) -> int:
    """Cập nhật chặng hàng loạt theo mã chuyến bay (mặc định bỏ qua vali đã DELIVERED)."""
    now_iso = _now_iso()
    if USE_SUPABASE and supabase_client is not None:
        try:
            query = (
                supabase_client.table("bags")
                .update(
                    {
                        "status": new_status,
                        "updated_by": "ADMIN",
                        "updated_at": now_iso,
                    }
                )
                .eq("flight_no", flight_no)
            )
            if not include_delivered:
                query = query.neq("status", "DELIVERED")
            res = query.execute()
            return len(res.data or [])
        except Exception as exc:
            _raise_supabase_503(f"cập nhật hàng loạt chuyến bay {flight_no}", exc)

    updated_count = 0
    for bag in MOCK_BAGS.values():
        if str(bag.get("flight_no", "")).strip().upper() != flight_no:
            continue
        if not include_delivered and bag.get("status") == "DELIVERED":
            continue
        bag["status"] = new_status
        bag["updated_by"] = "ADMIN"
        bag["updated_at"] = now_iso
        updated_count += 1
    return updated_count


def _save_alert_record(record: dict[str, Any], message: str) -> dict[str, Any]:
    code = record["short_id"]
    now_iso = _now_iso()
    alert = {
        "id": str(uuid.uuid4()),
        "short_id": code,
        "message": message.strip(),
        "created_at": now_iso,
        "resolved": False,
    }
    alerts = _normalize_alerts_list(record.get("alerts"), code)
    alerts.append(alert)

    if USE_SUPABASE and supabase_client is not None:
        try:
            supabase_client.table("bags").update(
                {"alerts": alerts, "updated_at": now_iso}
            ).eq("short_id", code).execute()
        except Exception as exc:
            _raise_supabase_503(f"lưu cảnh báo cho {code}", exc)
    else:
        record["alerts"] = alerts
        record["updated_at"] = now_iso

    return alert


def _resolve_alerts_for_bag(record: dict[str, Any]) -> int:
    code = record["short_id"]
    now_iso = _now_iso()
    alerts = _normalize_alerts_list(record.get("alerts"), code)
    resolved_count = 0

    for alert in alerts:
        if not alert.get("resolved", False):
            alert["resolved"] = True
            resolved_count += 1

    if USE_SUPABASE and supabase_client is not None:
        try:
            supabase_client.table("bags").update(
                {"alerts": alerts, "updated_by": "ADMIN", "updated_at": now_iso}
            ).eq("short_id", code).execute()
        except Exception as exc:
            _raise_supabase_503(f"xử lý cảnh báo cho {code}", exc)
    else:
        record["alerts"] = alerts
        record["updated_by"] = "ADMIN"
        record["updated_at"] = now_iso

    return resolved_count


def _to_bag_summary(record: dict[str, Any]) -> BagSummaryResponse:
    code = record["short_id"]
    raw_alerts = _normalize_alerts_list(record.get("alerts"), code)
    phone = record.get("contact_phone")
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
        updated_by=record.get("updated_by"),
        created_at=str(record["created_at"]),
        updated_at=str(record["updated_at"]) if record.get("updated_at") else None,
        has_contact_phone=bool(phone),
        contact_phone_masked=_mask_contact_phone(phone),
        alerts=summary_alerts,
    )


def _to_bag_response(record: dict[str, Any], include_contact_phone: bool = False) -> BagResponse:
    code = record["short_id"]
    phone = record.get("contact_phone") if include_contact_phone else None
    alerts = [BagAlertRecord(**a) for a in _normalize_alerts_list(record.get("alerts"), code)]
    qr_data = record.get("qr_base64") or generate_qr_base64(code)
    return BagResponse(
        id=str(record.get("id") or code),
        short_id=code,
        flight_no=record["flight_no"],
        status=record["status"],
        photo_base64=record.get("photo_base64"),
        contact_phone=phone,
        updated_by=record.get("updated_by"),
        created_at=str(record["created_at"]),
        updated_at=str(record["updated_at"]) if record.get("updated_at") else None,
        qr_base64=qr_data,
        alerts=alerts,
    )


# ---------------------------------------------------------------------------
# Quy định hành lý tham khảo theo hãng bay Việt Nam & Quốc tế (Phổ thông)
# ---------------------------------------------------------------------------
AIRLINE_DISCLAIMER = (
    "Thông tin tham khảo theo hạng Phổ thông tiêu chuẩn — vui lòng đối chiếu lại trên vé và hướng dẫn của an ninh sân bay."
)
GENERAL_SECURITY_NOTE = (
    "Quy định an ninh chung (CAAV): Pin sạc dự phòng chỉ mang xách tay, không ký gửi; vật sắc nhọn và chất dễ cháy bị cấm mang lên khoang hành khách."
)


def _make_airline_rule(
    code: str, name: str, region: str, supports_domestic: bool, summary: str
) -> dict[str, Any]:
    return {
        "code": code,
        "name": name,
        "region": region,
        "supports_domestic": supports_domestic,
        "summary": summary,
        "carry_on_summary": summary,
        "security_note": GENERAL_SECURITY_NOTE,
        "disclaimer": AIRLINE_DISCLAIMER,
    }


AIRLINE_RULES: dict[str, dict[str, Any]] = {
    # Nhóm hãng hàng không Việt Nam
    "VN": _make_airline_rule(
        "VN",
        "Vietnam Airlines",
        "VN",
        True,
        "Xách tay 10–12kg (tùy hạng vé), lưu ý kích thước chuẩn.",
    ),
    "VJ": _make_airline_rule(
        "VJ",
        "Vietjet Air",
        "VN",
        True,
        "Xách tay 7kg (56x36x23cm), thường kiểm tra chặt cân nặng và kích thước tại cửa lên tàu.",
    ),
    "QH": _make_airline_rule(
        "QH",
        "Bamboo Airways",
        "VN",
        True,
        "Xách tay 7kg (Phổ thông), pin sạc dự phòng bắt buộc để xách tay.",
    ),
    "VU": _make_airline_rule(
        "VU",
        "Vietravel Airlines",
        "VN",
        True,
        "Xách tay 7kg, chú ý quy định kích thước xách tay gọn nhẹ.",
    ),
    "BL": _make_airline_rule(
        "BL",
        "Pacific Airlines",
        "VN",
        True,
        "Xách tay 7kg (56x36x23cm), tuân thủ quy định an ninh hàng không chung.",
    ),
    # Nhóm hãng hàng không quốc tế
    "SQ": _make_airline_rule(
        "SQ",
        "Singapore Airlines",
        "INTL",
        False,
        "Xách tay 7kg (Phổ thông), tuân thủ giới hạn chất lỏng quốc tế ≤ 100ml/chai.",
    ),
    "KE": _make_airline_rule(
        "KE",
        "Korean Air",
        "INTL",
        False,
        "Xách tay 10kg (tổng 3 chiều ≤ 115cm), pin lithium chỉ được để xách tay.",
    ),
    "OZ": _make_airline_rule(
        "OZ",
        "Asiana Airlines",
        "INTL",
        False,
        "Xách tay 10kg (Phổ thông), chất lỏng xách tay ≤ 100ml/chai (tổng ≤ 1L).",
    ),
    "AK": _make_airline_rule(
        "AK",
        "AirAsia",
        "INTL",
        False,
        "Xách tay 7kg (56x36x23cm), kiểm tra chặt cân nặng hành lý tại cổng lên máy bay.",
    ),
    "CX": _make_airline_rule(
        "CX",
        "Cathay Pacific",
        "INTL",
        False,
        "Xách tay 7kg (Phổ thông), pin sạc dự phòng bắt buộc mang theo xách tay.",
    ),
    "BR": _make_airline_rule(
        "BR",
        "EVA Air",
        "INTL",
        False,
        "Xách tay 7kg (56x36x23cm), tuân thủ giới hạn chất lỏng quốc tế ≤ 100ml/chai.",
    ),
    "CI": _make_airline_rule(
        "CI",
        "China Airlines",
        "INTL",
        False,
        "Xách tay 7kg (56x36x23cm), không để pin dự phòng trong hành lý ký gửi.",
    ),
    "NH": _make_airline_rule(
        "NH",
        "ANA (All Nippon Airways)",
        "INTL",
        False,
        "Xách tay 10kg (tổng 3 chiều ≤ 115cm), áp dụng quy định an ninh quốc tế.",
    ),
    "TG": _make_airline_rule(
        "TG",
        "Thai Airways",
        "INTL",
        False,
        "Xách tay 7kg (56x45x25cm), chất lỏng xách tay ≤ 100ml/chai trong túi zip.",
    ),
    # Chung
    "OTHER": _make_airline_rule(
        "OTHER",
        "Hãng khác (Chung)",
        "OTHER",
        True,
        "Áp dụng quy định an ninh hàng không chung của Cục Hàng không Việt Nam (CAAV).",
    ),
}


# ---------------------------------------------------------------------------
# Hệ thống Lịch bay trực quan Hybrid (Sân bay Long Thành - LTH)
# ---------------------------------------------------------------------------
def _build_default_flights() -> dict[str, dict[str, Any]]:
    base_utc = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    now_iso = base_utc.isoformat()
    specs = [
        ("VN123", "VN", "Hà Nội", 45, 45, "A2", "02", "ON_TIME"),
        ("VJ456", "VJ", "Đà Nẵng", 75, 110, "B5", "01", "DELAYED"),
        ("SQ178", "SQ", "Singapore", 20, 20, "C1", "04", "BOARDING"),
        ("KE472", "KE", "Seoul", -25, -20, "C4", "03", "LANDED"),
        ("QH204", "QH", "Phú Quốc", 120, 120, "A5", "02", "ON_TIME"),
    ]
    flights: dict[str, dict[str, Any]] = {}
    for code, airline, route, sched_min, est_min, gate, belt, status in specs:
        flights[code] = {
            "flight_no": code,
            "airline_code": airline,
            "origin_or_dest": route,
            "scheduled_time": (base_utc + timedelta(minutes=sched_min)).isoformat(),
            "estimated_time": (base_utc + timedelta(minutes=est_min)).isoformat(),
            "gate": gate,
            "belt": belt,
            "status": status,
            "updated_at": now_iso,
        }
    return flights


DEFAULT_FLIGHTS: dict[str, dict[str, Any]] = _build_default_flights()
MOCK_FLIGHTS: dict[str, dict[str, Any]] = {k: dict(v) for k, v in DEFAULT_FLIGHTS.items()}

SUPABASE_FLIGHT_COLUMNS = (
    "flight_no, airline_code, origin_or_dest, scheduled_time, estimated_time, gate, belt, status, updated_at"
)


def _normalize_flight_record(row: dict[str, Any], source: str = "internal") -> dict[str, Any]:
    now_iso = _now_iso()
    status_raw = str(row.get("status") or "ON_TIME").strip().upper()
    if status_raw not in ("ON_TIME", "DELAYED", "BOARDING", "LANDED", "CANCELLED"):
        status_raw = "ON_TIME"
    return {
        "flight_no": str(row.get("flight_no") or "").strip().upper(),
        "airline_code": str(row.get("airline_code") or "OTHER").strip().upper(),
        "origin_or_dest": str(row.get("origin_or_dest") or "Long Thành (LTH)").strip(),
        "scheduled_time": str(row.get("scheduled_time") or now_iso),
        "estimated_time": str(row.get("estimated_time") or row.get("scheduled_time") or now_iso),
        "gate": str(row.get("gate") or "—").strip(),
        "belt": str(row.get("belt") or "—").strip(),
        "status": status_raw,
        "updated_at": str(row.get("updated_at") or now_iso),
        "source": source,
    }


def _list_flight_records() -> list[dict[str, Any]]:
    if USE_SUPABASE and supabase_client is not None:
        try:
            res = (
                supabase_client.table("flights")
                .select(SUPABASE_FLIGHT_COLUMNS)
                .order("scheduled_time", desc=False)
                .execute()
            )
            if res.data:
                return [_normalize_flight_record(dict(r), source="supabase") for r in res.data]
        except Exception as exc:
            logger.warning(
                "Không đọc được bảng flights trên Supabase (%s). Fallback sang DEFAULT_FLIGHTS in-memory.",
                exc,
            )
    return [
        _normalize_flight_record(dict(r), source="in_memory")
        for r in sorted(MOCK_FLIGHTS.values(), key=lambda f: f["scheduled_time"])
    ]


def _get_internal_flight(flight_no: str) -> Optional[dict[str, Any]]:
    code = flight_no.strip().upper()
    if USE_SUPABASE and supabase_client is not None:
        try:
            res = (
                supabase_client.table("flights")
                .select(SUPABASE_FLIGHT_COLUMNS)
                .eq("flight_no", code)
                .limit(1)
                .execute()
            )
            if res.data:
                return _normalize_flight_record(dict(res.data[0]), source="supabase")
        except Exception as exc:
            logger.warning("Fallback lịch bay in-memory cho %s (%s).", code, exc)

    if code in MOCK_FLIGHTS:
        return _normalize_flight_record(dict(MOCK_FLIGHTS[code]), source="in_memory")
    # Hỗ trợ đối chiếu linh hoạt nếu mã chuyến bay có dấu gạch ngang (VD: VN-123 -> VN123)
    compact = code.replace("-", "")
    for key, val in MOCK_FLIGHTS.items():
        if key.replace("-", "") == compact:
            return _normalize_flight_record(dict(val), source="in_memory")
    return None


def _fetch_live_flight_api(flight_no: str) -> Optional[dict[str, Any]]:
    """Adapter gọi Live Flight API nếu có FLIGHT_API_KEY (AviationStack); lỗi/timeout trả None để fallback."""
    if not FLIGHT_API_KEY:
        return None
    url = (
        f"http://api.aviationstack.com/v1/flights?"
        f"access_key={urllib.request.quote(FLIGHT_API_KEY)}&flight_iata={urllib.request.quote(flight_no)}"
    )
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        items = payload.get("data") or []
        if not items:
            return None
        f = items[0]
        raw_status = str(f.get("flight_status") or "").lower()
        status_map = {
            "scheduled": "ON_TIME",
            "active": "BOARDING",
            "landed": "LANDED",
            "cancelled": "CANCELLED",
            "incident": "DELAYED",
            "diverted": "DELAYED",
        }
        arrival = f.get("arrival") or {}
        departure = f.get("departure") or {}
        airline_iata = (f.get("airline") or {}).get("iata") or flight_no[:2]
        dest_name = arrival.get("airport") or departure.get("airport") or "Long Thành (LTH)"
        sched = arrival.get("scheduled") or departure.get("scheduled") or _now_iso()
        est = arrival.get("estimated") or departure.get("estimated") or sched
        return _normalize_flight_record(
            {
                "flight_no": flight_no,
                "airline_code": airline_iata,
                "origin_or_dest": dest_name,
                "scheduled_time": sched,
                "estimated_time": est,
                "gate": arrival.get("gate") or departure.get("gate") or "—",
                "belt": arrival.get("baggage") or "—",
                "status": status_map.get(raw_status, "ON_TIME"),
                "updated_at": _now_iso(),
            },
            source="live_api",
        )
    except Exception as exc:
        logger.warning("Live Flight API lỗi/timeout cho %s (%s). Fallback sang dữ liệu nội bộ.", flight_no, exc)
        return None


def get_flight_info(flight_no: str) -> Optional[dict[str, Any]]:
    """Adapter Hybrid: ưu tiên Live API (nếu có FLIGHT_API_KEY), fallback Supabase/in-memory."""
    code = flight_no.strip().upper()
    if not code:
        return None
    live = _fetch_live_flight_api(code)
    if live:
        return live
    return _get_internal_flight(code)


def _update_flight_schedule_record(
    flight_no: str,
    status: Optional[FlightStatus],
    gate: Optional[str],
    belt: Optional[str],
    estimated_time: Optional[str],
) -> Optional[dict[str, Any]]:
    code = flight_no.strip().upper()
    existing = _get_internal_flight(code)
    if not existing:
        return None

    now_iso = _now_iso()
    updated_fields: dict[str, Any] = {"updated_at": now_iso}
    if status is not None:
        updated_fields["status"] = status
    if gate is not None:
        updated_fields["gate"] = gate.strip().upper() or "—"
    if belt is not None:
        updated_fields["belt"] = belt.strip().upper() or "—"
    if estimated_time is not None and estimated_time.strip():
        updated_fields["estimated_time"] = estimated_time.strip()

    if USE_SUPABASE and supabase_client is not None:
        try:
            res = (
                supabase_client.table("flights")
                .update(updated_fields)
                .eq("flight_no", existing["flight_no"])
                .execute()
            )
            if res.data:
                return _normalize_flight_record(dict(res.data[0]), source="supabase")
        except Exception as exc:
            logger.warning(
                "Không cập nhật được bảng flights trên Supabase (%s). Cập nhật bản in-memory.",
                exc,
            )

    target_key = existing["flight_no"]
    if target_key not in MOCK_FLIGHTS:
        MOCK_FLIGHTS[target_key] = dict(existing)
    MOCK_FLIGHTS[target_key].update(updated_fields)
    return _normalize_flight_record(dict(MOCK_FLIGHTS[target_key]), source="in_memory")


def _normalize_airline(airline: Optional[str]) -> str:
    code = (airline or "OTHER").strip().upper()
    return code if code in AIRLINE_RULES else "OTHER"


def _normalize_flight_type(flight_type: Optional[str]) -> str:
    ft = (flight_type or "DOMESTIC").strip().upper()
    return ft if ft in ("DOMESTIC", "INTERNATIONAL") else "DOMESTIC"


# ---------------------------------------------------------------------------
# Logic Khâu 1: Quét đồ dùng AI (hoặc Mock theo tên file khi thiếu AI_API_KEY)
# ---------------------------------------------------------------------------
def _enrich_scan_result(
    base: ScanItemResponse, airline_code: str, flight_type: str, filename: str = ""
) -> ScanItemResponse:
    """Tách rõ Quy định an ninh chung (CAAV) và Lưu ý riêng theo hãng/chặng."""
    rule = AIRLINE_RULES.get(airline_code, AIRLINE_RULES["OTHER"])
    security_rule = base.reason.strip()

    note_parts = [f"{rule['name']}: {rule['carry_on_summary']}"]
    norm_context = _normalize_text(f"{filename} {base.item_name} {base.reason}")
    is_battery_or_elec = any(
        kw in norm_context for kw in ("pin", "lithium", "sac", "powerbank", "du phong", "du_phong", "dien tu")
    )

    if flight_type == "INTERNATIONAL":
        note_parts.append(
            "Chặng Quốc tế: Chất lỏng/mỹ phẩm xách tay tối đa 100ml/chai (tổng <= 1L đựng trong túi zip trong suốt)."
        )
        if is_battery_or_elec:
            note_parts.append(
                "Pin sạc dự phòng 100Wh–160Wh cần hãng bay chấp thuận trước và bắt buộc để hành lý xách tay."
            )
    else:
        note_parts.append("Chặng Nội địa (tham khảo hạng Phổ thông tiêu chuẩn).")

    airline_note = " ".join(note_parts)
    combined_reason = f"Quy định an ninh chung: {security_rule}\nLưu ý hãng & chặng: {airline_note}"

    return ScanItemResponse(
        level=base.level,
        item_name=base.item_name,
        reason=combined_reason,
        security_rule=security_rule,
        airline_note=airline_note,
        airline=airline_code,
        flight_type=flight_type,
    )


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

    liquid_keywords = ("nuoc", "my_pham", "my-pham", "sua_tam", "dau_goi", "kem", "xit", "chai", "liquid")
    if any(kw in norm for kw in liquid_keywords):
        return ScanItemResponse(
            level="YELLOW",
            item_name="Chất lỏng / Mỹ phẩm",
            reason="Cần đóng gói kín, tránh rò rỉ. Với chặng Quốc tế bắt buộc mỗi chai <= 100ml (tổng <= 1L trong túi zip trong suốt) nếu mang xách tay.",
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


def _parse_ai_vision_json(raw_text: str, default_reason: str = "") -> ScanItemResponse:
    """Parse an toàn JSON từ AI Vision kể cả khi bọc trong markdown ```json ... ``` hoặc dùng key alias."""
    cleaned = (raw_text or "").strip()
    if not cleaned:
        raise ValueError("Phản hồi AI rỗng")

    # Gỡ khung markdown ```json ... ``` hoặc ``` ... ```
    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned, flags=re.IGNORECASE)
    if fence_match:
        cleaned = fence_match.group(1).strip()

    # Nếu vẫn có chữ dẫn trước/sau JSON, trích khối { ... } đầu tiên
    if not cleaned.startswith("{"):
        brace_match = re.search(r"\{[\s\S]*\}", cleaned)
        if brace_match:
            cleaned = brace_match.group(0).strip()

    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("JSON trả về không phải object")

    raw_level = str(
        parsed.get("level")
        or parsed.get("status")
        or parsed.get("risk_level")
        or "YELLOW"
    ).strip().upper()
    if raw_level not in ("GREEN", "YELLOW", "RED"):
        logger.warning("[scan-item] Level không hợp lệ '%s', fallback YELLOW.", raw_level)
        raw_level = "YELLOW"

    item_name = str(
        parsed.get("item_name")
        or parsed.get("item")
        or parsed.get("name")
        or "Vật phẩm chưa xác định"
    ).strip()
    reason = str(
        parsed.get("reason")
        or parsed.get("explanation")
        or parsed.get("message")
        or default_reason
        or "Vui lòng đối chiếu với quy định an ninh hàng không tại sân bay."
    ).strip()
    return ScanItemResponse(level=raw_level, item_name=item_name, reason=reason)


def _call_ai_vision_scan(image_bytes: bytes, content_type: str) -> ScanItemResponse:
    """Gọi Gemini Vision API (khi có AI_API_KEY). Log rõ nguyên nhân lỗi (không in key), fallback YELLOW an toàn."""
    fallback = ScanItemResponse(
        level="YELLOW",
        item_name="Vật phẩm cần kiểm tra thủ công",
        reason="Ảnh chưa đủ rõ hoặc hệ thống AI không thể xác minh chắc chắn. Vui lòng kiểm tra tay tại quầy an ninh.",
    )

    if not image_bytes:
        logger.warning("[scan-item] EMPTY_IMAGE -> fallback YELLOW.")
        return fallback

    mime_type = content_type if content_type and content_type.startswith("image/") else "image/jpeg"
    b64_image = base64.b64encode(image_bytes).decode("ascii")

    prompt = (
        "Bạn là chuyên viên an ninh hàng không Cảng Hàng không Quốc tế Long Thành (Việt Nam). "
        "Hãy nhận diện vật phẩm chính trong ảnh và phân loại chính xác vào 1 trong 3 mức:\n"
        "- GREEN: Vật phẩm thông thường được phép mang (VD: quần áo, giày dép, sách vở, củ sạc/cáp không có pin, đồ ăn khô, bình rỗng, laptop/điện thoại).\n"
        "- YELLOW: Vật phẩm có điều kiện hoặc cần kiểm tra tay (VD: pin sạc dự phòng/pin lithium, chất lỏng/mỹ phẩm/nước hoa, bình xịt, hoặc ảnh quá mờ không thể nhận ra vật gì).\n"
        "- RED: Vật phẩm cấm mang lên khoang hành khách/máy bay (VD: dao, kéo mũi nhọn, dao rọc giấy, bật lửa khò, xăng dầu, bình gas mini, hóa chất độc/cháy nổ, vũ khí).\n"
        'Trả về DUY NHẤT 1 JSON object hợp lệ (không thêm chữ giải thích ngoài JSON): '
        '{"level": "GREEN"|"YELLOW"|"RED", "item_name": "<tên món đồ tiếng Việt ngắn gọn>", '
        '"reason": "<lý do tiếng Việt ngắn gọn, rõ ràng>"}. '
        "Chỉ trả YELLOW vì lý do ảnh mờ khi thực sự không nhìn rõ vật thể; nếu nhận diện rõ đồ thông thường hãy trả GREEN, đồ cấm hãy trả RED."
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

    # Thử model cấu hình trước, tự động fallback nếu model trả 404
    candidate_models: list[str] = []
    for m in (AI_VISION_MODEL, "gemini-2.5-flash", "gemini-2.0-flash", "gemini-1.5-flash"):
        if m and m not in candidate_models:
            candidate_models.append(m)

    encoded_payload = json.dumps(payload).encode("utf-8")

    for model_name in candidate_models:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model_name}:generateContent?key={AI_API_KEY}"
        )
        req = urllib.request.Request(
            url,
            data=encoded_payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            text = body["candidates"][0]["content"]["parts"][0]["text"]
            result = _parse_ai_vision_json(text, default_reason=fallback.reason)
            logger.info("[scan-item] AI Vision SUCCESS | model=%s | level=%s", model_name, result.level)
            return result
        except urllib.error.HTTPError as exc:
            err_preview = ""
            try:
                err_preview = exc.read().decode("utf-8", errors="ignore")[:220]
            except Exception:
                pass
            logger.warning(
                "[scan-item] HTTP_ERROR %s | model=%s | detail=%s",
                exc.code,
                model_name,
                err_preview,
            )
            if exc.code == 404:
                continue
            break
        except TimeoutError:
            logger.warning("[scan-item] TIMEOUT (15s) | model=%s -> fallback YELLOW.", model_name)
            break
        except urllib.error.URLError as exc:
            reason_str = str(getattr(exc, "reason", exc))
            if "timed out" in reason_str.lower():
                logger.warning("[scan-item] TIMEOUT | model=%s -> fallback YELLOW.", model_name)
            else:
                logger.warning("[scan-item] NETWORK_ERROR | model=%s | reason=%s", model_name, reason_str)
            break
        except (KeyError, IndexError, ValueError, json.JSONDecodeError) as exc:
            logger.warning("[scan-item] JSON_PARSE_ERROR | model=%s | detail=%s", model_name, exc)
            break
        except Exception as exc:
            logger.warning("[scan-item] UNEXPECTED_ERROR | model=%s | type=%s", model_name, type(exc).__name__)
            break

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


@app.get("/api/admin/verify")
def verify_admin_pin(
    request: Request,
    x_admin_pin: Optional[str] = Header(default=None, alias="X-Admin-Pin"),
) -> dict[str, Any]:
    """Xác thực mã PIN nhân viên kèm giới hạn thử sai theo IP (tối đa 5 lần/60s)."""
    client_ip = _get_client_ip(request)
    now = time.monotonic()
    recent_failures = [
        ts for ts in PIN_FAILED_ATTEMPTS.get(client_ip, []) if now - ts < PIN_FAIL_WINDOW_SECONDS
    ]
    PIN_FAILED_ATTEMPTS[client_ip] = recent_failures

    if len(recent_failures) >= PIN_MAX_FAILURES:
        raise HTTPException(
            status_code=429,
            detail="Thử sai quá nhiều lần, vui lòng đợi 1 phút",
        )

    if not _is_valid_admin_pin(x_admin_pin):
        recent_failures.append(now)
        PIN_FAILED_ATTEMPTS[client_ip] = recent_failures
        if len(recent_failures) > PIN_MAX_FAILURES:
            raise HTTPException(
                status_code=429,
                detail="Thử sai quá nhiều lần, vui lòng đợi 1 phút",
            )
        raise HTTPException(status_code=401, detail="Mã PIN nhân viên không đúng")

    PIN_FAILED_ATTEMPTS.pop(client_ip, None)
    return {"verified": True, "message": "Xác thực nhân viên thành công."}


@app.get("/api/bags", response_model=list[BagSummaryResponse])
def list_bags(
    x_admin_pin: Optional[str] = Header(default=None, alias="X-Admin-Pin"),
) -> list[BagSummaryResponse]:
    """Lấy danh sách tổng quan hành lý (bắt buộc X-Admin-Pin, không kèm qr_base64 nặng)."""
    _require_admin_pin(x_admin_pin)
    return [_to_bag_summary(record) for record in _list_bag_records()]


@app.patch("/api/bags/{short_id}/alerts/resolve", response_model=BagAlertResolveResponse)
def resolve_bag_alerts(
    short_id: str,
    x_admin_pin: Optional[str] = Header(default=None, alias="X-Admin-Pin"),
) -> BagAlertResolveResponse:
    """Admin: Đánh dấu đã xử lý toàn bộ cảnh báo đỏ của hành lý (bắt buộc X-Admin-Pin)."""
    _require_admin_pin(x_admin_pin)
    record = _get_bag_record(short_id)
    if not record:
        raise HTTPException(
            status_code=404,
            detail=f"Không tìm thấy hành lý với mã '{_normalize_short_id(short_id)}'.",
        )
    count = _resolve_alerts_for_bag(record)
    return BagAlertResolveResponse(
        success=True,
        short_id=record["short_id"],
        resolved_count=count,
        message="Đã đánh dấu xử lý cảnh báo hành lý thành công.",
    )


@app.patch("/api/flights/{flight_no}/status", response_model=FlightStatusUpdateResponse)
def update_flight_status(
    flight_no: str,
    payload: FlightStatusUpdateRequest,
    x_admin_pin: Optional[str] = Header(default=None, alias="X-Admin-Pin"),
) -> FlightStatusUpdateResponse:
    """Admin: Cập nhật chặng hàng loạt theo mã chuyến bay (mặc định bỏ qua vali đã DELIVERED)."""
    _require_admin_pin(x_admin_pin)
    normalized_flight = flight_no.strip().upper()
    if not normalized_flight:
        raise HTTPException(status_code=400, detail="Mã chuyến bay không được để trống.")

    updated_count = _bulk_update_flight_status(
        normalized_flight, payload.status, payload.include_delivered
    )
    return FlightStatusUpdateResponse(
        flight_no=normalized_flight,
        new_status=payload.status,
        updated_count=updated_count,
    )


@app.get("/api/airlines", response_model=list[AirlineRuleItem])
def list_airlines() -> list[AirlineRuleItem]:
    """Trả về danh sách hãng bay (VN & Quốc tế) kèm region, supports_domestic và tóm tắt quy định."""
    return [AirlineRuleItem(**rule) for rule in AIRLINE_RULES.values()]


@app.get("/api/flights", response_model=list[FlightResponse])
def list_flights() -> list[FlightResponse]:
    """Public: Danh sách toàn bộ lịch bay tại Sân bay Long Thành (LTH)."""
    return [FlightResponse(**row) for row in _list_flight_records()]


@app.get("/api/flights/{flight_no}", response_model=FlightResponse)
def get_flight_detail(flight_no: str) -> FlightResponse:
    """Public: Chi tiết 1 chuyến bay (ưu tiên Live API nếu có FLIGHT_API_KEY, fallback nội bộ)."""
    normalized = flight_no.strip().upper()
    if not normalized:
        raise HTTPException(status_code=404, detail="Không tìm thấy chuyến bay.")
    record = get_flight_info(normalized)
    if not record:
        raise HTTPException(
            status_code=404,
            detail=f"Không tìm thấy thông tin chuyến bay '{normalized}'.",
        )
    return FlightResponse(**record)


@app.patch("/api/flights/{flight_no}/schedule", response_model=FlightScheduleUpdateResponse)
def update_flight_schedule(
    flight_no: str,
    payload: FlightScheduleUpdateRequest,
    x_admin_pin: Optional[str] = Header(default=None, alias="X-Admin-Pin"),
) -> FlightScheduleUpdateResponse:
    """Admin: Cập nhật lịch bay (status, gate, belt, estimated_time) và tùy chọn đồng bộ vali ra CAROUSEL."""
    _require_admin_pin(x_admin_pin)
    normalized = flight_no.strip().upper()
    if not normalized:
        raise HTTPException(status_code=400, detail="Mã chuyến bay không được để trống.")

    updated = _update_flight_schedule_record(
        normalized,
        payload.status,
        payload.gate,
        payload.belt,
        payload.estimated_time,
    )
    if not updated:
        raise HTTPException(
            status_code=404,
            detail=f"Không tìm thấy chuyến bay '{normalized}'.",
        )

    updated_bags_count = 0
    if updated["status"] == "LANDED" and payload.sync_bags_to_carousel:
        updated_bags_count = _bulk_update_flight_status(
            updated["flight_no"], "CAROUSEL", include_delivered=False
        )

    return FlightScheduleUpdateResponse(**updated, updated_bags_count=updated_bags_count)


# ---------------------------------------------------------------------------
# Chatbot AI Hybrid Adapter (AI_CHAT_API_KEY -> Fallback Multi-keyword Regex)
# ---------------------------------------------------------------------------
CHAT_FINAL_DISCLAIMER = (
    "Lưu ý: Thông tin mang tính tham khảo theo hạng Phổ thông; quyết định cuối cùng thuộc về an ninh sân bay và hãng vận chuyển."
)


def _strip_non_sharp_vietnamese_idioms(raw_message: str) -> str:
    """Loại trừ các từ/cụm tiếng Việt dễ nhầm thành 'dao'/'keo' (VD: đi dạo chơi, đào, kẹo, keo xịt)."""
    raw_lower = raw_message.lower()
    # Loại các từ có dấu rõ ràng không phải dao/kéo
    cleaned_accented = re.sub(
        r"\b(đào|dạo|đạo|đảo|đáo|dào|dáo|kẹo|kèm|kém)\b", " ", raw_lower
    )
    norm = _normalize_text(cleaned_accented)
    # Loại các cụm không dấu dễ trùng 'dao' / 'keo'
    norm = re.sub(
        r"\b(di dao|dao choi|dao pho|dao bo|dao bien|dao mat|tra dao|hoa dao|qua dao|banh dao|chu dao|chi dao|lanh dao|huong dao|keo xit|banh keo|keo ngot|keo mut|keo deo|keo cao su|keo dan|keo sua)\b",
        " ",
        norm,
    )
    return re.sub(r"\s+", " ", norm).strip()


def _call_ai_chat_llm(message: str, airline_code: str, flight_type: str) -> Optional[str]:
    """Gọi LLM (timeout=5s) khi có AI_CHAT_API_KEY; lỗi/timeout trả None để fallback Rule Engine."""
    if not AI_CHAT_API_KEY:
        return None

    rule = AIRLINE_RULES.get(airline_code, AIRLINE_RULES["OTHER"])
    route_label = "Quốc tế" if flight_type == "INTERNATIONAL" else "Nội địa"
    system_context = (
        "Bạn là Trợ lý AI AeroCheck tại Cảng Hàng không Quốc tế Long Thành (LTH). "
        "Trả lời ngắn gọn, lịch sự bằng tiếng Việt dễ hiểu cho hành khách. "
        f"Hãng bay hiện chọn: {rule['name']} ({rule['summary']}). "
        f"Chặng bay: {route_label}. "
        "Luôn tuân thủ quy định CAAV (pin dự phòng chỉ xách tay <=100Wh, cấm ký gửi; "
        "chặng Quốc tế chất lỏng xách tay <=100ml/chai, tổng <=1L trong túi zip trong suốt; "
        "vật sắc nhọn không mang lên khoang khách). "
        "Kết thúc bằng 1 câu ngắn nhắc quyết định cuối cùng thuộc về an ninh sân bay."
    )
    payload = {
        "contents": [
            {"parts": [{"text": f"{system_context}\n\nCâu hỏi của hành khách: {message}"}]}
        ],
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 350},
    }
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"gemini-2.0-flash:generateContent?key={AI_CHAT_API_KEY}"
    )
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        text = str(body["candidates"][0]["content"]["parts"][0]["text"]).strip()
        return text or None
    except Exception as exc:
        logger.warning("AI Chat API lỗi/timeout (%s). Fallback sang Multi-keyword Rule Engine.", exc)
        return None


def _run_chat_rule_engine(
    message: str, airline_code: str, flight_type: str
) -> tuple[str, list[str]]:
    """Multi-keyword Regex Rule Engine (0 token): bắt nhiều ý trong cùng 1 câu hỏi."""
    norm = re.sub(r"\s+", " ", _normalize_text(message)).strip()
    sharp_norm = _strip_non_sharp_vietnamese_idioms(message)
    rule = AIRLINE_RULES.get(airline_code, AIRLINE_RULES["OTHER"])
    is_intl = flight_type == "INTERNATIONAL"
    route_label = "Quốc tế" if is_intl else "Nội địa"

    matched_topics: list[str] = []
    answers: list[str] = []

    # 1. Pin / Sạc dự phòng
    if re.search(
        r"\b(pin du phong|sac du phong|cuc sac|powerbank|pin lithium|pin sac|pin|cu sac)\b", norm
    ):
        matched_topics.append("battery")
        battery_text = (
            "• Pin / Sạc dự phòng: Bắt buộc mang theo hành lý xách tay, tuyệt đối KHÔNG để trong hành lý ký gửi. "
            "Pin dung lượng ≤ 100Wh (khoảng 27.000mAh) được mang bình thường; mức 100Wh–160Wh cần hãng bay chấp thuận trước."
        )
        answers.append(battery_text)

    # 2. Chất lỏng / Mỹ phẩm / Nước hoa
    if re.search(
        r"\b(chat long|nuoc hoa|my pham|sua tam|dau goi|kem duong|kem chong nang|kem danh rang|nuoc mam|ruou|bia|sua rua mat|sua tuoi|nuoc suoi|nuoc uong|nuoc tay trang|toner|serum|son moi|mat ong|tinh dau)\b",
        norm,
    ):
        matched_topics.append("liquid")
        if is_intl:
            liquid_text = (
                "• Chất lỏng / Mỹ phẩm (Chặng Quốc tế): Hành lý xách tay giới hạn tối đa 100ml/chai, "
                "tổng dung tích ≤ 1L đựng gọn trong túi zip trong suốt; chai trên 100ml bắt buộc gửi hành lý ký gửi."
            )
        else:
            liquid_text = (
                "• Chất lỏng / Mỹ phẩm (Chặng Nội địa): Không áp dụng giới hạn 100ml với mỹ phẩm/chất lỏng thông thường, "
                "cần đóng gói kín chống rò rỉ (nước mắm/đồ nặng mùi hoặc chai lớn nên ký gửi theo quy định hãng)."
            )
        answers.append(liquid_text)

    # 3. Vật sắc nhọn (đã loại trừ cụm như 'đi dạo chơi', 'đào', 'kẹo')
    if re.search(
        r"\b(keo|dao|dao cao|dao lam|cat mong tay|bam mong tay|do kim loai|dao roc giay|luoi lam|tua vit|tuoc no vit)\b",
        sharp_norm,
    ):
        matched_topics.append("sharp")
        answers.append(
            "• Vật sắc nhọn (kéo, dao, dao cạo lưỡi rời): Không được mang kéo lưỡi > 6cm, dao hoặc lưỡi lam rời lên khoang hành khách. "
            "Vui lòng bọc kỹ an toàn và để trong hành lý ký gửi."
        )

    # 4. Thiết bị điện tử
    if re.search(
        r"\b(laptop|macbook|may tinh|dien thoai|iphone|may anh|tablet|ipad|flycam|drone)\b", norm
    ):
        matched_topics.append("electronics")
        answers.append(
            "• Thiết bị điện tử (laptop, điện thoại, máy ảnh, tablet): Khuyến nghị mang theo hành lý xách tay "
            "và lấy ra đặt khay riêng khi qua cửa soi chiếu; nếu ký gửi phải tắt nguồn hoàn toàn."
        )

    # 5. Nhóm khác (thực phẩm/sầu riêng, thuốc men, bình xịt, bật lửa)
    other_notes: list[str] = []
    if re.search(r"\b(thuc pham|sau rieng|mam tom|hai san|do an|banh keo|trai cay)\b", norm):
        other_notes.append(
            "Thực phẩm khô/bánh kẹo mang xách tay bình thường; thực phẩm nặng mùi hoặc tươi sống (sầu riêng, mắm, hải sản...) cấm xách tay và cần đóng gói kín nhiều lớp để ký gửi (tùy hãng chấp nhận)."
        )
    if re.search(r"\b(thuoc men|thuoc|don thuoc|thuoc tay|thuoc ke don)\b", norm):
        if is_intl:
            other_notes.append(
                "Thuốc men cá nhân được mang xách tay; chặng Quốc tế nên mang kèm đơn bác sĩ với thuốc kê đơn."
            )
        else:
            other_notes.append(
                "Thuốc men cá nhân được mang xách tay; nên giữ nguyên bao bì/vỉ thuốc để tiện kiểm tra."
            )
    if re.search(r"\b(binh xit|xit khoang|keo xit toc|chong muoi|xit khu mui)\b", norm):
        other_notes.append(
            "Bình xịt khí nén thường giới hạn ≤ 500ml/bình, tổng ≤ 2L và phải có nắp/van bảo vệ (nên để ký gửi)."
        )
    if re.search(r"\b(bat lua|hop quet|binh gas)\b", norm):
        other_notes.append(
            "Bật lửa khò và bình gas mini bị cấm tuyệt đối cả xách tay lẫn ký gửi; bật lửa thường tuân theo kiểm tra an ninh tại sân bay."
        )
    if other_notes:
        matched_topics.append("other")
        answers.append("• Lưu ý vật phẩm khác: " + " ".join(other_notes))

    if not answers:
        fallback_reply = (
            "Hiện tôi chưa nhận diện rõ món đồ trong câu hỏi của bạn. "
            "Bạn hãy chuyển sang tab 'Quét đồ' để chụp ảnh vật phẩm thực tế, hoặc chạm nhanh 1 trong 3 câu hỏi mẫu bên dưới nhé!\n"
            f"{CHAT_FINAL_DISCLAIMER}"
        )
        return fallback_reply, []

    header = f"Theo chặng {route_label} — {rule['name']} ({rule['summary']}):"
    reply = "\n".join([header, *answers, CHAT_FINAL_DISCLAIMER])
    return reply, matched_topics


@app.post("/api/chat", response_model=ChatResponse)
def chat_assistant(payload: ChatRequest) -> ChatResponse:
    """Trợ lý AI AeroCheck (Hybrid Adapter: AI_CHAT_API_KEY -> fallback Multi-keyword Rule Engine)."""
    clean_message = (payload.message or "").strip()
    if not clean_message:
        raise HTTPException(status_code=400, detail="Vui lòng nhập câu hỏi trước khi gửi.")
    if len(clean_message) > 500:
        raise HTTPException(status_code=400, detail="Câu hỏi vượt quá giới hạn 500 ký tự.")

    airline_code = _normalize_airline(payload.airline)
    norm_flight_type = _normalize_flight_type(payload.flight_type)

    ai_reply = _call_ai_chat_llm(clean_message, airline_code, norm_flight_type)
    if ai_reply:
        _, topics = _run_chat_rule_engine(clean_message, airline_code, norm_flight_type)
        return ChatResponse(reply=ai_reply, mode="ai", matched_topics=topics)

    rule_reply, matched_topics = _run_chat_rule_engine(
        clean_message, airline_code, norm_flight_type
    )
    return ChatResponse(reply=rule_reply, mode="rule", matched_topics=matched_topics)


# ---------------------------------------------------------------------------
# 5 Endpoints chuẩn theo GEMINI.md
# ---------------------------------------------------------------------------
@app.post("/api/scan-item", response_model=ScanItemResponse)
async def scan_item(
    file: UploadFile = File(...),
    airline: Optional[str] = Form(default="OTHER"),
    flight_type: Optional[str] = Form(default="DOMESTIC"),
) -> ScanItemResponse:
    """Khâu 1: Quét ảnh đồ dùng, tách rõ quy định an ninh chung và lưu ý theo hãng/chặng."""
    image_bytes = await file.read()
    airline_code = _normalize_airline(airline)
    norm_flight_type = _normalize_flight_type(flight_type)

    if not AI_API_KEY:
        logger.warning(
            "[scan-item] AI_API_KEY=MISSING -> dùng chế độ mock theo tên file '%s' (tên file camera chung như IMG_xxx.jpg sẽ rơi về YELLOW mặc định).",
            file.filename or "",
        )
        base_result = _mock_scan_by_filename(file.filename or "")
    else:
        base_result = _call_ai_vision_scan(image_bytes, file.content_type or "image/jpeg")

    return _enrich_scan_result(base_result, airline_code, norm_flight_type, file.filename or "")


@app.post("/api/bags", response_model=BagResponse, status_code=201)
def create_bag(
    payload: BagCreateRequest,
    x_admin_pin: Optional[str] = Header(default=None, alias="X-Admin-Pin"),
) -> BagResponse:
    """Khâu 2: Đăng ký hành lý mới, sinh short_id không trùng và mã QR in-memory."""
    flight_no = payload.flight_no.strip().upper()
    if not flight_no:
        raise HTTPException(status_code=422, detail="Mã chuyến bay không được để trống.")

    validated_phone = _sanitize_and_validate_phone(payload.contact_phone)
    short_id = _generate_unique_short_id()
    compressed_photo = compress_photo_base64_if_needed(payload.photo_base64)
    qr_data = generate_qr_base64(short_id)
    now_iso = _now_iso()
    created_by = "ADMIN" if _is_valid_admin_pin(x_admin_pin) else "PASSENGER"

    record = {
        "id": str(uuid.uuid4()),
        "short_id": short_id,
        "flight_no": flight_no,
        "contact_phone": validated_phone,
        "status": "CHECKED_IN",
        "photo_base64": compressed_photo,
        "qr_base64": qr_data,
        "alerts": [],
        "updated_by": created_by,
        "created_at": now_iso,
        "updated_at": now_iso,
    }
    saved = _insert_bag_record(record)
    return _to_bag_response(saved, include_contact_phone=True)


@app.get("/api/bags/{short_id}", response_model=BagResponse)
def get_bag(
    short_id: str,
    x_admin_pin: Optional[str] = Header(default=None, alias="X-Admin-Pin"),
) -> BagResponse:
    """Khâu 3: Tra cứu hành lý. Chỉ trả contact_phone đầy đủ khi có X-Admin-Pin hợp lệ."""
    record = _get_bag_record(short_id)
    if not record:
        raise HTTPException(
            status_code=404,
            detail=f"Không tìm thấy hành lý với mã '{_normalize_short_id(short_id)}'.",
        )
    return _to_bag_response(record, include_contact_phone=_is_valid_admin_pin(x_admin_pin))


@app.patch("/api/bags/{short_id}/status", response_model=BagResponse)
def update_bag_status(
    short_id: str,
    payload: BagStatusUpdateRequest,
    x_admin_pin: Optional[str] = Header(default=None, alias="X-Admin-Pin"),
) -> BagResponse:
    """Cập nhật chặng: Admin đổi mọi chặng; Hành khách không PIN chỉ đổi CAROUSEL -> DELIVERED."""
    record = _get_bag_record(short_id)
    if not record:
        raise HTTPException(
            status_code=404,
            detail=f"Không tìm thấy hành lý với mã '{_normalize_short_id(short_id)}'.",
        )

    is_admin = _is_valid_admin_pin(x_admin_pin)
    if not is_admin:
        if not (record.get("status") == "CAROUSEL" and payload.status == "DELIVERED"):
            raise HTTPException(
                status_code=403,
                detail="Chỉ nhân viên quản trị mới có quyền thực hiện chuyển chặng này.",
            )
        actor = "PASSENGER"
    else:
        actor = "ADMIN"

    updated = _update_bag_status_record(record["short_id"], payload.status, actor)
    if not updated:
        raise HTTPException(
            status_code=404,
            detail=f"Không tìm thấy hành lý với mã '{_normalize_short_id(short_id)}'.",
        )
    return _to_bag_response(updated, include_contact_phone=is_admin)


@app.post("/api/bags/{short_id}/alert", response_model=BagAlertResponse)
def create_bag_alert(short_id: str, payload: BagAlertRequest) -> BagAlertResponse:
    """Khâu 3/Admin: Báo lấy nhầm hoặc mất dấu hành lý."""
    record = _get_bag_record(short_id)
    if not record:
        raise HTTPException(
            status_code=404,
            detail=f"Không tìm thấy hành lý với mã '{_normalize_short_id(short_id)}'.",
        )
    alert_dict = _save_alert_record(record, payload.message)
    alert = BagAlertRecord(**alert_dict)
    return BagAlertResponse(
        success=True,
        short_id=record["short_id"],
        alert=alert,
        message="Đã ghi nhận cảnh báo hành lý thành công.",
    )


if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
