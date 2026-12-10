"""车辆信息协作应用（v6）- FastAPI 后端，含密码与持久化会话。"""
import json
import threading
import time
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Header, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

import database as db
import sync
import ocr
import announce
import gallery
import spec
import annlib
import vinfo
import vecc
import feedback
import analytics
import export as exporter

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)
DB_PATH = DATA_DIR / "vehicles.db"
CONFIG_PATH = DATA_DIR / "config.json"

db.set_db_path(str(DB_PATH))
db.init_db()
feedback.init_tables()
annlib.init_tables()

APP_VERSION = "6.7"
app = FastAPI(title="车辆信息协作应用")
app.add_middleware(GZipMiddleware, minimum_size=1024)

# 统计结果缓存（键含数据版本，写完即失效）
_OV_CACHE: dict = {}
_OV_CACHE_LOCK = threading.Lock()


@app.middleware("http")
async def restore_auth_header(request: Request, call_next):
    """兼容公网发布网关：部分网关会用平台令牌覆盖 Authorization 头，
    导致业务 token 丢失、登录后立即 401。前端因此同时发送 X-Auth-Token，
    这里把它还原为标准 Authorization，使本地与公网行为一致。"""
    x_token = request.headers.get("x-auth-token")
    if x_token:
        headers = [(k, v) for k, v in request.scope["headers"]
                   if k.lower() != b"authorization"]
        headers.append((b"authorization", f"Bearer {x_token}".encode()))
        request.scope["headers"] = headers
    return await call_next(request)


ADMIN_NAME = db.ADMIN_NAME

ROLE_ADMIN = "admin"            # 超级管理员：全系统
ROLE_STATION = "station_admin"  # 检测站管理员：本站数据、看板、导出、本站人员
ROLE_STAFF = "staff"            # 员工：本站录入与查看

ROLE_LABELS = {ROLE_ADMIN: "超级管理员", ROLE_STATION: "检测站管理员", ROLE_STAFF: "录入员"}

CONFIG = {
    "github_token": "",
    "github_owner": "",
    "github_repo": "",
    "github_branch": "main",
    "auto_sync": False,
    "sync_interval_minutes": 10,
    "ocr_secret_id": "",
    "ocr_secret_key": "",
    "ocr_region": "ap-guangzhou",
    # OCR 通道：auto=腾讯优先、免费额度用尽自动切百度；也可锁定 tencent / baidu
    "ocr_provider": "auto",
    "baidu_api_key": "",
    "baidu_secret_key": "",
    "tencent_free_quota": 1000,
    "baidu_free_quota": 2000,
}


def load_config():
    if CONFIG_PATH.exists():
        try:
            CONFIG.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception:
            pass


def save_config():
    CONFIG_PATH.write_text(json.dumps(CONFIG, ensure_ascii=False, indent=2), encoding="utf-8")


load_config()


def auth(authorization: Optional[str]) -> dict:
    """通过持久化 token 解析当前用户。"""
    if not authorization:
        raise HTTPException(status_code=401, detail="请先登录")
    token = authorization.replace("Bearer ", "").strip()
    person_id = db.get_session_person_id(token)
    if not person_id:
        raise HTTPException(status_code=401, detail="登录已失效，请重新登录")
    person = db.get_person_by_id(person_id)
    if not person:
        raise HTTPException(status_code=401, detail="账号已被删除，请重新登录")
    role = person["role"]
    station_name = None
    if person.get("station_id"):
        conn = db.get_conn()
        try:
            row = conn.execute("SELECT name FROM stations WHERE id = ?",
                               (person["station_id"],)).fetchone()
            station_name = row["name"] if row else None
        finally:
            conn.close()
    return {
        "token": token,
        "id": person["id"],
        "name": person["name"],
        "role": role,
        "role_label": ROLE_LABELS.get(role, role),
        "station_id": person.get("station_id"),
        "station_name": station_name if role != ROLE_ADMIN else "全部检测站",
        "permissions": {
            "dashboard": role in (ROLE_ADMIN, ROLE_STATION),
            "export": role in (ROLE_ADMIN, ROLE_STATION),
            "manage_staff": role in (ROLE_ADMIN, ROLE_STATION),
            "delete_vehicle": role in (ROLE_ADMIN, ROLE_STATION),
            "manage_stations": role == ROLE_ADMIN,
            "manage_announce_library": role == ROLE_ADMIN,
            "manage_config": role == ROLE_ADMIN,
            "sync": role == ROLE_ADMIN,
        },
    }


def require_admin(authorization: Optional[str]) -> dict:
    """仅超级管理员（姓名固定为 ADMIN_NAME）可执行。"""
    sess = auth(authorization)
    if sess["name"] != ADMIN_NAME and sess["role"] != ROLE_ADMIN:
        raise HTTPException(status_code=403, detail="仅超级管理员可执行此操作")
    return sess


def require_station_admin(authorization: Optional[str]) -> dict:
    """超级管理员或检测站管理员可执行。"""
    sess = auth(authorization)
    if sess["role"] not in (ROLE_ADMIN, ROLE_STATION):
        raise HTTPException(status_code=403, detail="仅检测站管理员及以上可执行此操作")
    return sess


def require_staff(authorization: Optional[str]) -> dict:
    """登录即可（录入员及以上）。"""
    return auth(authorization)


def _is_admin(sess: dict) -> bool:
    return sess["role"] == ROLE_ADMIN or sess["name"] == ADMIN_NAME


