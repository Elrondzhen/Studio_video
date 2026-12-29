"""SQLite 任务管理: 状态持久化 / 断点续跑 / 用量记录

tasks 表以 (project, stage, episode, shot) 为唯一键;
重跑时 done 任务直接复用结果, failed/pending 任务重新执行。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

from utils import ensure_dir, get_logger

log = get_logger("tasks")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    key        TEXT PRIMARY KEY,
    project    TEXT NOT NULL,
    stage      TEXT NOT NULL,
    episode    INTEGER DEFAULT 0,
    shot       INTEGER DEFAULT 0,
    status     TEXT DEFAULT 'pending',   -- pending/running/done/failed/skipped
    attempts   INTEGER DEFAULT 0,
    payload    TEXT DEFAULT '{}',
    result     TEXT,
    error      TEXT,
    created_at REAL,
    updated_at REAL
);
CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks(project, status);
CREATE TABLE IF NOT EXISTS usage (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    project     TEXT NOT NULL,
    provider    TEXT,
    model       TEXT,
    kind        TEXT,                    -- text/image/video
    input_tokens  INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    images        INTEGER DEFAULT 0,
    video_tokens  INTEGER DEFAULT 0,
    duration      REAL DEFAULT 0,
    cost_rmb      REAL DEFAULT 0,
    ts            REAL
);
CREATE INDEX IF NOT EXISTS idx_usage_project ON usage(project);
"""


class TaskManager:
    def __init__(self, db_path: str | Path):
        ensure_dir(Path(db_path).parent)
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    # ---------- 任务 ----------
    @staticmethod
    def make_key(project: str, stage: str, episode: int = 0, shot: int = 0) -> str:
        return f"{project}:{stage}:ep{episode:02d}:shot{shot:02d}"

    def ensure(self, key: str, project: str, stage: str, episode: int = 0,
               shot: int = 0, payload: dict | None = None) -> sqlite3.Row:
        now = time.time()
        with self._lock:
            self._conn.execute(
                """INSERT INTO tasks(key, project, stage, episode, shot, payload,
                                     created_at, updated_at)
                   VALUES(?,?,?,?,?,?,?,?)
                   ON CONFLICT(key) DO NOTHING""",
                (key, project, stage, episode, shot,
                 json.dumps(payload or {}, ensure_ascii=False), now, now))
            self._conn.commit()
            return self._conn.execute("SELECT * FROM tasks WHERE key=?", (key,)).fetchone()

    def get(self, key: str) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute("SELECT * FROM tasks WHERE key=?", (key,)).fetchone()

    def is_done(self, key: str) -> bool:
        row = self.get(key)
        return bool(row and row["status"] == "done")

    def result_of(self, key: str):
        row = self.get(key)
        if row and row["status"] == "done" and row["result"]:
            return json.loads(row["result"])
        return None

    def set_status(self, key: str, status: str, *, result=None, error=None,
                   inc_attempts: bool = False) -> None:
        with self._lock:
            self._conn.execute(
                """UPDATE tasks SET status=?, updated_at=?,
                   result=COALESCE(?, result), error=?,
                   attempts=attempts+? WHERE key=?""",
                (status, time.time(),
                 json.dumps(result, ensure_ascii=False) if result is not None else None,
                 error, 1 if inc_attempts else 0, key))
            self._conn.commit()

    def update_payload(self, key: str, patch: dict) -> None:
        """合并更新 payload (如记录 seedance task_id 供断点续传)"""
        with self._lock:
            row = self._conn.execute("SELECT payload FROM tasks WHERE key=?", (key,)).fetchone()
            payload = json.loads(row["payload"] or "{}") if row else {}
            payload.update(patch)
            self._conn.execute("UPDATE tasks SET payload=?, updated_at=? WHERE key=?",
                               (json.dumps(payload, ensure_ascii=False), time.time(), key))
            self._conn.commit()

    def payload_of(self, key: str) -> dict:
        row = self.get(key)
        return json.loads(row["payload"] or "{}") if row else {}

    def reopen(self, key: str, payload_patch: dict | None = None) -> None:
        """重开已完成任务(清空结果)，用于一致性自测不合格后的定向重生成"""
        with self._lock:
            row = self._conn.execute("SELECT payload FROM tasks WHERE key=?", (key,)).fetchone()
            payload = json.loads(row["payload"] or "{}") if row else {}
            if payload_patch:
                payload.update(payload_patch)
            self._conn.execute(
                "UPDATE tasks SET status='pending', result=NULL, error=NULL, "
                "payload=?, updated_at=? WHERE key=?",
                (json.dumps(payload, ensure_ascii=False), time.time(), key))
            self._conn.commit()

    def delete_project(self, project: str) -> None:
        """清空项目全部任务与成本记录(项目配置变更时重新生成用)"""
        with self._lock:
            for table in ("tasks", "usage"):
                self._conn.execute(f"DELETE FROM {table} WHERE project=?", (project,))
            self._conn.commit()

    def reset_failed(self, project: str) -> int:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE tasks SET status='pending', error=NULL, updated_at=? "
                "WHERE project=? AND status IN ('failed','running')",
                (time.time(), project))
            self._conn.commit()
            return cur.rowcount

    def summary(self, project: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT stage, status, COUNT(*) n FROM tasks WHERE project=? "
                "GROUP BY stage, status ORDER BY stage", (project,)).fetchall()
        return [dict(r) for r in rows]

    def failed_tasks(self, project: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tasks WHERE project=? AND status='failed'", (project,)).fetchall()
        return [dict(r) for r in rows]

    # ---------- 用量 ----------
    def record_usage(self, project: str, rec: dict, cost_rmb: float) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT INTO usage(project, provider, model, kind, input_tokens,
                                     output_tokens, images, video_tokens, duration,
                                     cost_rmb, ts)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (project, rec.get("provider"), rec.get("model"), rec.get("kind"),
                 rec.get("input_tokens", 0), rec.get("output_tokens", 0),
                 rec.get("images", 0), rec.get("video_tokens", 0),
                 rec.get("duration", 0), cost_rmb, time.time()))
            self._conn.commit()

    def usage_rows(self, project: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM usage WHERE project=? ORDER BY ts", (project,)).fetchall()
        return [dict(r) for r in rows]

    def total_cost(self, project: str) -> float:
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(cost_rmb),0) c FROM usage WHERE project=?",
                (project,)).fetchone()
        return float(row["c"])

    def route_decisions_of(self, project: str) -> dict:
        """汇总本项目各镜头已落库的动态路由决策(断点续跑/批量也能完整还原)"""
        out: dict[str, dict] = {}
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, payload FROM tasks WHERE project=? AND stage='shot_video'",
                (project,)).fetchall()
        for r in rows:
            payload = json.loads(r["payload"] or "{}")
            latest = None
            for dec in (payload.get("decisions") or {}).values():
                if dec:
                    latest = dec  # 按 attempt 升序，取最近一次决策
            if latest:
                out[r["key"]] = latest
        return out

    def close(self) -> None:
        self._conn.close()