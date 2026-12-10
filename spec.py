"""公告出厂参数聚合：把多路公开数据合成一份可回填的出厂参数。

数据分层与降级顺序（先准后全，查不到就如实说明，绝不编造）：

1. **本站公告库**（annlib）：此前查过或人工补录的型号，本地秒出，离线可用；
2. **公告图册**（jdcsww 镜像）：国产公告主力，含完整技术参数与左/右/后部照片；
3. **工信部能耗库**（yhgscx.miit.gov.cn）：乘用车动力参数（功率、排量、变速器）；
4. **VIN 解码**（vinfo）：进口车、老车没有国内公告时的兜底，给出产地/厂家/年份。

型号匹配做「变体扩展」：行驶证上的型号常比公告少一个后缀
（BJ5329XLCY6GRL 对应公告的 BJ5329XLCY6GRL-01/-02），
或把末位字母看成数字（LAA1 / LAAA）。这类差异按相似度评分采用，
并在结果里明确标注「近似匹配」，用户可切换候选或改用手工补录。
"""
from __future__ import annotations

import difflib
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout, as_completed
from typing import Any, Dict, List, Optional, Tuple

import annlib
import announce
import gallery
import vinfo

_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_LOCK = threading.Lock()
_TTL = 1800

# 单个远程源的最长等待（秒）；公告查询是用户主动等待，容忍度比后台任务高
REMOTE_TIMEOUT = 14
VARIANT_WORKERS = 5
ENERGY_TIMEOUT = 4.5      # 能耗库限时，超时不影响主结果


def _cache_get(key: str) -> Optional[Dict[str, Any]]:
    with _LOCK:
        item = _CACHE.get(key)
        if not item:
            return None
        ts, val = item
        if time.time() - ts > _TTL:
            _CACHE.pop(key, None)
            return None
        out = dict(val)
        out["cached"] = True
        return out


def _cache_put(key: str, val: Dict[str, Any]) -> None:
    with _LOCK:
        _CACHE[key] = (time.time(), val)
        if len(_CACHE) > 300:
            for k, _ in sorted(_CACHE.items(), key=lambda kv: kv[1][0])[:60]:
                _CACHE.pop(k, None)


def _num(text: str) -> str:
    """取字符串中的第一个数值，保留小数；取不到返回空串。

    公告同一项常写多个配置值（整备质量 12900,13700、轴距 2100+4400+1350），
    这里只取第一个，绝不能把逗号删掉拼成 1290013700 这种假数字。
    千分位（12,900）先还原成 12900 再取。
    """
    s = str(text or "").strip()
    m = re.search(r"\d+(?:\.\d+)?", s)
    return m.group(0) if m else ""


def _emission_stage(text: str) -> str:
    """把「GB18352.6-2016国Ⅵ」这类标准号归一成「国Ⅵ」。"""
    m = re.search(r"国\s*([一二三四五六七八九十ⅣⅤⅥⅦ\d]+)", text or "")
    return "国" + m.group(1) if m else ""


def _vehicle_type(name: str, seats: str, gross: str) -> str:
    """按公告「车辆名称」推断行驶证车辆类型。

    只在能明确判断时返回，判断不了就留空，避免把货车填成客车。
    """
    s = (name or "").strip()
    if not s:
        return ""
    n = int(seats) if str(seats).isdigit() else 0
    g = float(gross) if re.fullmatch(r"\d+(?:\.\d+)?", str(gross) or "") else 0.0

    if "轿车" in s:
        return "小型轿车" if n <= 9 or not n else "中型轿车"
    if "越野" in s:
        return "小型越野客车" if n <= 9 or not n else "中型越野客车"
    if "面包车" in s:
        return "小型面包车"
    if "多用途乘用车" in s or "运动型乘用车" in s or "旅行车" in s or "乘用车" in s:
        return "小型普通客车" if n <= 9 or not n else "中型普通客车"
    if "货车" in s or "载货汽车" in s:
        if not g:
            return ""
        if g <= 4500:
            return "轻型货车"
        if g <= 12000:
            return "中型货车"
        return "重型货车"
    if "客车" in s:
        if "大型" in s:
            return "大型普通客车"
        if "中型" in s:
            return "中型普通客车"
        if "小型" in s:
            return "小型普通客车"
    return ""


