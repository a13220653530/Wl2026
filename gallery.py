"""公告图册：调阅《道路机动车辆生产企业及产品公告》中的出厂设计照片。

数据来源为公开的机动车公告查询站（司机宝宝 / jdcsww.com），其内容镜像工信部公告，
包含公告型号、批次、主要技术参数以及左/右部、后部、选装照片。图片统一由本站代理，
避免跨域、混合内容与防盗链问题。

说明：
- 只覆盖现行有效公告车型，停产多年的老型号可能查不到；
- 图片与参数仅用于核对实车外观、选装件与公告是否一致，最终以工信部公告原页为准；
- 查询结果与图片均做本地缓存，减少对来源站点的请求。
"""

from __future__ import annotations

import os
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

BASE = "https://www.jdcsww.com"
SEARCH_URL = BASE + "/qcggs"
DETAIL_URL = BASE + "/qcggdetail"
IMAGE_URL = BASE + "/GetGgImage"

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Referer": BASE + "/",
}
TIMEOUT = 12
SEARCH_TTL = 3600          # 搜索结果缓存 1 小时
DETAIL_TTL = 6 * 3600      # 公告详情缓存 6 小时
MAX_IMAGE_BYTES = 5 * 1024 * 1024

_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_lock = threading.Lock()

_ZW = re.compile(r"[\u200b-\u200f\u2060\ufeff]")


class GalleryUnavailable(Exception):
    """来源站点暂时不可用。"""


def _clean(text: Any) -> str:
    s = _ZW.sub("", str(text or ""))
    s = s.replace("\xa0", " ")
    return re.sub(r"\s+", " ", s).strip()


def _cache_get(key: str, ttl: int) -> Optional[Dict[str, Any]]:
    with _lock:
        item = _cache.get(key)
        if not item:
            return None
        ts, val = item
        if time.time() - ts > ttl:
            _cache.pop(key, None)
            return None
        return val


def _cache_put(key: str, val: Dict[str, Any]) -> None:
    with _lock:
        if len(_cache) > 400:
            old = sorted(_cache.items(), key=lambda kv: kv[1][0])[:80]
            for k, _ in old:
                _cache.pop(k, None)
        _cache[key] = (time.time(), val)


def normalize_model(text: str) -> str:
    """把「别克牌SGM7151LAA1」这类写法归一为型号。"""
    raw = _clean(text).upper()
    raw = re.sub(r"[^0-9A-Z\u4e00-\u9fa5\-]", "", raw)
    groups = re.findall(r"[A-Z0-9\-]{5,}", raw)
    if groups:
        return max(groups, key=len)
    return raw


def _get(url: str, params: Optional[Dict[str, Any]] = None) -> str:
    try:
        import requests
    except ImportError:
        raise GalleryUnavailable("服务器缺少 requests 组件")
    try:
        resp = requests.get(url, params=params, headers=HEADERS, timeout=TIMEOUT)
    except Exception as exc:
        raise GalleryUnavailable("公告图库连接失败：%s" % str(exc)[:100])
    if resp.status_code != 200:
        raise GalleryUnavailable("公告图库返回 %s" % resp.status_code)
    resp.encoding = resp.apparent_encoding or "utf-8"
    return resp.text


def _bh_of(href: str) -> str:
    try:
        qs = parse_qs(urlparse(href).query)
    except Exception:
        return ""
    return (qs.get("bh") or [""])[0].strip()


def _parse_list(html: str) -> List[Dict[str, Any]]:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    items: List[Dict[str, Any]] = []
    seen = set()
    for li in soup.select("ul.car-sale-list > li"):
        link = li.find("a", href=re.compile(r"qcggdetail\?bh="))
        if not link:
            continue
        bh = _bh_of(link.get("href", ""))
        if not bh or bh in seen:
            continue
        seen.add(bh)

        name_el = li.select_one(".car_name")
        model_els = li.select(".car_model")
        pub_el = li.select_one(".car_publish")
        text = _clean(li.get_text(" ", strip=True))

        model = ""
        for el in model_els:
            val = _clean(el.get_text(" ", strip=True))
            if re.fullmatch(r"[A-Za-z0-9\-]{4,}", val or ""):
                model = val.upper()
                break

        batch = ""
        m = re.search(r"公告批次[：:]\s*(\d{1,4})", text)
        if m:
            batch = m.group(1)
        pub = ""
        m = re.search(r"发布时间[：:]\s*(\d{4}-\d{2}-\d{2})", text)
        if m:
            pub = m.group(1)

        items.append({
            "bh": bh,
            "model": model,
            "name": _clean(name_el.get_text(" ", strip=True)) if name_el else "",
            "batch": batch,
            "publish_date": pub,
            "detail_url": DETAIL_URL + "?bh=" + bh,
        })
    return items


