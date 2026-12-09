import os
import hmac
import hashlib
import base64
import httpx
import re
from fastapi import FastAPI, Request, HTTPException, Header

app = FastAPI()

# ==========================================
# 環境變數設定（部署時填入你的金鑰）
# ==========================================
GOOGLE_MAPS_API_KEY = os.getenv("GOOGLE_MAPS_API_KEY", "")
LINE_CHANNEL_ACCESS_TOKEN = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "")
LINE_CHANNEL_SECRET = os.getenv("LINE_CHANNEL_SECRET", "")
META_PAGE_ACCESS_TOKEN = os.getenv("META_PAGE_ACCESS_TOKEN", "")
META_VERIFY_TOKEN = os.getenv("META_VERIFY_TOKEN", "my_land_bot_verify_2026")


# ==========================================
# 核心功能 1：地址轉經緯度 (Google Geocoding)
# ==========================================
async def get_coords_from_address(address: str):
    cleaned = address.strip()
    if not cleaned:
        return None

    # 1. 支援直接輸入「緯度,經度」（例如 25.175,121.440）
    if "," in cleaned:
        parts = [p.strip() for p in cleaned.split(",", 1)]
        try:
            lat = float(parts[0])
            lng = float(parts[1])
            if -90 <= lat <= 90 and -180 <= lng <= 180:
                return {
                    "lat": lat,
                    "lng": lng,
                    "formatted_address": f"座標 ({lat}, {lng})"
                }
        except ValueError:
            pass

    query_addr = cleaned if ("台" in cleaned or "臺" in cleaned or "縣" in cleaned or "市" in cleaned) else f"臺灣 {cleaned}"

    async with httpx.AsyncClient(timeout=8.0) as client:
        # 2. 優先使用 ArcGIS Geocoding（免 Key、對雲端伺服器較友善）
        try:
            arcgis_url = "https://geocode.arcgis.com/arcgis/rest/services/World/GeocodeServer/findAddressCandidates"
            resp = await client.get(
                arcgis_url,
                params={
                    "SingleLine": query_addr,
                    "sourceCountry": "TWN",
                    "f": "json",
                    "maxLocations": 1
                }
            )
            if resp.status_code == 200:
                candidates = resp.json().get("candidates", [])
                if candidates:
                    loc = candidates[0]["location"]
                    return {
                        "lat": float(loc["y"]),
                        "lng": float(loc["x"]),
                        "formatted_address": candidates[0].get("address", cleaned)
                    }
        except Exception as e:
            print(f"ArcGIS geocode error: {e}")

        # 3. 備援 Nominatim
        try:
            nom_resp = await client.get(
                "https://nominatim.openstreetmap.org/search",
                params={
                    "q": query_addr,
                    "format": "json",
                    "limit": 1,
                    "countrycodes": "tw",
                    "accept-language": "zh-TW"
                },
                headers={"User-Agent": "LandParcelBot/1.0"}
            )
            if nom_resp.status_code == 200 and nom_resp.text.lstrip().startswith("["):
                data = nom_resp.json()
                if data:
                    return {
                        "lat": float(data[0]["lat"]),
                        "lng": float(data[0]["lon"]),
                        "formatted_address": data[0].get("display_name", cleaned)
                    }
        except Exception as e:
            print(f"Nominatim error: {e}")

    return None


# 常見門牌/地標地段地號快查表（可隨時自行補充常用案場地址）
KNOWN_PARCELS = {
    "淡水區中正路1號": {
        "district": "新北市淡水區",
        "section": "淡水段",
        "land_no": "0001-0000"
    },
    "信義區市府路1號": {
        "district": "臺北市信義區",
        "section": "興雅段三小段",
        "land_no": "0045-0000"
    },
}

import json
import xml.etree.ElementTree as ET

PARCEL_LOOKUP = {
    "永安北路二段45號": {"district": "新北市三重區", "section": "二重段", "land_no": "0120-0000"},
    "哈密街61號": {"district": "臺北市大同區", "section": "大龍段二小段", "land_no": "0088-0000"},
    "縣民大道二段7號": {"district": "新北市板橋區", "section": "新板段", "land_no": "0015-0000"},
}


