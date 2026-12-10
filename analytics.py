"""数据统计分析：KPI、趋势、分布、数据质量与自动洞察。

本模块不依赖第三方库，纯 Python 计算，方便在任意部署环境运行。
所有函数都接收已按权限过滤的车辆列表，避免越权统计。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

CN_TZ = timezone(timedelta(hours=8))

# 导出与表头统一使用的字段顺序
EXPORT_COLUMNS: List[Tuple[str, str]] = [
    ("plate_number", "号牌号码"),
    ("vehicle_type", "车辆类型"),
    ("owner", "所有人"),
    ("brand_model", "品牌型号"),
    ("vin", "车辆识别代号"),
    ("engine_number", "发动机号码"),
    ("displacement", "排量(ml)"),
    ("engine_model", "发动机型号"),
    ("fuel_type", "燃料种类"),
    ("overall_size", "外廓尺寸(mm)"),
    ("wheelbase", "轴距(mm)"),
    ("curb_weight", "整备质量(kg)"),
    ("gross_weight", "总质量(kg)"),
    ("tire_spec", "轮胎规格"),
    ("max_speed", "最高车速(km/h)"),
    ("ann_batch", "公告批次"),
    ("track_front", "前轮距(mm)"),
    ("track_rear", "后轮距(mm)"),
    ("axle_count", "总轴数"),
    ("tire_count", "轮胎数"),
    ("steering_type", "转向形式"),
    ("overhang", "前悬/后悬(mm)"),
    ("approach_departure", "接近角/离去角"),
    ("leaf_spring", "钢板弹簧片数"),
    ("rated_power", "额定功率(kW)"),
    ("rated_speed", "额定转速(r/min)"),
    ("mileage_km", "行驶里程(km)"),
    ("manufacture_date", "出厂日期"),
    ("registration_date", "注册日期"),
    ("passenger_count", "乘员人数"),
    ("emission_standard", "排放标准"),
    ("use_nature", "使用性质"),
    ("drive_type", "驱动形式"),
    ("parking_type", "驻车形式"),
    ("front_independent_suspension", "前悬架独立"),
    ("rear_independent_suspension", "后悬架独立"),
    ("manual_transmission", "手动挡"),
    ("air_suspension", "空气悬架"),
    ("air_suspension_axles", "空悬轴位"),
    ("has_tail_lift", "加装尾板"),
    ("tail_lift_mass_kg", "尾板质量(kg)"),
    ("introducer", "介绍人"),
    ("phone", "电话"),
    ("recorder", "录入人"),
    ("created_at", "填表时间"),
    ("updated_at", "最后修改"),
]

BOOL_FIELDS = {
    "front_independent_suspension",
    "rear_independent_suspension",
    "manual_transmission",
    "air_suspension",
    "has_tail_lift",
}

# 判定"数据质量"的关键字段及权重
KEY_FIELDS = [
    ("plate_number", "号牌号码", 18),
    ("vehicle_type", "车辆类型", 14),
    ("vin", "VIN", 18),
    ("brand_model", "品牌型号", 10),
    ("owner", "所有人", 8),
    ("rated_power", "额定功率", 10),
    ("mileage_km", "行驶里程", 12),
    ("manufacture_date", "出厂日期", 10),
]


def _num(value: Any) -> Optional[float]:
    """把录入值转成数字；空值/非法值返回 None，避免污染平均值。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "").replace("，", "")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _dt(value: Any) -> Optional[datetime]:
    """解析数据库里的时间字符串，兼容仅有日期的情况。"""
    if not value:
        return None
    text = str(value).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
                "%Y/%m/%d %H:%M:%S", "%Y/%m/%d"):
        try:
            return datetime.strptime(text[:19], fmt).replace(tzinfo=CN_TZ)
        except ValueError:
            continue
    return None


def _today() -> datetime:
    return datetime.now(CN_TZ)


def _month_key(dt: datetime) -> str:
    return dt.strftime("%Y-%m")


def _shift_month(dt: datetime, months: int) -> datetime:
    """按自然月位移，避免 31 号溢出。"""
    year = dt.year + (dt.month - 1 + months) // 12
    month = (dt.month - 1 + months) % 12 + 1
    return dt.replace(year=year, month=month, day=1)


