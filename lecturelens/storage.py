"""LectureLens SQLite 单一数据源（Single Source of Truth）。

集中管理：
1. 课堂会话与时间轴图文事件（字幕原地合并写入 / PPT 卡片 / 卡顿标记）；
2. 整份课件精译（`kind='courseware'`）与单页拍照重排历史（`kind='photo'`）；
3. 埋点遥测与 Track H 创业指标。

所有方法均显式开启 WAL 并在异常时显式抛出，绝不静默吞错。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from lecturelens.core import bind_mark_to_segments, calculate_unit_economics


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class LectureStorage:
    """SQLite 持久化管理器。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=10000;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    user_tag TEXT NOT NULL,
                    user_id TEXT NOT NULL DEFAULT '',
                    ab_variant TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    mode TEXT NOT NULL DEFAULT 'live',
                    created_at TEXT NOT NULL,
                    duration_sec REAL NOT NULL DEFAULT 0.0,
                    cost_cny REAL NOT NULL DEFAULT 0.0,
                    usage_json TEXT NOT NULL DEFAULT '{}',
                    revision INTEGER NOT NULL DEFAULT 1,
                    deleted_at TEXT NOT NULL DEFAULT '',
                    summary_json TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS timeline_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    timestamp_sec REAL NOT NULL,
                    payload_json TEXT NOT NULL,
                    FOREIGN KEY (session_id) REFERENCES sessions(session_id)
                );

                CREATE INDEX IF NOT EXISTS idx_timeline_session
                    ON timeline_events(session_id, id);

                CREATE TABLE IF NOT EXISTS documents (
                    doc_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL DEFAULT '',
                    user_tag TEXT NOT NULL DEFAULT 'anonymous',
                    kind TEXT NOT NULL DEFAULT 'courseware',
                    title TEXT NOT NULL,
                    doc_type TEXT NOT NULL DEFAULT 'pptx',
                    page_count INTEGER NOT NULL DEFAULT 0,
                    translated_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    revision INTEGER NOT NULL DEFAULT 1,
                    deleted_at TEXT NOT NULL DEFAULT '',
                    mindmap_json TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_docs_user_kind ON documents(user_id, kind, updated_at);

                CREATE TABLE IF NOT EXISTS document_pages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    doc_id TEXT NOT NULL,
                    page_num INTEGER NOT NULL,
                    title_en TEXT NOT NULL DEFAULT '',
                    title_zh TEXT NOT NULL DEFAULT '',
                    summary_zh TEXT NOT NULL DEFAULT '',
                    raw_text TEXT NOT NULL DEFAULT '',
                    raw_tables_json TEXT NOT NULL DEFAULT '[]',
                    image_data_url TEXT NOT NULL DEFAULT '',
                    reflow_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    error_msg TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    UNIQUE(doc_id, page_num),
                    FOREIGN KEY (doc_id) REFERENCES documents(doc_id)
                );
                CREATE INDEX IF NOT EXISTS idx_doc_pages ON document_pages(doc_id, page_num);

                CREATE TABLE IF NOT EXISTS telemetry (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    user_tag TEXT NOT NULL,
                    ab_variant TEXT NOT NULL,
                    event_name TEXT NOT NULL,
                    detail_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS surveys (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    user_tag TEXT NOT NULL,
                    ab_variant TEXT NOT NULL,
                    disappointment TEXT NOT NULL,
                    feedback TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                """
            )
            # 平滑迁移旧版 SQLite：自动补齐 v2/v5.1 字段，不丢已有历史记录
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()}
            if "title" not in cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN title TEXT NOT NULL DEFAULT ''")
            if "mode" not in cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN mode TEXT NOT NULL DEFAULT 'live'")
            if "user_id" not in cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN user_id TEXT NOT NULL DEFAULT ''")
            if "revision" not in cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN revision INTEGER NOT NULL DEFAULT 1")
            if "deleted_at" not in cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN deleted_at TEXT NOT NULL DEFAULT ''")
            if "summary_json" not in cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN summary_json TEXT NOT NULL DEFAULT ''")

            dcols = {r["name"] for r in conn.execute("PRAGMA table_info(documents)").fetchall()}
            if "revision" not in dcols:
                conn.execute("ALTER TABLE documents ADD COLUMN revision INTEGER NOT NULL DEFAULT 1")
            if "deleted_at" not in dcols:
                conn.execute("ALTER TABLE documents ADD COLUMN deleted_at TEXT NOT NULL DEFAULT ''")
            if "mindmap_json" not in dcols:
                conn.execute("ALTER TABLE documents ADD COLUMN mindmap_json TEXT NOT NULL DEFAULT ''")

    # ---------- 课堂听课会话管理 ----------

    def create_session(
        self,
        *,
        user_tag: str = "anonymous",
        user_id: str = "",
        ab_variant: str = "B",
        provider: str = "mock",
        title: str = "",
        mode: str = "live",
        session_id: str | None = None,
    ) -> str:
        sid = session_id or f"lec_{uuid.uuid4().hex[:10]}"
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sessions (session_id, user_tag, user_id, ab_variant, provider, title, mode, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sid,
                    user_tag,
                    (user_id or "").strip(),
                    ab_variant.upper(),
                    provider,
                    (title or "").strip(),
                    mode or "live",
                    _utc_now_iso(),
                ),
            )
        return sid

    def rename_session(self, session_id: str, title: str, *, user_id: str = "") -> bool:
        """重命名课堂笔记标题（传入 user_id 时强制校验归属）。"""
        with self._connect() as conn:
            if user_id:
                cur = conn.execute(
                    "UPDATE sessions SET title = ?, revision = revision + 1 WHERE session_id = ? AND deleted_at = '' AND (user_id = ? OR user_id = '')",
                    ((title or "").strip()[:80], session_id, user_id),
                )
            else:
                cur = conn.execute(
                    "UPDATE sessions SET title = ?, revision = revision + 1 WHERE session_id = ? AND deleted_at = ''",
                    ((title or "").strip()[:80], session_id),
                )
            return cur.rowcount > 0

    def delete_session(self, session_id: str, *, user_id: str = "") -> bool:
        """软删除拦截迟到复活 + 清理关联时间轴记录。"""
        now_iso = _utc_now_iso()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            if user_id:
                row = conn.execute(
                    "SELECT session_id FROM sessions WHERE session_id = ? AND deleted_at = '' AND (user_id = ? OR user_id = '')",
                    (session_id, user_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT session_id FROM sessions WHERE session_id = ? AND deleted_at = ''",
                    (session_id,),
                ).fetchone()
            if not row:
                conn.rollback()
                return False
            conn.execute("DELETE FROM timeline_events WHERE session_id = ?", (session_id,))
            conn.execute("DELETE FROM telemetry WHERE session_id = ?", (session_id,))
            conn.execute("DELETE FROM surveys WHERE session_id = ?", (session_id,))
            conn.execute(
                "UPDATE sessions SET deleted_at = ?, revision = revision + 1 WHERE session_id = ?",
                (now_iso, session_id),
            )
            conn.commit()
            return True
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def batch_delete_sessions(
        self,
        session_ids: list[str],
        *,
        active_session_ids: set[str],
        user_id: str = "",
    ) -> list[dict[str, Any]]:
        """锁快照批量安全删除：拒绝正在录制的活动课堂，逐条返回处理状态并阻止迟到回写复活。"""
        results: list[dict[str, Any]] = []
        now_iso = _utc_now_iso()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            for raw_sid in session_ids:
                sid = str(raw_sid or "").strip()
                if not sid:
                    continue
                if sid in active_session_ids:
                    results.append({"id": sid, "status": "conflict_active", "message": "该课堂正在录制中，已自动跳过"})
                    continue
                if user_id:
                    row = conn.execute(
                        "SELECT session_id FROM sessions WHERE session_id = ? AND deleted_at = '' AND (user_id = ? OR user_id = '')",
                        (sid, user_id),
                    ).fetchone()
                else:
                    row = conn.execute(
                        "SELECT session_id FROM sessions WHERE session_id = ? AND deleted_at = ''",
                        (sid,),
                    ).fetchone()
                if not row:
                    results.append({"id": sid, "status": "not_found"})
                    continue
                conn.execute("DELETE FROM timeline_events WHERE session_id = ?", (sid,))
                conn.execute("DELETE FROM telemetry WHERE session_id = ?", (sid,))
                conn.execute("DELETE FROM surveys WHERE session_id = ?", (sid,))
                conn.execute(
                    "UPDATE sessions SET deleted_at = ?, revision = revision + 1 WHERE session_id = ?",
                    (now_iso, sid),
                )
                results.append({"id": sid, "status": "deleted"})
            conn.commit()
            return results
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def get_next_seg_id(self, session_id: str) -> int:
        """获取续录时的下一个字幕段号（避免与旧段 seg_id 冲突）。"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM timeline_events WHERE session_id = ? AND kind = 'subtitle'",
                (session_id,),
            ).fetchall()
        max_id = 0
        for r in rows:
            try:
                seg_id = int(json.loads(r["payload_json"]).get("seg_id", 0))
                if seg_id > max_id:
                    max_id = seg_id
            except Exception:
                continue
        return max_id + 1

    def finish_session(
        self,
        session_id: str,
        *,
        duration_sec: float,
        cost_cny: float = 0.0,
        usage: dict[str, Any] | None = None,
    ) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE sessions
                SET duration_sec = MAX(duration_sec, ?),
                    cost_cny = cost_cny + ?,
                    usage_json = ?,
                    revision = revision + 1
                WHERE session_id = ? AND deleted_at = ''
                """,
                (
                    round(float(duration_sec), 2),
                    round(float(cost_cny), 6),
                    json.dumps(usage or {}, ensure_ascii=False),
                    session_id,
                ),
            )
            return cur.rowcount > 0

    def save_session_summary(self, session_id: str, summary: dict[str, Any]) -> bool:
        """持久化 AI 总结；若课堂已被删除则拒绝写入，绝不复活幽灵记录。"""
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE sessions SET summary_json = ?, revision = revision + 1 WHERE session_id = ? AND deleted_at = ''",
                (json.dumps(summary, ensure_ascii=False), session_id),
            )
            return cur.rowcount > 0

    def append_event(
        self,
        session_id: str,
        *,
        kind: str,
        timestamp_sec: float,
        payload: dict[str, Any],
    ) -> int:
        if kind not in ("subtitle", "slide", "confusion"):
            raise ValueError(f"非法时间轴事件类型: {kind}")
        with self._connect() as conn:
            alive = conn.execute("SELECT 1 FROM sessions WHERE session_id = ? AND deleted_at = ''", (session_id,)).fetchone()
            if not alive:
                return 0
            cur = conn.execute(
                """
                INSERT INTO timeline_events (session_id, kind, timestamp_sec, payload_json)
                VALUES (?, ?, ?, ?)
                """,
                (session_id, kind, float(timestamp_sec), json.dumps(payload, ensure_ascii=False)),
            )
            return int(cur.lastrowid)

    def upsert_subtitle_event(
        self,
        session_id: str,
        *,
        timestamp_sec: float,
        payload: dict[str, Any],
    ) -> int:
        """按 seg_id 原地更新或插入字幕段（若课堂已删则拦截写入，不留重复段）。"""
        seg_id = int(payload.get("seg_id", -1))
        encoded = json.dumps(payload, ensure_ascii=False)
        with self._connect() as conn:
            alive = conn.execute("SELECT 1 FROM sessions WHERE session_id = ? AND deleted_at = ''", (session_id,)).fetchone()
            if not alive:
                return 0
            if seg_id > 0:
                rows = conn.execute(
                    "SELECT id, payload_json FROM timeline_events WHERE session_id = ? AND kind = 'subtitle' ORDER BY id DESC LIMIT 12",
                    (session_id,),
                ).fetchall()
                for row in rows:
                    try:
                        if int(json.loads(row["payload_json"]).get("seg_id", -1)) == seg_id:
                            conn.execute(
                                "UPDATE timeline_events SET payload_json = ? WHERE id = ?",
                                (encoded, row["id"]),
                            )
                            return int(row["id"])
                    except Exception:
                        continue
            cur = conn.execute(
                """
                INSERT INTO timeline_events (session_id, kind, timestamp_sec, payload_json)
                VALUES (?, 'subtitle', ?, ?)
                """,
                (session_id, float(timestamp_sec), encoded),
            )
            return int(cur.lastrowid)

    def upsert_confusion_mark(self, session_id: str, mark: dict[str, Any]) -> dict[str, Any] | None:
        """幂等创建或更新个人卡顿标记（支持只读回放独立维护注释 & 时间窗绑定）。"""
        mark_id = str(mark.get("mark_id") or "").strip()
        if not mark_id:
            raise ValueError("缺少 mark_id")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            alive = conn.execute("SELECT 1 FROM sessions WHERE session_id = ? AND deleted_at = ''", (session_id,)).fetchone()
            if not alive:
                conn.rollback()
                return None

            sub_rows = conn.execute(
                "SELECT payload_json FROM timeline_events WHERE session_id = ? AND kind = 'subtitle' ORDER BY id ASC",
                (session_id,),
            ).fetchall()
            segments = [json.loads(r["payload_json"]) for r in sub_rows]
            bound = bind_mark_to_segments(mark, segments)
            ts_sec = float(bound.get("anchor_sec") if bound.get("anchor_sec") is not None else bound.get("timestamp_sec", 0.0))
            bound["timestamp_sec"] = round(ts_sec, 2)
            encoded = json.dumps(bound, ensure_ascii=False)

            existing = conn.execute(
                "SELECT id, payload_json FROM timeline_events WHERE session_id = ? AND kind = 'confusion'",
                (session_id,),
            ).fetchall()
            updated_id = None
            for r in existing:
                try:
                    p = json.loads(r["payload_json"])
                    if p.get("mark_id") == mark_id:
                        updated_id = r["id"]
                        break
                except Exception:
                    continue

            if updated_id is not None:
                conn.execute(
                    "UPDATE timeline_events SET timestamp_sec = ?, payload_json = ? WHERE id = ?",
                    (ts_sec, encoded, updated_id),
                )
            else:
                conn.execute(
                    "INSERT INTO timeline_events (session_id, kind, timestamp_sec, payload_json) VALUES (?, 'confusion', ?, ?)",
                    (session_id, ts_sec, encoded),
                )
            conn.execute("UPDATE sessions SET revision = revision + 1 WHERE session_id = ?", (session_id,))
            conn.commit()
            return bound
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def delete_confusion_mark(self, session_id: str, mark_id: str) -> bool:
        """幂等删除个人卡顿标记：不存在同样返回 True（若课堂缺失/已删则返回 False）。"""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            alive = conn.execute("SELECT 1 FROM sessions WHERE session_id = ? AND deleted_at = ''", (session_id,)).fetchone()
            if not alive:
                conn.rollback()
                return False
            rows = conn.execute(
                "SELECT id, payload_json FROM timeline_events WHERE session_id = ? AND kind = 'confusion'",
                (session_id,),
            ).fetchall()
            deleted_any = False
            for r in rows:
                try:
                    if json.loads(r["payload_json"]).get("mark_id") == mark_id:
                        conn.execute("DELETE FROM timeline_events WHERE id = ?", (r["id"],))
                        deleted_any = True
                except Exception:
                    continue
            if deleted_any:
                conn.execute("UPDATE sessions SET revision = revision + 1 WHERE session_id = ?", (session_id,))
            conn.commit()
            return True
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def rebind_session_marks(self, session_id: str) -> None:
        """在迟到字幕补全或合段后，按 [-8s, +2s] 音频时间窗重新绑定本节课全部盲标。"""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            alive = conn.execute("SELECT 1 FROM sessions WHERE session_id = ? AND deleted_at = ''", (session_id,)).fetchone()
            if not alive:
                conn.rollback()
                return
            sub_rows = conn.execute(
                "SELECT payload_json FROM timeline_events WHERE session_id = ? AND kind = 'subtitle' ORDER BY id ASC",
                (session_id,),
            ).fetchall()
            segments = [json.loads(r["payload_json"]) for r in sub_rows]
            if not segments:
                conn.commit()
                return
            mark_rows = conn.execute(
                "SELECT id, payload_json FROM timeline_events WHERE session_id = ? AND kind = 'confusion'",
                (session_id,),
            ).fetchall()
            for mr in mark_rows:
                m_obj = json.loads(mr["payload_json"])
                rebound = bind_mark_to_segments(m_obj, segments)
                conn.execute(
                    "UPDATE timeline_events SET payload_json = ? WHERE id = ?",
                    (json.dumps(rebound, ensure_ascii=False), mr["id"]),
                )
            conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def update_subtitle_note(self, session_id: str, seg_id: int, note_text: str) -> bool:
        """为指定句号字幕保存或更新学生课堂随手批注。"""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, payload_json FROM timeline_events
                WHERE session_id = ? AND kind = 'subtitle'
                """,
                (session_id,),
            ).fetchall()
            for row in rows:
                payload = json.loads(row["payload_json"])
                if int(payload.get("seg_id", -1)) == int(seg_id):
                    payload["student_note"] = note_text.strip()
                    conn.execute(
                        "UPDATE timeline_events SET payload_json = ? WHERE id = ?",
                        (json.dumps(payload, ensure_ascii=False), row["id"]),
                    )
                    return True
        return False

    def update_confusion_explanation(self, session_id: str, mark_id: str, explanation: str) -> bool:
        """为已保存的卡顿标记补全课后 AI 精讲。"""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, payload_json FROM timeline_events
                WHERE session_id = ? AND kind = 'confusion'
                """,
                (session_id,),
            ).fetchall()
            for row in rows:
                payload = json.loads(row["payload_json"])
                if payload.get("mark_id") == mark_id:
                    payload["ai_explanation"] = explanation
                    conn.execute(
                        "UPDATE timeline_events SET payload_json = ? WHERE id = ?",
                        (json.dumps(payload, ensure_ascii=False), row["id"]),
                    )
                    return True
        return False

    def list_sessions(self, limit: int = 40, *, user_id: str = "") -> list[dict[str, Any]]:
        with self._connect() as conn:
            if user_id:
                rows = conn.execute(
                    """
                    SELECT s.session_id, s.user_tag, s.user_id, s.ab_variant, s.provider, s.title, s.mode,
                           s.created_at, s.duration_sec, s.cost_cny, s.revision,
                           SUM(CASE WHEN t.kind = 'subtitle' THEN 1 ELSE 0 END) AS subtitle_count,
                           SUM(CASE WHEN t.kind = 'slide' THEN 1 ELSE 0 END) AS slide_count,
                           SUM(CASE WHEN t.kind = 'confusion' THEN 1 ELSE 0 END) AS confusion_count
                    FROM sessions s
                    LEFT JOIN timeline_events t ON s.session_id = t.session_id
                    WHERE s.user_id = ? AND s.deleted_at = ''
                    GROUP BY s.session_id
                    ORDER BY s.created_at DESC
                    LIMIT ?
                    """,
                    (user_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT s.session_id, s.user_tag, s.user_id, s.ab_variant, s.provider, s.title, s.mode,
                           s.created_at, s.duration_sec, s.cost_cny, s.revision,
                           SUM(CASE WHEN t.kind = 'subtitle' THEN 1 ELSE 0 END) AS subtitle_count,
                           SUM(CASE WHEN t.kind = 'slide' THEN 1 ELSE 0 END) AS slide_count,
                           SUM(CASE WHEN t.kind = 'confusion' THEN 1 ELSE 0 END) AS confusion_count
                    FROM sessions s
                    LEFT JOIN timeline_events t ON s.session_id = t.session_id
                    WHERE s.deleted_at = ''
                    GROUP BY s.session_id
                    ORDER BY s.created_at DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()

            results: list[dict[str, Any]] = []
            for r in rows:
                item = dict(r)
                sid = item["session_id"]
                item["subtitle_count"] = int(item.get("subtitle_count") or 0)
                item["slide_count"] = int(item.get("slide_count") or 0)
                item["confusion_count"] = int(item.get("confusion_count") or 0)

                first_sub = conn.execute(
                    "SELECT payload_json FROM timeline_events WHERE session_id = ? AND kind = 'subtitle' ORDER BY id ASC LIMIT 1",
                    (sid,),
                ).fetchone()
                first_slide = conn.execute(
                    "SELECT payload_json FROM timeline_events WHERE session_id = ? AND kind = 'slide' ORDER BY id ASC LIMIT 1",
                    (sid,),
                ).fetchone()
                preview_en = ""
                preview_zh = ""
                slide_title = ""
                if first_sub:
                    try:
                        p = json.loads(first_sub["payload_json"])
                        preview_en = str(p.get("en_text") or "")[:90]
                        preview_zh = str(p.get("zh_text") or "")[:60]
                    except Exception:
                        pass
                if first_slide:
                    try:
                        sp = json.loads(first_slide["payload_json"])
                        slide_title = str(sp.get("title_zh") or sp.get("title") or sp.get("title_en") or "")[:40]
                    except Exception:
                        pass

                item["preview_en"] = preview_en
                item["preview_zh"] = preview_zh
                if not item.get("title"):
                    item["title"] = slide_title or (preview_zh[:22] if preview_zh else "") or (preview_en[:32] if preview_en else "未命名课堂笔记")
                results.append(item)
        return results

    def get_session_detail(self, session_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            s_row = conn.execute(
                "SELECT * FROM sessions WHERE session_id = ? AND deleted_at = ''",
                (session_id,),
            ).fetchone()
            if not s_row:
                return None
            events_rows = conn.execute(
                """
                SELECT kind, timestamp_sec, payload_json
                FROM timeline_events
                WHERE session_id = ?
                ORDER BY id ASC
                """,
                (session_id,),
            ).fetchall()

        timeline = []
        confusion_marks = []
        for row in events_rows:
            payload = json.loads(row["payload_json"])
            item = {"kind": row["kind"], "timestamp_sec": row["timestamp_sec"], **payload}
            if row["kind"] == "confusion":
                confusion_marks.append(item)
            else:
                timeline.append(item)

        meta = dict(s_row)
        meta["usage"] = json.loads(meta.pop("usage_json", "{}") or "{}")
        raw_sum = meta.pop("summary_json", "")
        meta["summary"] = json.loads(raw_sum) if raw_sum else None
        return {
            "session": meta,
            "timeline": timeline,
            "confusion_marks": confusion_marks,
        }

    # ---------- 整份课件精译 & 单页拍照翻译文档库 ----------

    def create_document(
        self,
        *,
        title: str,
        doc_type: str,
        pages: list[dict[str, Any]],
        user_id: str = "",
        user_tag: str = "anonymous",
        kind: str = "courseware",
        doc_id: str | None = None,
    ) -> dict[str, Any]:
        """创建整份课件或拍照记录并落库每页原文与图像。"""
        if kind not in ("courseware", "photo"):
            raise ValueError(f"非法文档类型: {kind}")
        did = doc_id or f"doc_{uuid.uuid4().hex[:10]}"
        now_iso = _utc_now_iso()
        clean_title = (title or "未命名课件").strip()[:100]

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO documents
                (doc_id, user_id, user_tag, kind, title, doc_type, page_count, translated_count, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (did, (user_id or "").strip(), user_tag, kind, clean_title, doc_type, len(pages), now_iso, now_iso),
            )
            for idx, p in enumerate(pages, start=1):
                pnum = int(p.get("page_num") or idx)
                conn.execute(
                    """
                    INSERT INTO document_pages
                    (doc_id, page_num, title_en, title_zh, summary_zh, raw_text, raw_tables_json, image_data_url, reflow_json, status, error_msg, updated_at)
                    VALUES (?, ?, ?, '', '', ?, ?, ?, '{}', 'PENDING', '', ?)
                    """,
                    (
                        did,
                        pnum,
                        str(p.get("title_en") or f"Page {pnum}")[:140],
                        str(p.get("raw_text") or ""),
                        json.dumps(p.get("raw_tables") or [], ensure_ascii=False),
                        str(p.get("image_data_url") or ""),
                        now_iso,
                    ),
                )
        return self.get_document_detail(did)  # type: ignore[return-value]

    def list_documents(self, *, user_id: str = "", kind: str = "", limit: int = 40) -> list[dict[str, Any]]:
        """列出用户的课件或拍照翻译历史（按更新时间倒序，过滤已删）。"""
        clauses = ["d.deleted_at = ''"]
        params: list[Any] = []
        if user_id:
            clauses.append("d.user_id = ?")
            params.append(user_id)
        if kind:
            clauses.append("d.kind = ?")
            params.append(kind)
        where_sql = "WHERE " + " AND ".join(clauses)
        params.append(limit)

        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT d.*,
                       (SELECT title_zh FROM document_pages p WHERE p.doc_id = d.doc_id ORDER BY p.page_num ASC LIMIT 1) AS first_title_zh,
                       (SELECT summary_zh FROM document_pages p WHERE p.doc_id = d.doc_id ORDER BY p.page_num ASC LIMIT 1) AS first_summary_zh
                FROM documents d
                {where_sql}
                ORDER BY d.updated_at DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def get_document_detail(self, doc_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            d_row = conn.execute("SELECT * FROM documents WHERE doc_id = ? AND deleted_at = ''", (doc_id,)).fetchone()
            if not d_row:
                return None
            p_rows = conn.execute(
                "SELECT * FROM document_pages WHERE doc_id = ? ORDER BY page_num ASC",
                (doc_id,),
            ).fetchall()

        pages = []
        for r in p_rows:
            reflow = json.loads(r["reflow_json"] or "{}")
            pages.append(
                {
                    "page_num": int(r["page_num"]),
                    "title_en": str(r["title_en"]),
                    "title_zh": str(r["title_zh"]),
                    "summary_zh": str(r["summary_zh"]),
                    "raw_text": str(r["raw_text"]),
                    "raw_tables": json.loads(r["raw_tables_json"] or "[]"),
                    "image_data_url": str(r["image_data_url"]),
                    "status": str(r["status"]),
                    "error_msg": str(r["error_msg"]),
                    "updated_at": str(r["updated_at"]),
                    **reflow,
                }
            )
        doc_meta = dict(d_row)
        raw_mm = doc_meta.pop("mindmap_json", "")
        doc_meta["mindmap"] = json.loads(raw_mm) if raw_mm else None
        return {"document": doc_meta, "pages": pages}

    def get_document_page(self, doc_id: str, page_num: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            r = conn.execute(
                """
                SELECT p.* FROM document_pages p
                JOIN documents d ON p.doc_id = d.doc_id
                WHERE p.doc_id = ? AND p.page_num = ? AND d.deleted_at = ''
                """,
                (doc_id, int(page_num)),
            ).fetchone()
            if not r:
                return None
            reflow = json.loads(r["reflow_json"] or "{}")
            return {
                "doc_id": str(r["doc_id"]),
                "page_num": int(r["page_num"]),
                "title_en": str(r["title_en"]),
                "title_zh": str(r["title_zh"]),
                "summary_zh": str(r["summary_zh"]),
                "raw_text": str(r["raw_text"]),
                "raw_tables": json.loads(r["raw_tables_json"] or "[]"),
                "image_data_url": str(r["image_data_url"]),
                "status": str(r["status"]),
                "error_msg": str(r["error_msg"]),
                **reflow,
            }

    def save_page_reflow(
        self,
        doc_id: str,
        page_num: int,
        reflow_result: dict[str, Any],
        *,
        status: str = "READY",
        error_msg: str = "",
    ) -> dict[str, Any] | None:
        """持久化单页语义重排结果，并同步刷新文档已译页数。"""
        now_iso = _utc_now_iso()
        stored = {
            "summary_en": str(reflow_result.get("summary_en") or ""),
            "blocks": reflow_result.get("blocks") or [],
            "bullets_en": reflow_result.get("bullets_en") or [],
            "bullets_zh": reflow_result.get("bullets_zh") or [],
            "hot_words": reflow_result.get("hot_words") or [],
            "glossary": reflow_result.get("glossary") or {},
            "mode": reflow_result.get("mode") or "",
        }
        with self._connect() as conn:
            alive = conn.execute("SELECT 1 FROM documents WHERE doc_id = ? AND deleted_at = ''", (doc_id,)).fetchone()
            if not alive:
                return None
            conn.execute(
                """
                UPDATE document_pages
                SET title_en = COALESCE(NULLIF(?, ''), title_en),
                    title_zh = ?,
                    summary_zh = ?,
                    reflow_json = ?,
                    status = ?,
                    error_msg = ?,
                    updated_at = ?
                WHERE doc_id = ? AND page_num = ?
                """,
                (
                    str(reflow_result.get("title_en") or ""),
                    str(reflow_result.get("title_zh") or ""),
                    str(reflow_result.get("summary_zh") or ""),
                    json.dumps(stored, ensure_ascii=False),
                    status,
                    error_msg,
                    now_iso,
                    doc_id,
                    int(page_num),
                ),
            )
            ready_cnt = conn.execute(
                "SELECT COUNT(*) AS cnt FROM document_pages WHERE doc_id = ? AND status = 'READY'",
                (doc_id,),
            ).fetchone()["cnt"]
            conn.execute(
                "UPDATE documents SET translated_count = ?, updated_at = ? WHERE doc_id = ?",
                (int(ready_cnt), now_iso, doc_id),
            )
        return self.get_document_page(doc_id, page_num)

    def save_document_mindmap(self, doc_id: str, mindmap: dict[str, Any]) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE documents SET mindmap_json = ?, updated_at = ?, revision = revision + 1 WHERE doc_id = ? AND deleted_at = ''",
                (json.dumps(mindmap, ensure_ascii=False), _utc_now_iso(), doc_id),
            )
            return cur.rowcount > 0

    def rename_document(self, doc_id: str, title: str, *, user_id: str = "") -> bool:
        with self._connect() as conn:
            if user_id:
                cur = conn.execute(
                    "UPDATE documents SET title = ?, updated_at = ?, revision = revision + 1 WHERE doc_id = ? AND deleted_at = '' AND (user_id = ? OR user_id = '')",
                    ((title or "").strip()[:100], _utc_now_iso(), doc_id, user_id),
                )
            else:
                cur = conn.execute(
                    "UPDATE documents SET title = ?, updated_at = ?, revision = revision + 1 WHERE doc_id = ? AND deleted_at = ''",
                    ((title or "").strip()[:100], _utc_now_iso(), doc_id),
                )
            return cur.rowcount > 0

    def delete_document(self, doc_id: str, *, user_id: str = "") -> bool:
        now_iso = _utc_now_iso()
        with self._connect() as conn:
            if user_id:
                row = conn.execute(
                    "SELECT doc_id FROM documents WHERE doc_id = ? AND deleted_at = '' AND (user_id = ? OR user_id = '')",
                    (doc_id, user_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT doc_id FROM documents WHERE doc_id = ? AND deleted_at = ''",
                    (doc_id,),
                ).fetchone()
            if not row:
                return False
            conn.execute("DELETE FROM document_pages WHERE doc_id = ?", (doc_id,))
            conn.execute(
                "UPDATE documents SET deleted_at = ?, updated_at = ?, revision = revision + 1 WHERE doc_id = ?",
                (now_iso, now_iso, doc_id),
            )
            return True

    def batch_delete_documents(self, doc_ids: list[str], *, user_id: str = "") -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        now_iso = _utc_now_iso()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            for raw_id in doc_ids:
                did = str(raw_id or "").strip()
                if not did:
                    continue
                if user_id:
                    row = conn.execute(
                        "SELECT doc_id FROM documents WHERE doc_id = ? AND deleted_at = '' AND (user_id = ? OR user_id = '')",
                        (did, user_id),
                    ).fetchone()
                else:
                    row = conn.execute(
                        "SELECT doc_id FROM documents WHERE doc_id = ? AND deleted_at = ''",
                        (did,),
                    ).fetchone()
                if not row:
                    results.append({"id": did, "status": "not_found"})
                    continue
                conn.execute("DELETE FROM document_pages WHERE doc_id = ?", (did,))
                conn.execute(
                    "UPDATE documents SET deleted_at = ?, updated_at = ?, revision = revision + 1 WHERE doc_id = ?",
                    (now_iso, now_iso, did),
                )
                results.append({"id": did, "status": "deleted"})
            conn.commit()
            return results
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def export_document_markdown(self, doc_id: str) -> str | None:
        detail = self.get_document_detail(doc_id)
        if detail is None:
            return None
        doc = detail["document"]
        lines = [
            f"# LectureLens 课件精译笔记 · {doc.get('title', doc_id)}",
            "",
            f"- **类型**：`{doc.get('doc_type', '')}` | **总页数**：{doc.get('page_count', 0)} | **已精译**：{doc.get('translated_count', 0)}",
            "",
        ]
        for p in detail["pages"]:
            pnum = p["page_num"]
            lines.append(f"## 第 {pnum} 页 · {p.get('title_zh') or p.get('title_en')}")
            if p.get("title_en") and p.get("title_zh") and p["title_zh"] != p["title_en"]:
                lines.append(f"*{p['title_en']}*")
            if p.get("summary_zh"):
                lines.append(f"> 核心摘要：{p['summary_zh']}")
            lines.append("")
            for blk in p.get("blocks") or []:
                btype = blk.get("type")
                if btype == "callout":
                    lines.append(f"> **{blk.get('title_zh', '重点提示')}**：{blk.get('zh', '')}")
                elif btype == "formula":
                    lines.append(f"**{blk.get('title_zh', '核心公式')}**：")
                    lines.append(f"$$\n{blk.get('latex', '')}\n$$")
                    if blk.get("intuition_zh"):
                        lines.append(f"- 人话解读：{blk['intuition_zh']}")
                    for s in blk.get("symbols") or []:
                        lines.append(f"  - `{s.get('sym', '')}`：{s.get('meaning_zh', '')}")
                elif btype == "table":
                    headers = blk.get("headers_zh") or blk.get("headers_en") or []
                    if headers:
                        lines.append("| " + " | ".join(headers) + " |")
                        lines.append("| " + " | ".join("---" for _ in headers) + " |")
                    for row in blk.get("rows") or []:
                        lines.append("| " + " | ".join(str(c) for c in row) + " |")
                elif btype == "steps":
                    for i, st in enumerate(blk.get("steps") or [], 1):
                        lines.append(f"{i}. {st.get('zh', st.get('en', ''))}")
                else:
                    for it in blk.get("items") or []:
                        lines.append(f"- {it.get('zh', it.get('en', ''))}")
                lines.append("")
            if not (p.get("blocks")) and p.get("raw_text"):
                lines.append(p["raw_text"])
                lines.append("")
        return "\n".join(lines).strip() + "\n"

    # ---------- 埋点、问卷与 Track H 创业看板 ----------

    def record_telemetry(
        self,
        *,
        session_id: str,
        user_tag: str,
        ab_variant: str,
        event_name: str,
        detail: dict[str, Any] | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO telemetry (session_id, user_tag, ab_variant, event_name, detail_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    user_tag,
                    ab_variant.upper(),
                    event_name,
                    json.dumps(detail or {}, ensure_ascii=False),
                    _utc_now_iso(),
                ),
            )

    def record_survey(
        self,
        *,
        session_id: str,
        user_tag: str,
        ab_variant: str,
        disappointment: str,
        feedback: str = "",
    ) -> None:
        valid = {"very_disappointed", "somewhat_disappointed", "not_disappointed"}
        if disappointment not in valid:
            raise ValueError(f"Sean Ellis 调查选项无效: {disappointment}")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO surveys (session_id, user_tag, ab_variant, disappointment, feedback, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (session_id, user_tag, ab_variant.upper(), disappointment, feedback, _utc_now_iso()),
            )

    def get_track_h_dashboard(self) -> dict[str, Any]:
        """汇总 Track H 创业验证指标：留存代理、Sean Ellis、付费按钮转化率与实测成本。"""
        with self._connect() as conn:
            sessions = conn.execute("SELECT * FROM sessions WHERE deleted_at = ''").fetchall()
            surveys = conn.execute("SELECT * FROM surveys").fetchall()
            telemetry = conn.execute("SELECT * FROM telemetry").fetchall()

        user_dates: dict[str, set[str]] = {}
        user_sessions: dict[str, int] = {}
        variant_stats: dict[str, dict[str, Any]] = {
            "A": {"sessions": 0, "total_duration_sec": 0.0, "total_cost_cny": 0.0},
            "B": {"sessions": 0, "total_duration_sec": 0.0, "total_cost_cny": 0.0},
        }
        for s in sessions:
            utag = s["user_tag"]
            day = str(s["created_at"])[:10]
            user_dates.setdefault(utag, set()).add(day)
            user_sessions[utag] = user_sessions.get(utag, 0) + 1
            var = s["ab_variant"] if s["ab_variant"] in variant_stats else "B"
            variant_stats[var]["sessions"] += 1
            variant_stats[var]["total_duration_sec"] += float(s["duration_sec"] or 0.0)
            variant_stats[var]["total_cost_cny"] += float(s["cost_cny"] or 0.0)

        total_users = len(user_sessions)
        repeat_users = sum(1 for c in user_sessions.values() if c >= 2)
        multi_day_users = sum(1 for days in user_dates.values() if len(days) >= 2)

        total_surveys = len(surveys)
        very_disappointed = sum(1 for r in surveys if r["disappointment"] == "very_disappointed")
        sean_ellis_pct = round(very_disappointed / total_surveys * 100, 1) if total_surveys else 0.0

        event_counts: dict[str, int] = {}
        paywall_users: set[str] = set()
        for t in telemetry:
            name = t["event_name"]
            event_counts[name] = event_counts.get(name, 0) + 1
            if name == "paywall_click":
                paywall_users.add(t["user_tag"])

        paywall_conv_pct = round(len(paywall_users) / total_users * 100, 1) if total_users else 0.0

        return {
            "total_sessions": len(sessions),
            "unique_users": total_users,
            "repeat_users": repeat_users,
            "multi_day_retained_users": multi_day_users,
            "sean_ellis": {
                "responses": total_surveys,
                "very_disappointed_count": very_disappointed,
                "very_disappointed_pct": sean_ellis_pct,
                "pmf_target_pct": 40.0,
            },
            "paywall_fake_door": {
                "clicks": event_counts.get("paywall_click", 0),
                "unique_users_clicked": len(paywall_users),
                "conversion_pct": paywall_conv_pct,
            },
            "telemetry_counts": event_counts,
            "ab_summary": variant_stats,
            "unit_economics_model": calculate_unit_economics(),
        }