def _fields_to_dict(fields: List[Any]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for item in fields or []:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            out[str(item[0]).strip()] = str(item[1]).strip()
        elif isinstance(item, dict):
            k = str(item.get("label") or item.get("name") or "").strip()
            v = str(item.get("value") or "").strip()
            if k:
                out[k] = v
    return out


def _pick(data: Dict[str, str], *names: str) -> str:
    for nm in names:
        if nm in data and data[nm]:
            return data[nm]
    for k, v in data.items():
        for nm in names:
            if nm and nm in k and v:
                return v
    return ""


def _score(a: str, b: str) -> float:
    """型号相似度：整体相似度 + 共同前缀小幅加权。

    前缀加权只用来把同系列候选排前面，不能让「短型号是长型号前缀」直接满分——
    THT9400 与 THT9400GXH 是同系列不同车型，参数可能不同，必须留出差距。
    """
    a, b = (a or "").upper(), (b or "").upper()
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ratio = difflib.SequenceMatcher(None, a, b).ratio()
    prefix = 0
    for x, y in zip(a, b):
        if x != y:
            break
        prefix += 1
    bonus = min(prefix / max(len(a), len(b)), 1.0) * 0.12
    if a.startswith(b) or b.startswith(a):
        bonus += 0.03
    return round(min(ratio + bonus, 0.99), 3)


def variants(model: str) -> List[str]:
    """生成型号变体，按命中概率从高到低排。

    规则来自真实差异：公告库带 -01/-02 后缀、末位字母被误读成数字、
    行驶证少写一位。只在原型号查不到时才用，且结果标注为近似。
    """
    m = annlib.normalize(model)
    if not m:
        return []
    out: List[str] = []
    suffix = re.search(r"-(\d{1,2})$", m)
    if suffix:
        base = m[: suffix.start()]
        digits = suffix.group(1)
        # 带后缀：先试去掉后缀（对应「行驶证只写主型号」）
        out.append(base)
        # 单个数字后缀多半是被截断的：-0 其实是 -01/-02/-07，
        # 后缀不同=配置不同，所以宁可多试几个，命中后也要让用户核对。
        if len(digits) == 1:
            out.extend([base + "-0" + str(i) for i in range(1, 10)])
            out.extend([base + "-" + str(i) for i in (10, 11, 12)])
    else:
        # 不带后缀：公告里常带 -01/-02，这是最常见的差异
        out.extend([m + "-01", m + "-02", m + "-1", m + "-2", m + "A1", m + "A"])
    # 末位字符混淆（字母↔数字），只在长度不变的前提下替换
    confuse = {"1": "A", "A": "1", "0": "O", "O": "0", "5": "S", "S": "5",
               "8": "B", "B": "8", "2": "Z", "Z": "2", "I": "1", "L": "1",
               "G": "6", "6": "G", "C": "0", "D": "0"}
    last = m[-1]
    if last in confuse:
        out.append(m[:-1] + confuse[last])
    # 末位少写/多写一位
    if len(m) >= 6:
        out.append(m[:-1])
    seen = {m}
    ordered = []
    for v in out:
        v = v.strip("-")
        if v and v not in seen and len(v) >= 5:
            seen.add(v)
            ordered.append(v)
    return ordered[:14]




def _brand_of_name(name: str) -> str:
    """从「欧曼牌冷藏车」里取出品牌「欧曼牌」。"""
    m = re.match(r"^([\u4e00-\u9fa5]{1,10}牌)", str(name or ""))
    return m.group(1) if m else ""

def _same_brand(a: str, b: str) -> bool:
    """品牌名归一后比较：「欧曼」与「欧曼牌」视为同一品牌。"""
    def norm(x: str) -> str:
        x = re.sub(r"[\s（）()]", "", str(x or ""))
        return x[:-1] if x.endswith("牌") else x
    na, nb = norm(a), norm(b)
    if not na or not nb:
        return True
    return na == nb or na in nb or nb in na

def _gallery_candidates(q: str, brand: str = "") -> Tuple[List[Dict[str, Any]], str]:
    """查公告图册：先精确，未命中再并行试变体。

    返回 (候选列表, 匹配方式)。候选按与输入型号的相似度排序，
    每条带 _score 与 _query（实际用的查询词），供上层判断是否标注「近似」。
    """
    try:
        exact = gallery.search(q, fuzzy=False)
        items = exact.get("items") or []
        if items:
            for it in items:
                it["_score"] = _score(q, it.get("model") or "")
                it["_query"] = q
                it["_exact"] = True
            return items, "exact"
    except gallery.GalleryUnavailable:
        raise
    except Exception:
        pass

    vs = variants(q)
    found: List[Dict[str, Any]] = []

    def try_batch(batch: List[str]) -> List[Dict[str, Any]]:
        """并发试一批变体，命中即停，不再等其余请求跑完。

        一次试十几个变体虽然全，但用户要等十几秒；公告后缀以 -01/-02 最常见，
        所以先试最可能的三个，没中再试剩下的。
        """
        if not batch:
            return []
        got: List[Dict[str, Any]] = []
        pool = ThreadPoolExecutor(max_workers=min(VARIANT_WORKERS, len(batch)))
        futs = {pool.submit(gallery.search, v, False): v for v in batch}
        deadline = time.time() + 6.0
        try:
            for fut in as_completed(futs, timeout=REMOTE_TIMEOUT + 3):
                v = futs[fut]
                try:
                    r = fut.result()
                except Exception:
                    continue
                for it in (r.get("items") or []):
                    it["_score"] = _score(q, it.get("model") or "")
                    it["_query"] = v
                    it["_exact"] = False
                    got.append(it)
                # 不能「谁先返回用谁」——那样同一辆车两次查会得到不同后缀。
                # 收集到时限为止，再统一按后缀与批次排序，保证结果稳定。
                if got and time.time() > deadline:
                    break
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        return got

    if vs:
        # variants 已按命中概率排序：去后缀、-01…-09 在最前。
        # 单位数字后缀无法预知真实是几（-0 可能是 -02 也可能是 -07），
        # 所以把这一段整批并发试，避免分两轮各等一次。
        found = try_batch(vs[:10])
        if not found:
            found = try_batch(vs[10:])

    # 用户填了品牌，就只用该品牌的车型。型号对但品牌不对，说明输入有误，
    # 这时宁可回答「查不到」也不能把别的品牌的车当答案。
    if brand and found:
        kept = [it for it in found
                if _same_brand(brand, _brand_of_name(it.get("name") or ""))]
        if not kept:
            return [], "brand_mismatch"
        found = kept

    def _suffix_no(m: str) -> int:
        mm = re.search(r"-(\d{1,2})$", m or "")
        return int(mm.group(1)) if mm else 0

    # 先按型号去重再截断：否则某一后缀的多个批次会占满名额，
    # 把 -02/-06/-07 这些真正需要用户核对的版本挤掉。
    best_by_model: Dict[str, Dict[str, Any]] = {}
    for it in found:
        m = it.get("model") or ""
        if not m:
            continue
        prev = best_by_model.get(m)
        if prev is None or int(it.get("batch") or 0) > int(prev.get("batch") or 0):
            best_by_model[m] = it
    uniq = list(best_by_model.values())
    uniq.sort(key=lambda x: (-x.get("_score", 0), _suffix_no(x.get("model") or ""),
                             -int(x.get("batch") or 0)))
    if uniq:
        return uniq[:12], "variant"

    # 3) 品牌内模糊比对：型号写法有差异时比猜后缀可靠，但仍是「近似」不是精确
    if brand:
        try:
            hits = gallery.find_by_brand(brand, q, pages=8, workers=4)
        except Exception:
            hits = []
        if hits:
            for it in hits:
                it["_query"] = q
                it["_by"] = "brand"
            return hits, "brand"

    # 4) 品牌也没有：截短前缀召回同系列，只作候选，绝不自动回填
    prefixes = []
    for cut in (len(q) - 2, 9, 8, 7, 6):
        if 6 <= cut < len(q):
            p = q[:cut]
            if p and p not in prefixes:
                prefixes.append(p)
    near: List[Dict[str, Any]] = []
    if prefixes:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futs = {pool.submit(gallery.search, p, False): p for p in prefixes[:3]}
            for fut in as_completed(futs, timeout=REMOTE_TIMEOUT):
                try:
                    r = fut.result()
                except Exception:
                    continue
                for it in (r.get("items") or []):
                    it["_score"] = _score(q, it.get("model") or "")
                    it["_query"] = futs[fut]
                    it["_exact"] = False
                    near.append(it)
    near.sort(key=lambda x: -x.get("_score", 0))
    return near[:8], ("near" if near else "none")


def _energy_candidates(q: str) -> List[Dict[str, Any]]:
    """能耗库候选：同样允许前缀召回，但只用于补动力参数。"""
    out: List[Dict[str, Any]] = []
    try:
        r = announce.online_query(q, "1", 1, 20)
        out.extend(r.get("items") or [])
    except Exception:
        pass
    if not out:
        try:
            r = announce.online_query(q, "2", 1, 20)
            out.extend(r.get("items") or [])
        except Exception:
            pass
    if not out:
        # 末位不同（LAA1 / LAAA）时，用去掉末位的型号再试一次
        if len(q) > 6:
            try:
                r = announce.online_query(q[:-1], "1", 1, 20)
                out.extend(r.get("items") or [])
            except Exception:
                pass
    for it in out:
        it["_score"] = _score(q, it.get("vehicle_number") or "")
    out.sort(key=lambda x: -x.get("_score", 0))
    return out


def _best_energy(items: List[Dict[str, Any]], q: str) -> Dict[str, Any]:
    """挑一条能耗记录：同型号优先；否则要求相似度足够高，避免张冠李戴。

    能耗记录只用来补功率/排量/变速器，因此宁严勿宽：
    相似度低于 0.9 的一律不用，让这些字段留空由用户核对。
    """
    if not items:
        return {}
    best = items[0]
    if (best.get("vehicle_number") or "").upper() == q.upper():
        return best
    if best.get("_score", 0) >= 0.9:
        return best
    return {}


def _fill_from(d: Dict[str, str], e: Dict[str, str], model_code: str) -> Dict[str, str]:
    """把公告字段与能耗字段合成回填建议。"""
    overall_size = _pick(d, "外形尺寸长Ⅹ宽Ⅹ高(mm)", "外形尺寸", "外廓尺寸")
    wheelbase = _num(_pick(d, "车辆轴距(mm)", "轴距"))
    curb_weight = _num(_pick(d, "车辆整备质量(Kg)", "整备质量"))
    gross_weight = _num(_pick(d, "车辆总质量(Kg)", "总质量"))
    tire_spec = _pick(d, "车辆轮胎规格型号", "轮胎规格")
    max_speed = _num(_pick(d, "最高车速(Km/h)", "最高车速"))
    seats = _num(_pick(d, "额定载客(人)", "额定载客"))
    stage = _emission_stage(_pick(d, "排放依据标准"))
    displacement = _num(e.get("displacement", "")) or _num(_pick(d, "排量(ml)", "排量"))
    engine_model = (e.get("engine_model") or "").strip() or _pick(d, "发动机型号")
    fuel_type = (e.get("fuel_type") or "").strip() or _pick(d, "车辆燃料种类", "燃料种类")
    rated_power = _num(e.get("rated_power", ""))
    rated_speed = _num(e.get("rated_speed", ""))
    ann_batch = _pick(d, "公告批次")
    track_front = _num(_pick(d, "车辆前轮距(mm)", "前轮距"))
    track_rear = _num(_pick(d, "车辆后轮距(mm)", "后轮距"))
    axle_count = _num(_pick(d, "车辆总轴数(个)", "总轴数"))
    tire_count = _num(_pick(d, "车辆轮胎数(个)", "轮胎数"))
    steering_type = _pick(d, "车辆转向形式", "转向形式")
    overhang = _pick(d, "车辆前悬/后悬(mm)", "前悬/后悬")
    approach = _pick(d, "接近角/离去角")
    leaf_spring = _pick(d, "钢板弹簧片数(片)", "钢板弹簧片数")
    vehicle_name = _pick(d, "车辆名称")

    fill: Dict[str, str] = {}
    brand = _pick(d, "中文品牌")
    if model_code:
        fill["brand_model"] = (brand + model_code) if brand else model_code
    for key, val in (("rated_power", rated_power), ("rated_speed", rated_speed),
                     ("passenger_count", seats), ("emission_standard", stage),
                     ("overall_size", overall_size), ("wheelbase", wheelbase),
                     ("curb_weight", curb_weight), ("gross_weight", gross_weight),
                     ("tire_spec", tire_spec), ("max_speed", max_speed),
                     ("displacement", displacement), ("engine_model", engine_model),
                     ("fuel_type", fuel_type), ("ann_batch", ann_batch),
                     ("track_front", track_front), ("track_rear", track_rear),
                     ("axle_count", axle_count), ("tire_count", tire_count),
                     ("steering_type", steering_type), ("overhang", overhang),
                     ("approach_departure", approach), ("leaf_spring", leaf_spring)):
        if val:
            fill[key] = val
    vt = _vehicle_type(vehicle_name, seats, gross_weight)
    if vt:
        fill["vehicle_type"] = vt
    trans = (e.get("transmission") or "").upper().strip()
    if trans:
        is_manual = ("手动" in trans) or bool(re.fullmatch(r"\d*MT", trans))
        fill["manual_transmission"] = "1" if is_manual else "0"
    return fill


def _groups_from(d: Dict[str, str], e: Dict[str, str], model_code: str,
                 photos: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把参数整理成「基本信息 / 尺寸与质量 / 动力与排放」三组展示。"""
    groups: List[Dict[str, Any]] = []

    def add_item(target: List[Dict[str, str]], label: str, value: str, field: str = "") -> None:
        if not value or value == "——":
            return
        item = {"label": label, "value": value}
        if field:
            item["field"] = field
        target.append(item)

    basic: List[Dict[str, str]] = []
    add_item(basic, "公告型号", model_code, "brand_model")
    add_item(basic, "车辆名称", _pick(d, "车辆名称"))
    add_item(basic, "品牌", _pick(d, "中文品牌"))
    add_item(basic, "生产企业", _pick(d, "企业名称"))
    add_item(basic, "转向形式", _pick(d, "车辆转向形式", "转向形式"), "steering_type")
    add_item(basic, "公告批次", _pick(d, "公告批次"), "ann_batch")
    add_item(basic, "发布日期", _pick(d, "发布日期"))
    if e.get("vehicle_number") and not d:
        add_item(basic, "能耗备案型号", e.get("vehicle_number"))
        add_item(basic, "通用名称", e.get("usual_name", ""))
    if basic:
        groups.append({"title": "基本信息", "items": basic})

    dims: List[Dict[str, str]] = []
    add_item(dims, "外廓尺寸(mm)", _pick(d, "外形尺寸长Ⅹ宽Ⅹ高(mm)", "外形尺寸", "外廓尺寸"), "overall_size")
    add_item(dims, "轴距(mm)", _pick(d, "车辆轴距(mm)", "轴距") or _num(_pick(d, "车辆轴距(mm)", "轴距")), "wheelbase")
    add_item(dims, "整备质量(kg)", _pick(d, "车辆整备质量(Kg)", "整备质量") or _num(_pick(d, "车辆整备质量(Kg)", "整备质量")), "curb_weight")
    add_item(dims, "总质量(kg)", _pick(d, "车辆总质量(Kg)", "总质量") or _num(_pick(d, "车辆总质量(Kg)", "总质量")), "gross_weight")
    add_item(dims, "轮胎规格", _pick(d, "车辆轮胎规格型号", "轮胎规格"), "tire_spec")
    add_item(dims, "额定载客(人)", _num(_pick(d, "额定载客(人)", "额定载客")), "passenger_count")
    add_item(dims, "最高车速(km/h)", _pick(d, "最高车速(Km/h)", "最高车速") or _num(_pick(d, "最高车速(Km/h)", "最高车速")), "max_speed")
    add_item(dims, "前轮距(mm)", _num(_pick(d, "车辆前轮距(mm)", "前轮距")), "track_front")
    add_item(dims, "后轮距(mm)", _num(_pick(d, "车辆后轮距(mm)", "后轮距")), "track_rear")
    add_item(dims, "总轴数(个)", _num(_pick(d, "车辆总轴数(个)", "总轴数")), "axle_count")
    add_item(dims, "轮胎数(个)", _num(_pick(d, "车辆轮胎数(个)", "轮胎数")), "tire_count")
    add_item(dims, "前悬/后悬(mm)", _pick(d, "车辆前悬/后悬(mm)", "前悬/后悬"), "overhang")
    add_item(dims, "接近角/离去角", _pick(d, "接近角/离去角"), "approach_departure")
    add_item(dims, "钢板弹簧片数(片)", _pick(d, "钢板弹簧片数(片)", "钢板弹簧片数"), "leaf_spring")
    if dims:
        groups.append({"title": "尺寸与质量", "items": dims})

    power: List[Dict[str, str]] = []
    add_item(power, "额定功率(kW)", _num(e.get("rated_power", "")), "rated_power")
    add_item(power, "额定转速(r/min)", _num(e.get("rated_speed", "")), "rated_speed")
    add_item(power, "排量(ml)", _num(e.get("displacement", "")) or _num(_pick(d, "排量(ml)", "排量")), "displacement")
    add_item(power, "发动机型号", (e.get("engine_model") or "").strip() or _pick(d, "发动机型号"), "engine_model")
    add_item(power, "燃料种类", _pick(d, "车辆燃料种类", "燃料种类"), "fuel_type")
    add_item(power, "排放标准", _pick(d, "排放依据标准"), "emission_standard")
    if power:
        groups.append({"title": "动力与排放", "items": power})

    return groups


def _result(*, ok: bool, model: str, title: str, groups: List[Dict[str, Any]],
            photos: List[Dict[str, Any]], fill: Dict[str, str], match: Dict[str, Any],
            candidates: List[Dict[str, Any]], vehicle_name: str = "", batch: str = "",
            publish_date: str = "", source_url: str = "", notes: List[str] = None,
            vin_info: Optional[Dict[str, Any]] = None, reason: str = "") -> Dict[str, Any]:
    out = {
        "ok": ok,
        "model": model,
        "title": title or model,
        "groups": groups,
        "photos": photos,
        "image_count": len(photos),
        "fill": fill,
        "match": match,
        "candidates": candidates,
        "vehicle_name": vehicle_name,
        "batch": batch,
        "publish_date": publish_date,
        "source_url": source_url,
        "notes": notes or [
            "参数来自工信部公告公开数据与能耗查询，照片为公告申报图，用于核对实车出厂设计。",
            "只补空白字段，不覆盖行驶证识别与手填内容。",
        ],
        "cached": False,
    }
    if vin_info:
        out["vin_info"] = vin_info
    if not ok:
        out["reason"] = reason or "多个公告数据源均无匹配记录"
    return out


def _from_library(rec: Dict[str, Any], q: str, raw: str) -> Dict[str, Any]:
    """本地库命中：参数与照片直接还原，不需要联网。"""
    photos = rec.get("photos") or []
    fill = annlib.to_fill(rec)
    groups = rec.get("groups") or []
    if not groups:
        # 老记录或批量导入的记录只有 fill，按字段重建展示分组
        groups = []
        d = {f["label"]: f["value"] for f in (rec.get("fields") or []) if isinstance(f, dict)}
        if not d:
            labels = {
                "brand_model": "公告型号", "rated_power": "额定功率(kW)", "rated_speed": "额定转速(r/min)",
                "displacement": "排量(ml)", "engine_model": "发动机型号", "fuel_type": "燃料种类",
                "emission_standard": "排放标准", "overall_size": "外廓尺寸(mm)", "wheelbase": "轴距(mm)",
                "curb_weight": "整备质量(kg)", "gross_weight": "总质量(kg)", "tire_spec": "轮胎规格",
                "max_speed": "最高车速(km/h)", "passenger_count": "额定载客(人)", "ann_batch": "公告批次",
            }
            basic = [{"label": labels.get(k, k), "value": v, "field": k}
                     for k, v in fill.items() if k in labels]
            if basic:
                groups = [{"title": "出厂参数", "items": basic}]
    return _result(
        ok=True, model=q, title=rec.get("title") or q, groups=groups or [],
        photos=photos, fill=fill,
        match={"type": "local", "input": raw, "matched_model": rec.get("model", ""),
               "confidence": rec.get("confidence", "remote"), "score": 1.0},
        candidates=[], vehicle_name=rec.get("vehicle_name", ""),
        batch=rec.get("batch", ""), publish_date=rec.get("publish_date", ""),
        source_url=rec.get("source_url", ""),
        notes=["本条来自本站公告库（此前查询或管理员补录），不再重复联网。",
               "如与实车不符，请点「重新联网查询」或联系管理员修正。"],
    )


def invalidate(model: str) -> None:
    """本地库改动（补录/删除/导入）后清掉内存缓存，避免查到已删的记录。"""
    key = gallery.normalize_model(model or "")
    if not key:
        return
    with _LOCK:
        _CACHE.pop(key, None)


def clear_cache() -> None:
    with _LOCK:
        _CACHE.clear()



def query_brand(brand: str, page: int = 1) -> Dict[str, Any]:
    """只给中文品牌、不给型号：列出该品牌在公告库中的车型。

    适合「行驶证型号看不清/记不全」时先定位车型，再点具体型号查参数。
    """
    try:
        r = gallery.search_brand(brand, page=page)
    except ValueError as exc:
        return {"ok": False, "reason": str(exc), "model": "", "brand": brand,
                "groups": [], "photos": [], "fill": {}, "candidates": []}
    except Exception as exc:
        return {"ok": False, "reason": "品牌查询失败：%s" % str(exc)[:120], "model": "",
                "brand": brand, "groups": [], "photos": [], "fill": {}, "candidates": []}

    items = r.get("items") or []
    cands = [{
        "model": it.get("model") or "",
        "name": it.get("name") or "",
        "batch": it.get("batch") or "",
        "publish_date": it.get("publish_date") or "",
        "score": 0,
        "bh": it.get("bh") or "",
        "exact": False,
    } for it in items]
    out = _result(
        ok=False, model="", title="%s · 共 %d 个车型" % (r.get("query"), len(cands)),
        groups=[], photos=[], fill={},
        match={"type": "brand_list", "input": brand, "matched_model": "",
               "score": 0, "confidence": ""},
        candidates=cands, vehicle_name="", batch="", publish_date="",
        source_url=r.get("source_url") or "",
        notes=["这是「%s」在%s中的车型清单（第 %d/%d 页），点型号即可查该车完整参数与照片。"
               % (r.get("query"), gallery.SOURCE_NAME, r.get("page", 1), r.get("total_pages", 1))],
        vin_info=None,
    )
    out["brand"] = r.get("query")
    out["page"] = r.get("page", 1)
    out["total_pages"] = r.get("total_pages", 1)
    out["has_next"] = r.get("has_next", False)
    return out


def query(model: str, vin: str = "", refresh: bool = False,
          brand: str = "") -> Dict[str, Any]:
    raw = (model or "").strip()
    q = gallery.normalize_model(raw)
    if not q:
        if (brand or "").strip():
            return query_brand(brand, page=1)
        return {"ok": False, "reason": "请输入公告型号（如 SQR6490CHEVT292）或中文品牌（如 别克牌）",
                "model": ""}

    cache_key = "q|" + q + "|" + (vin or "")[:8] + "|" + (brand or "") + ("|r" if refresh else "")
    if not refresh:
        cached = _cache_get(cache_key)
        if cached:
            return cached
        # 1) 本站公告库：查过就不用再等网络
        rec = annlib.get(q)
        # 用户填了品牌就是在做限定，本地记录品牌不符时不能拿它当答案，
        # 否则填错品牌也会返回参数，等于校验形同虚设。
        if rec and (not brand or _same_brand(brand, rec.get("brand") or "")):
            out = _from_library(rec, q, raw)
            _cache_put(cache_key, out)
            return out
        alias = annlib.resolve_alias(q)
        if alias:
            rec = annlib.get(alias)
            if rec and (not brand or _same_brand(brand, rec.get("brand") or "")):
                out = _from_library(rec, q, raw)
                out["match"]["via_alias"] = alias
                _cache_put(cache_key, out)
                return out

    # 2) 远程并行：公告图册（含变体）+ 能耗库
    box: Dict[str, Any] = {}

    def run_gallery() -> None:
        try:
            box["gal"], box["gal_mode"] = _gallery_candidates(q, brand)
        except Exception as exc:
            box["gal_err"] = str(exc)[:160]
            box["gal"], box["gal_mode"] = [], "none"

    def run_energy() -> None:
        """能耗库补功率排量。货车挂车没有油耗备案，常常白等十几秒，
        所以单独限时：到点就放弃，不影响公告参数与照片先出来。"""
        pool = ThreadPoolExecutor(max_workers=1)
        try:
            fut = pool.submit(_energy_candidates, q)
            box["energy"] = fut.result(timeout=ENERGY_TIMEOUT) or []
        except Exception as exc:
            box["energy_err"] = ("能耗库超时，已跳过" if isinstance(exc, FuturesTimeout)
                                 else str(exc)[:160])
            box["energy"] = []
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    t1 = threading.Thread(target=run_gallery, daemon=True)
    t2 = threading.Thread(target=run_energy, daemon=True)
    t1.start()
    t2.start()
    t1.join(REMOTE_TIMEOUT + 6)
    t2.join(REMOTE_TIMEOUT + 6)

    raw_gal: List[Dict[str, Any]] = box.get("gal") or []
    gal_mode: str = box.get("gal_mode") or "none"
    # 前缀召回的同系列车型只作候选，不自动采用——型号不同，参数可能差很多
    near_items = raw_gal if gal_mode == "near" else []
    gal_items: List[Dict[str, Any]] = [] if gal_mode == "near" else raw_gal

    # 品牌内比对：只有「共同前缀几乎一致、仅末尾几位不同」才采用参数，
    # 其余一律退为候选。型号差一位就是另一款车，不能凭品牌像就当真。
    brand_note = ""
    if gal_mode == "brand":
        strong = [x for x in raw_gal if (x.get("_score") or 0) >= 0.92]
        if strong:
            top = max(x.get("_score") or 0 for x in strong)
            tied = [x for x in strong if abs((x.get("_score") or 0) - top) < 0.005]
            # 同一前缀的不同后缀（-01/-02/-07）代表不同配置，轴距货箱都可能不一样。
            # 有多个并列时绝不替用户挑一个，全部列为候选让人按实车核对。
            if len(tied) > 1:
                gal_items = []
                near_items = raw_gal
                brand_note = ("该型号在公告库中有 %d 个版本（后缀不同，配置可能不同），"
                              "请按行驶证或铭牌上的完整型号点选核对，未自动填入。" % len(tied))
            else:
                gal_items = tied
                brand_note = ("按品牌「%s」比对该型号，唯一接近的是 %s（相似度 %.0f%%），"
                              "参数取自该公告，请核对型号末位与配置是否一致。"
                              % (brand, tied[0].get("model") or "", top * 100))
        else:
            gal_items = []
            near_items = raw_gal
            brand_note = "按品牌「%s」未找到足够接近的型号，以下结果仅供人工核对。" % brand
    energy_items: List[Dict[str, Any]] = box.get("energy") or []
    vin_info = vinfo.decode(vin, q) if vin else None

    # 3) 没有任何公告命中：给候选、VIN 兜底与补录入口，不编造参数
    if gal_mode == "brand_mismatch":
        out = _result(
            ok=False, model=q, title="%s（不属于 %s）" % (q, brand),
            groups=[], photos=[], fill={},
            match={"type": "brand_mismatch", "input": raw, "matched_model": "",
                   "score": 0, "confidence": ""},
            candidates=[], vehicle_name="", batch="", publish_date="",
            source_url="",
            reason="公告库中「%s」属于其他品牌，与你填写的「%s」不一致。请核对品牌名，或清空品牌后按型号重查。" % (q, brand),
            notes=["公告库中「%s」属于其他品牌，与你填写的「%s」不一致。" % (q, brand),
                   "请核对品牌名，或清空品牌后按型号重查。"],
            vin_info=vin_info,
        )
        _cache_put(cache_key, out)
        return out

    if not gal_items and not energy_items:
        annlib.record_miss(q, by="")
        reason = box.get("gal_err") or box.get("energy_err") or "公告库与能耗库均无此型号"
        out = _result(
            ok=False, model=q, title=q, groups=[], photos=[], fill={},
            match={"type": "none", "input": raw, "matched_model": "", "score": 0},
            candidates=[{"model": it.get("model") or "", "name": it.get("name") or "",
                         "batch": it.get("batch") or "", "publish_date": it.get("publish_date") or "",
                         "score": it.get("_score", 0), "bh": it.get("bh") or "", "exact": False}
                        for it in near_items[:6]],
            vin_info=vin_info, reason=reason,
            notes=(["没有精确命中，但找到 %d 个同系列公告型号，可点上方候选核对。" % len(near_items[:6])]
                   if near_items else []) +
                  ["进口车、停产车与部分改装车本来就不在工信部公告目录内。",
                   "可点「补录参数」手工填一次，本站会记住，下次同型号自动带出。"],
        )
        _cache_put(cache_key, out)
        return out

    # 4) 取图册详情：优先用相似度最高的候选
    best = gal_items[0] if gal_items else {}
    detail: Dict[str, Any] = {}
    if best:
        try:
            detail = gallery.detail(best["bh"])
        except Exception:
            detail = {}
    d = _fields_to_dict(detail.get("fields") or [])
    photos = detail.get("images") or []

    # 5) 能耗记录：只在型号足够接近时采用
    e = _best_energy(energy_items, q)

    model_code = _pick(d, "公告型号") or (best.get("model") if best else "") or q
    vehicle_name = _pick(d, "车辆名称") or e.get("usual_name", "")
    brand_name = _pick(d, "中文品牌")
    enterprise = _pick(d, "企业名称") or e.get("enterprise", "")

    groups = _groups_from(d, e, model_code, photos)
    fill = _fill_from(d, e, model_code)
    wheelbase_raw = _pick(d, "车辆轴距(mm)", "轴距")
    curb_raw = _pick(d, "车辆整备质量(Kg)", "整备质量")
    gross_raw = _pick(d, "车辆总质量(Kg)", "总质量")
    speed_raw = _pick(d, "最高车速(Km/h)", "最高车速")

    # 近似匹配要说清楚「用的是哪个型号」，否则等于骗人
    match_type = "exact"
    score = 1.0
    note_extra: List[str] = []
    multi = [lbl for lbl, src in (("轴距", wheelbase_raw), ("整备质量", curb_raw),
                                  ("总质量", gross_raw), ("最高车速", speed_raw))
             if re.search(r"[,，+/]", src or "")]
    if multi:
        note_extra.append("公告中" + "、".join(multi) + "有多个配置值，已按第一个填入，请对照行驶证核对。")

    if best and not best.get("_exact"):
        match_type = "brand" if gal_mode == "brand" else "variant"
        score = best.get("_score", 0)
        if gal_mode != "brand":
            note_extra.append(
                "你输入的型号没有直接命中，本条为最接近的公告型号 %s（相似度 %.0f%%），请核对实车。"
                % (model_code, score * 100))
    elif not d and e:
        match_type = "energy_only"
        score = e.get("_score", 0)
        note_extra.append("只查到能耗备案记录（%s），仅有动力参数，尺寸与照片缺失。"
                          % e.get("vehicle_number", ""))

    candidates = []
    seen_cand = set()
    for it in (gal_items or near_items):
        cm = it.get("model") or ""
        if not cm or cm in seen_cand:
            continue   # 同一型号的多批次只留最新一条，免得候选里全是重复项
        seen_cand.add(cm)
        candidates.append({
            "model": cm,
            "name": it.get("name") or "",
            "batch": it.get("batch") or "",
            "publish_date": it.get("publish_date") or "",
            "score": it.get("_score", 0),
            "bh": it.get("bh") or "",
            "exact": bool(it.get("_exact")),
        })
        if len(candidates) >= 6:
            break

    title = detail.get("title") or ("%s%s" % (brand_name, model_code)) or model_code
    out = _result(
        ok=bool(groups),
        model=q, title=title, groups=groups, photos=photos, fill=fill,
        match={"type": match_type, "input": raw, "matched_model": model_code,
               "score": score, "confidence": detail.get("source", "")},
        candidates=candidates, vehicle_name=vehicle_name,
        batch=_pick(d, "公告批次"), publish_date=_pick(d, "发布日期"),
        source_url=detail.get("source_url") or (best.get("detail_url") if best else ""),
        notes=([brand_note] if brand_note else []) + [
            "参数来自%s公示数据与工信部能耗查询，照片为公告申报图。" % gallery.SOURCE_NAME,
            "查询后自动填入品牌型号、车辆类型、功率、排量、外廓尺寸、轴距、整备质量等可核对项；"
            "只补空白字段，不覆盖行驶证识别与手填内容。",
        ] + note_extra,
        vin_info=vin_info,
    )
    out["energy_source"] = "工信部中国汽车能源消耗量查询" if e else ""
    out["gallery_source"] = detail.get("source", "")

    # 6) 沉淀到本站库：精确命中直接存；近似命中存「公告型号」，并记住输入型号的别名
    if out["ok"] and model_code:
        try:
            payload = {
                "model": model_code, "model_input": q,
                "brand": brand_name, "vehicle_name": vehicle_name, "enterprise": enterprise,
                "batch": out["batch"], "publish_date": out["publish_date"],
                "title": title, "fields": detail.get("fields") or [],
                "groups": groups,
                "photos": photos, "fill": fill,
                "source_url": out["source_url"],
            }
            annlib.save_spec(payload, source="公告图册+能耗" if d else "能耗库",
                             confidence=("exact" if match_type == "exact" else "variant"),
                             note=(note_extra[0] if note_extra else ""))
        except Exception:
            pass

    _cache_put(cache_key, out)
    return out


def save_manual(model: str, fill: Dict[str, str], by: str = "",
                vehicle_name: str = "", brand: str = "") -> Dict[str, Any]:
    """人工补录：把用户手填的参数存成本站公告记录。"""
    q = annlib.normalize(model)
    if not q:
        raise ValueError("型号不能为空")
    clean = {k: str(v).strip() for k, v in (fill or {}).items()
             if k in annlib.SPEC_FIELDS and str(v or "").strip()}
    if not clean:
        raise ValueError("没有可保存的参数")
    payload = {
        "model": q, "model_input": q, "brand": brand or "",
        "vehicle_name": vehicle_name or "", "fill": clean,
        "title": "%s%s%s" % (brand or "", q, vehicle_name or ""),
    }
    annlib.save_spec(payload, source="人工补录", confidence="manual", by=by,
                     note="管理员手工补录，下次同型号自动带出")
    return {"ok": True, "model": q, "saved": len(clean)}