def _manageable(sess: dict, target: dict) -> bool:
    """当前用户是否有权管理目标人员。

    超管：全部（但不能动自己）；
    站长：只能是本站的录入员或本站其他站长，且不能碰超管、不能跨站。
    """
    if target["id"] == sess.get("id"):
        return False
    if _is_admin(sess):
        return True
    if sess["role"] != ROLE_STATION:
        return False
    if target.get("role") == ROLE_ADMIN or target.get("name") == ADMIN_NAME:
        return False
    return target.get("station_id") == sess.get("station_id")


@app.get("/")
def index():
    return FileResponse(BASE_DIR / "static" / "index.html")


@app.get("/announce")
def announce_page():
    """站内公告查询页（独立窗口/手机全屏使用）。

    不依赖用户本机能否打开外网：数据由服务端向工信部接口取回，
    页面自动读取 ?q= 并立即查询，解决“点官方系统打不开”的问题。
    """
    return FileResponse(BASE_DIR / "static" / "announce.html")


# ---- 认证 ----
@app.post("/api/login")
def api_login(payload: dict):
    name = (payload.get("name") or "").strip()
    password = payload.get("password") or ""
    if not name or not password:
        raise HTTPException(status_code=400, detail="请输入姓名和密码")
    person = db.get_person_by_name(name)
    if not person:
        raise HTTPException(status_code=403, detail="姓名未在访问名单中，请联系管理员")
    # 管理员首次登录：设置密码
    if name == ADMIN_NAME and not person.get("password_hash"):
        db.set_person_password(person["id"], password)
        person = db.get_person_by_name(name)
    elif not db.verify_password(password, person.get("password_hash")):
        raise HTTPException(status_code=401, detail="密码错误")
    if person["role"] != ROLE_ADMIN and not person.get("station_id"):
        raise HTTPException(status_code=403, detail="该姓名尚未分配检测站，请联系管理员")
    token = db.create_session(person["id"])
    sess = auth("Bearer " + token)
    return sess


@app.get("/api/me")
def api_me(authorization: Optional[str] = Header(None)):
    return auth(authorization)


@app.post("/api/logout")
def api_logout(authorization: Optional[str] = Header(None)):
    token = (authorization or "").replace("Bearer ", "").strip()
    if token:
        db.delete_session(token)
    return {"ok": True}


# ---- 数据接口（按权限隔离）----
def _station_scope(sess: dict, station_id: str = ""):
    """解析检测站范围：员工强制本站，管理员可按参数筛选。"""
    if not _is_admin(sess):
        return sess["station_id"]
    if station_id:
        try:
            return int(station_id)
        except (ValueError, TypeError):
            return None
    return None


def _scoped_vehicles(sess: dict, q: str = "", station_id: str = "",
                     start: str = "", end: str = "") -> list:
    """按角色、检测站、关键字和时间范围取数，供列表/统计/导出共用。"""
    rows = db.list_vehicles(_station_scope(sess, station_id), q)
    if start or end:
        rows = analytics.filter_by_range(rows, start, end)
    return rows


@app.get("/api/meta")
def api_meta():
    """版本与能力探测，便于前端按需展示。"""
    return {"version": APP_VERSION, "developer": db.ADMIN_NAME,
            "formats": ["xlsx", "csv", "docx", "pdf", "json"]}