def search(model: str, fuzzy: bool = True) -> Dict[str, Any]:
    """按公告型号查询。

    fuzzy=True 时型号查不到会逐级缩短前缀再试，适合人工随手输入；
    fuzzy=False 只查这个型号本身，供聚合层自己做「变体扩展」用——
    缩短前缀会把 BJ5329 这种同系列不同车型的结果混进来，反而更难判重。
    """
    key_model = normalize_model(model)
    if not key_model:
        raise ValueError("请输入公告型号，如 SQR6490CHEVT292")

    cache_key = "search|" + ("f" if fuzzy else "e") + "|" + key_model
    hit = _cache_get(cache_key, SEARCH_TTL)
    if hit:
        out = dict(hit)
        out["cached"] = True
        return out

    if fuzzy:
        candidates = [key_model]
        cut = key_model
        while len(cut) > 7:
            cut = cut[:-1]
            if cut not in candidates:
                candidates.append(cut)
        candidates = candidates[:4]
    else:
        candidates = [key_model]

    items: List[Dict[str, Any]] = []
    used = key_model
    last_err = ""
    for cand in candidates:
        try:
            html = _get(SEARCH_URL, {"ggxh": cand})
        except GalleryUnavailable as exc:
            last_err = str(exc)
            break
        found = _parse_list(html)
        if found:
            items = found
            used = cand
            break

    if not items and last_err:
        raise GalleryUnavailable(last_err)

    # 精确型号排前面，其余按批次倒序，便于优先看最新公告
    def rank(it):
        exact = 1 if (it.get("model") or "").upper() == key_model else 0
        batch = int(it.get("batch") or 0)
        return (-exact, -batch)

    items.sort(key=rank)
    out = {
        "ok": True,
        "query": key_model,
        "matched": used,
        "count": len(items),
        "items": items[:20],
        "source": "机动车公告网（工信部公告公开数据镜像）",
        "source_url": SEARCH_URL + "?ggxh=" + key_model,
    }
    _cache_put(cache_key, out)
    return out


def _cells(row) -> List[str]:
    return [_clean(td.get_text(" ", strip=True)) for td in row.find_all(["td", "th"])]


def _pairs(cells: List[str]) -> List[Tuple[str, str]]:
    out: List[Tuple[str, str]] = []
    i = 0
    n = len(cells)
    while i < n:
        cur = cells[i]
        if cur.endswith("：") or cur.endswith(":"):
            label = cur.rstrip("：:").strip()
            val = ""
            if i + 1 < n:
                nxt = cells[i + 1]
                if not (nxt.endswith("：") or nxt.endswith(":")):
                    val = nxt
                    i += 2
                else:
                    i += 1
            else:
                i += 1
            if label:
                out.append((label, val))
        else:
            i += 1
    return out


FIELD_ORDER = [
    "公告型号", "车辆名称", "中文品牌", "企业名称", "公告批次", "公告类型",
    "发布日期", "产品号", "公告状态", "公告生效日期",
    "外形尺寸长Ⅹ宽Ⅹ高(mm)", "货箱栏板长Ⅹ宽Ⅹ高(mm)",
    "车辆总质量(Kg)", "车辆整备质量(Kg)", "额定载质量(Kg)",
    "车辆总轴数(个)", "车辆轴距(mm)", "最高车速(Km/h)", "额定载客(人)",
    "车辆前轮距(mm)", "车辆后轮距(mm)", "车辆轮胎数(个)", "车辆轮胎规格型号",
    "车辆燃料种类", "排放依据标准", "车辆转向形式",
    "接近角/离去角", "车辆前悬/后悬(mm)", "车辆识别代码",
    "钢板弹簧片数(片)", "半挂车鞍座最大载质量(Kg)", "准拖挂车总质量(Kg)",
]


def _image_items(soup) -> List[Dict[str, Any]]:
    images: List[Dict[str, Any]] = []
    seen = set()
    for img in soup.select('img[src*="GetGgImage"]'):
        src = img.get("src") or ""
        qs = parse_qs(urlparse(src).query)
        pc = (qs.get("pc") or [""])[0]
        pic = (qs.get("pic") or [""])[0]
        if not pc or not pic or (pc, pic) in seen:
            continue
        seen.add((pc, pic))
        images.append({
            "pc": pc,
            "pic": pic,
            "label": "公告照片 %d" % (len(images) + 1),
            "url": "/api/announce/gallery/photo?pc=%s&pic=%s&thum=1" % (pc, pic),
            "thumb": "/api/announce/gallery/photo?pc=%s&pic=%s&thum=0" % (pc, pic),
        })
    return images


