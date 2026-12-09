"""Geographic Broker (地緣分點) lookup and matching helpers."""

import json
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict
import requests

logger = logging.getLogger(__name__)

_CITY_BRANCH_KEYWORDS: Dict[str, tuple] = {
    "台北": (
        "台北", "臺北", "敦南", "敦北", "忠孝", "信義", "仁愛", "松山", "內湖",
        "南港", "士林", "北投", "天母", "館前", "城中", "古亭", "大安", "中山",
        "民生", "南京", "復興", "站前", "承德", "景美", "木柵",
    ),
    "新北": (
        "新北", "板橋", "新莊", "中和", "永和", "三重", "蘆洲", "新店", "土城",
        "汐止", "樹林", "淡水", "鶯歌", "三峽", "林口",
    ),
    "桃園": ("桃園", "中壢", "平鎮", "八德", "楊梅", "蘆竹", "南崁", "龜山", "大園", "龍潭"),
    "新竹": ("新竹", "竹北", "竹科", "科學園區", "園區", "竹東", "湖口"),
    "苗栗": ("苗栗", "頭份", "竹南"),
    "台中": ("台中", "臺中", "豐原", "大里", "太平", "西屯", "中港", "市政", "文心", "北屯", "南屯", "沙鹿", "清水", "潭子"),
    "彰化": ("彰化", "員林", "鹿港", "和美"),
    "南投": ("南投", "草屯", "埔里"),
    "雲林": ("雲林", "斗六", "虎尾"),
    "嘉義": ("嘉義", "朴子"),
    "台南": ("台南", "臺南", "永華", "永康", "新營", "善化", "南科", "安平", "東門"),
    "高雄": ("高雄", "鳳山", "左營", "楠梓", "岡山", "小港", "三民", "前鎮", "苓雅", "五甲"),
    "屏東": ("屏東", "潮州", "東港"),
    "宜蘭": ("宜蘭", "羅東"),
    "花蓮": ("花蓮",),
    "台東": ("台東", "臺東"),
    "基隆": ("基隆",),
}

_EN_CITY_RULES = (
    ("new taipei", "新北"),
    ("taipei", "台北"),
    ("taoyuan", "桃園"),
    ("hsinchu", "新竹"),
    ("miaoli", "苗栗"),
    ("taichung", "台中"),
    ("changhua", "彰化"),
    ("nantou", "南投"),
    ("yunlin", "雲林"),
    ("chiayi", "嘉義"),
    ("tainan", "台南"),
    ("kaohsiung", "高雄"),
    ("pingtung", "屏東"),
    ("yilan", "宜蘭"),
    ("hualien", "花蓮"),
    ("taitung", "台東"),
    ("keelung", "基隆"),
)


def normalize_city_from_address(address: str) -> str:
    """Extract canonical Taiwan city name from Chinese or English company address."""
    if not address:
        return ""
    norm = address.replace("臺", "台").strip()
    for city in _CITY_BRANCH_KEYWORDS:
        if city in norm:
            return city
    low = norm.lower()
    for token, city in _EN_CITY_RULES:
        if token in low:
            return city
    return ""


def extract_broker_city(broker_name: str) -> str:
    """Extract Taiwan city from a broker branch name (ignores generic HQ/foreign desks)."""
    if not broker_name or "-" not in broker_name:
        return ""
    branch_part = broker_name.split("-", 1)[1].strip()
    if not branch_part:
        return ""
    for city, keywords in _CITY_BRANCH_KEYWORDS.items():
        if any(kw in branch_part for kw in keywords):
            return city
    return ""


def is_geo_broker(company_city: str, broker_name: str) -> bool:
    """Return True if broker branch is located in the same city as the company."""
    if not company_city:
        return False
    return extract_broker_city(broker_name) == company_city


def _load_or_refresh_company_geo_map(cache_path: str = "data/company_geo_map.json") -> Dict[str, str]:
    """Load stock_id -> city mapping from cache or TWSE/TPEx OpenAPI (TTL 30 days)."""
    base_dir = Path(__file__).resolve().parent.parent
    cpath = Path(cache_path) if os.path.isabs(cache_path) else (base_dir / cache_path)
    if cpath.exists():
        try:
            mtime = datetime.fromtimestamp(cpath.stat().st_mtime)
            if datetime.now() - mtime < timedelta(days=30):
                data = json.loads(cpath.read_text(encoding="utf-8"))
                if isinstance(data, dict) and len(data) > 100:
                    return data
        except Exception:
            pass

    geo_map: Dict[str, str] = {}
    try:
        r_twse = requests.get("https://openapi.twse.com.tw/v1/opendata/t187ap03_L", timeout=12)
        if r_twse.status_code == 200:
            for item in r_twse.json():
                code = str(item.get("公司代號", "")).strip()
                city = normalize_city_from_address(str(item.get("住址", "")))
                if code and city:
                    geo_map[code] = city
    except Exception as e:
        logger.debug(f"TWSE 公司所在地抓取失敗: {e}")

    try:
        r_tpex = requests.get("https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O", timeout=12)
        if r_tpex.status_code == 200:
            for item in r_tpex.json():
                code = str(item.get("SecuritiesCompanyCode", "")).strip()
                city = normalize_city_from_address(str(item.get("Address", "")))
                if code and city and code not in geo_map:
                    geo_map[code] = city
    except Exception as e:
        logger.debug(f"TPEx 公司所在地抓取失敗: {e}")

    if geo_map:
        try:
            cpath.parent.mkdir(parents=True, exist_ok=True)
            cpath.write_text(json.dumps(geo_map, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
    return geo_map


def get_company_city(stock_id: str, cache_path: str = "data/company_geo_map.json") -> str:
    """Return canonical city for a given stock_id, or empty string if unavailable."""
    geo_map = _load_or_refresh_company_geo_map(cache_path=cache_path)
    return geo_map.get(str(stock_id).strip(), "")