@app.get("/api/vehicles")
def api_list_vehicles(q: str = "", station_id: str = "",
                      start: str = "", end: str = "",
                      page: int = 0, size: int = 0,
                      authorization: Optional[str] = Header(None)):
    sess = auth(authorization)
    # 传 page/size 时在数据库层分页，只取当前页；不传时保持原数组格式兼容旧客户端。
    if page > 0 and size > 0 and not (start or end):
        items, total, cur_page, pages = db.query_vehicles(
            _station_scope(sess, station_id), q, page, size)
        return {"items": items, "total": total, "page": cur_page,
                "size": min(size, 500), "pages": pages}
    rows = _scoped_vehicles(sess, q, station_id, start, end)
    if page > 0 and size > 0:
        size = min(size, 500)
        total = len(rows)
        pages = max(1, (total + size - 1) // size)
        cur_page = min(max(1, page), pages)
        start_idx = (cur_page - 1) * size
        return {"items": rows[start_idx:start_idx + size], "total": total,
                "page": cur_page, "size": size, "pages": pages}
    return rows


@app.get("/api/vehicles/{vehicle_id}")
def api_get_vehicle(vehicle_id: int, authorization: Optional[str] = Header(None)):
    sess = auth(authorization)
    v = db.get_vehicle(vehicle_id)
    if not v:
        raise HTTPException(status_code=404, detail="记录不存在")
    if not _is_admin(sess) and v.get("station_id") != sess["station_id"]:
        raise HTTPException(status_code=403, detail="无权访问其他检测站的数据")
    return v


@app.post("/api/vehicles")
def api_create_vehicle(payload: dict, authorization: Optional[str] = Header(None)):
    sess = auth(authorization)
    data = dict(payload)
    data["recorder"] = sess["name"]
    if _is_admin(sess):
        # 超管可代任意检测站录入；未指定时落到其选择值，避免出现无站记录
        try:
            data["station_id"] = int(payload.get("station_id"))
        except (TypeError, ValueError):
            data["station_id"] = None
    else:
        data["station_id"] = sess["station_id"]
    return db.create_vehicle(data)


@app.put("/api/vehicles/{vehicle_id}")
def api_update_vehicle(vehicle_id: int, payload: dict, authorization: Optional[str] = Header(None)):
    sess = auth(authorization)
    existing = db.get_vehicle(vehicle_id)
    if not existing:
        raise HTTPException(status_code=404, detail="记录不存在")
    if not _is_admin(sess) and existing.get("station_id") != sess["station_id"]:
        raise HTTPException(status_code=403, detail="无权修改其他检测站的数据")
    data = dict(payload)
    data["editor"] = sess["name"]
    return db.update_vehicle(vehicle_id, data)


@app.delete("/api/vehicles/{vehicle_id}")
def api_delete_vehicle(vehicle_id: int, authorization: Optional[str] = Header(None)):
    # 删除属高风险操作：录入员不可删，站长只能删本站，超管不限
    sess = require_station_admin(authorization)
    existing = db.get_vehicle(vehicle_id)
    if not existing:
        raise HTTPException(status_code=404, detail="记录不存在")
    if not _is_admin(sess) and existing.get("station_id") != sess["station_id"]:
        raise HTTPException(status_code=403, detail="无权删除其他检测站的数据")
    if not db.delete_vehicle(vehicle_id):
        raise HTTPException(status_code=404, detail="记录不存在")
    return {"ok": True}


@app.get("/api/type-ranking")
def api_type_ranking(authorization: Optional[str] = Header(None)):
    """类型使用频率：非超管只统计本站，避免跨站数据外泄。"""
    sess = auth(authorization)
    sid = None if _is_admin(sess) else sess["station_id"]
    return db.type_usage_ranking(sid)


# ---- 统计分析 / 自动报告 / 多格式导出 ----
def _station_map() -> dict:
    return {s["id"]: s["name"] for s in db.list_stations()}


def _range_text(start: str, end: str) -> str:
    if start and end:
        return f"{start} 至 {end}"
    if start:
        return f"{start} 起"
    if end:
        return f"截至 {end}"
    return "全部数据"


@app.get("/api/stats/overview")
def api_stats_overview(q: str = "", station_id: str = "",
                       start: str = "", end: str = "",
                       authorization: Optional[str] = Header(None)):
    """看板数据：KPI、趋势、分布、质量与自动洞察，一次返回避免多次请求。

    统计结果按「数据版本 + 查询条件」缓存，重复打开看板不再重新计算；
    任何新增/修改/删除都会改变数据版本，缓存自动失效。
    """
    sess = require_station_admin(authorization)
    key = (db.data_stamp(), sess["role"], sess["station_id"], q, station_id, start, end)
    with _OV_CACHE_LOCK:
        cached = _OV_CACHE.get(key)
    if cached is not None:
        return cached
    rows = _scoped_vehicles(sess, q, station_id, start, end)
    overview = analytics.build_overview(rows, _station_map(), start, end)
    overview["version"] = APP_VERSION
    overview["scope"] = sess["station_name"]
    overview["can_export"] = True
    with _OV_CACHE_LOCK:
        if len(_OV_CACHE) > 64:
            _OV_CACHE.clear()
        _OV_CACHE[key] = overview
    return overview


@app.get("/api/export")
def api_export(fmt: str = "xlsx", q: str = "", station_id: str = "",
               start: str = "", end: str = "",
               authorization: Optional[str] = Header(None)):
    """导出当前筛选范围内的数据，格式可选 xlsx/csv/docx/pdf/json。

    导出会带走全量明细，属敏感操作：仅检测站管理员及以上可用，
    且站长只能导出本站数据（服务端强制，不依赖前端隐藏按钮）。
    """
    sess = require_station_admin(authorization)
    rows = _scoped_vehicles(sess, q, station_id, start, end)
    if not rows:
        raise HTTPException(status_code=400, detail="当前筛选范围内没有数据，无法导出")

    fmt = (fmt or "xlsx").lower().strip()
    if fmt not in ("xlsx", "csv", "docx", "pdf", "json"):
        raise HTTPException(status_code=400, detail="不支持的导出格式")

    overview = analytics.build_overview(rows, _station_map(), start, end)
    stamp = time.strftime("%Y%m%d_%H%M")
    title = f"车辆信息统计报告（{_range_text(start, end)}）"
    meta = {
        "title": title,
        "range_text": _range_text(start, end),
        "generated_at": overview["generated_at"],
        "count": str(len(rows)),
        "scope": sess["station_name"] or "",
    }

    try:
        if fmt == "csv":
            data = exporter.build_csv(rows)
            media = "text/csv; charset=utf-8"
        elif fmt == "xlsx":
            data = exporter.build_xlsx(rows, overview, meta)
            media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        elif fmt == "docx":
            data = exporter.build_docx(rows, overview, meta)
            media = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        elif fmt == "pdf":
            data = exporter.build_pdf(rows, overview, meta)
            media = "application/pdf"
        else:
            payload = {
                "generated_at": overview["generated_at"],
                "range": overview["range"],
                "scope": sess["station_name"],
                "count": len(rows),
                "summary": dict(analytics.summary_rows(overview)),
                "insights": overview["insights"],
                "quality": overview["quality"],
                "vehicles": rows,
            }
            data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            media = "application/json; charset=utf-8"
    except Exception as e:  # 生成失败时给出可读原因，而不是 500 堆栈
        raise HTTPException(status_code=500, detail=f"生成 {fmt.upper()} 失败：{e}")

    ext = "json" if fmt == "json" else fmt
    filename = f"车辆信息_{stamp}.{ext}"
    ascii_name = f"vehicles_{stamp}.{ext}"
    return Response(
        content=data,
        media_type=media,
        headers={
            "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; "
                                   f"filename*=UTF-8''{quote(filename)}",
            "Cache-Control": "no-store",
        },
    )


# ---- 行驶证 OCR 拍照识别（需登录，防止未授权消耗付费额度）----
@app.get("/api/ocr/status")
def api_ocr_status(authorization: Optional[str] = Header(None)):
    auth(authorization)
    usage = ocr.get_usage()
    return {
        "configured": bool(
            (CONFIG.get("ocr_secret_id") and CONFIG.get("ocr_secret_key"))
            or (CONFIG.get("baidu_api_key") and CONFIG.get("baidu_secret_key"))
        ),
        "provider": CONFIG.get("ocr_provider", "auto"),
        "tencent_ready": bool(CONFIG.get("ocr_secret_id") and CONFIG.get("ocr_secret_key")),
        "baidu_ready": bool(CONFIG.get("baidu_api_key") and CONFIG.get("baidu_secret_key")),
        "usage": usage,
        "quota": {
            "tencent": int(CONFIG.get("tencent_free_quota") or 0),
            "baidu": int(CONFIG.get("baidu_free_quota") or 0),
        },
    }


@app.post("/api/ocr/vehicle-license")
def api_ocr_vehicle_license(payload: dict, authorization: Optional[str] = Header(None)):
    auth(authorization)
    image_base64 = payload.get("image_base64") or ""
    # 兼容前端传入的 data:image/...;base64, 前缀
    if "," in image_base64 and image_base64.strip().startswith("data:"):
        image_base64 = image_base64.split(",", 1)[1]
    try:
        return ocr.recognize_license_auto(image_base64, CONFIG)
    except ocr.OCRError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/ocr/test")
def api_ocr_test(payload: dict, authorization: Optional[str] = Header(None)):
    """测试百度通道鉴权（只取 token，不消耗识别次数）。"""
    require_admin(authorization)
    provider = (payload or {}).get("provider") or "baidu"
    if provider != "baidu":
        raise HTTPException(status_code=400, detail="目前仅支持测试百度通道")
    if not (CONFIG.get("baidu_api_key") and CONFIG.get("baidu_secret_key")):
        raise HTTPException(status_code=400, detail="百度密钥未配置")
    try:
        ocr._baidu_token(CONFIG["baidu_api_key"], CONFIG["baidu_secret_key"])
        return {"ok": True, "message": "百度密钥有效，备用通道可用"}
    except ocr.OCRError as e:
        return {"ok": False, "message": str(e)}


# ---- 汽车公告查询 ----
@app.get("/api/announce/lookup")
def api_announce_lookup(q: str = "", vin: str = "",
                        authorization: Optional[str] = Header(None)):
    """按品牌型号/车辆型号查本地公告库，同时返回官方查询入口。"""
    auth(authorization)
    brand, model = announce.split_brand_model(q)
    key = announce.normalize_model(model or q)
    matches = db.lookup_announcements(key) if key else []
    if not matches and q:
        matches = db.lookup_announcements(announce.normalize_model(q))
    for m in matches:
        m.pop("id", None)
    return {
        "query": q,
        "brand": brand,
        "model": key,
        "matches": matches,
        "library_count": db.announcement_count(),
        "official": announce.official_links(model or q, vin),
    }


@app.get("/api/announce/online")
def api_announce_online(q: str = "", kind: str = "1", page: int = 1, size: int = 20,
                        authorization: Optional[str] = Header(None)):
    """在线调阅工信部公告（实时）。

    失败时返回 ok=False 与原因，前端据此提示并降级到本地库 / 官方跳转，
    绝不返回编造数据。
    """
    auth(authorization)
    q = (q or "").strip()
    if not q:
        raise HTTPException(status_code=400, detail="请输入车辆型号、品牌或生产企业")
    # 行驶证常见写法“别克牌SGM7151LAA1”，拆出型号再查，命中率更高
    _, model = announce.split_brand_model(q)
    keyword = model or q
    try:
        result = announce.online_query(keyword, kind=kind, page=page, size=size)
        result["query"] = q
        return result
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except announce.OnlineUnavailable as e:
        return {
            "ok": False,
            "query": q,
            "keyword": keyword,
            "reason": str(e),
            "official": announce.official_links(keyword, ""),
            "hint": "在线公告暂时不可用，可稍后重试，或点下方官方入口手动查询",
        }


@app.get("/api/announce/gallery")
def api_announce_gallery(model: str = "", q: str = "",
                         authorization: Optional[str] = Header(None)):
    """按公告型号调阅公告图册（出厂设计照片 + 公告参数）。"""
    auth(authorization)
    q = (q or model or "").strip()
    if not q:
        raise HTTPException(status_code=400, detail="请输入车辆型号，如 SQR6490CHEVT292")
    try:
        result = gallery.search(q)
        result["query_text"] = q
        return result
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except gallery.GalleryUnavailable as e:
        model = gallery.normalize_model(q)
        return {
            "ok": False,
            "query": model,
            "query_text": q,
            "items": [],
            "reason": str(e),
            "source_url": gallery.SEARCH_URL + "?ggxh=" + model,
            "hint": "公告图库暂时不可用，可稍后重试；也可点「公告原页」手动查询。",
        }


@app.get("/api/announce/gallery/detail")
def api_announce_gallery_detail(bh: str = "", authorization: Optional[str] = Header(None)):
    """取单条公告的详细参数与全部公告照片。"""
    auth(authorization)
    if not bh:
        raise HTTPException(status_code=400, detail="缺少公告编号")
    try:
        return gallery.detail(bh)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except gallery.GalleryUnavailable as e:
        return {"ok": False, "bh": bh, "reason": str(e), "fields": [], "images": []}


@app.get("/api/announce/gallery/photo")
def api_announce_gallery_photo(pc: str = "", pic: str = "", thum: int = 1):
    """公告照片代理。图片为公开公告数据，只允许本站缓存的固定来源。"""
    try:
        data, ctype = gallery.fetch_image(pc, pic, thum)
    except (ValueError, gallery.GalleryUnavailable):
        raise HTTPException(status_code=404, detail="图片不存在")
    return Response(content=data, media_type=ctype,
                    headers={"Cache-Control": "public, max-age=604800"})


@app.get("/api/announce/spec")
def api_announce_spec(model: str = "", q: str = "", vin: str = "", brand: str = "",
                      refresh: int = 0,
                      authorization: Optional[str] = Header(None)):
    """出厂参数聚合：本站库 → 人人佰服公告库（精确/变体/品牌内比对）→ 能耗库 → VIN 兜底。

    只填 brand 不填型号时，返回该品牌的车型清单供点选。
    前端「公告查询」栏只调这一个接口。refresh=1 跳过本地库强制联网重查。
    """
    auth(authorization)
    key = (q or model or "").strip()
    if not key and not (brand or "").strip():
        raise HTTPException(status_code=400,
                            detail="请输入公告型号（如 SQR6490CHEVT292）或中文品牌（如 别克牌）")
    try:
        return spec.query(key, vin=vin, refresh=bool(refresh), brand=(brand or "").strip())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/announce/brand")
def api_announce_brand(brand: str = "", page: int = 1,
                       authorization: Optional[str] = Header(None)):
    """按中文品牌列车型：人人佰服公告库支持只凭品牌查询，无需验证码。"""
    auth(authorization)
    name = (brand or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="请输入中文品牌，如 别克牌")
    try:
        return spec.query_brand(name, page=page)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/announce/manual")
def api_announce_manual(payload: dict, authorization: Optional[str] = Header(None)):
    """手工补录出厂参数：查不到的车型填一次，本站记住，下次自动带出。"""
    sess = auth(authorization)
    model = (payload.get("model") or "").strip()
    if not model:
        raise HTTPException(status_code=400, detail="请先填写公告型号")
    try:
        out = spec.save_manual(model, payload.get("fill") or {}, by=sess.get("name", ""),
                               vehicle_name=payload.get("vehicle_name") or "",
                               brand=payload.get("brand") or "")
        spec.invalidate(model)
        return out
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/vin/decode")
def api_vin_decode(payload: dict, authorization: Optional[str] = Header(None)):
    """VIN 兜底识别：产地、制造厂、年份、型号类别提示。"""
    auth(authorization)
    return vinfo.decode(payload.get("vin") or "", payload.get("model") or "")


@app.get("/api/announce/library")
def api_announce_library(keyword: str = "", limit: int = 30,
                         authorization: Optional[str] = Header(None)):
    """本站公告库：已沉淀的型号与参数。"""
    auth(authorization)
    items = annlib.search(keyword, max(1, min(limit, 100)))
    return {"items": items, "stats": annlib.stats()}


@app.post("/api/announce/library/import")
def api_announce_library_import(payload: dict, authorization: Optional[str] = Header(None)):
    """批量导入公告参数（Excel 转 JSON 行 / CSV 解析后的行）。仅管理员。"""
    sess = require_admin(authorization)
    rows = payload.get("rows") or []
    if not isinstance(rows, list) or not rows:
        raise HTTPException(status_code=400, detail="没有可导入的数据")
    if len(rows) > 20000:
        raise HTTPException(status_code=400, detail="单次最多导入 2 万行")
    out = annlib.import_rows(rows, by=sess.get("name", ""))
    spec.clear_cache()
    return out


@app.delete("/api/announce/library/{model}")
def api_announce_library_delete(model: str, authorization: Optional[str] = Header(None)):
    require_admin(authorization)
    n = annlib.remove(model)
    if not n:
        raise HTTPException(status_code=404, detail="公告库里没有该型号")
    spec.invalidate(model)
    return {"ok": True, "deleted": n}


@app.get("/api/announce/unmatched")
def api_announce_unmatched(limit: int = 50, authorization: Optional[str] = Header(None)):
    """查不到公告的型号清单，按查询次数排序，指导补录与导入。"""
    auth(authorization)
    return {"items": annlib.list_misses(max(1, min(limit, 200)))}



@app.post("/api/vecc/query")
def api_vecc_query(payload: dict, authorization: Optional[str] = Header(None)):
    """环保信息随车清单：输入 VIN 与发动机号，后端自动取后 6 位查询。

    官方页面要求手工输入「发动机编号后 6 位」和验证码；实测其验证码仅前端校验，
    真正提交的只有 vin + fdjh，因此这里直接调用公开接口，把后 6 位自动带上。
    """
    auth(authorization)
    vin = (payload.get("vin") or "").strip()
    engine = (payload.get("engine_number") or "").strip()
    if not vin:
        raise HTTPException(status_code=400, detail="请先填写车辆识别代号（VIN）")
    return vecc.query(vin, engine)


# ---- 意见专栏 ----
@app.get("/api/feedback/meta")
def api_feedback_meta(authorization: Optional[str] = Header(None)):
    """专栏说明、联系方式与标语；登录后可见，避免公网爬取。"""
    sess = auth(authorization)
    return {
        "contact": feedback.CONTACT,
        "categories": feedback.CATEGORIES,
        "is_admin": feedback.is_admin(sess),
        "unread": feedback.unread_count(sess),
    }


@app.get("/api/feedback/threads")
def api_feedback_threads(status: str = "", authorization: Optional[str] = Header(None)):
    sess = auth(authorization)
    return {"items": feedback.list_threads(sess, status),
            "unread": feedback.unread_count(sess),
            "is_admin": feedback.is_admin(sess)}


@app.post("/api/feedback/threads")
def api_feedback_create(payload: dict, authorization: Optional[str] = Header(None)):
    sess = auth(authorization)
    try:
        thread = feedback.create_thread(sess, payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "thread": thread, "unread": feedback.unread_count(sess)}


@app.get("/api/feedback/threads/{thread_id}")
def api_feedback_thread(thread_id: int, after: int = 0, wait: float = 0,
                        authorization: Optional[str] = Header(None)):
    """会话详情；after 传上次最大消息 id，只取增量。

    wait>0 时走长轮询：没有新消息就挂住最多 wait 秒（上限 25），
    有新消息立刻返回，做到「对方一发、这边就到」，又不必上 WebSocket。
    """
    sess = auth(authorization)
    thread = feedback.get_thread(thread_id)
    if not thread:
        raise HTTPException(status_code=404, detail="会话不存在")
    if not feedback.can_access(sess, thread):
        raise HTTPException(status_code=403, detail="无权查看该会话")
    if wait and after > 0:
        messages = feedback.list_messages_wait(thread_id, after, wait)
    else:
        messages = feedback.list_messages(thread_id, after)
    if after <= 0:
        feedback.mark_read(thread_id, sess)
        thread = feedback.get_thread(thread_id) or thread
    return {"thread": thread, "messages": messages,
            "typing": feedback.typing_peers(thread_id, sess),
            "unread": feedback.unread_count(sess), "is_admin": feedback.is_admin(sess)}


@app.post("/api/feedback/typing")
def api_feedback_typing(payload: dict, authorization: Optional[str] = Header(None)):
    """记录「正在输入」，会话另一方拉取时可见，5 秒后自动失效。"""
    sess = auth(authorization)
    thread_id = int(payload.get("thread_id") or 0)
    if not thread_id:
        return {"ok": False}
    thread = feedback.get_thread(thread_id)
    if not thread or not feedback.can_access(sess, thread):
        return {"ok": False}
    feedback.touch_typing(thread_id, sess)
    return {"ok": True}


@app.post("/api/feedback/threads/{thread_id}/messages")
def api_feedback_reply(thread_id: int, payload: dict,
                       authorization: Optional[str] = Header(None)):
    sess = auth(authorization)
    thread = feedback.get_thread(thread_id)
    if not thread:
        raise HTTPException(status_code=404, detail="会话不存在")
    if not feedback.can_access(sess, thread):
        raise HTTPException(status_code=403, detail="无权回复该会话")
    try:
        msg = feedback.add_message(thread, sess, payload.get("body") or "")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "message": msg,
            "thread": feedback.get_thread(thread_id),
            "unread": feedback.unread_count(sess)}