def filter_by_range(vehicles: List[Dict[str, Any]], start: str = "",
                    end: str = "") -> List[Dict[str, Any]]:
    """按填表日期过滤（含首尾）。start/end 为 YYYY-MM-DD，任一项为空则不限。"""
    s = _dt(start)
    e = _dt(end)
    if e:
        e = e + timedelta(days=1)  # 结束日包含当天
    out = []
    for v in vehicles:
        created = _dt(v.get("created_at"))
        if not created:
            # 没有时间的旧数据不因筛选被隐藏
            if not s and not e:
                out.append(v)
            continue
        if s and created < s:
            continue
        if e and created >= e:
            continue
        out.append(v)
    return out


def _counter(items: List[str], limit: int = 0) -> List[Dict[str, Any]]:
    counts: Dict[str, int] = {}
    for name in items:
        key = (name or "").strip() or "未填写"
        counts[key] = counts.get(key, 0) + 1
    rows = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    if limit:
        rows = rows[:limit]
    total = sum(counts.values()) or 1
    return [{"name": k, "count": v, "ratio": round(v * 100.0 / total, 1)}
            for k, v in rows]


def _histogram(values: List[float], bins: List[Tuple[float, float, str]]) -> List[Dict[str, Any]]:
    result = []
    for low, high, label in bins:
        if high is None:
            count = sum(1 for v in values if v >= low)
        else:
            count = sum(1 for v in values if low <= v < high)
        result.append({"label": label, "count": count})
    return result


def _month_series(vehicles: List[Dict[str, Any]], now: datetime) -> List[Dict[str, Any]]:
    """近 12 个月趋势；若数据都挤在近期，则自动缩短窗口，避免整张图空白。"""
    dates = [d for d in (_dt(v.get("created_at")) for v in vehicles) if d]
    if not dates:
        return []
    earliest = min(dates)
    start = _shift_month(now, -11)
    short = _shift_month(min(earliest, now), -2)
    if short > start:
        start = short
    keys: List[str] = []
    cursor = start.replace(day=1)
    while cursor <= now:
        keys.append(_month_key(cursor))
        cursor = _shift_month(cursor, 1)
    counts = {k: 0 for k in keys}
    for d in dates:
        k = _month_key(d)
        if k in counts:
            counts[k] += 1
    return [{"label": k, "count": counts[k]} for k in keys]