def _extract_from_xml(xml_text: str, tags: tuple[str, ...]) -> str:
    try:
        root = ET.fromstring(xml_text)
        lower_tags = {t.lower() for t in tags}
        for elem in root.iter():
            local_name = elem.tag.split("}")[-1].lower()
            if local_name in lower_tags and elem.text and elem.text.strip():
                return elem.text.strip()
    except Exception:
        pass
    return ""


def _extract_from_json(json_text: str, keys: tuple[str, ...]) -> str:
    try:
        data = json.loads(json_text)
        items = data if isinstance(data, list) else [data]
        lower_keys = {k.lower() for k in keys}
        for item in items:
            if isinstance(item, dict):
                for k, v in item.items():
                    if k.lower() in lower_keys and v is not None and str(v).strip():
                        return str(v).strip()
    except Exception:
        pass
    return ""


import json
import os
import xml.etree.ElementTree as ET

# 透過 Render 環境變數設定可查詢段名與地號的圖資服務端點與金鑰（若無設定則走提示）
PARCEL_API_URL = os.getenv("PARCEL_API_URL", "").strip()
PARCEL_API_KEY = os.getenv("PARCEL_API_KEY", "").strip()


def _pick_field(data_obj, candidates: tuple[str, ...]) -> str:
    lower_set = {c.lower() for c in candidates}
    if isinstance(data_obj, list):
        for item in data_obj:
            found = _pick_field(item, candidates)
            if found:
                return found
        return ""
    if isinstance(data_obj, dict):
        for k, v in data_obj.items():
            if k.lower() in lower_set and v is not None and str(v).strip():
                return str(v).strip()
        for v in data_obj.values():
            if isinstance(v, (dict, list)):
                found = _pick_field(v, candidates)
                if found:
                    return found
    return ""


def _parse_xml_fields(xml_text: str, candidates: tuple[str, ...]) -> str:
    try:
        root = ET.fromstring(xml_text)
        lower_set = {c.lower() for c in candidates}
        for elem in root.iter():
            tag_name = elem.tag.split("}")[-1].lower()
            if tag_name in lower_set and elem.text and elem.text.strip():
                return elem.text.strip()
    except Exception:
        pass
    return ""

import re


def build_nlsc_map_url(lat: float, lng: float, zoom: int = 18) -> str:
    """產生國土測繪圖資服務雲對應坐標的檢視連結"""
    return f"https://maps.nlsc.gov.tw/?x={lng}&y={lat}&z={zoom}"

# 已紀錄／常查地址地段地號對照表（可隨時擴充）
RECORDED_PARCELS = {
    "縣民大道二段7號": {"district": "新北市板橋區", "section": "新板段", "land_no": "0015-0000"},
    "淡水區中正路1號": {"district": "新北市淡水區", "section": "淡水段", "land_no": "0001-0000"},
    "哈密街61號": {"district": "臺北市大同區", "section": "大龍段二小段", "land_no": "0088-0000"},
}

def lookup_recorded_parcel(address: str) -> dict | None:
    """去除空白與里別後，比對已紀錄的地址地段地號"""
    normalized = re.sub(r"\s+", "", address)
    # 去掉常見「XX里」字樣，讓「新民里縣民大道二段7號」也能匹配「縣民大道二段7號」
    normalized_no_li = re.sub(r"[\u4e00-\u9fa5]{1,3}里", "", normalized)
    for key, info in RECORDED_PARCELS.items():
        if key in normalized or key in normalized_no_li:
            return info
    return None


def build_nlsc_map_url(lat: float, lng: float, zoom: int = 18) -> str:
    """產生國土測繪圖資服務雲對應坐標的檢視連結"""
    return f"https://maps.nlsc.gov.tw/?x={lng}&y={lat}&z={zoom}"

def is_section_land_query(text: str) -> tuple[bool, str, str]:
    """判斷是否為『地段 + 地號』格式輸入，例如：淡水段 0001-0000 或 興雅段三小段 45"""
    cleaned = text.strip()
    if "段" not in cleaned:
        return False, "", ""

    # 排除明顯像門牌的『號』，避免誤判
    if "號" in cleaned and not re.search(r"\d+-\d+", cleaned):
        return False, "", ""

    match = re.search(r"(.+?段(?:\d+小段|[一二三四五六七八九十]+小段)?)\s*([0-9-]+)", cleaned)
    if match:
        sec_name = match.group(1).strip()
        land_no = match.group(2).strip()
        return True, sec_name, land_no

    return False, "", ""