@app.post("/api/feedback/threads/{thread_id}/read")
def api_feedback_read(thread_id: int, authorization: Optional[str] = Header(None)):
    """把会话标记为已读。轮询到新消息且用户正在看该会话时调用。"""
    sess = auth(authorization)
    thread = feedback.get_thread(thread_id)
    if not thread:
        raise HTTPException(status_code=404, detail="会话不存在")
    if not feedback.can_access(sess, thread):
        raise HTTPException(status_code=403, detail="无权操作该会话")
    feedback.mark_read(thread_id, sess)
    return {"ok": True, "unread": feedback.unread_count(sess)}


@app.post("/api/feedback/threads/{thread_id}/close")
def api_feedback_close(thread_id: int, payload: Optional[dict] = None,
                       authorization: Optional[str] = Header(None)):
    sess = auth(authorization)
    thread = feedback.get_thread(thread_id)
    if not thread:
        raise HTTPException(status_code=404, detail="会话不存在")
    if not feedback.is_admin(sess):
        raise HTTPException(status_code=403, detail="仅超级管理员可结单")
    closed = True if payload is None else bool(payload.get("closed", True))
    feedback.close_thread(thread_id, sess, closed)
    return {"ok": True, "thread": feedback.get_thread(thread_id)}


@app.get("/api/feedback/unread")
def api_feedback_unread(authorization: Optional[str] = Header(None)):
    sess = auth(authorization)
    return {"unread": feedback.unread_count(sess)}


