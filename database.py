"""车辆信息协作应用的数据库层（v3：含密码、持久化会话、检测站隔离）。"""
import sqlite3
import hashlib
import secrets
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Any

DB_PATH = None
CN_TZ = timezone(timedelta(hours=8))
ADMIN_NAME = "刘子才"


def hash_password(password: str) -> str:
    """用 salt + PBKDF2 生成密码哈希。"""
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                 bytes.fromhex(salt), 100000).hex()
    return f"{salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    if not stored or "$" not in stored:
        return False
    salt, digest = stored.split("$", 1)
    try:
        calc = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                   bytes.fromhex(salt), 100000).hex()
    except ValueError:
        return False
    return secrets.compare_digest(calc, digest)


def set_db_path(path: str):
    global DB_PATH
    DB_PATH = path


def now_beijing() -> str:
    return datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_conn()
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS stations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                created_at TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS persons (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                role TEXT NOT NULL DEFAULT 'staff',
                station_id INTEGER,
                password_hash TEXT,
                created_at TEXT
            )
        """)
        # 兼容旧库：补 password_hash 列
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(persons)").fetchall()]
        if "password_hash" not in cols:
            conn.execute("ALTER TABLE persons ADD COLUMN password_hash TEXT")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                person_id INTEGER,
                created_at TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS vehicles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                plate_number TEXT,
                vehicle_type TEXT,
                owner TEXT,
                brand_model TEXT,
                vin TEXT,
                engine_number TEXT,
                overall_size TEXT,
                wheelbase TEXT,
                curb_weight TEXT,
                gross_weight TEXT,
                tire_spec TEXT,
                max_speed TEXT,
                displacement TEXT,
                engine_model TEXT,
                fuel_type TEXT,
                ann_batch TEXT,
                track_front TEXT,
                track_rear TEXT,
                axle_count TEXT,
                tire_count TEXT,
                steering_type TEXT,
                overhang TEXT,
                approach_departure TEXT,
                leaf_spring TEXT,
                rated_power TEXT,
                rated_speed TEXT,
                mileage_km TEXT,
                manufacture_date TEXT,
                registration_date TEXT,
                passenger_count TEXT,
                emission_standard TEXT,
                use_nature TEXT,
                drive_type TEXT,
                parking_type TEXT,
                front_independent_suspension INTEGER DEFAULT 0,
                rear_independent_suspension INTEGER DEFAULT 0,
                manual_transmission INTEGER DEFAULT 0,
                air_suspension INTEGER DEFAULT 0,
                air_suspension_axles TEXT,
                has_tail_lift INTEGER DEFAULT 0,
                tail_lift_mass_kg REAL,
                introducer TEXT,
                phone TEXT,
                station_id INTEGER,
                recorder TEXT,
                created_at TEXT,
                last_editor TEXT,
                updated_at TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS type_usage (
                vehicle_type TEXT PRIMARY KEY,
                count INTEGER DEFAULT 0
            )
        """)
        # 本地汽车公告库：按车辆型号存储公告参数，供录入时查询回填
        conn.execute("""
            CREATE TABLE IF NOT EXISTS announcements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                model_code TEXT,
                brand TEXT,
                vehicle_name TEXT,
                enterprise TEXT,
                announcement_no TEXT,
                engine_model TEXT,
                fuel_type TEXT,
                displacement TEXT,
                rated_power TEXT,
                rated_speed TEXT,
                emission_standard TEXT,
                overall_dimension TEXT,
                wheelbase TEXT,
                curb_weight TEXT,
                gross_weight TEXT,
                tire_spec TEXT,
                axle_count TEXT,
                source TEXT,
                updated_at TEXT
            )
        """)
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_ann_model ON announcements(model_code)")
        # 查询索引：数据量增长后，按站点/时间/号牌/车型筛选仍能保持毫秒级响应
        conn.execute("CREATE INDEX IF NOT EXISTS idx_v_station ON vehicles(station_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_v_created ON vehicles(created_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_v_plate ON vehicles(plate_number)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_v_type ON vehicles(vehicle_type)")
        # 迁移：为旧版本已存在的 vehicles 表补充新增列，避免升级后缺列报错
        existing_cols = {r["name"] for r in conn.execute("PRAGMA table_info(vehicles)").fetchall()}
        for col, decl in (("manufacture_date", "TEXT"), ("passenger_count", "TEXT"),
                          ("rated_power", "TEXT"), ("rated_speed", "TEXT"),
                          ("mileage_km", "TEXT"), ("emission_standard", "TEXT"),
                          ("overall_size", "TEXT"), ("wheelbase", "TEXT"),
                          ("curb_weight", "TEXT"), ("gross_weight", "TEXT"),
                          ("tire_spec", "TEXT"), ("max_speed", "TEXT"),
                          ("displacement", "TEXT"), ("engine_model", "TEXT"),
                          ("fuel_type", "TEXT"), ("ann_batch", "TEXT"),
                          ("track_front", "TEXT"), ("track_rear", "TEXT"),
                          ("axle_count", "TEXT"), ("tire_count", "TEXT"),
                          ("steering_type", "TEXT"), ("overhang", "TEXT"),
                          ("approach_departure", "TEXT"), ("leaf_spring", "TEXT")):
            if col not in existing_cols:
                conn.execute(f"ALTER TABLE vehicles ADD COLUMN {col} {decl}")
        # 初始化管理员账号（首次登录时设置密码）
        conn.execute("""
            INSERT OR IGNORE INTO persons (name, role, station_id, password_hash, created_at)
            VALUES (?, 'admin', NULL, NULL, ?)
        """, (ADMIN_NAME, now_beijing()))
        conn.commit()
    finally:
        conn.close()


