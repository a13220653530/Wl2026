"""本地公告参数库：把「查到的公告」沉淀成自己的库，越用越全。

为什么要有这一层：
- 第三方公告镜像按「公告型号精确匹配」，型号差一个后缀就查不到；
- 工信部能耗库只覆盖乘用车，进口车与老车根本没有国内公告；
- 检测站重复车辆比例高，同一辆车第二次来就不该再等网络。

所以这里做三件事：
1. **沉淀**：任何一次查到的公告参数（远程或人工补录）都落本地，下次秒出；
2. **别名**：把「输入型号 → 公告型号」的对应关系记住，解决 -01/A1 这类后缀差异；
3. **补录与导入**：查不到的车型由管理员补一次，或整表导入，形成本站私有知识。

本地库只存公告公开技术参数，不存车主信息；数据来源与置信度逐条留痕，
人工补录的记录带 created_by，便于追责与纠错。
"""
from __future__ import annotations

import difflib
import json
import re
from typing import Any, Dict, List, Optional

import database as db

# 与 spec.fill 对齐的参数字段（顺序即前端展示顺序）
SPEC_FIELDS = [
    "brand_model", "vehicle_type", "rated_power", "rated_speed", "displacement",
    "engine_model", "fuel_type", "emission_standard", "overall_size", "wheelbase",
    "curb_weight", "gross_weight", "tire_spec", "max_speed", "passenger_count",
    "ann_batch", "track_front", "track_rear", "axle_count", "tire_count",
    "steering_type", "overhang", "approach_departure", "leaf_spring",
    "manual_transmission",
]

# 表列：除 fill 的 24 项外，另存展示用的名称类字段与来源信息
_COLUMNS = [
    ("model", "TEXT NOT NULL UNIQUE"),
    ("model_input", "TEXT"),
    ("vehicle_name", "TEXT"),
    ("brand", "TEXT"),
    ("enterprise", "TEXT"),
    ("batch", "TEXT"),
    ("publish_date", "TEXT"),
    ("title", "TEXT"),
    ("fields_json", "TEXT"),
    ("groups_json", "TEXT"),
    ("photos_json", "TEXT"),
    ("fill_json", "TEXT"),
    ("source", "TEXT"),
    ("source_url", "TEXT"),
    ("confidence", "TEXT"),
    ("note", "TEXT"),
    ("hits", "INTEGER DEFAULT 0"),
    ("created_by", "TEXT"),
    ("created_at", "TEXT"),
    ("updated_at", "TEXT"),
]


def normalize(model: str) -> str:
    """型号归一化：只留字母数字与连字符，统一大写。"""
    s = re.sub(r"[^0-9A-Za-z\-]", "", (model or "").upper())
    return s.strip("-")