@app.get("/api/announce/stats")
def api_announce_stats(authorization: Optional[str] = Header(None)):
    auth(authorization)
    entry = announce.available_entry()
    return {"count": db.announcement_count(),
            "official_url": (entry or {}).get("url") or announce.MIIT_URL,
            "official_name": (entry or {}).get("name") or announce.MIIT_HOME,
            "official_ms": (entry or {}).get("ms", 0),
            "online_available": True,
            "inapp_url": "/announce",
            "online_source": "工信部中国汽车能源消耗量查询"}


@app.get("/api/announce/endpoints")
def api_announce_endpoints(authorization: Optional[str] = Header(None),
                           force: int = 0):
    """官方入口可达性。前端据此自动选择能打开的地址，避免跳到死链。"""
    auth(authorization)
    items = announce.probe_endpoints(force=bool(force))
    best = next((x for x in items if x.get("ok")), None)
    return {
        "items": items,
        "best": best,
        "inapp": {"name": "站内公告查询", "url": "/announce"},
        "legacy": {"url": announce.MIIT_LEGACY, "note": "旧公告系统域名已停用，不要作为主入口"},
    }


@app.get("/api/announce/template")
def api_announce_template(authorization: Optional[str] = Header(None)):
    require_admin(authorization)
    return {"filename": "汽车公告库导入模板.csv", "content": announce.template_csv()}


