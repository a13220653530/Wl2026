"""意见专栏：用户与超级管理员刘子才的站内即时沟通。

设计原则：
- 一个用户可开多个主题，每个主题是一个会话（thread），消息按时间追加；
- 普通用户只看自己的会话，超级管理员（姓名固定刘子才）看全部并可回复；
- 未读用两个计数列（admin_unread / user_unread）维护，前端轮询增量拉取，
  不引入 WebSocket，部署简单、断网恢复后也不会丢消息；
- 联系方式与标语由后端统一返回，前端不硬编码，便于后续修改。
"""
from __future__ import annotations

import threading
import time
from typing import Any, Dict, List, Optional

import database as db

ADMIN_NAME = db.ADMIN_NAME

CATEGORIES = ["意见建议", "功能需求", "数据纠错", "使用问题", "其他"]

CONTACT = {
    "admin": ADMIN_NAME,
    "role": "超级管理员",
    "wechat": "a132220653530",
    "qq": "463841850",
    "email": "463841850@qq.com",
    "slogan": "您的每个意见和建议，对我们来说都是一笔非常宝贵的财富",
    "hours": "工作日 08:00–18:00，其他时间留言也会看到",
}

MAX_TITLE = 60
MAX_BODY = 2000


def init_tables() -> None:
    conn = db.get_conn()
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS feedback_threads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                person_id INTEGER,
                person_name TEXT,
                station_id INTEGER,
                station_name TEXT,
                category TEXT,
                title TEXT,
                contact TEXT,
                status TEXT DEFAULT 'open',
                created_at TEXT,
                updated_at TEXT,
                last_body TEXT,
                last_sender TEXT,
                last_role TEXT,
                last_at TEXT,
                admin_unread INTEGER DEFAULT 0,
                user_unread INTEGER DEFAULT 0
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS feedback_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                thread_id INTEGER,
                sender_id INTEGER,
                sender_name TEXT,
                sender_role TEXT,
                body TEXT,
                created_at TEXT
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_fb_thread ON feedback_messages(thread_id, id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_fb_person ON feedback_threads(person_id)")
        conn.commit()
    finally:
        conn.close()


def is_admin(person: Dict[str, Any]) -> bool:
    return bool(person) and (person.get("name") == ADMIN_NAME or person.get("role") == "admin")


def _row(r) -> Dict[str, Any]:
    return {k: r[k] for k in r.keys()}


def create_thread(person: Dict[str, Any], data: Dict[str, Any]) -> Dict[str, Any]:
    title = (data.get("title") or "").strip()[:MAX_TITLE]
    body = (data.get("content") or "").strip()[:MAX_BODY]
    if not body:
        raise ValueError("请填写意见内容")
    if not title:
        title = body[:24] + ("…" if len(body) > 24 else "")
    category = (data.get("category") or "意见建议").strip()
    if category not in CATEGORIES:
        category = "其他"
    contact = (data.get("contact") or "").strip()[:80]
    now = db.now_beijing()
    conn = db.get_conn()
    try:
        cur = conn.execute("""
            INSERT INTO feedback_threads
              (person_id, person_name, station_id, station_name, category, title,
               contact, status, created_at, updated_at, last_body, last_sender,
               last_role, last_at, admin_unread, user_unread)
            VALUES (?,?,?,?,?,?,?, 'open', ?,?,?,?,?,?,1,0)
        """, (person.get("id"), person.get("name"), person.get("station_id"),
              person.get("station_name") or "", category, title, contact,
              now, now, body, person.get("name"), person.get("role"), now))
        tid = cur.lastrowid
        conn.execute("""
            INSERT INTO feedback_messages (thread_id, sender_id, sender_name, sender_role, body, created_at)
            VALUES (?,?,?,?,?,?)
        """, (tid, person.get("id"), person.get("name"), person.get("role"), body, now))
        conn.commit()
        return get_thread(tid) or {}
    finally:
        conn.close()


def get_thread(thread_id: int) -> Optional[Dict[str, Any]]:
    conn = db.get_conn()
    try:
        r = conn.execute("SELECT * FROM feedback_threads WHERE id = ?", (thread_id,)).fetchone()
        return _row(r) if r else None
    finally:
        conn.close()


def can_access(person: Dict[str, Any], thread: Dict[str, Any]) -> bool:
    if is_admin(person):
        return True
    return thread.get("person_id") == person.get("id")


def list_threads(person: Dict[str, Any], status: str = "") -> List[Dict[str, Any]]:
    conn = db.get_conn()
    try:
        sql = "SELECT * FROM feedback_threads"
        args: List[Any] = []
        where = []
        if not is_admin(person):
            where.append("person_id = ?")
            args.append(person.get("id"))
        if status in ("open", "closed"):
            where.append("status = ?")
            args.append(status)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY COALESCE(last_at, created_at) DESC, id DESC LIMIT 200"
        rows = [_row(r) for r in conn.execute(sql, args).fetchall()]
        for r in rows:
            r["unread"] = r["admin_unread"] if is_admin(person) else r["user_unread"]
        return rows
    finally:
        conn.close()


def list_messages(thread_id: int, after_id: int = 0) -> List[Dict[str, Any]]:
    conn = db.get_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM feedback_messages WHERE thread_id = ? AND id > ? ORDER BY id ASC",
            (thread_id, max(0, after_id))).fetchall()
        return [_row(r) for r in rows]
    finally:
        conn.close()


