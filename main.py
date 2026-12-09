import asyncio
import base64
import hashlib
import hmac
import os
import re
from fastapi import FastAPI, Header, HTTPException, Request
import httpx

app = FastAPI()

GOOGLE_MAPS_API_KEY = os.getenv("GOOGLE_MAPS_API_KEY", "")
LINE_CHANNEL_ACCESS_TOKEN = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "")
LINE_CHANNEL_SECRET = os.getenv("LINE_CHANNEL_SECRET", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")

RECORDED_PARCELS = {
    "新北市板橋區新民里縣民大道二段7號": {
        "district": "板橋區",
        "section": "新板段",
        "land_no": "0015-0000",
    }
}


def build_nlsc_map_url(lat: float, lng: float, zoom: int = 18) -> str:
    return f"https://maps.nlsc.gov.tw/?x={lng}&y={lat}&z={zoom}"


def is_section_land_query(text: str) -> tuple[bool, str, str]:
    # 若包含明確門牌/行政區字眼（如 路、街、巷、弄、號、里、區、市、縣），視為地址而非單純地段地號
    if re.search(r"[縣市區里路街巷弄號]", text):
        return False, "", ""
    m = re.search(r"([\u4e00-\u9fff]{1,10}段)\s*(\d{1,4}(?:-\d{1,4})?)", text)
    if m:
        return True, m.group(1), m.group(2)
    return False, "", ""


def lookup_recorded_parcel(address: str) -> dict | None:
    cleaned = address.strip()
    if cleaned in RECORDED_PARCELS:
        return RECORDED_PARCELS[cleaned]
    for k, v in RECORDED_PARCELS.items():
        if cleaned and (cleaned in k or k in cleaned):
            return v
    return None


async def get_coords_from_address(address: str) -> dict | None:
    cleaned = address.strip()
    if not cleaned:
        return None

    if "," in cleaned:
        parts = [p.strip() for p in cleaned.split(",", 1)]
        try:
            lat, lng = float(parts[0]), float(parts[1])
            return {"formatted_address": cleaned, "lat": lat, "lng": lng}
        except ValueError:
            pass

    if not GOOGLE_MAPS_API_KEY:
        return None

    url = "https://maps.googleapis.com/maps/api/geocode/json"
    params = {
        "address": cleaned,
        "key": GOOGLE_MAPS_API_KEY,
        "language": "zh-TW",
        "region": "tw",
    }
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(url, params=params)
        data = resp.json()

    if data.get("status") != "OK" or not data.get("results"):
        return None

    top = data["results"][0]
    loc = top["geometry"]["location"]
    return {
        "formatted_address": top.get("formatted_address", cleaned),
        "lat": loc["lat"],
        "lng": loc["lng"],
    }


async def get_quick_building_note(
    address: str, lat: float, lng: float, recorded: dict | None
) -> str:
    default_note = "🏗 建築初判：需由 AI Agent 核對「土地使用分區、臨路建築線、套繪／限建」"
    if not GEMINI_API_KEY:
        return default_note

    parcel_hint = (
        f"已知紀錄：{recorded.get('district', '')}{recorded.get('section', '')}{recorded.get('land_no', '')}"
        if recorded
        else "尚無已知地段地號紀錄"
    )
    prompt = (
        f"你是台灣建築與土地開發助理。針對地址「{address}」（座標 {lat:.6f}, {lng:.6f}，{parcel_hint}），"
        "請用繁體中文給出 3 點精簡提醒（每點不超過 25 字）："
        "1. 常見需確認之土地使用分區或管制重點；2. 能否建築關鍵看臨路／建築線與套繪；3. 建議下一步查核方向。"
        "末端請註明僅供初判參考。"
    )
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"gemini-2.5-flash:generateContent?key={GEMINI_API_KEY}"
    )
    payload = {"contents": [{"parts": [{"text": prompt}]}]}
    try:
        async with httpx.AsyncClient(timeout=12.0) as client:
            resp = await client.post(url, json=payload)
        if resp.status_code == 200:
            data = resp.json()
            text = (
                data.get("candidates", [{}])[0]
                .get("content", {})
                .get("parts", [{}])[0]
                .get("text", "")
                .strip()
            )
            if text:
                return f"🏗 建築初判：\n{text}"
    except Exception:
        pass
    return default_note