def detail(bh: str) -> Dict[str, Any]:
    bh = _clean(bh)
    if not re.fullmatch(r"[A-Za-z0-9]{8,24}", bh or ""):
        raise ValueError("公告编号不合法")

    cache_key = "detail|" + bh
    hit = _cache_get(cache_key, DETAIL_TTL)
    if hit:
        out = dict(hit)
        out["cached"] = True
        return out

    html = _get(DETAIL_URL, {"bh": bh})
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    title = ""
    h1 = soup.find("h1")
    if h1:
        title = _clean(h1.get_text(" ", strip=True))
    if not title and soup.title:
        title = _clean(soup.title.get_text(" ", strip=True))

    pairs: List[Tuple[str, str]] = []
    for row in soup.find_all("tr"):
        pairs.extend(_pairs(_cells(row)))

    data: Dict[str, str] = {}
    for k, v in pairs:
        k = _clean(k)
        if k and k not in data:
            data[k] = v

    # 兼容字段名里带空格、制表符的情况
    def pick(*names: str) -> str:
        for nm in names:
            if nm in data and data[nm]:
                return data[nm]
        for k, v in data.items():
            for nm in names:
                if nm and nm in k and v:
                    return v
        return ""

    fields: List[List[str]] = []
    for name in FIELD_ORDER:
        val = pick(name)
        if val:
            fields.append([name, val])

    select_note = pick("其它", "选装描述", "补充说明")
    if select_note:
        fields.append(["选装/其它说明", select_note])

    images = _image_items(soup)
    out = {
        "ok": True,
        "bh": bh,
        "title": title,
        "fields": fields,
        "images": images,
        "image_count": len(images),
        "source": "机动车公告网（工信部公告公开数据镜像）",
        "source_url": DETAIL_URL + "?bh=" + bh,
        "note": ("公告照片通常依次为左/右部、后部、选装照片，具体以公告原页为准；"
                 "照片用于核对实车外观与选装件，不能替代实车查验。"),
    }
    _cache_put(cache_key, out)
    return out


_cache_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "cache", "gallery")


def _ensure_dir() -> str:
    os.makedirs(_cache_dir, exist_ok=True)
    return _cache_dir


def _sniff_type(data: bytes) -> str:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:2] == b"\xff\xd8":
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


def _cleanup_images(limit: int = 300) -> None:
    try:
        files = []
        for name in os.listdir(_cache_dir):
            p = os.path.join(_cache_dir, name)
            if os.path.isfile(p):
                files.append((os.path.getmtime(p), p))
        if len(files) <= limit:
            return
        files.sort()
        for _, p in files[: max(60, len(files) - limit)]:
            try:
                os.remove(p)
            except OSError:
                pass
    except OSError:
        pass


def fetch_image(pc: str, pic: str, thum: int = 1) -> Tuple[bytes, str]:
    """代理公告照片。返回 (二进制, content-type)。"""
    pc = _clean(pc)
    pic = _clean(pic)
    if not re.fullmatch(r"\d{1,4}", pc or ""):
        raise ValueError("图片参数不合法")
    if not re.fullmatch(r"[A-Za-z0-9]{6,16}", pic or ""):
        raise ValueError("图片参数不合法")
    thum = 0 if str(thum) == "0" else 1

    folder = _ensure_dir()
    path = os.path.join(folder, "%s_%s_%d.bin" % (pc, pic, thum))
    if os.path.exists(path) and os.path.getsize(path) > 1024:
        with open(path, "rb") as fh:
            data = fh.read()
        ctype = _sniff_type(data)
        if ctype:
            return data, ctype
        try:
            os.remove(path)
        except OSError:
            pass

    try:
        import requests
    except ImportError:
        raise GalleryUnavailable("服务器缺少 requests 组件")

    headers = dict(HEADERS)
    headers["Referer"] = DETAIL_URL
    try:
        resp = requests.get(IMAGE_URL, params={"pc": pc, "pic": pic, "thum": thum},
                            headers=headers, timeout=TIMEOUT)
    except Exception as exc:
        raise GalleryUnavailable("图片下载失败：%s" % str(exc)[:80])
    if resp.status_code != 200:
        raise GalleryUnavailable("图片下载失败（%s）" % resp.status_code)
    data = resp.content
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise GalleryUnavailable("图片大小异常")
    ctype = _sniff_type(data)
    if not ctype:
        raise GalleryUnavailable("图片格式异常")

    # 只缓存真实公告照片（JPEG 且体积正常），避免无效参数占满磁盘
    if ctype == "image/jpeg" and len(data) > 30 * 1024:
        try:
            with open(path, "wb") as fh:
                fh.write(data)
            _cleanup_images()
        except OSError:
            pass
    return data, ctype