@app.post("/api/announce/import")
def api_announce_import(payload: dict, authorization: Optional[str] = Header(None)):
    require_admin(authorization)
    text = (payload or {}).get("csv") or ""
    if not text.strip():
        raise HTTPException(status_code=400, detail="未收到文件内容")
    if len(text) > 8 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="文件超过 8MB，请拆分后分批导入")
    try:
        rows = announce.parse_csv(text)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    inserted, updated, skipped = db.upsert_announcements(rows)
    return {"ok": True, "inserted": inserted, "updated": updated,
            "skipped": skipped, "total": db.announcement_count()}


@app.post("/api/announce/clear")
def api_announce_clear(authorization: Optional[str] = Header(None)):
    require_admin(authorization)
    return {"ok": True, "deleted": db.clear_announcements()}


# ---- 检测站 ----
@app.get("/api/stations")
def api_list_stations(authorization: Optional[str] = Header(None)):
    """超管看全部；站长只看本站（用于表单展示，不泄露其他站信息）。"""
    sess = auth(authorization)
    all_st = db.list_stations()
    if _is_admin(sess):
        return all_st
    return [x for x in all_st if x["id"] == sess.get("station_id")]


@app.post("/api/stations")
def api_add_station(payload: dict, authorization: Optional[str] = Header(None)):
    require_admin(authorization)
    station = db.add_station(payload.get("name"))
    if not station:
        raise HTTPException(status_code=400, detail="检测站名称为空或已存在")
    return station


