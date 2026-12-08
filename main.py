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


async def query_land_parcel(lat: float, lng: float):
    """透過座標查詢台灣地段地號（NLSC 國土測繪中心）與提供圖資連結"""
    parcel_info = {
        "section": "需至國土測繪圖資確認",
        "land_no": "需至國土測繪圖資確認",
        "map_url": f"https://maps.nlsc.gov.tw/?x={lng}&y={lat}&z=18"
    }

    # 嘗試呼叫 NLSC 地段與地號查詢服務（依回傳 XML/JSON 安全解析）
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            # 查詢地段 (縣市/鄉鎮/段別)
            sec_url = f"https://api.nlsc.gov.tw/MapService/GetTownVillage/{lng}/{lat}"
            sec_resp = await client.get(sec_url)
            if sec_resp.status_code == 200 and sec_resp.text:
                import xml.etree.ElementTree as ET
                root = ET.fromstring(sec_resp.text)
                cty = root.findtext(".//ctyName") or ""
                town = root.findtext(".//townName") or ""
                vil = root.findtext(".//villageName") or ""
                if cty or town:
                    parcel_info["district"] = f"{cty}{town}{vil}"

            # 查詢地號 (段名與地號)
            land_url = f"https://api.nlsc.gov.tw/MapService/GetLandNo/{lng}/{lat}"
            land_resp = await client.get(land_url)
            if land_resp.status_code == 200 and land_resp.text:
                import xml.etree.ElementTree as ET
                l_root = ET.fromstring(land_resp.text)
                sec_name = l_root.findtext(".//sectName") or l_root.findtext(".//sectionName") or ""
                land_no = l_root.findtext(".//landNo") or ""
                if sec_name:
                    parcel_info["section"] = sec_name
                if land_no:
                    parcel_info["land_no"] = land_no
    except Exception as e:
        print(f"NLSC parcel query error: {e}")

    return parcel_info
async def process_user_query(text: str = None, lat: float = None, lng: float = None) -> str:
    if lat is not None and lng is not None:
        parcel_result = await query_land_parcel(lat, lng)
        return f"📡 已收到您的 GPS 定位！\n{parcel_result}"

    if not text or len(text.strip()) < 4:
        return "請輸入完整的台灣地址（包含縣市與路名），例如：\n「新北市淡水區中正路1號」\n\n或直接點擊「傳送位置資訊」查詢腳下土地！"

    geo = await get_coords_from_address(text.strip())
    if not geo:
        return f"❌ 找不到「{text}」的座標位置，請確認地址是否正確並包含縣市名稱。"

    parcel_result = await query_land_parcel(geo["lat"], geo["lng"])
    return f"🏠 查詢地址：{geo['formatted_address']}\n{parcel_result}"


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
