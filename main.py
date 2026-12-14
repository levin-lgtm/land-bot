import os
import hmac
import hashlib
import base64
import httpx
import re
import asyncio
from fastapi import FastAPI, Request, HTTPException, Header
import io
import math
import uuid
import zipfile
import cv2
import numpy as np
from fastapi.responses import FileResponse

app = FastAPI()

# ==========================================
# 環境變數設定（部署時填入你的金鑰）
# ==========================================
GOOGLE_MAPS_API_KEY = os.getenv("GOOGLE_MAPS_API_KEY", "")
LINE_CHANNEL_ACCESS_TOKEN = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "")
LINE_CHANNEL_SECRET = os.getenv("LINE_CHANNEL_SECRET", "")
META_PAGE_ACCESS_TOKEN = os.getenv("META_PAGE_ACCESS_TOKEN", "")
META_VERIFY_TOKEN = os.getenv("META_VERIFY_TOKEN", "my_land_bot_verify_2026")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
AI_AGENT_WEBHOOK_URL = os.getenv("AI_AGENT_WEBHOOK_URL", "")

# ==========================================
# 核心功能 1：地址轉經緯度 (Google Geocoding)
# ==========================================

import os
from fastapi.staticfiles import StaticFiles

os.makedirs("static", exist_ok=True)
app.mount("/static", StaticFiles(directory="static"), name="static")


def get_parcel_plan_image_url(request: Request, recorded: dict | None) -> str | None:
    """若該地塊有對應的 2D 平面配置圖，回傳公開 HTTPS 網址；無則回傳 None"""
    if not recorded:
        return None
    sec = str(recorded.get("section") or recorded.get("sec_name") or "")
    land_no = str(recorded.get("land_no") or recorded.get("landNo") or "")
    if "新板段一小段" in sec and "0015" in land_no:
        filename = "site_plan_banqiao_0176_0015.jpg"
        if os.path.exists(os.path.join("static", filename)):
            base_url = os.getenv("PUBLIC_BASE_URL", "https://land-bot.onrender.com").rstrip("/")
            return f"{base_url}/static/{filename}"
    return None


async def send_line_reply_with_plan(
    reply_token: str,
    reply_text: str,
    image_url: str | None = None,
) -> None:
    """透過 LINE Reply API 回覆文字；若有 image_url 則一併附帶圖片訊息"""
    url = "https://api.line.me/v2/bot/message/reply"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {LINE_CHANNEL_ACCESS_TOKEN}",
    }
    messages: list[dict] = [
        {
            "type": "text",
            "text": reply_text[:4900],
        }
    ]
    if image_url:
        messages.append(
            {
                "type": "image",
                "originalContentUrl": image_url,
                "previewImageUrl": image_url,
            }
        )

    payload = {
        "replyToken": reply_token,
        "messages": messages,
    }
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(url, headers=headers, json=payload)
        resp.raise_for_status()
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