@app.delete("/api/stations/{station_id}")
def api_delete_station(station_id: int, authorization: Optional[str] = Header(None)):
    require_admin(authorization)
    if not db.delete_station(station_id):
        raise HTTPException(status_code=404, detail="检测站不存在")
    return {"ok": True}


# ---- 人员与密码（超管全站，站长限本站）----
VALID_ROLES = (ROLE_STATION, ROLE_STAFF)


@app.get("/api/persons")
def api_list_persons(authorization: Optional[str] = Header(None)):
    sess = require_station_admin(authorization)
    persons = db.list_persons()
    if _is_admin(sess):
        return persons
    # 站长只看到本站成员，且不显示超管
    return [p for p in persons
            if p.get("station_id") == sess.get("station_id") and p.get("role") != ROLE_ADMIN]


@app.post("/api/persons")
def api_add_person(payload: dict, authorization: Optional[str] = Header(None)):
    sess = require_station_admin(authorization)
    name = (payload.get("name") or "").strip()
    if name == ADMIN_NAME:
        raise HTTPException(status_code=400, detail="该姓名已保留给超级管理员")
    password = payload.get("password") or ""
    if len(password) < 4:
        raise HTTPException(status_code=400, detail="登录密码至少 4 位")
    role = payload.get("role") or ROLE_STAFF
    if role not in VALID_ROLES:
        raise HTTPException(status_code=400, detail="角色只能是检测站管理员或录入员")
    if _is_admin(sess):
        try:
            station_id = int(payload.get("station_id"))
        except (ValueError, TypeError):
            raise HTTPException(status_code=400, detail="请选择检测站")
    else:
        # 站长只能在本站建号，忽略任何跨站参数
        station_id = sess.get("station_id")
    person = db.add_person(name, station_id, password, role)
    if not person:
        raise HTTPException(status_code=400, detail="姓名为空或已被使用")
    person.pop("password_hash", None)
    return person


@app.post("/api/persons/bootstrap-station-admins")
def api_bootstrap_station_admins(authorization: Optional[str] = Header(None)):
    """为尚无管理员的检测站，把最早加入的员工提升为检测站管理员。

    仅超管可用；已有站长的检测站不动，避免覆盖人工设置。
    """
    require_admin(authorization)
    stations = db.list_stations()
    persons = db.list_persons()
    promoted, skipped = [], []
    for st in stations:
        members = [p for p in persons if p.get("station_id") == st["id"]
                   and p.get("role") != ROLE_ADMIN]
        if any(p.get("role") == ROLE_STATION for p in members):
            skipped.append({"station": st["name"], "reason": "已有管理员"})
            continue
        if not members:
            skipped.append({"station": st["name"], "reason": "暂无人员"})
            continue
        first = sorted(members, key=lambda p: p["id"])[0]
        if db.update_person(first["id"], ROLE_STATION, st["id"]):
            promoted.append({"station": st["name"], "name": first["name"]})
        else:
            skipped.append({"station": st["name"], "reason": "更新失败"})
    return {"ok": True, "promoted": promoted, "skipped": skipped}


@app.put("/api/persons/{person_id}")
def api_update_person(person_id: int, payload: dict,
                      authorization: Optional[str] = Header(None)):
    """改角色或调整所属检测站。站长仅能改本站普通成员的角色。"""
    sess = require_station_admin(authorization)
    target = db.get_person_by_id(person_id)
    if not target:
        raise HTTPException(status_code=404, detail="人员不存在")
    if not _manageable(sess, target):
        raise HTTPException(status_code=403, detail="无权修改该账号")
    role = (payload.get("role") or "").strip()
    if role and role not in VALID_ROLES:
        raise HTTPException(status_code=400, detail="角色只能是检测站管理员或录入员")
    station_id = target.get("station_id")
    if _is_admin(sess) and payload.get("station_id") not in (None, ""):
        try:
            station_id = int(payload.get("station_id"))
        except (ValueError, TypeError):
            raise HTTPException(status_code=400, detail="检测站不合法")
    if not role and station_id == target.get("station_id"):
        raise HTTPException(status_code=400, detail="没有需要修改的内容")
    if not db.update_person(person_id, role or target["role"], station_id):
        raise HTTPException(status_code=400, detail="修改失败")
    person = db.get_person_by_id(person_id) or {}
    person.pop("password_hash", None)
    return person