FIELDS = [
    "plate_number", "vehicle_type", "owner", "brand_model", "vin",
    "engine_number", "overall_size", "wheelbase", "curb_weight",
    "gross_weight", "tire_spec", "max_speed", "displacement",
    "engine_model", "fuel_type", "ann_batch", "track_front", "track_rear",
    "axle_count", "tire_count", "steering_type", "overhang",
    "approach_departure", "leaf_spring",
    "rated_power", "rated_speed", "mileage_km",
    "manufacture_date", "registration_date", "passenger_count",
    "emission_standard", "use_nature", "drive_type",
    "parking_type", "front_independent_suspension", "rear_independent_suspension",
    "manual_transmission", "air_suspension", "air_suspension_axles",
    "has_tail_lift", "tail_lift_mass_kg", "introducer", "phone",
    "station_id", "recorder", "created_at", "last_editor", "updated_at",
]
BOOL_FIELDS = [
    "front_independent_suspension", "rear_independent_suspension",
    "manual_transmission", "air_suspension", "has_tail_lift",
]


def row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    d = {f: row[f] for f in FIELDS}
    d["id"] = row["id"]
    for f in BOOL_FIELDS:
        d[f] = bool(d[f])
    return d


# ---- 检测站管理 ----
def list_stations() -> List[Dict[str, Any]]:
    conn = get_conn()
    try:
        rows = conn.execute("SELECT * FROM stations ORDER BY id").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def add_station(name: str) -> Optional[Dict[str, Any]]:
    name = (name or "").strip()
    if not name:
        return None
    conn = get_conn()
    try:
        try:
            conn.execute("INSERT INTO stations (name, created_at) VALUES (?, ?)",
                         (name, now_beijing()))
            conn.commit()
        except sqlite3.IntegrityError:
            return None
        row = conn.execute("SELECT * FROM stations WHERE name = ?", (name,)).fetchone()
        return dict(row)
    finally:
        conn.close()


