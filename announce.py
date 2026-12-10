"""汽车公告查询适配层。

数据来源分三层，逐层降级，任一层不可用都不影响录单：

1. **在线公告（实时）**：工业和信息化部政务服务平台「中国汽车能源消耗量查询」
   （https://yhgscx.miit.gov.cn）。该站点对公众开放，按车辆型号 / 生产企业 /
   通用名称查询，返回备案号、生产企业、通用名称、车辆型号、车辆种类、排量、
   最大净功率、变速器类型、燃料消耗量、启用日期。数据为官方公开数据，可核查。
   接口路径与参数经浏览器抓包实测确认，非猜测。

2. **本地公告库（离线）**：管理员导入 CSV 后按型号精确匹配，适合内网或无网络环境。

3. **官方页面跳转**：工信部《公告》综合查询系统与生态环境部随车清单，
   仅生成跳转地址与查询词，不抓取、不伪造。

说明：能耗查询覆盖乘用车与部分商用车（传统能源约 9.4 万条、新能源约 1.1 万条），
不等于《公告》全量车型；查不到时如实提示，不用假数据填充。
"""
import csv
import io
import re
import threading
import time
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

# 官方查询入口（2026-12 逐条实测）
# 注意：旧入口 service.miit-eidc.org.cn 已长期无响应（TCP 层超时，非 404），
# 不能再作为默认跳转，否则用户点开就是白屏。这里只保留实测可达的地址。
MIIT_URL = "https://yhgscx.miit.gov.cn/fuel-consumption-web/mainPage"
MIIT_HOME = "https://www.miit.gov.cn"
MIIT_LEGACY = "https://service.miit-eidc.org.cn/miitxxgk/gonggao/xxgk/index?querylb=qy"
# 环保信息随车清单：VIN 直接拼在路径上，页面仍需发动机号后 6 位 + 验证码
VECC_URL = "https://xxgk.vecc.org.cn/vin/{vin}"

# 在线公告接口（实测可用，路径为双段拼接，勿简化）
ONLINE_API = ("https://yhgscx.miit.gov.cn/fuel-consumption-center/"
              "fuel-consumption-center/fcSearchCtr/queryList")
ONLINE_DETAIL = ("https://yhgscx.miit.gov.cn/fuel-consumption-center/"
                 "fuel-consumption-center/fcSearchCtr/queryDetail")
ONLINE_HEADERS = {
    "Content-Type": "application/json;charset=UTF-8",
    "Origin": "https://yhgscx.miit.gov.cn",
    "Referer": "https://yhgscx.miit.gov.cn/",
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"),
}
ONLINE_TIMEOUT = 15

# CSV 列名别名 -> 数据库列名
COLUMN_ALIASES: Dict[str, List[str]] = {
    "model_code": ["车辆型号", "型号", "公告型号", "产品型号"],
    "brand": ["品牌", "商标", "车辆品牌"],
    "vehicle_name": ["车辆名称", "产品名称", "车辆类别"],
    "enterprise": ["生产企业", "企业名称", "制造企业", "车辆制造企业名称"],
    "announcement_no": ["公告批次", "批次", "公告号", "公告序号"],
    "engine_model": ["发动机型号", "发动机"],
    "fuel_type": ["燃料种类", "燃料类型", "能源类型"],
    "displacement": ["排量", "排量(ml)", "排量（ml）"],
    "rated_power": ["额定功率", "功率", "额定功率(kW)", "额定功率（kW）"],
    "rated_speed": ["额定转速", "转速", "额定转速(r/min)", "额定转速（r/min）"],
    "emission_standard": ["排放标准", "排放依据标准", "排放阶段"],
    "overall_dimension": ["外廓尺寸", "外形尺寸", "外廓尺寸(mm)", "外廓尺寸（mm）"],
    "wheelbase": ["轴距", "轴距(mm)", "轴距（mm）"],
    "curb_weight": ["整备质量", "整备质量(kg)", "整备质量（kg）"],
    "gross_weight": ["总质量", "总质量(kg)", "总质量（kg）"],
    "tire_spec": ["轮胎规格", "轮胎"],
    "axle_count": ["轴数"],
}

TEMPLATE_HEADER = [
    "车辆型号", "品牌", "车辆名称", "生产企业", "公告批次", "发动机型号", "燃料种类",
    "排量", "额定功率", "额定转速", "排放标准", "外廓尺寸", "轴距", "整备质量", "总质量",
    "轮胎规格", "轴数",
]
MAX_ROWS = 20000