def add_message(thread: Dict[str, Any], person: Dict[str, Any], body: str) -> Dict[str, Any]:
    text = (body or "").strip()[:MAX_BODY]
    if not text:
        raise ValueError("消息不能为空")
    now = db.now_beijing()
    admin = is_admin(person)
    conn = db.get_conn()
    try:
        cur = conn.execute("""
            INSERT INTO feedback_messages (thread_id, sender_id, sender_name, sender_role, body, created_at)
            VALUES (?,?,?,?,?,?)
        """, (thread["id"], person.get("id"), person.get("name"), person.get("role"), text, now))
        if admin:
            conn.execute("""
                UPDATE feedback_threads SET last_body=?, last_sender=?, last_role=?, last_at=?,
                    updated_at=?, user_unread=user_unread+1, status='open' WHERE id=?
            """, (text, person.get("name"), person.get("role"), now, now, thread["id"]))
        else:
            conn.execute("""
                UPDATE feedback_threads SET last_body=?, last_sender=?, last_role=?, last_at=?,
                    updated_at=?, admin_unread=admin_unread+1, status='open' WHERE id=?
            """, (text, person.get("name"), person.get("role"), now, now, thread["id"]))
        conn.commit()
        r = conn.execute("SELECT * FROM feedback_messages WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _row(r)
    finally:
        conn.close()


def mark_read(thread_id: int, person: Dict[str, Any]) -> None:
    conn = db.get_conn()
    try:
        if is_admin(person):
            conn.execute("UPDATE feedback_threads SET admin_unread = 0 WHERE id = ?", (thread_id,))
        else:
            conn.execute("UPDATE feedback_threads SET user_unread = 0 WHERE id = ? AND person_id = ?",
                         (thread_id, person.get("id")))
        conn.commit()
    finally:
        conn.close()


def close_thread(thread_id: int, person: Dict[str, Any], closed: bool = True) -> bool:
    if not is_admin(person):
        return False
    conn = db.get_conn()
    try:
        conn.execute("UPDATE feedback_threads SET status=?, updated_at=? WHERE id=?",
                     ("closed" if closed else "open", db.now_beijing(), thread_id))
        conn.commit()
        return True
    finally:
        conn.close()


def unread_count(person: Dict[str, Any]) -> int:
    conn = db.get_conn()
    try:
        if is_admin(person):
            r = conn.execute("SELECT COALESCE(SUM(admin_unread),0) AS n FROM feedback_threads").fetchone()
        else:
            r = conn.execute("SELECT COALESCE(SUM(user_unread),0) AS n FROM feedback_threads WHERE person_id = ?",
                             (person.get("id"),)).fetchone()
        return int(r["n"] or 0)
    finally:
        conn.close()


# ---- 即时感增强：长轮询 + 正在输入 ----

_TYPING: Dict[tuple, tuple] = {}      # (thread_id, person_id) -> (ts, name)
_TYPING_LOCK = threading.Lock()
TYPING_TTL = 5.0                      # 5 秒内有输入动作才算「正在输入」


def list_messages_wait(thread_id: int, after_id: int = 0, wait: float = 0.0) -> List[Dict[str, Any]]:
    """长轮询：没有新消息就挂住最多 wait 秒，有新消息立刻返回。

    比固定 4 秒轮询延迟更低（新消息通常 0.3 秒内到达），又不用引入 WebSocket，
    断网、休眠、代理层都能正常工作。
    """
    wait = max(0.0, min(float(wait or 0), 25.0))
    if wait <= 0:
        return list_messages(thread_id, after_id)
    deadline = time.time() + wait
    while True:
        rows = list_messages(thread_id, after_id)
        if rows or time.time() >= deadline:
            return rows
        time.sleep(0.35)


def touch_typing(thread_id: int, person: Dict[str, Any]) -> None:
    if not thread_id or not person:
        return
    with _TYPING_LOCK:
        _TYPING[(int(thread_id), int(person.get("id") or 0))] = (
            time.time(), person.get("name") or "")


def typing_peers(thread_id: int, viewer: Dict[str, Any]) -> List[str]:
    """返回此刻正在该会话输入的其他人的名字（不含自己）。"""
    now = time.time()
    me = int((viewer or {}).get("id") or 0)
    names: List[str] = []
    with _TYPING_LOCK:
        for (tid, pid), (ts, name) in list(_TYPING.items()):
            if now - ts > TYPING_TTL:
                _TYPING.pop((tid, pid), None)
                continue
            if tid == int(thread_id) and pid != me and name:
                names.append(name)
    return names