@app.post("/api/persons/{person_id}/password")
def api_change_password(person_id: int, payload: dict,
                        authorization: Optional[str] = Header(None)):
    sess = require_station_admin(authorization)
    target = db.get_person_by_id(person_id)
    if not target:
        raise HTTPException(status_code=404, detail="人员不存在")
    if not _manageable(sess, target):
        raise HTTPException(status_code=403, detail="无权修改该账号密码")
    password = payload.get("password") or ""
    if len(password) < 4:
        raise HTTPException(status_code=400, detail="密码至少 4 位")
    if not db.set_person_password(person_id, password):
        raise HTTPException(status_code=404, detail="人员不存在")
    return {"ok": True}


@app.delete("/api/persons/{person_id}")
def api_delete_person(person_id: int, authorization: Optional[str] = Header(None)):
    sess = require_station_admin(authorization)
    target = db.get_person_by_id(person_id)
    if not target:
        raise HTTPException(status_code=404, detail="人员不存在")
    if target.get("role") == ROLE_ADMIN or target.get("name") == ADMIN_NAME:
        raise HTTPException(status_code=400, detail="超级管理员账号不可删除")
    if not _manageable(sess, target):
        raise HTTPException(status_code=403, detail="无权删除该账号")
    if not db.delete_person(person_id):
        raise HTTPException(status_code=404, detail="人员不存在")
    return {"ok": True}


# ---- GitHub 同步（管理员）----
@app.get("/api/config")
def api_get_config(authorization: Optional[str] = Header(None)):
    require_admin(authorization)
    # 只返回「是否已配置」，不回显任何密钥片段：
    # 片段回显会在截图、录屏、共享屏幕时泄露真实凭据的一部分。
    safe = dict(CONFIG)
    for key in ("github_token", "ocr_secret_id", "ocr_secret_key",
                "baidu_api_key", "baidu_secret_key"):
        value = safe.get(key) or ""
        safe[key] = ""
        safe[key + "_set"] = bool(value)
    safe["ocr_usage"] = ocr.get_usage()
    return safe


@app.post("/api/config")
def api_set_config(payload: dict, authorization: Optional[str] = Header(None)):
    require_admin(authorization)
    for key in ("github_token", "github_owner", "github_repo", "github_branch",
                "ocr_secret_id", "ocr_secret_key", "ocr_region",
                "ocr_provider", "baidu_api_key", "baidu_secret_key"):
        if key in payload:
            CONFIG[key] = payload[key]
            if key in ("baidu_api_key", "baidu_secret_key"):
                ocr.reset_baidu_token()  # 换密钥后作废旧 token
    for key in ("tencent_free_quota", "baidu_free_quota"):
        if key in payload:
            try:
                CONFIG[key] = max(0, int(payload[key]))
            except (ValueError, TypeError):
                pass
    if "auto_sync" in payload:
        CONFIG["auto_sync"] = bool(payload["auto_sync"])
    if "sync_interval_minutes" in payload:
        try:
            CONFIG["sync_interval_minutes"] = max(1, int(payload["sync_interval_minutes"]))
        except (ValueError, TypeError):
            pass
    save_config()
    return api_get_config(authorization)


@app.post("/api/sync/push")
def api_sync_push(authorization: Optional[str] = Header(None)):
    require_admin(authorization)
    if not all([CONFIG["github_token"], CONFIG["github_owner"], CONFIG["github_repo"]]):
        raise HTTPException(status_code=400, detail="GitHub 同步配置不完整")
    vehicles = db.export_all()
    try:
        result = sync.push_to_github(
            vehicles, CONFIG["github_owner"], CONFIG["github_repo"],
            CONFIG["github_token"], CONFIG["github_branch"],
        )
        return {"ok": True, "count": len(vehicles), "result": result.get("content", {})}
    except sync.SyncError as e:
        raise HTTPException(status_code=502, detail=str(e))


@app.post("/api/sync/pull")
def api_sync_pull(authorization: Optional[str] = Header(None)):
    require_admin(authorization)
    if not all([CONFIG["github_token"], CONFIG["github_owner"], CONFIG["github_repo"]]):
        raise HTTPException(status_code=400, detail="GitHub 同步配置不完整")
    try:
        vehicles = sync.pull_from_github(
            CONFIG["github_owner"], CONFIG["github_repo"],
            CONFIG["github_token"], CONFIG["github_branch"],
        )
    except sync.SyncError as e:
        raise HTTPException(status_code=502, detail=str(e))
    db.replace_all(vehicles)
    return {"ok": True, "count": len(vehicles)}


def sync_worker():
    """后台自动同步：按配置的分钟间隔推送，配置变更即时生效。"""
    last_sync = 0.0
    while True:
        time.sleep(5)  # 细粒度轮询，便于配置修改后快速生效
        if not (CONFIG.get("auto_sync") and all([
            CONFIG["github_token"], CONFIG["github_owner"], CONFIG["github_repo"]
        ])):
            continue
        try:
            interval = max(1, int(CONFIG.get("sync_interval_minutes", 10))) * 60
        except (ValueError, TypeError):
            interval = 600
        now = time.time()
        if now - last_sync >= interval:
            try:
                sync.push_to_github(
                    db.export_all(), CONFIG["github_owner"], CONFIG["github_repo"],
                    CONFIG["github_token"], CONFIG["github_branch"],
                )
                last_sync = now
            except Exception:
                pass  # 同步失败不影响主服务，下一轮重试


threading.Thread(target=sync_worker, daemon=True).start()

app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
