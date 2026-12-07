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
    async with httpx.AsyncClient(timeout=10.0) as client:
        # 1. 第一關：先用免費的 OpenStreetMap (Nominatim)
        try:
            osm_url = "https://nominatim.openstreetmap.org/search"
            osm_params = {
                "q": address,
                "format": "json",
                "limit": 1,
                "countrycodes": "tw",
                "accept-language": "zh-TW"
            }
            osm_headers = {"User-Agent": "LandParcelBot/1.0 (contact@example.com)"}
            osm_resp = await client.get(osm_url, params=osm_params, headers=osm_headers)
            osm_data = osm_resp.json()
            if osm_data:
                top = osm_data[0]
                return {
                    "lat": float(top["lat"]),
                    "lng": float(top["lon"]),
                    "formatted_address": top.get("display_name", address)
                }
        except Exception:
            pass  # 若 OpenStreetMap 失敗，安靜往下走給 Google 接手

        # 2. 第二關：若查不到且有設定 Google 金鑰，自動改用 Google Geocoding
        if GOOGLE_MAPS_API_KEY:
            google_url = "https://maps.googleapis.com/maps/api/geocode/json"
            google_params = {
                "address": address,
                "key": GOOGLE_MAPS_API_KEY,
                "language": "zh-TW",
                "region": "tw"
            }
            g_resp = await client.get(google_url, params=google_params)
            g_data = g_resp.json()
            if g_data.get("status") == "OK" and g_data.get("results"):
                result = g_data["results"][0]
                loc = result["geometry"]["location"]
                return {
                    "lat": loc["lat"],
                    "lng": loc["lng"],
                    "formatted_address": result["formatted_address"]
                }

    return None


# ==========================================
# 核心功能 2：經緯度反查台灣地段與地號
# 串接國土測繪中心 / 地政圖資查詢介面
# ==========================================
async def query_land_parcel(lat: float, lng: float) -> str:
    # 國土測繪中心圖資服務查詢端點 (依經緯度查詢段籍/地號)
    nlsc_url = f"https://api.nlsc.gov.tw/other/TownVillagePointQuery/{lng}/{lat}/4326"
    
    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            # 1. 先取得精確行政區代碼與村里
            resp = await client.get(nlsc_url)
            if resp.status_code != 200:
                return "⚠️ 政府圖資中心暫時無回應，請稍後再試。"
            
            # 解析 XML 回傳取得縣市與鄉鎮名稱
            import xml.etree.ElementTree as ET
            root = ET.fromstring(resp.text)
            cty_name = root.findtext("ctyName", "")
            town_name = root.findtext("townName", "")
            village_name = root.findtext("villageName", "")

            # 2. 查詢地籍段號圖層 (Easymap / NLSC 地籍定位介面)
            cadastral_url = "https://easymap.land.moi.gov.tw/R02/City_json_getDoorPlate"
            # 備援：透過國土測繪地籍圖資空間查詢
            land_api = f"https://api.nlsc.gov.tw/MapSearch/ContentSearch?word={lng},{lat}&mode=Coord"
            land_resp = await client.get(land_api)
            
            land_info_text = ""
            if land_resp.status_code == 200 and land_resp.text.strip():
                land_info_text = f"\n📑 圖資定位資訊：\n{land_resp.text[:200]}"

            # 提供一鍵開啟政府地籍圖資系統的精準定位連結
            map_link = f"https://maps.nlsc.gov.tw/T09/mapshow.action?lon={lng}&lat={lat}"

            return (
                f"📍 定位座標：{lat:.6f}, {lng:.6f}\n"
                f"🏙️ 行政區：{cty_name}{town_name} ({village_name})\n"
                f"{land_info_text}\n"
                f"🗺️ 點擊查看完整地段地號與地籍圖：\n{map_link}"
            )
        except Exception as e:
            return f"⚠️ 查詢過程發生錯誤：{str(e)}"


# ==========================================
# 統一訊息處理中心
# ==========================================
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