class OnlineUnavailable(Exception):
    """在线公告接口不可用（网络、超时、限流或返回异常）。"""


def _norm_header(text: str) -> str:
    s = unicodedata.normalize("NFKC", str(text or ""))
    return re.sub(r"\s+", "", s).lower()


_ALIAS_INDEX = {}
for _col, _names in COLUMN_ALIASES.items():
    for _n in _names:
        _ALIAS_INDEX[_norm_header(_n)] = _col


def normalize_model(text: str) -> str:
    """型号归一化：全角转半角、去空格、转大写、统一连字符。"""
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", str(text)).upper()
    s = re.sub(r"\s+", "", s)
    for a in ("—", "－", "–", "−"):
        s = s.replace(a, "-")
    return s


def split_brand_model(text: str) -> Tuple[str, str]:
    """拆「品牌型号」：行驶证上常见“别克牌SGM7151LAA1”，拆成品牌与型号。"""
    t = (text or "").strip()
    if not t:
        return "", ""
    if "牌" in t:
        brand, model = t.split("牌", 1)
        return brand.strip(), model.strip()
    return "", t


def parse_csv(text: str) -> List[Dict[str, str]]:
    if text is None:
        raise ValueError("文件内容为空")
    text = text.lstrip("\ufeff")
    if not text.strip():
        raise ValueError("文件内容为空，请确认选择的是 CSV 文件")

    sample = text[:4096]
    delimiter = "\t" if sample.count("\t") > sample.count(",") else ","
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    try:
        header = next(reader)
    except StopIteration:
        raise ValueError("文件没有表头")

    mapping: Dict[int, str] = {}
    for idx, name in enumerate(header):
        col = _ALIAS_INDEX.get(_norm_header(name))
        if col and col not in mapping.values():
            mapping[idx] = col
    if "model_code" not in mapping.values():
        raise ValueError("未找到「车辆型号」列，请先下载模板按表头填写")

    rows: List[Dict[str, str]] = []
    for cells in reader:
        if not any((c or "").strip() for c in cells):
            continue
        item = {}
        for idx, col in mapping.items():
            item[col] = (cells[idx].strip() if idx < len(cells) else "")
        if not item.get("model_code"):
            continue
        rows.append(item)
        if len(rows) > MAX_ROWS:
            raise ValueError(f"单次最多导入 {MAX_ROWS} 行，请拆分文件后分批导入")
    if not rows:
        raise ValueError("没有解析到有效数据行（车辆型号为空的行会被跳过）")
    return rows


def template_csv() -> str:
    buf = io.StringIO()
    csv.writer(buf).writerow(TEMPLATE_HEADER)
    return buf.getvalue()


def official_links(model: str, vin: str) -> Dict[str, Any]:
    """返回官方入口集合。

    只给实测可达的地址；旧公告系统域名已失效，单独标注为“已停用”，
    避免前端把它当主入口再次出现白屏。
    """
    keyword = (model or "").strip()
    return {
        "miit": MIIT_URL,
        "miit_home": MIIT_HOME,
        "miit_name": "工信部中国汽车能源消耗量查询",
        "miit_keyword": keyword,
        "miit_legacy": MIIT_LEGACY,
        "miit_legacy_note": "旧公告系统域名已停用，多数网络无法访问",
        "vecc": VECC_URL.format(vin=(vin or "").strip()) if vin else "",
        "vecc_name": "生态环境部机动车环保信息随车清单",
        "vecc_note": "需再输入发动机号后 6 位与图形验证码",
        "online_name": "工信部中国汽车能源消耗量查询",
        "online_url": "https://yhgscx.miit.gov.cn/",
        "inapp": "/announce",
        "inapp_note": "站内查询页，不依赖本机能否打开外网",
    }


# ---------------- 在线公告查询 ----------------
_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_cache_lock = threading.Lock()
CACHE_TTL = 1800  # 30 分钟


def _cache_get(key: str) -> Optional[Dict[str, Any]]:
    with _cache_lock:
        item = _cache.get(key)
        if not item:
            return None
        ts, val = item
        if time.time() - ts > CACHE_TTL:
            _cache.pop(key, None)
            return None
        return val


def _cache_put(key: str, val: Dict[str, Any]) -> None:
    with _cache_lock:
        if len(_cache) > 500:
            oldest = sorted(_cache.items(), key=lambda kv: kv[1][0])[:120]
            for k, _ in oldest:
                _cache.pop(k, None)
        _cache[key] = (time.time(), val)