def format_land_no_assist_reply(raw_text: str, sec_name: str, land_no: str) -> str:
    base_map_url = "https://maps.nlsc.gov.tw/"
    return (
        f"📐 辨識地段：{sec_name}\n"
        f"🔢 辨識地號：{land_no}\n"
        f"💡 輔助說明：目前未串接即時地籍資料庫，請至國土測繪圖資開啟「地籍圖」圖層並以地段地號定位核對\n"
        f"🔗 國土測繪圖資：{base_map_url}"
    )


def format_coordinate_assist_reply(
    address: str,
    lat: float,
    lng: float,
    raw_input: str = "",
    building_note: str = "",
) -> str:
    recorded = lookup_recorded_parcel(raw_input or address)
    if recorded:
        parcel_lines = (
            f"📐 地段：{recorded['section']}（已紀錄）\n"
            f"🔢 地號：{recorded['land_no']}\n"
        )
    else:
        parcel_lines = "🧭 地段地號：目前無免費即時 API，請點下方圖資對照地籍圖層\n"

    map_url = build_nlsc_map_url(lat, lng, zoom=18)
    note_line = f"\n{building_note}" if building_note else ""
    return (
        f"📍 查詢位置：{address}\n"
        f"🗺 座標：{lat:.6f}, {lng:.6f}\n"
        f"{parcel_lines}"
        f"🔗 國土測繪圖資：{map_url}"
        f"{note_line}"
    )


async def process_user_query(
    text: str | None = None, lat: float | None = None, lng: float | None = None
) -> str:
    if lat is not None and lng is not None:
        return format_coordinate_assist_reply(f"位置資訊 ({lat:.6f}, {lng:.6f})", lat, lng)

    if not text or not text.strip():
        return "請輸入台灣地址、經緯度（如 25.175,121.440）、地段地號，或直接傳送位置資訊。"

    cleaned = text.strip()
    is_land, sec_name, land_no = is_section_land_query(cleaned)
    if is_land:
        return format_land_no_assist_reply(cleaned, sec_name, land_no)

    geo = await get_coords_from_address(cleaned)
    if not geo:
        return "找不到該地址的座標資訊，請確認地址是否完整。"

    recorded = lookup_recorded_parcel(cleaned)
    building_note = await get_quick_building_note(
        geo["formatted_address"], geo["lat"], geo["lng"], recorded
    )
    return format_coordinate_assist_reply(
        geo["formatted_address"],
        geo["lat"],
        geo["lng"],
        raw_input=cleaned,
        building_note=building_note,
    )


def verify_line_signature(body: bytes, signature: str | None) -> bool:
    if not LINE_CHANNEL_SECRET or not signature:
        return False
    mac = hmac.new(LINE_CHANNEL_SECRET.encode("utf-8"), body, hashlib.sha256).digest()
    expected = base64.b64encode(mac).decode("utf-8")
    return hmac.compare_digest(expected, signature)


async def reply_line_message(reply_token: str, message_text: str) -> None:
    if not LINE_CHANNEL_ACCESS_TOKEN or not reply_token:
        return
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {LINE_CHANNEL_ACCESS_TOKEN}",
    }
    payload = {
        "replyToken": reply_token,
        "messages": [{"type": "text", "text": message_text[:4900]}],
    }
    async with httpx.AsyncClient(timeout=10.0) as client:
        await client.post(
            "https://api.line.me/v2/bot/message/reply", headers=headers, json=payload
        )


@app.get("/")
async def health_check():
    return {"status": "ok", "service": "land-bot"}


@app.post("/webhook/line")
async def line_webhook(request: Request, x_line_signature: str | None = Header(default=None)):
    body = await request.body()
    if not verify_line_signature(body, x_line_signature):
        raise HTTPException(status_code=400, detail="Invalid signature")

    data = await request.json()
    tasks = []
    for event in data.get("events", []):
        if event.get("type") != "message":
            continue
        reply_token = event.get("replyToken")
        msg = event.get("message", {})
        msg_type = msg.get("type")

        if msg_type == "text":
            tasks.append(_handle_text_event(reply_token, msg.get("text", "")))
        elif msg_type == "location":
            tasks.append(
                _handle_location_event(reply_token, msg.get("latitude"), msg.get("longitude"))
            )

    if tasks:
        await asyncio.gather(*tasks)
    return {"status": "ok"}


async def _handle_text_event(reply_token: str, text: str) -> None:
    reply_text = await process_user_query(text=text)
    await reply_line_message(reply_token, reply_text)


async def _handle_location_event(reply_token: str, lat: float | None, lng: float | None) -> None:
    reply_text = await process_user_query(lat=lat, lng=lng)
    await reply_line_message(reply_token, reply_text)