def delete_station(station_id: int) -> bool:
    conn = get_conn()
    try:
        cur = conn.execute("DELETE FROM stations WHERE id = ?", (station_id,))
        conn.execute("UPDATE persons SET station_id = NULL WHERE station_id = ?", (station_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


# ---- 人员管理 ----
def _person_public(row: sqlite3.Row) -> Dict[str, Any]:
    d = dict(row)
    d["has_password"] = bool(d.get("password_hash"))
    d.pop("password_hash", None)  # 绝不外泄哈希
    return d


def list_persons() -> List[Dict[str, Any]]:
    conn = get_conn()
    try:
        rows = conn.execute("""
            SELECT p.*, s.name AS station_name
            FROM persons p LEFT JOIN stations s ON p.station_id = s.id
            ORDER BY p.id
        """).fetchall()
        return [_person_public(r) for r in rows]
    finally:
        conn.close()


def get_person_by_name(name: str) -> Optional[Dict[str, Any]]:
    conn = get_conn()
    try:
        row = conn.execute("""
            SELECT p.*, s.name AS station_name
            FROM persons p LEFT JOIN stations s ON p.station_id = s.id
            WHERE p.name = ?
        """, ((name or "").strip(),)).fetchone()
        return dict(row) if row else None  # 内部使用，含哈希
    finally:
        conn.close()


def get_person_by_id(person_id: int) -> Optional[Dict[str, Any]]:
    conn = get_conn()
    try:
        row = conn.execute("SELECT * FROM persons WHERE id = ?", (person_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def add_person(name: str, station_id: int, password: str,
               role: str = "staff") -> Optional[Dict[str, Any]]:
    name = (name or "").strip()
    if not name or not password:
        return None
    conn = get_conn()
    try:
        try:
            conn.execute(
                "INSERT INTO persons (name, role, station_id, password_hash, created_at) VALUES (?, ?, ?, ?, ?)",
                (name, role, station_id, hash_password(password), now_beijing()),
            )
            conn.commit()
        except sqlite3.IntegrityError:
            return None
        return get_person_by_name(name)
    finally:
        conn.close()


def set_person_password(person_id: int, password: str) -> bool:
    conn = get_conn()
    try:
        cur = conn.execute("UPDATE persons SET password_hash = ? WHERE id = ?",
                           (hash_password(password), person_id))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def update_person(person_id: int, role: str, station_id: Optional[int]) -> bool:
    """调整角色与所属检测站；不动密码与会话。"""
    if role not in ("admin", "station_admin", "staff"):
        return False
    conn = get_conn()
    try:
        cur = conn.execute("UPDATE persons SET role = ?, station_id = ? WHERE id = ?",
                           (role, station_id, person_id))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def delete_person(person_id: int) -> bool:
    conn = get_conn()
    try:
        cur = conn.execute("DELETE FROM persons WHERE id = ?", (person_id,))
        conn.execute("DELETE FROM sessions WHERE person_id = ?", (person_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


# ---- 持久化会话（一次登录长期有效）----
def create_session(person_id: int) -> str:
    token = secrets.token_urlsafe(32)
    conn = get_conn()
    try:
        conn.execute("INSERT INTO sessions (token, person_id, created_at) VALUES (?, ?, ?)",
                     (token, person_id, now_beijing()))
        conn.commit()
        return token
    finally:
        conn.close()


def get_session_person_id(token: str) -> Optional[int]:
    conn = get_conn()
    try:
        row = conn.execute("SELECT person_id FROM sessions WHERE token = ?", (token,)).fetchone()
        return row["person_id"] if row else None
    finally:
        conn.close()


def delete_session(token: str):
    conn = get_conn()
    try:
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
        conn.commit()
    finally:
        conn.close()


# ---- 车辆数据 ----
def list_vehicles(station_id: Optional[int] = None, q: str = "") -> List[Dict[str, Any]]:
    conn = get_conn()
    try:
        where, params = [], []
        if station_id is not None:
            where.append("station_id = ?")
            params.append(station_id)
        q = (q or "").strip()
        if q:
            like = f"%{q}%"
            where.append("(plate_number LIKE ? OR vin LIKE ? OR owner LIKE ? "
                         "OR brand_model LIKE ? OR vehicle_type LIKE ? OR engine_number LIKE ?)")
            params.extend([like] * 6)
        sql = "SELECT * FROM vehicles"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC"
        rows = conn.execute(sql, params).fetchall()
        return [row_to_dict(r) for r in rows]
    finally:
        conn.close()


def query_vehicles(station_id: Optional[int] = None, q: str = "",
                   page: int = 1, size: int = 20) -> tuple:
    """数据库层分页：只取当前页，避免每次翻页都把全表读进内存。

    返回 (当前页记录, 总条数)。索引覆盖 station_id / plate_number / vin 等常用条件。
    """
    conn = get_conn()
    try:
        where, params = [], []
        if station_id is not None:
            where.append("station_id = ?")
            params.append(station_id)
        q = (q or "").strip()
        if q:
            like = f"%{q}%"
            where.append("(plate_number LIKE ? OR vin LIKE ? OR owner LIKE ? "
                         "OR brand_model LIKE ? OR vehicle_type LIKE ? OR engine_number LIKE ?)")
            params.extend([like] * 6)
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        total = conn.execute(f"SELECT COUNT(*) AS c FROM vehicles{clause}", params).fetchone()["c"]
        size = max(1, min(int(size), 500))
        page = max(1, int(page))
        pages = max(1, (total + size - 1) // size)
        page = min(page, pages)
        rows = conn.execute(
            f"SELECT * FROM vehicles{clause} ORDER BY id DESC LIMIT ? OFFSET ?",
            params + [size, (page - 1) * size],
        ).fetchall()
        return [row_to_dict(r) for r in rows], total, page, pages
    finally:
        conn.close()


def get_vehicle(vehicle_id: int) -> Optional[Dict[str, Any]]:
    conn = get_conn()
    try:
        row = conn.execute("SELECT * FROM vehicles WHERE id = ?", (vehicle_id,)).fetchone()
        return row_to_dict(row) if row else None
    finally:
        conn.close()


def create_vehicle(data: Dict[str, Any]) -> Dict[str, Any]:
    now = now_beijing()
    values = {f: data.get(f) for f in FIELDS}
    for f in BOOL_FIELDS:
        values[f] = 1 if values.get(f) else 0
    if not values.get("has_tail_lift"):
        values["tail_lift_mass_kg"] = None
    if not values.get("air_suspension"):
        values["air_suspension_axles"] = None
    values["created_at"] = now
    values["updated_at"] = now
    values["last_editor"] = values.get("recorder")
    cols = ", ".join(FIELDS)
    placeholders = ", ".join("?" for _ in FIELDS)
    conn = get_conn()
    try:
        cur = conn.execute(
            f"INSERT INTO vehicles ({cols}) VALUES ({placeholders})",
            [values[f] for f in FIELDS],
        )
        conn.commit()
        vt = (values.get("vehicle_type") or "").strip()
        if vt:
            conn.execute("""
                INSERT INTO type_usage (vehicle_type, count) VALUES (?, 1)
                ON CONFLICT(vehicle_type) DO UPDATE SET count = count + 1
            """, (vt,))
            conn.commit()
        return get_vehicle(cur.lastrowid)
    finally:
        conn.close()


def update_vehicle(vehicle_id: int, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    existing = get_vehicle(vehicle_id)
    if not existing:
        return None
    now = now_beijing()
    editable = [f for f in FIELDS if f not in ("recorder", "created_at", "station_id")]
    sets, vals = [], []
    for f in editable:
        if f in data:
            sets.append(f"{f} = ?")
            if f in BOOL_FIELDS:
                vals.append(1 if data.get(f) else 0)
            else:
                vals.append(data[f])
    if "has_tail_lift" in data and not data.get("has_tail_lift"):
        sets.append("tail_lift_mass_kg = ?")
        vals.append(None)
    if "air_suspension" in data and not data.get("air_suspension"):
        sets.append("air_suspension_axles = ?")
        vals.append(None)
    sets.append("updated_at = ?")
    vals.append(now)
    if data.get("editor"):
        sets.append("last_editor = ?")
        vals.append(data["editor"])
    vals.append(vehicle_id)
    conn = get_conn()
    try:
        conn.execute(f"UPDATE vehicles SET {', '.join(sets)} WHERE id = ?", vals)
        conn.commit()
        # 车型使用频率只在"新增录入"时累加；编辑已有车辆不应虚增统计。
        # 若编辑时车型发生变化，则把计数从旧车型迁移到新车型，保证排序反映真实存量。
        old_vt = (existing.get("vehicle_type") or "").strip()
        new_vt = (data.get("vehicle_type") or "").strip() if "vehicle_type" in data else old_vt
        if new_vt != old_vt:
            if old_vt:
                conn.execute("UPDATE type_usage SET count = MAX(count - 1, 0) WHERE vehicle_type = ?",
                             (old_vt,))
            if new_vt:
                conn.execute("""
                    INSERT INTO type_usage (vehicle_type, count) VALUES (?, 1)
                    ON CONFLICT(vehicle_type) DO UPDATE SET count = count + 1
                """, (new_vt,))
            conn.commit()
        return get_vehicle(vehicle_id)
    finally:
        conn.close()


def delete_vehicle(vehicle_id: int) -> bool:
    conn = get_conn()
    try:
        cur = conn.execute("DELETE FROM vehicles WHERE id = ?", (vehicle_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def type_usage_ranking(station_id: Optional[int] = None) -> List[Dict[str, Any]]:
    """按车辆类型统计使用次数。

    直接对 vehicles 实时聚合，天然支持检测站隔离；
    旧版 type_usage 表仅作历史兼容，不再作为数据源。
    """
    conn = get_conn()
    try:
        if station_id is None:
            rows = conn.execute(
                """SELECT vehicle_type, COUNT(*) AS count FROM vehicles
                   WHERE IFNULL(vehicle_type,'') <> ''
                   GROUP BY vehicle_type ORDER BY count DESC, vehicle_type"""
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT vehicle_type, COUNT(*) AS count FROM vehicles
                   WHERE station_id = ? AND IFNULL(vehicle_type,'') <> ''
                   GROUP BY vehicle_type ORDER BY count DESC, vehicle_type""",
                (station_id,),
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def replace_all(vehicles: List[Dict[str, Any]]):
    conn = get_conn()
    try:
        conn.execute("DELETE FROM vehicles")
        for v in vehicles:
            values = {f: v.get(f) for f in FIELDS}
            for f in BOOL_FIELDS:
                values[f] = 1 if values.get(f) else 0
            cols = ", ".join(FIELDS)
            placeholders = ", ".join("?" for _ in FIELDS)
            conn.execute(
                f"INSERT INTO vehicles ({cols}) VALUES ({placeholders})",
                [values[f] for f in FIELDS],
            )
        conn.commit()
    finally:
        conn.close()


def export_all() -> List[Dict[str, Any]]:
    return list_vehicles()


def data_stamp() -> str:
    """车辆数据的版本戳：数量 + 最大 ID + 最后修改时间。

    用于统计结果缓存失效判断，任何新增、修改、删除都会让戳变化。
    """
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS c, IFNULL(MAX(id),0) AS m, IFNULL(MAX(updated_at),'') AS u FROM vehicles"
        ).fetchone()
        return f"{row['c']}-{row['m']}-{row['u']}"
    finally:
        conn.close()


# ---- 本地汽车公告库 ----
ANNOUNCE_COLUMNS = [
    "model_code", "brand", "vehicle_name", "enterprise", "announcement_no",
    "engine_model", "fuel_type", "displacement", "rated_power", "rated_speed",
    "emission_standard", "overall_dimension", "wheelbase", "curb_weight",
    "gross_weight", "tire_spec", "axle_count", "source", "updated_at",
]


def upsert_announcements(rows: List[Dict[str, Any]]) -> tuple:
    """按车辆型号写入公告数据，已存在则覆盖。返回 (新增, 更新, 跳过)。"""
    conn = get_conn()
    inserted = updated = skipped = 0
    try:
        for r in rows:
            model = (r.get("model_code") or "").strip()
            if not model:
                skipped += 1
                continue
            values = {c: (r.get(c) or "") for c in ANNOUNCE_COLUMNS
                      if c not in ("model_code", "updated_at")}
            values["updated_at"] = now_beijing()
            exists = conn.execute(
                "SELECT id FROM announcements WHERE model_code = ?", (model,)
            ).fetchone()
            if exists:
                sets = ", ".join(f"{c} = ?" for c in values)
                conn.execute(f"UPDATE announcements SET {sets} WHERE id = ?",
                             list(values.values()) + [exists["id"]])
                updated += 1
            else:
                cols = ["model_code"] + list(values.keys())
                placeholders = ", ".join("?" for _ in cols)
                conn.execute(
                    f"INSERT INTO announcements ({', '.join(cols)}) VALUES ({placeholders})",
                    [model] + list(values.values()),
                )
                inserted += 1
        conn.commit()
    finally:
        conn.close()
    return inserted, updated, skipped


def lookup_announcements(model_code: str, limit: int = 5) -> List[Dict[str, Any]]:
    """优先精确匹配车辆型号，其次模糊匹配型号/车辆名称/品牌。"""
    q = (model_code or "").strip()
    if not q:
        return []
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM announcements WHERE model_code = ? LIMIT ?", (q, limit)
        ).fetchall()
        if not rows:
            like = f"%{q}%"
            rows = conn.execute(
                """SELECT * FROM announcements
                   WHERE model_code LIKE ? OR vehicle_name LIKE ? OR brand LIKE ?
                   ORDER BY LENGTH(model_code) LIMIT ?""",
                (like, like, like, limit),
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def announcement_count() -> int:
    conn = get_conn()
    try:
        return conn.execute("SELECT COUNT(*) AS c FROM announcements").fetchone()["c"]
    finally:
        conn.close()


def clear_announcements() -> int:
    conn = get_conn()
    try:
        n = conn.execute("SELECT COUNT(*) AS c FROM announcements").fetchone()["c"]
        conn.execute("DELETE FROM announcements")
        conn.commit()
        return n
    finally:
        conn.close()