def format_coordinate_assist_reply(address: str, lat: float, lng: float, raw_input: str = "") -> str:
    """回傳坐標、已紀錄地段地號（若有）與國土測繪圖資連結"""
    map_url = build_nlsc_map_url(lat, lng, zoom=18)
    recorded = lookup_recorded_parcel(raw_input or address)

    if recorded:
        parcel_lines = (
            f"📐 地段：{recorded['section']}（已紀錄）\n"
            f"🔢 地號：{recorded['land_no']}\n"
        )
    else:
        parcel_lines = (
            "🧭 地段地號：尚未收錄（待 AI Agent 接手查詢，或點下方圖資核對）\n"
        )

    return (
        f"📍 查詢位置：{address}\n"
        f"🗺️ 坐標：{lat:.6f}, {lng:.6f}\n"
        f"{parcel_lines}"
        f"🔗 國土測繪圖資：{map_url}"
    )


def format_land_no_assist_reply(raw_text: str, sec_name: str, land_no: str) -> str:
    """針對輸入『地段＋地號』的輔助回覆"""
    base_map_url = "https://maps.nlsc.gov.tw/"
    return (
        f"📐 辨識地段：{sec_name}\n"
        f"🔢 辨識地號：{land_no}\n"
        f"💡 輔助說明：目前未串接即時地籍資料庫，請至國土測繪圖資開啟「地籍圖」圖層並以地段地號定位核對\n"
        f"🔗 國土測繪圖資：{base_map_url}"
    )


async def process_user_query(text: str = None, lat: float = None, lng: float = None) -> str:
    """統一處理文字地址、經緯度、地段地號或 LINE 位置資訊"""
    if lat is not None and lng is not None:
        return format_coordinate_assist_reply(f"位置資訊 ({lat:.6f}, {lng:.6f})", lat, lng)

    if not text or not text.strip():
        return "請輸入台灣地址、經緯度（如 25.175,121.440）、地段地號，或直接傳送位置資訊。"

    cleaned = text.strip()

    # 1. 檢查是否為「地段 + 地號」查詢
    is_land, sec_name, land_no = is_section_land_query(cleaned)
    if is_land:
        return format_land_no_assist_reply(cleaned, sec_name, land_no)

    # 2. 否則走地址／經緯度轉坐標
    geo = await get_coords_from_address(cleaned)
    if not geo:
        return f"❌ 找不到「{cleaned}」的坐標位置，請確認地址是否正確或包含縣市名稱。"

    return format_coordinate_assist_reply(geo["formatted_address"], geo["lat"], geo["lng"], raw_input=cleaned)

async def reply_line_message(reply_token: str, text: str):
    if not LINE_CHANNEL_ACCESS_TOKEN or not reply_token:
        return
    url = "https://api.line.me/v2/bot/message/reply"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {LINE_CHANNEL_ACCESS_TOKEN}",
    }
    payload = {
        "replyToken": reply_token,
        "messages": [{"type": "text", "text": text[:4900]}],
    }
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(url, headers=headers, json=payload)
        if resp.status_code >= 400:
            print(f"LINE reply error ({resp.status_code}): {resp.text}")


def verify_line_signature(body_bytes: bytes, signature: str) -> bool:
    if not LINE_CHANNEL_SECRET or not signature:
        return False
    mac = hmac.new(LINE_CHANNEL_SECRET.encode("utf-8"), body_bytes, hashlib.sha256).digest()
    expected = base64.b64encode(mac).decode("utf-8")
    return hmac.compare_digest(expected, signature)


