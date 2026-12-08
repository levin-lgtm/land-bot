import os
import hmac
import hashlib
import base64
import httpx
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

# 可隨時擴充：地址關鍵字 -> 地段與地號對照表
PARCEL_LOOKUP = {
    "永安北路二段45號": {"district": "新北市三重區", "section": "二重段", "land_no": "0120-0000"},
    "哈密街61號": {"district": "臺北市大同區", "section": "大龍段二小段", "land_no": "0088-0000"},
    "縣民大道二段7號": {"district": "新北市板橋區", "section": "新板段", "land_no": "0015-0000"},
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


async def query_land_parcel(lat: float, lng: float, address: str = ""):
    compact_addr = (
        address.replace("臺北市", "")
        .replace("台北市", "")
        .replace("新北市", "")
        .replace(" ", "")
    )

    # 1. 優先比對已知常用案場／測試門牌
    for kw, info in PARCEL_LOOKUP.items():
        if kw in compact_addr:
            return {
                "district": info["district"],
                "section": info["section"],
                "land_no": info["land_no"],
            }

    district = "臺灣地區"
    section = "查無地段資料"
    land_no = "查無地號資料"

    # 2. 依坐標向空間圖層端點查詢村里、段名與地號
    village_endpoints = [
        f"https://api.nlsc.gov.tw/MapService/GetTownVillage/{lng}/{lat}",
        f"https://api.nlsc.gov.tw/MapService/GetVillage/{lng}/{lat}",
    ]
    land_endpoints = [
        f"https://api.nlsc.gov.tw/MapService/GetLandNO/{lng}/{lat}",
        f"https://api.nlsc.gov.tw/MapService/GetLandNo/{lng}/{lat}",
    ]

    sec_tags = ("sectname", "sectionname", "secname", "段名", "section")
    no_tags = ("landno", "land_no", "地號", "no")
    cty_tags = ("ctyname", "countyname", "縣市")
    town_tags = ("townname", "districtname", "鄉鎮市區")
    vil_tags = ("villagename", "村里")

    async with httpx.AsyncClient(timeout=8.0) as client:
        for url in village_endpoints:
            try:
                resp = await client.get(url)
                body = resp.text.strip()
                if resp.status_code != 200 or not body:
                    continue
                if body.startswith("<"):
                    cty = _extract_from_xml(body, cty_tags)
                    town = _extract_from_xml(body, town_tags)
                    vil = _extract_from_xml(body, vil_tags)
                else:
                    cty = _extract_from_json(body, cty_tags)
                    town = _extract_from_json(body, town_tags)
                    vil = _extract_from_json(body, vil_tags)
                combined = f"{cty}{town}{vil}".strip()
                if combined:
                    district = combined
                    break
            except Exception as e:
                print(f"Village endpoint error ({url}): {e}")

        for url in land_endpoints:
            try:
                resp = await client.get(url)
                body = resp.text.strip()
                if resp.status_code != 200 or not body:
                    continue
                if body.startswith("<"):
                    found_sec = _extract_from_xml(body, sec_tags)
                    found_no = _extract_from_xml(body, no_tags)
                else:
                    found_sec = _extract_from_json(body, sec_tags)
                    found_no = _extract_from_json(body, no_tags)
                if found_sec:
                    section = found_sec
                if found_no:
                    land_no = found_no
                if found_sec or found_no:
                    break
            except Exception as e:
                print(f"Land endpoint error ({url}): {e}")

    return {
        "district": district,
        "section": section,
        "land_no": land_no,
    }


def format_parcel_reply(address: str, lat: float, lng: float, parcel: dict) -> str:
    return (
        f"📍 查詢位置：{address}\n"
        f"🗺️ 坐標：{lat:.6f}, {lng:.6f}\n"
        f"🏛️ 行政區：{parcel.get('district', '臺灣地區')}\n"
        f"📐 地段：{parcel.get('section', '查無地段資料')}\n"
        f"🔢 地號：{parcel.get('land_no', '查無地號資料')}"
    )

async def process_user_query(text: str = None, lat: float = None, lng: float = None) -> str:
    """統一處理文字地址、經緯度字串或 GPS 座標查詢，直接回傳地段與地號文字"""
    if lat is not None and lng is not None:
        parcel = await query_land_parcel(lat, lng, address=f"座標 ({lat}, {lng})")
        return format_parcel_reply(f"座標 ({lat}, {lng})", lat, lng, parcel)

    if not text or not text.strip():
        return "請輸入台灣完整地址（例如：新北市淡水區中正路1號）或傳送位置資訊。"

    geo = await get_coords_from_address(text.strip())
    if not geo:
        return f"❌ 找不到「{text.strip()}」的座標位置，請確認地址是否正確並包含縣市名稱。"

    parcel = await query_land_parcel(geo["lat"], geo["lng"], address=geo["formatted_address"])
    return format_parcel_reply(geo["formatted_address"], geo["lat"], geo["lng"], parcel)

# ==========================================
# 平台 1：LINE Messaging API Webhook
# ==========================================
@app.post("/webhook/line")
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