def _pick(row: Dict[str, Any]) -> Dict[str, Any]:
    """把接口原始字段整理成统一结构。"""
    work = (row.get("workConditionVos") or [{}])[0]
    fuel = row.get("comprehensiveConditions") or work.get("comprehensiveConditions") or ""
    return {
        "vehicle_number": (row.get("vehicleNumber") or "").strip(),
        "usual_name": (row.get("usualName") or "").strip(),
        "enterprise": (row.get("oversrasName") or "").strip(),
        "vehicle_type": (row.get("vehicleType") or "").strip(),
        "displacement": (row.get("displacement") or "").strip(),
        "rated_power": (row.get("ratedPower") or "").strip(),
        "peak_power": (row.get("peakPower") or "").strip(),
        "transmission": (row.get("transmissionType") or "").strip(),
        "fuel_consumption": (str(fuel) or "").strip(),
        "public_time": (row.get("publicTime") or "").strip(),
        "record_no": (row.get("uniqId") or row.get("applyId") or "").strip(),
        "abandon_time": (row.get("abandonTime") or "").strip(),
        "source": "工信部中国汽车能源消耗量查询",
    }


def online_query(keyword: str = "", kind: str = "1", page: int = 1,
                 size: int = 20) -> Dict[str, Any]:
    """在线查询公告。keyword 可为车辆型号、生产企业或通用名称。

    实测接口参数：reportType（1 传统能源 / 2 新能源）、vehicleNumber / usualName /
    oversrasName。同一关键词在三者上表现不同，按「型号 → 通用名 → 企业」顺序尝试，
    命中即返回，兼顾准确性与召回率。
    """
    keyword = (keyword or "").strip()
    if not keyword:
        raise ValueError("请输入车辆型号、品牌或生产企业")

    kind = "2" if str(kind) == "2" else "1"
    page = max(1, int(page or 1))
    size = max(1, min(int(size or 20), 50))
    key = f"{kind}|{keyword.upper()}|{page}|{size}"
    hit = _cache_get(key)
    if hit:
        hit = dict(hit)
        hit["cached"] = True
        return hit

    try:
        import requests
    except ImportError:
        raise OnlineUnavailable("服务器缺少 requests 组件，无法联网查询")

    base = {"reportType": kind, "currentPage": page, "pageSize": size}
    # 行驶证型号常比公告库更细（如 SGM7151LAA1），接口按前缀匹配；
    # 完整型号无结果时逐级缩短，保证「输入行驶证型号也能查到」。
    models = [keyword]
    compact = re.sub(r"[^0-9A-Za-z\u4e00-\u9fa5-]", "", keyword).upper()
    if compact != keyword.upper():
        models.append(compact)
    cut = compact
    while len(cut) > 6:
        cut = cut[:-1]
        if cut not in models:
            models.append(cut)

    attempts = [("vehicleNumber", {"vehicleNumber": m}) for m in models[:6]]
    attempts += [
        ("usualName", {"usualName": keyword}),
        ("oversrasName", {"oversrasName": keyword}),
    ]

    last_err = ""
    best: Optional[Dict[str, Any]] = None
    for field, extra in attempts:
        body = dict(base)
        body.update(extra)
        try:
            resp = requests.post(ONLINE_API, json=body, headers=ONLINE_HEADERS,
                                 timeout=ONLINE_TIMEOUT)
            if resp.status_code != 200:
                last_err = f"接口返回 {resp.status_code}"
                continue
            data = resp.json()
        except Exception as exc:  # 网络、超时、JSON 解析
            last_err = str(exc)[:120]
            continue

        info = data.get("info") or {}
        total = int(info.get("totalSize") or 0)
        rows = [_pick(x) for x in (info.get("list") or [])]
        if total <= 0 or not rows:
            continue
        used = (extra or {}).get("vehicleNumber") or ""
        result = {
            "ok": True,
            "keyword": keyword,
            "matched_keyword": used or keyword,
            "matched_by": field,
            "kind": kind,
            "total": total,
            "page": page,
            "size": size,
            "pages": max(1, (total + size - 1) // size),
            "items": rows,
            "cached": False,
            "source": "工信部中国汽车能源消耗量查询",
        }
        # 型号命中视为最佳结果，直接返回；否则记住并继续尝试更精确字段
        if field == "vehicleNumber":
            _cache_put(key, result)
            return result
        if best is None:
            best = result

    if best:
        _cache_put(key, best)
        return best
    if last_err:
        raise OnlineUnavailable(f"在线公告查询失败：{last_err}")
    raise OnlineUnavailable("在线公告库没有匹配记录，可换型号关键字或在官方系统查询")


def online_detail(record_no: str) -> Dict[str, Any]:
    """按备案号取详情（含能耗标识）。失败时抛出 OnlineUnavailable。"""
    record_no = (record_no or "").strip()
    if not record_no:
        raise ValueError("缺少备案号")
    try:
        import requests
    except ImportError:
        raise OnlineUnavailable("服务器缺少 requests 组件")
    for body in ({"uniqId": record_no}, {"applyId": record_no}):
        try:
            resp = requests.post(ONLINE_DETAIL, json=body, headers=ONLINE_HEADERS,
                                 timeout=ONLINE_TIMEOUT)
            if resp.status_code == 200:
                data = resp.json()
                info = data.get("info")
                if isinstance(info, dict) and info:
                    return {"ok": True, "detail": _pick(info) if "vehicleNumber" in info else info}
        except Exception as exc:
            raise OnlineUnavailable(str(exc)[:120])
    raise OnlineUnavailable("未取到公告详情")


# ---------------- 官方入口可达性探测 ----------------
# 目的：不再让「官方系统」按钮指向一个已经打不开的域名。
# 服务端每 10 分钟探测一次，前端按结果展示；探测失败不代表浏览器不可达，
# 因此探测结果只用于排序与提示，不作为唯一依据。
_PROBE: Dict[str, Any] = {"ts": 0.0, "items": []}
_PROBE_LOCK = threading.Lock()
PROBE_TTL = 600
PROBE_TIMEOUT = 6

PROBE_TARGETS = [
    ("online", "工信部汽车能源消耗量查询", "https://yhgscx.miit.gov.cn/"),
    ("main", "工信部官网", MIIT_HOME),
    ("vecc", "生态环境部环保信息查询", "https://xxgk.vecc.org.cn/"),
]


def _probe_one(url: str) -> Dict[str, Any]:
    """探测一个入口。能拿到 HTTP 响应即视为可达（403 也算，说明网络通）。"""
    try:
        import requests
    except ImportError:
        return {"ok": False, "status": 0, "ms": 0, "note": "服务器缺少 requests 组件"}
    started = time.time()
    try:
        resp = requests.get(url, timeout=PROBE_TIMEOUT, allow_redirects=True,
                            headers={"User-Agent": ONLINE_HEADERS["User-Agent"]})
        ms = int((time.time() - started) * 1000)
        ok = resp.status_code < 500
        note = "" if ok else f"HTTP {resp.status_code}"
        return {"ok": ok, "status": resp.status_code, "ms": ms, "note": note}
    except Exception as exc:
        ms = int((time.time() - started) * 1000)
        name = type(exc).__name__
        return {"ok": False, "status": 0, "ms": ms, "note": f"连接失败（{name}）"}


def probe_endpoints(force: bool = False) -> List[Dict[str, Any]]:
    """返回各官方入口的可达状态，结果缓存 10 分钟。

    三个入口并行探测：任一站点无响应时最多等一个超时周期（6 秒），
    不会串行累加成 18 秒。
    """
    with _PROBE_LOCK:
        if not force and _PROBE["items"] and time.time() - _PROBE["ts"] < PROBE_TTL:
            return _PROBE["items"]

    def run(target):
        key, name, url = target
        info = _probe_one(url)
        info.update({"key": key, "name": name, "url": url})
        return info

    items: List[Dict[str, Any]] = []
    try:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=len(PROBE_TARGETS)) as pool:
            items = list(pool.map(run, PROBE_TARGETS))
    except Exception:
        items = [run(t) for t in PROBE_TARGETS]

    with _PROBE_LOCK:
        _PROBE["ts"] = time.time()
        _PROBE["items"] = items
    return items


def available_entry() -> Dict[str, Any]:
    """挑一个当前最可能打得开的官方入口。

    绝不阻塞业务请求：没有缓存时先用默认入口返回，同时后台线程去探测，
    下次请求就能用上真实结果。
    """
    with _PROBE_LOCK:
        items = _PROBE["items"]
        fresh = bool(items) and time.time() - _PROBE["ts"] < PROBE_TTL
    if fresh:
        for item in items:
            if item.get("ok"):
                return {"name": item["name"], "url": item["url"], "ms": item.get("ms", 0)}
        return {}
    # 后台预热，不等待
    threading.Thread(target=probe_endpoints, kwargs={"force": True}, daemon=True).start()
    return {"name": "工信部中国汽车能源消耗量查询", "url": MIIT_URL, "ms": 0}