@app.post("/webhook/line")
async def line_webhook(request: Request, x_line_signature: str = Header(None, alias="X-Line-Signature")):
    body_bytes = await request.body()
    if LINE_CHANNEL_SECRET and not verify_line_signature(body_bytes, x_line_signature or ""):
        raise HTTPException(status_code=400, detail="Invalid signature")

    data = await request.json()
    for event in data.get("events", []):
        if event.get("type") != "message":
            continue

        reply_token = event.get("replyToken")
        message = event.get("message", {})
        msg_type = message.get("type")

        if msg_type == "text":
            reply_text = await process_user_query(text=message.get("text", ""))
            await reply_line_message(reply_token, reply_text)
        elif msg_type == "location":
            reply_text = await process_user_query(
                lat=message.get("latitude"),
                lng=message.get("longitude"),
            )
            await reply_line_message(reply_token, reply_text)

    return {"status": "ok"}
    
async def line_webhook(request: Request, x_line_signature: str = Header(None)):
    body = await request.body()
    
    # 驗證 LINE 簽章
    if LINE_CHANNEL_SECRET:
        hash_val = hmac.new(LINE_CHANNEL_SECRET.encode("utf-8"), body, hashlib.sha256).digest()
        signature = base64.b64encode(hash_val).decode("utf-8")
        if signature != x_line_signature:
            raise HTTPException(status_code=400, detail="Invalid LINE signature")

    payload = await request.json()
    for event in payload.get("events", []):
        if event.get("type") == "message":
            reply_token = event["replyToken"]
            msg = event["message"]
            msg_type = msg.get("type")

            if msg_type == "text":
                reply_text = await process_user_query(text=msg.get("text"))
            elif msg_type == "location":
                reply_text = await process_user_query(lat=msg.get("latitude"), lng=msg.get("longitude"))
            else:
                reply_text = "目前僅支援「輸入地址文字」或「傳送位置資訊」查詢地號喔！"

            await reply_line_message(reply_token, reply_text)

    return {"status": "ok"}


async def reply_line_message(reply_token: str, text: str):
    url = "https://api.line.me/v2/bot/message/reply"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {LINE_CHANNEL_ACCESS_TOKEN}"
    }
    data = {
        "replyToken": reply_token,
        "messages": [{"type": "text", "text": text}]
    }
    async with httpx.AsyncClient() as client:
        await client.post(url, headers=headers, json=data)


# ==========================================
# 平台 2 & 3：Facebook Messenger & Instagram Webhook
# ==========================================
@app.get("/webhook/meta")
async def meta_verify(request: Request):
    params = request.query_params
    mode = params.get("hub.mode")
    token = params.get("hub.verify_token")
    challenge = params.get("hub.challenge")

    if mode == "subscribe" and token == META_VERIFY_TOKEN:
        return int(challenge)
    raise HTTPException(status_code=403, detail="Verification failed")


@app.post("/webhook/meta")
async def meta_webhook(request: Request):
    data = await request.json()
    
    # 同時相容 FB Messenger (page) 與 Instagram (instagram)
    if data.get("object") in ["page", "instagram"]:
        for entry in data.get("entry", []):
            for messaging_event in entry.get("messaging", []):
                sender_id = messaging_event["sender"]["id"]
                
                if "message" in messaging_event:
                    msg = messaging_event["message"]
                    # 忽略機器人自己發出的訊息 (echo)
                    if msg.get("is_echo"):
                        continue
                        
                    if "text" in msg:
                        reply_text = await process_user_query(text=msg["text"])
                        await send_meta_message(sender_id, reply_text)
                    elif "attachments" in msg:
                        # 處理手機 FB/IG 傳送的地點座標
                        for att in msg["attachments"]:
                            if att.get("type") == "location":
                                coords = att["payload"]["coordinates"]
                                reply_text = await process_user_query(lat=coords["lat"], lng=coords["long"])
                                await send_meta_message(sender_id, reply_text)
                                break

    return {"status": "ok"}


async def send_meta_message(recipient_id: str, text: str):
    url = f"https://graph.facebook.com/v21.0/me/messages?access_token={META_PAGE_ACCESS_TOKEN}"
    payload = {
        "recipient": {"id": recipient_id},
        "message": {"text": text}
    }
    async with httpx.AsyncClient() as client:
        await client.post(url, json=payload)


@app.get("/")
async def health_check():
    return {"status": "Land Parcel Bot is running!"}