def init_tables() -> None:
    conn = db.get_conn()
    try:
        cols = ", ".join("%s %s" % (n, t) for n, t in _COLUMNS)
        conn.execute("CREATE TABLE IF NOT EXISTS ann_specs (id INTEGER PRIMARY KEY AUTOINCREMENT, %s)" % cols)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ann_specs_model ON ann_specs(model)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS ann_alias (
                alias TEXT PRIMARY KEY,
                model TEXT NOT NULL,
                hits INTEGER DEFAULT 0,
                created_at TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS ann_misses (
                model TEXT PRIMARY KEY,
                count INTEGER DEFAULT 0,
                last_at TEXT,
                last_by TEXT
            )
        """)
        # 老库升级：缺列就补，避免新字段写不进去
        have = {r[1] for r in conn.execute("PRAGMA table_info(ann_specs)")}
        for name, decl in _COLUMNS:
            if name not in have:
                conn.execute("ALTER TABLE ann_specs ADD COLUMN %s %s" % (name, decl))
        conn.commit()
    finally:
        conn.close()


def _row_to_dict(row) -> Dict[str, Any]:
    out: Dict[str, Any] = {k: row[k] for k in row.keys()}
    for key in ("fields_json", "groups_json", "photos_json", "fill_json"):
        raw = out.pop(key, "") or ""
        target = key.replace("_json", "")
        try:
            out[target] = json.loads(raw) if raw else ([] if target != "fill" else {})
        except ValueError:
            out[target] = [] if target not in ("fill",) else {}
    return out


def get(model: str) -> Optional[Dict[str, Any]]:
    key = normalize(model)
    if not key:
        return None
    conn = db.get_conn()
    try:
        row = conn.execute("SELECT * FROM ann_specs WHERE model = ?", (key,)).fetchone()
        if not row:
            return None
        conn.execute("UPDATE ann_specs SET hits = COALESCE(hits,0)+1 WHERE model = ?", (key,))
        conn.commit()
        return _row_to_dict(row)
    finally:
        conn.close()


def resolve_alias(model: str) -> str:
    key = normalize(model)
    if not key:
        return ""
    conn = db.get_conn()
    try:
        row = conn.execute("SELECT model FROM ann_alias WHERE alias = ?", (key,)).fetchone()
        if not row:
            return ""
        conn.execute("UPDATE ann_alias SET hits = COALESCE(hits,0)+1 WHERE alias = ?", (key,))
        conn.commit()
        return row["model"]
    finally:
        conn.close()


def save_alias(alias: str, model: str) -> None:
    a, m = normalize(alias), normalize(model)
    if not a or not m or a == m:
        return
    conn = db.get_conn()
    try:
        conn.execute(
            "INSERT INTO ann_alias(alias, model, hits, created_at) VALUES(?,?,1,?) "
            "ON CONFLICT(alias) DO UPDATE SET model=excluded.model, hits=COALESCE(ann_alias.hits,0)+1",
            (a, m, db.now_beijing()))
        conn.commit()
    finally:
        conn.close()


def save_spec(payload: Dict[str, Any], *, model: str = "", source: str = "",
              confidence: str = "remote", by: str = "", note: str = "") -> str:
    """写入/更新一条公告记录。payload 结构同 spec.query 的返回。"""
    key = normalize(model or payload.get("model") or "")
    if not key:
        return ""
    fill = payload.get("fill") or {}
    fields = payload.get("fields") or []
    photos = payload.get("photos") or []
    values = {
        "model": key,
        "model_input": (payload.get("model_input") or "")[:40],
        "vehicle_name": (payload.get("vehicle_name") or "")[:60],
        "brand": (payload.get("brand") or "")[:40],
        "enterprise": (payload.get("enterprise") or "")[:120],
        "batch": (payload.get("batch") or "")[:16],
        "publish_date": (payload.get("publish_date") or "")[:20],
        "title": (payload.get("title") or "")[:160],
        "fields_json": json.dumps(fields, ensure_ascii=False) if fields else "",
        "groups_json": json.dumps(payload.get("groups") or [], ensure_ascii=False) if payload.get("groups") else "",
        "photos_json": json.dumps(photos, ensure_ascii=False) if photos else "",
        "fill_json": json.dumps(fill, ensure_ascii=False) if fill else "",
        "source": (source or payload.get("source") or "")[:80],
        "source_url": (payload.get("source_url") or "")[:300],
        "confidence": confidence,
        "note": (note or "")[:300],
        "created_by": (by or "")[:40],
    }
    cols = list(values.keys())
    conn = db.get_conn()
    try:
        now = db.now_beijing()
        exist = conn.execute("SELECT id FROM ann_specs WHERE model = ?", (key,)).fetchone()
        if exist:
            # 人工补录优先：不让人工数据被远程结果覆盖
            if confidence != "manual":
                old = conn.execute("SELECT confidence FROM ann_specs WHERE model = ?", (key,)).fetchone()
                if old and old["confidence"] == "manual":
                    return key
            sets = ", ".join("%s = ?" % c for c in cols if c != "model")
            params = [values[c] for c in cols if c != "model"] + [now, key]
            conn.execute("UPDATE ann_specs SET %s, updated_at = ? WHERE model = ?" % sets, params)
        else:
            conn.execute(
                "INSERT INTO ann_specs(%s, created_at, updated_at) VALUES(%s, ?, ?)"
                % (", ".join(cols), ", ".join("?" * len(cols))),
                [values[c] for c in cols] + [now, now])
        # 记下「输入型号 → 公告型号」的对应，下次免升级
        inp = normalize(payload.get("model_input") or "")
        if inp and inp != key:
            conn.execute(
                "INSERT INTO ann_alias(alias, model, hits, created_at) VALUES(?,?,1,?) "
                "ON CONFLICT(alias) DO UPDATE SET model=excluded.model, hits=COALESCE(ann_alias.hits,0)+1",
                (inp, key, now))
        conn.commit()
    finally:
        conn.close()
    return key


def record_miss(model: str, by: str = "") -> None:
    key = normalize(model)
    if not key:
        return
    conn = db.get_conn()
    try:
        conn.execute(
            "INSERT INTO ann_misses(model, count, last_at, last_by) VALUES(?,1,?,?) "
            "ON CONFLICT(model) DO UPDATE SET count=COALESCE(ann_misses.count,0)+1, "
            "last_at=excluded.last_at, last_by=excluded.last_by",
            (key, db.now_beijing(), (by or "")[:40]))
        conn.commit()
    finally:
        conn.close()


def list_misses(limit: int = 50) -> List[Dict[str, Any]]:
    conn = db.get_conn()
    try:
        rows = conn.execute(
            "SELECT model, count, last_at FROM ann_misses ORDER BY count DESC, last_at DESC LIMIT ?",
            (limit,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def search(keyword: str = "", limit: int = 30) -> List[Dict[str, Any]]:
    conn = db.get_conn()
    try:
        if keyword:
            kw = "%" + normalize(keyword) + "%"
            rows = conn.execute(
                "SELECT * FROM ann_specs WHERE model LIKE ? OR vehicle_name LIKE ? "
                "ORDER BY hits DESC, updated_at DESC LIMIT ?",
                (kw, "%" + keyword + "%", limit)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM ann_specs ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
        return [_row_to_dict(r) for r in rows]
    finally:
        conn.close()


def similar(model: str, limit: int = 5) -> List[Dict[str, Any]]:
    """本地库里找相近型号，型号写错时给候选。"""
    key = normalize(model)
    if not key:
        return []
    conn = db.get_conn()
    try:
        rows = conn.execute("SELECT * FROM ann_specs LIMIT 5000").fetchall()
    finally:
        conn.close()
    scored = []
    for r in rows:
        m = r["model"]
        if not m:
            continue
        score = difflib.SequenceMatcher(None, key, m).ratio()
        # 前缀一致额外加分，避免把同长度但无关的型号排前面
        if m.startswith(key[:6]):
            score += 0.15
        if score >= 0.72:
            scored.append((score, r))
    scored.sort(key=lambda x: -x[0])
    out = []
    for score, r in scored[:limit]:
        item = _row_to_dict(r)
        item["score"] = round(score, 3)
        out.append(item)
    return out


def stats() -> Dict[str, Any]:
    conn = db.get_conn()
    try:
        total = conn.execute("SELECT COUNT(*) c FROM ann_specs").fetchone()["c"]
        manual = conn.execute("SELECT COUNT(*) c FROM ann_specs WHERE confidence='manual'").fetchone()["c"]
        aliases = conn.execute("SELECT COUNT(*) c FROM ann_alias").fetchone()["c"]
        misses = conn.execute("SELECT COUNT(*) c FROM ann_misses").fetchone()["c"]
        hit_sum = conn.execute("SELECT COALESCE(SUM(hits),0) s FROM ann_specs").fetchone()["s"]
        return {"total": total, "manual": manual, "aliases": aliases,
                "misses": misses, "hit_total": hit_sum}
    finally:
        conn.close()


def remove(model: str) -> int:
    key = normalize(model)
    if not key:
        return 0
    conn = db.get_conn()
    try:
        cur = conn.execute("DELETE FROM ann_specs WHERE model = ?", (key,))
        conn.execute("DELETE FROM ann_alias WHERE model = ?", (key,))
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


# ---- 批量导入 ----
IMPORT_ALIASES: Dict[str, List[str]] = {
    "model": ["公告型号", "车辆型号", "型号", "model"],
    "brand": ["品牌", "商标", "中文品牌", "brand"],
    "vehicle_name": ["车辆名称", "产品名称", "车辆类型", "vehicle_name"],
    "enterprise": ["企业名称", "生产企业", "制造企业", "enterprise"],
    "batch": ["公告批次", "批次", "batch"],
    "overall_size": ["外形尺寸", "外廓尺寸", "外形尺寸长Ⅹ宽Ⅹ高(mm)", "overall_size"],
    "wheelbase": ["轴距", "轴距(mm)", "wheelbase"],
    "curb_weight": ["整备质量", "整备质量(kg)", "curb_weight"],
    "gross_weight": ["总质量", "总质量(kg)", "gross_weight"],
    "tire_spec": ["轮胎规格", "轮胎规格型号", "tire_spec"],
    "max_speed": ["最高车速", "最高车速(km/h)", "max_speed"],
    "passenger_count": ["额定载客", "额定载客(人)", "passenger_count"],
    "displacement": ["排量", "排量(ml)", "displacement"],
    "engine_model": ["发动机型号", "engine_model"],
    "fuel_type": ["燃料种类", "燃料类型", "fuel_type"],
    "rated_power": ["功率", "额定功率", "发动机功率", "rated_power"],
    "rated_speed": ["额定转速", "rated_speed"],
    "emission_standard": ["排放标准", "排放依据标准", "emission_standard"],
    "axle_count": ["轴数", "总轴数", "axle_count"],
}


def _map_row(row: Dict[str, Any]) -> Dict[str, str]:
    lower = {str(k).strip().lower(): v for k, v in row.items()}
    out: Dict[str, str] = {}
    for field, names in IMPORT_ALIASES.items():
        for nm in names:
            if nm.lower() in lower and str(lower[nm.lower()] or "").strip():
                out[field] = str(lower[nm.lower()]).strip()
                break
    # 型号是主键，没有就丢弃这一行
    if not out.get("model"):
        return {}
    return out


def import_rows(rows: List[Dict[str, Any]], by: str = "") -> Dict[str, int]:
    """批量导入。返回 {imported, skipped}。"""
    ok = skip = 0
    for row in rows or []:
        mapped = _map_row(row)
        if not mapped:
            skip += 1
            continue
        fill = {k: v for k, v in mapped.items() if k in SPEC_FIELDS and v}
        payload = {
            "model": mapped["model"],
            "model_input": mapped["model"],
            "brand": mapped.get("brand", ""),
            "vehicle_name": mapped.get("vehicle_name", ""),
            "enterprise": mapped.get("enterprise", ""),
            "batch": mapped.get("batch", ""),
            "fill": fill,
            "source": "批量导入",
        }
        if mapped.get("vehicle_name"):
            payload["title"] = "%s%s%s" % (mapped.get("brand", ""), mapped["model"], mapped.get("vehicle_name", ""))
        if save_spec(payload, source="批量导入（管理员）", confidence="manual", by=by,
                     note="Excel/CSV 批量导入"):
            ok += 1
        else:
            skip += 1
    return {"imported": ok, "skipped": skip}


def to_fill(rec: Dict[str, Any]) -> Dict[str, str]:
    """把本地记录转成前端回填结构。"""
    fill = dict(rec.get("fill") or {})
    return {k: str(v) for k, v in fill.items() if v not in (None, "")}