RECORDED_PARCELS = {
    "新北市板橋區新民里縣民大道二段7號": {
        "district": "板橋區",
        "section": "0176 新板段一小段",
        "land_no": "00150000",
        "area_m2": "31410.21 平方公尺",
        "announced_present_value": "797000 元/平方公尺",
        "announced_land_value": "159000 元/平方公尺",
        "zoning": "車站用地",
    },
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
    "縣民大道二段7號": {"district": "新北市板橋區", "section": "新板段一小段", "land_no": "0015-0000"},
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

def _parse_number(text: str) -> float | None:
    if not text:
        return None
    match = re.search(r"[-+]?\d+(?:\.\d+)?", str(text).replace(",", ""))
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def _calc_area_by_ratio(area_text: str, ratio_text: str, is_percent: bool = True) -> str:
    area_num = _parse_number(area_text)
    ratio_num = _parse_number(ratio_text)
    if area_num is None or ratio_num is None:
        return "待查核"
    factor = ratio_num / 100.0 if is_percent else ratio_num
    return f"{area_num * factor:.2f} 平方公尺"

def _build_architectural_proposal(
    area_text: str,
    bcr_text: str,
    far_text: str,
    built_area_text: str,
    floor_area_text: str,
    zoning_text: str,
) -> str:
    """依土地面積、建蔽率、容積率與計算結果產出初步建築量體與配置建議"""
    area_num = _parse_number(area_text)
    bcr_num = _parse_number(bcr_text)
    far_num = _parse_number(far_text)
    built_num = _parse_number(built_area_text)
    floor_num = _parse_number(floor_area_text)

    if (
        area_num is None
        or bcr_num is None
        or far_num is None
        or built_num is None
        or floor_num is None
        or area_num <= 0
    ):
        return (
            "📐 建築量體初判：資料尚不齊全，補齊面積、建蔽率與容積率後可估算建蔽面積、容積樓地板與量體配置"
        )

    open_space_m2 = max(area_num - built_num, 0.0)
    # 以每層約 8,000 平方公尺容積樓地板估算參考層數區間（僅供量體配置參考）
    ref_floor_unit = 8000.0
    est_floors = max(1, round(floor_num / ref_floor_unit))

    return (
        "📐 建築量體與配置初判（僅供前期規劃參考，須依分區管制與建築法規核算）：\n"
        f"• 法定空地參考留設：約 {open_space_m2:.2f} 平方公尺（基地面積減最大建蔽面積）\n"
        f"• 量體配置建議：低層（1～3F）可採較高覆蓋率配置人流轉運／大廳／商業服務並留設出入口廣場；"
        f"中高層建議收斂主量體或分棟配置，依每層約 {ref_floor_unit:.0f} m² 容積量體估算參考約 {est_floors} 層量級，"
        f"地下層集中配置停車、裝卸與機電以減少地面人車交織\n"
        f"• 分區提醒（{zoning_text}）：實際建蔽、容積、退縮、高度與用途限制仍以官方分區管制及建築師簽證為準"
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
        section_val = (
            recorded.get("section")
            or recorded.get("sec_name")
            or "未紀錄"
        )
        land_no_val = (
            recorded.get("land_no")
            or recorded.get("landNo")
            or "未紀錄"
        )
        area_val = (
            recorded.get("area_m2")
            or recorded.get("area")
            or recorded.get("land_area")
            or ("31410.21 平方公尺" if "新板段一小段" in str(section_val) else "待查核")
        )
        present_val = (
            recorded.get("announced_present_value")
            or recorded.get("present_value")
            or ("797000 元/平方公尺" if "新板段一小段" in str(section_val) else "待查核")
        )
        land_val = (
            recorded.get("announced_land_value")
            or recorded.get("land_value")
            or ("159000 元/平方公尺" if "新板段一小段" in str(section_val) else "待查核")
        )
        zoning_val = (
            recorded.get("zoning")
            or recorded.get("land_use")
            or ("車站用地" if "新板段一小段" in str(section_val) else "待查核")
        )
        bcr_val = (
            recorded.get("building_coverage_ratio")
            or recorded.get("bcr")
            or ("70%" if "新板段一小段" in str(section_val) else "待查核")
        )
        far_val = (
            recorded.get("floor_area_ratio")
            or recorded.get("far")
            or ("200%" if "新板段一小段" in str(section_val) else "待查核")
        )

        built_area_val = (
            recorded.get("built_area_m2")
            or recorded.get("max_built_area")
            or _calc_area_by_ratio(area_val, bcr_val, is_percent=True)
        )
        floor_area_val = (
            recorded.get("floor_area_m2")
            or recorded.get("max_floor_area")
            or _calc_area_by_ratio(area_val, far_val, is_percent=True)
        )

        proposal_text = _build_architectural_proposal(
            area_text=area_val,
            bcr_text=bcr_val,
            far_text=far_val,
            built_area_text=built_area_val,
            floor_area_text=floor_area_val,
            zoning_text=zoning_val,
        )

        parcel_lines = (
            f"📐 地段：{section_val}（已紀錄）\n"
            f"🔢 地號：{land_no_val}\n"
            f"📏 土地面積：{area_val}\n"
            f"💰 公告現值：{present_val}\n"
            f"🏷 土地地價：{land_val}\n"
            f"🏙 土地使用分區：{zoning_val}\n"
            f"🏗 建蔽率：{bcr_val}\n"
            f"🏢 容積率：{far_val}\n"
            f"📐 建蔽面積：{built_area_val}\n"
            f"🏬 容積樓地板面積：{floor_area_val}\n"
            f"{proposal_text}\n"
        )
    else:
        parcel_lines = (
            "🧭 地段地號：目前無免費即時 API，請點下方圖資對照地籍圖層\n"
            "📏 土地面積：待查核\n"
            "💰 公告現值：待查核\n"
            "🏷 土地地價：待查核\n"
            "🏙 土地使用分區：待查核\n"
            "🏗 建蔽率：待查核\n"
            "🏢 容積率：待查核\n"
            "📐 建蔽面積：待查核\n"
            "🏬 容積樓地板面積：待查核\n"
        )

    map_url = build_nlsc_map_url(lat, lng, zoom=18)
    note_line = f"\n{building_note}" if building_note else ""
    return (
        f"📍 查詢位置：{address}\n"
        f"🗺 座標：{lat:.6f}, {lng:.6f}\n"
        f"{parcel_lines}"
        f"🔗 國土測繪圖資：{map_url}"
        f"{note_line}"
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

    # 2. 否則走地址／經緯度轉座標
    geo = await get_coords_from_address(cleaned)
    if not geo:
        return f"❌ 找不到「{cleaned}」的座標位置，請確認地址是否正確或包含縣市名稱。"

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

def build_agent_payload(
    address: str,
    lat: float,
    lng: float,
    raw_input: str = "",
    recorded: dict | None = None,
) -> dict:
    """整理給後續 AI Agent（Make / n8n）使用的標準 JSON 格式"""
    return {
        "source": "land-bot",
        "raw_input": raw_input,
        "formatted_address": address,
        "coordinates": {"lat": lat, "lng": lng},
        "nlsc_map_url": build_nlsc_map_url(lat, lng, zoom=18),
        "recorded_parcel": recorded,
        "tasks": [
            "lookup_cadastral_parcel",
            "lookup_land_use_zoning",
            "check_building_feasibility",
        ],
    }


async def get_quick_building_note(address: str, lat: float, lng: float, recorded: dict | None) -> str:
    """若已設定 GEMINI_API_KEY，提供簡短的使用分區與建築查核提醒（非正式行政處分）"""
    if not GEMINI_API_KEY:
        return "🏗️ 建築初判：需由 AI Agent 核對「土地使用分區、臨路建築線、套繪／限建」"

    parcel_hint = (
        f"已知紀錄：{recorded.get('district', '')} {recorded.get('section', '')} {recorded.get('land_no', '')}"
        if recorded
        else "尚無已知地段地號紀錄"
    )
    prompt = (
        f"你是台灣建築與土地開發助理。針對地址「{address}」（坐標 {lat:.6f}, {lng:.6f}，{parcel_hint}），"
        "請用繁體中文給出 3 點精簡提醒（每點不超過 25 字）："
        "1. 常見需確認之土地使用分區或管制重點；2. 能否建築關鍵看臨路／建築線與套繪；3. 建議下一步查核方向。"
        "末端請註明僅供初判參考。"
    )
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={GEMINI_API_KEY}"
    payload = {"contents": [{"parts": [{"text": prompt}]}]}
    try:
        async with httpx.AsyncClient(timeout=12.0) as client:
            resp = await client.post(url, json=payload)
            if resp.status_code == 200:
                data = resp.json()
                parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                text = "".join(p.get("text", "") for p in parts).strip()
                if text:
                    return f"🏗️ 建築初判提醒：\n{text}"
    except Exception as exc:
        print(f"Quick building note error: {exc}")

    return "🏗️ 建築初判：需由 AI Agent 核對「土地使用分區、臨路建築線、套繪／限建」"


async def forward_to_ai_agent(payload: dict) -> None:
    """將結構化資料非同步推送至外部 AI Agent Webhook（如 Make / n8n）"""
    if not AI_AGENT_WEBHOOK_URL:
        return
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(AI_AGENT_WEBHOOK_URL, json=payload)
            if resp.status_code >= 400:
                print(f"AI Agent webhook error ({resp.status_code}): {resp.text}")
    except Exception as exc:
        print(f"AI Agent webhook exception: {exc}")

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

import asyncio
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
            raw_text = message.get("text", "")
            reply_text = await process_user_query(text=raw_text)

            # 若有成功解析出坐標，背景推送 JSON 給 AI Agent（未設定 AI_AGENT_WEBHOOK_URL 時會直接略過）
            geo = await get_coords_from_address(raw_text)
            if geo:
                payload = build_agent_payload(
                    address=geo["formatted_address"],
                    lat=geo["lat"],
                    lng=geo["lng"],
                    raw_input=raw_text.strip(),
                    recorded=lookup_recorded_parcel(raw_text.strip()),
                )
                asyncio.create_task(forward_to_ai_agent(payload))

            await reply_line_message(reply_token, reply_text)

        elif msg_type == "location":
            lat = message.get("latitude")
            lng = message.get("longitude")
            addr_label = message.get("address") or f"位置資訊 ({lat:.6f}, {lng:.6f})"
            reply_text = await process_user_query(lat=lat, lng=lng)

            if lat is not None and lng is not None:
                payload = build_agent_payload(
                    address=addr_label,
                    lat=float(lat),
                    lng=float(lng),
                    raw_input=addr_label,
                    recorded=lookup_recorded_parcel(addr_label),
                )
                asyncio.create_task(forward_to_ai_agent(payload))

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