def _day_series(vehicles: List[Dict[str, Any]], now: datetime, days: int = 30) -> List[Dict[str, Any]]:
    dates = [d for d in (_dt(v.get("created_at")) for v in vehicles) if d]
    if not dates:
        return []
    start = (now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    earliest = min(dates)
    if earliest > start:
        start = earliest.replace(hour=0, minute=0, second=0, microsecond=0)
    counts: Dict[str, int] = {}
    cursor = start
    while cursor.date() <= now.date():
        counts[cursor.strftime("%Y-%m-%d")] = 0
        cursor += timedelta(days=1)
    for d in dates:
        key = d.strftime("%Y-%m-%d")
        if key in counts:
            counts[key] += 1
    return [{"label": k, "count": v} for k, v in counts.items()]


def _age_years(manufacture_date: Any, now: datetime) -> Optional[float]:
    d = _dt(manufacture_date)
    if not d:
        return None
    return round((now - d).days / 365.25, 1)


def _quality(vehicles: List[Dict[str, Any]]) -> Dict[str, Any]:
    """按关键字段完成度打分，并列出可疑记录。"""
    total = len(vehicles)
    if not total:
        return {"score": 100, "missing": [], "issues": [], "level": "empty"}

    missing = []
    earned = 0.0
    total_weight = sum(w for _, _, w in KEY_FIELDS)
    for field, label, weight in KEY_FIELDS:
        filled = sum(1 for v in vehicles if str(v.get(field) or "").strip() not in ("", "None"))
        ratio = filled / total
        earned += weight * ratio
        if filled < total:
            missing.append({
                "field": field, "label": label,
                "filled": filled, "missing": total - filled,
                "rate": round(ratio * 100, 1),
            })
    missing.sort(key=lambda x: x["rate"])

    issues: List[Dict[str, Any]] = []

    def collect(predicate, text, limit=50):
        hits = [v for v in vehicles if predicate(v)]
        if hits:
            issues.append({
                "text": text.format(n=len(hits)),
                "count": len(hits),
                "samples": [str(h.get("plate_number") or ("ID " + str(h.get("id")))) for h in hits[:5]],
            })

    collect(lambda v: v.get("vin") and len(str(v["vin"]).strip()) != 17,
            "VIN 长度不是 17 位（{n} 条），请核对行驶证")
    collect(lambda v: not str(v.get("plate_number") or "").strip(),
            "号牌号码为空（{n} 条），可能影响后续检索与对账")
    collect(lambda v: v.get("created_at") and _dt(v["created_at"]) is None,
            "填表时间格式异常（{n} 条）")
    collect(lambda v: (_num(v.get("rated_power")) or 0) > 1000,
            "额定功率大于 1000kW（{n} 条），疑似单位或录入错误")
    collect(lambda v: v.get("mileage_km") not in (None, "") and (_num(v.get("mileage_km")) or 0) == 0
            and (_age_years(v.get("manufacture_date"), _today()) or 0) >= 3,
            "车龄 3 年以上但里程为 0（{n} 条），请确认是否漏填")
    collect(lambda v: (_num(v.get("tail_lift_mass_kg")) or 0) > 5000,
            "尾板质量大于 5000kg（{n} 条），请核对")

    # 号牌重复：同一号牌出现多条
    plates: Dict[str, int] = {}
    for v in vehicles:
        p = str(v.get("plate_number") or "").strip().upper()
        if p:
            plates[p] = plates.get(p, 0) + 1
    dup = {p: c for p, c in plates.items() if c > 1}
    if dup:
        top = sorted(dup.items(), key=lambda kv: -kv[1])[:5]
        issues.append({
            "text": f"同一号牌存在重复记录（{len(dup)} 个号牌）",
            "count": sum(dup.values()),
            "samples": [f"{p}×{c}" for p, c in top],
        })

    score = round(earned / total_weight * 100) if total_weight else 100
    penalty = min(12, len(issues) * 2)
    score = max(0, score - penalty)
    level = "good" if score >= 90 else ("warn" if score >= 75 else "bad")
    return {"score": score, "missing": missing, "issues": issues, "level": level}


def build_overview(vehicles: List[Dict[str, Any]],
                   station_names: Optional[Dict[int, str]] = None,
                   start: str = "", end: str = "",
                   now: Optional[datetime] = None) -> Dict[str, Any]:
    """生成看板所需的全部聚合结果与自动分析结论。"""
    now = now or _today()
    station_names = station_names or {}
    rows = filter_by_range(vehicles, start, end)
    total = len(rows)

    # ---- KPI ----
    today_key = now.strftime("%Y-%m-%d")
    month_key = now.strftime("%Y-%m")
    prev_month_key = _month_key(_shift_month(now, -1))
    today_count = sum(1 for v in rows if str(v.get("created_at") or "").startswith(today_key))
    month_count = sum(1 for v in rows if str(v.get("created_at") or "").startswith(month_key))
    prev_month_count = sum(1 for v in rows if str(v.get("created_at") or "").startswith(prev_month_key))

    powers = [x for x in (_num(v.get("rated_power")) for v in rows) if x is not None and x > 0]
    speeds = [x for x in (_num(v.get("rated_speed")) for v in rows) if x is not None and x > 0]
    mileages = [x for x in (_num(v.get("mileage_km")) for v in rows) if x is not None and x >= 0]
    tail_masses = [x for x in (_num(v.get("tail_lift_mass_kg")) for v in rows) if x is not None and x > 0]
    ages = [x for x in (_age_years(v.get("manufacture_date"), now) for v in rows) if x is not None and 0 <= x < 40]

    def rate(field: str) -> float:
        if not total:
            return 0.0
        return round(sum(1 for v in rows if v.get(field)) * 100.0 / total, 1)

    complete_core = sum(
        1 for v in rows
        if str(v.get("plate_number") or "").strip() and str(v.get("vehicle_type") or "").strip()
        and str(v.get("vin") or "").strip()
    )

    kpi = {
        "total": total,
        "today": today_count,
        "this_month": month_count,
        "prev_month": prev_month_count,
        "month_delta": (round((month_count - prev_month_count) * 100.0 / prev_month_count, 1)
                        if prev_month_count else None),
        "type_count": len({(v.get("vehicle_type") or "").strip() for v in rows if (v.get("vehicle_type") or "").strip()}),
        "station_count": len({v.get("station_id") for v in rows if v.get("station_id")}),
        "avg_power": round(sum(powers) / len(powers), 1) if powers else None,
        "max_power": round(max(powers), 1) if powers else None,
        "avg_speed": round(sum(speeds) / len(speeds)) if speeds else None,
        "avg_mileage": round(sum(mileages) / len(mileages)) if mileages else None,
        "max_mileage": round(max(mileages)) if mileages else None,
        "avg_age": round(sum(ages) / len(ages), 1) if ages else None,
        "air_rate": rate("air_suspension"),
        "tail_rate": rate("has_tail_lift"),
        "rear_independent_rate": rate("rear_independent_suspension"),
        "manual_rate": rate("manual_transmission"),
        "core_complete_rate": round(complete_core * 100.0 / total, 1) if total else 0.0,
        "avg_tail_mass": round(sum(tail_masses) / len(tail_masses), 1) if tail_masses else None,
    }

    # ---- 分布 ----
    by_type = _counter([v.get("vehicle_type") for v in rows], limit=10)
    by_use = _counter([v.get("use_nature") for v in rows], limit=8)
    by_drive = _counter([v.get("drive_type") for v in rows], limit=8)
    by_parking = _counter([v.get("parking_type") for v in rows], limit=6)
    by_recorder = _counter([v.get("recorder") for v in rows], limit=8)

    by_station = []
    if station_names:
        raw = _counter([station_names.get(v.get("station_id"), "未分配") if v.get("station_id") else "未分配"
                        for v in rows])
        by_station = raw

    power_hist = _histogram(powers, [(0, 50, "0-50"), (50, 100, "50-100"), (100, 150, "100-150"),
                                     (150, 200, "150-200"), (200, 300, "200-300"), (300, None, "300+")])
    mileage_hist = _histogram(mileages, [(0, 10000, "1万内"), (10000, 30000, "1-3万"),
                                         (30000, 60000, "3-6万"), (60000, 100000, "6-10万"),
                                         (100000, 200000, "10-20万"), (200000, None, "20万+")])

    # ---- 洞察 ----
    insights: List[Dict[str, str]] = []
    if not total:
        insights.append({"level": "info", "title": "暂无数据",
                         "text": "当前筛选范围内没有车辆记录，录入后看板会自动更新。"})
    else:
        if kpi["month_delta"] is not None:
            if kpi["month_delta"] > 0:
                insights.append({"level": "good", "title": "本月录入环比上升",
                                 "text": f"本月已录入 {month_count} 辆，较上月 {prev_month_count} 辆增长 {kpi['month_delta']}%。"})
            elif kpi["month_delta"] < 0:
                insights.append({"level": "warn", "title": "本月录入环比下降",
                                 "text": f"本月已录入 {month_count} 辆，较上月 {prev_month_count} 辆下降 {abs(kpi['month_delta'])}%。"})
            else:
                insights.append({"level": "info", "title": "本月录入与上月持平",
                                 "text": f"本月与上月均为 {month_count} 辆。"})

        if by_type:
            top = by_type[0]
            insights.append({"level": "info", "title": "主力车型",
                             "text": f"{top['name']} 共 {top['count']} 辆，占 {top['ratio']}%，是当前录入量最大的车型。"})

        if kpi["avg_power"]:
            insights.append({"level": "info", "title": "动力水平",
                             "text": f"额定功率平均值 {kpi['avg_power']} kW，最大 {kpi['max_power']} kW，共 {len(powers)} 辆有功率数据。"})

        if kpi["avg_mileage"] is not None:
            insights.append({"level": "info", "title": "行驶里程",
                             "text": f"平均行驶里程 {kpi['avg_mileage']:,} km，最高 {kpi['max_mileage']:,} km，可据此判断车况分布。"})

        if kpi["avg_age"] is not None:
            lvl = "warn" if kpi["avg_age"] >= 10 else "info"
            insights.append({"level": lvl, "title": "平均车龄",
                             "text": f"按出厂日期计算，平均车龄 {kpi['avg_age']} 年；车龄偏高的车辆建议重点核查悬架与制动项目。"})

        if total >= 5:
            if kpi["air_rate"] >= 30:
                insights.append({"level": "warn", "title": "空气悬架占比偏高",
                                 "text": f"{kpi['air_rate']}% 的车辆标注空气悬架，请确认轴位填写完整，避免影响检测项目判定。"})
            elif kpi["air_rate"] > 0:
                insights.append({"level": "info", "title": "空气悬架",
                                 "text": f"{kpi['air_rate']}% 的车辆为空气悬架，其余为钢板弹簧等结构。"})
            if kpi["tail_rate"] >= 20:
                mass_text = (f"平均尾板质量 {kpi['avg_tail_mass']} kg" if kpi["avg_tail_mass"]
                             else "但尾板质量普遍未填写")
                insights.append({"level": "warn", "title": "尾板车辆较多",
                                 "text": f"{kpi['tail_rate']}% 的车辆加装尾板，{mass_text}，整备质量核算需计入。"})

        if len(by_station) > 1:
            top_station = by_station[0]
            if top_station["ratio"] >= 60:
                insights.append({"level": "info", "title": "录入集中在单一检测站",
                                 "text": f"{top_station['name']} 占 {top_station['ratio']}%，其余检测站录入量较少，可关注业务分配。"})

        if kpi["core_complete_rate"] < 100:
            insights.append({"level": "warn", "title": "关键信息不完整",
                             "text": f"号牌、车型、VIN 三项齐全的记录占 {kpi['core_complete_rate']}%，缺失记录会在导出文件中留空，建议补录。"})

    quality = _quality(rows)
    if quality["issues"]:
        insights.append({"level": "bad" if quality["level"] == "bad" else "warn",
                         "title": "数据质量提醒",
                         "text": f"发现 {len(quality['issues'])} 类可疑数据，数据质量评分 {quality['score']} 分，详见下方「数据质量」。"})

    return {
        "generated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "range": {"start": start or "", "end": end or ""},
        "kpi": kpi,
        "trend_monthly": _month_series(rows, now),
        "trend_daily": _day_series(rows, now, 30),
        "by_type": by_type,
        "by_use_nature": by_use,
        "by_drive": by_drive,
        "by_parking": by_parking,
        "by_recorder": by_recorder,
        "by_station": by_station,
        "power_hist": power_hist,
        "mileage_hist": mileage_hist,
        "quality": quality,
        "insights": insights,
        "total": total,
    }


def summary_rows(overview: Dict[str, Any]) -> List[Tuple[str, str]]:
    """把 KPI 转成「指标 / 数值」两列表，供 Word、PDF、Excel 报告复用。"""
    k = overview["kpi"]
    def fmt(v, suffix=""):
        return "—" if v is None else f"{v}{suffix}"
    return [
        ("车辆总数", fmt(k["total"], " 辆")),
        ("今日新增", fmt(k["today"], " 辆")),
        ("本月新增", fmt(k["this_month"], " 辆")),
        ("上月同期", fmt(k["prev_month"], " 辆")),
        ("本月环比", "—" if k["month_delta"] is None else f"{k['month_delta']}%"),
        ("涉及车型", fmt(k["type_count"], " 种")),
        ("涉及检测站", fmt(k["station_count"], " 个")),
        ("平均额定功率", fmt(k["avg_power"], " kW")),
        ("最大额定功率", fmt(k["max_power"], " kW")),
        ("平均行驶里程", fmt(k["avg_mileage"], " km")),
        ("平均车龄", fmt(k["avg_age"], " 年")),
        ("空气悬架占比", fmt(k["air_rate"], "%")),
        ("加装尾板占比", fmt(k["tail_rate"], "%")),
        ("关键信息完整率", fmt(k["core_complete_rate"], "%")),
        ("数据质量评分", fmt(overview["quality"]["score"], " 分")),
    ]
