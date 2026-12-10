"""环保信息随车清单查询（生态环境部机动车环保信息公开平台）。

实现要点（2026-12 实测）：
- 官方入口 https://xxgk.vecc.org.cn/vin/<VIN> 会 302 到
  /HJ1350/scqd/swVin?vin=<VIN>，页面要求再输入「发动机编号后 6 位」和验证码。
- 页面验证码由前端 canvas 随机生成并在前端比对（`identifyCode == loginForm.code`），
  并不会提交给服务端；真正提交的只有 vin 与 fdjh（发动机号后 6 位）。
  因此后端可直接调用公开查询接口，把后 6 位自动带上，用户无需手打、无需看验证码。
- 命中后返回一个一次性文档地址（VinXxgkTmp.jsp?key1..key3），内容是
  Word 导出的 HTML《机动车环保信息随车清单》，可直接解析出排放阶段等字段。

合规说明：只查询用户主动输入的 VIN，不批量抓取、不落库存储清单原文，
结果仅用于本车录入核对。
"""
from __future__ import annotations

import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup

BASE = "https://xxgk.vecc.org.cn"
QUERY_URL = BASE + "/prod-api/server/checkFdj/"
PAGE_URL = BASE + "/HJ1350/scqd/swVin"

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept": "application/json, text/plain, */*",
}

TIMEOUT = 10
_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL = 3600


def _cache_get(key: str) -> Optional[Dict[str, Any]]:
    with _CACHE_LOCK:
        item = _CACHE.get(key)
        if not item:
            return None
        ts, val = item
        if time.time() - ts > _CACHE_TTL:
            _CACHE.pop(key, None)
            return None
        out = dict(val)
        out["cached"] = True
        return out


def _cache_put(key: str, val: Dict[str, Any]) -> None:
    with _CACHE_LOCK:
        _CACHE[key] = (time.time(), val)
        if len(_CACHE) > 500:
            oldest = sorted(_CACHE.items(), key=lambda kv: kv[1][0])[:100]
            for k, _ in oldest:
                _CACHE.pop(k, None)


def normalize_vin(text: str) -> str:
    return re.sub(r"[^0-9A-Za-z]", "", (text or "")).upper()


def engine_tail(engine_number: str, length: int = 6) -> str:
    """发动机号后 6 位：去空格与符号后取末尾 6 位，保持原字母大小写。"""
    raw = re.sub(r"[^0-9A-Za-z]", "", engine_number or "")
    return raw[-length:] if len(raw) >= length else raw


def _get(url: str, params: Optional[Dict[str, Any]] = None) -> requests.Response:
    return requests.get(url, params=params, headers=HEADERS, timeout=TIMEOUT)


def _parse_doc(html: str) -> Tuple[List[Dict[str, str]], Dict[str, str]]:
    """解析随车清单 HTML，返回（展示字段, 可回填字段）。"""
    soup = BeautifulSoup(html, "html.parser")
    # 去掉脚本样式，保留可见文本；表格单元格之间补空格，避免文字粘连
    for tag in soup(["script", "style"]):
        tag.decompose()
    text = soup.get_text(" ", strip=True)
    text = re.sub(r"[\u00a0\u3000]+", " ", text)

    def pick(pattern: str, limit: int = 80) -> str:
        m = re.search(pattern, text)
        if not m:
            return ""
        val = (m.group(1) or "").strip(" ：:，,;；")
        return val[:limit].strip()

    model = pick(r"车辆型号\s*[：:]\s*([0-9A-Za-z\-\*×xX]+)")
    brand = pick(r"商\s*标\s*[：:]\s*([^\s]+)")
    category = pick(r"汽车分类\s*[：:]\s*([^\s]+)")
    emission = pick(r"排放阶段\s*[：:]\s*([^\s]+)")
    maker = pick(r"车辆制造商名称\s*[：:]\s*(.+?)\s*(?:\d+\s|生产厂地址|$)", 120)
    engine_model = pick(r"发动机型号\s*/\s*生产厂\s*[：:]\s*([^/\s]+)")
    gearbox = pick(r"变速器型式\s*/\s*档位数\s*[：:]\s*([^\s]+)")
    std = pick(r"依\s*据\s*的\s*标\s*准\s+([A-Z]{2}\s*[\d.]+-[\d]+)", 40)
    vin = pick(r"\b([A-HJ-NPR-Z0-9]{17})\b", 20)

    fields: List[Dict[str, str]] = []
    for label, val in (("车辆型号", model), ("商标", brand), ("汽车分类", category),
                       ("排放阶段", emission), ("车辆制造商", maker),
                       ("发动机型号", engine_model), ("变速器", gearbox),
                       ("依据标准", std), ("VIN", vin)):
        if val:
            fields.append({"label": label, "value": val})

    fill: Dict[str, str] = {}
    # 排放阶段是最有价值的回填项：公告只写标准号，随车清单直接给「国五/国六」
    if emission and re.match(r"^国[一二三四五六七八九十ⅣⅤⅥ\d]+", emission):
        fill["emission_standard"] = emission
    return fields, fill


def query(vin: str, engine_number: str) -> Dict[str, Any]:
    """按 VIN + 发动机号查询随车清单；后 6 位由后端自动截取。"""
    v = normalize_vin(vin)
    tail = engine_tail(engine_number)
    if len(v) != 17:
        return {"ok": False, "reason": "VIN 需为 17 位，请核对行驶证", "vin": v, "fdjh_tail": tail}
    if len(tail) < 6:
        return {"ok": False, "reason": "发动机号不足 6 位，请核对行驶证", "vin": v, "fdjh_tail": tail}

    key = f"{v}:{tail.upper()}"
    cached = _cache_get(key)
    if cached:
        return cached

    try:
        resp = _get(QUERY_URL, {"vin": v, "fdjh": tail})
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as exc:
        return {"ok": False, "reason": f"环保平台连接失败：{exc.__class__.__name__}",
                "vin": v, "fdjh_tail": tail, "source_url": PAGE_URL + "?vin=" + v}
    except ValueError:
        return {"ok": False, "reason": "环保平台返回格式异常，请稍后重试",
                "vin": v, "fdjh_tail": tail, "source_url": PAGE_URL + "?vin=" + v}

    if data.get("status") != 200 or not data.get("data"):
        msg = data.get("message") or "未查询到随车清单"
        return {"ok": False, "reason": msg, "vin": v, "fdjh_tail": tail,
                "source_url": PAGE_URL + "?vin=" + v}

    doc_url = str(data["data"])
    fields: List[Dict[str, str]] = []
    fill: Dict[str, str] = {}
    if doc_url.startswith(BASE):
        try:
            doc = _get(doc_url)
            doc.raise_for_status()
            fields, fill = _parse_doc(doc.text)
        except requests.RequestException:
            pass

    result = {
        "ok": True,
        "vin": v,
        "fdjh_tail": tail,
        "fields": fields,
        "fill": fill,
        "message": data.get("message") or "查询成功",
        "source_url": doc_url,
        "official_url": PAGE_URL + "?vin=" + v,
        "note": "发动机号后 6 位已自动带入，无需手打，也无需输入验证码。",
        "fetched_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    _cache_put(key, result)
    return result
