"""SQLite WAL state store for jobs, audit logs, personal tokens, notification dedup, and job runs."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import secrets
import sqlite3
import threading
from typing import Any


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class SQLiteStore:
    """Thread-safe SQLite WAL persistence backend."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        self.init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS jobs (
                        job_id TEXT PRIMARY KEY,
                        kind TEXT NOT NULL DEFAULT '',
                        service TEXT NOT NULL DEFAULT '',
                        branch TEXT NOT NULL DEFAULT '',
                        tag TEXT NOT NULL DEFAULT '',
                        node_id TEXT NOT NULL DEFAULT '',
                        operator TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'queued',
                        stage TEXT NOT NULL DEFAULT '',
                        commit_sha TEXT NOT NULL DEFAULT '',
                        failure_summary TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS audit_logs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts TEXT NOT NULL,
                        operator TEXT NOT NULL,
                        action TEXT NOT NULL,
                        target TEXT NOT NULL DEFAULT '',
                        tag TEXT NOT NULL DEFAULT '',
                        node_id TEXT NOT NULL DEFAULT '',
                        result TEXT NOT NULL DEFAULT 'succeeded',
                        detail TEXT NOT NULL DEFAULT '',
                        auth_source TEXT NOT NULL DEFAULT 'local'
                    );
                    CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_logs(id DESC);

                    CREATE TABLE IF NOT EXISTS personal_tokens (
                        token_id TEXT PRIMARY KEY,
                        operator TEXT NOT NULL,
                        label TEXT NOT NULL DEFAULT '',
                        token_prefix TEXT NOT NULL,
                        token_hash TEXT NOT NULL UNIQUE,
                        created_at TEXT NOT NULL,
                        revoked_at TEXT NOT NULL DEFAULT '',
                        last_used_at TEXT NOT NULL DEFAULT ''
                    );

                    CREATE TABLE IF NOT EXISTS notify_dedup (
                        dedup_key TEXT PRIMARY KEY,
                        sent_at TEXT NOT NULL,
                        detail TEXT NOT NULL DEFAULT ''
                    );

                    CREATE TABLE IF NOT EXISTS xxl_executors (
                        service TEXT NOT NULL,
                        tag TEXT NOT NULL,
                        host TEXT NOT NULL DEFAULT '',
                        port INTEGER NOT NULL DEFAULT 0,
                        appname TEXT NOT NULL DEFAULT '',
                        last_seen_at TEXT NOT NULL DEFAULT '',
                        PRIMARY KEY (service, tag)
                    );

                    CREATE TABLE IF NOT EXISTS xxl_job_runs (
                        run_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        service TEXT NOT NULL,
                        tag TEXT NOT NULL,
                        handler TEXT NOT NULL,
                        log_id INTEGER NOT NULL,
                        status TEXT NOT NULL DEFAULT 'running',
                        params TEXT NOT NULL DEFAULT '',
                        operator TEXT NOT NULL DEFAULT '',
                        handle_code INTEGER NOT NULL DEFAULT 0,
                        handle_msg TEXT NOT NULL DEFAULT '',
                        started_at TEXT NOT NULL,
                        finished_at TEXT NOT NULL DEFAULT ''
                    );

                    CREATE TABLE IF NOT EXISTS config_overrides (
                        service TEXT NOT NULL,
                        tag TEXT NOT NULL,
                        overrides_json TEXT NOT NULL,
                        raw_yaml TEXT NOT NULL DEFAULT '',
                        updated_by TEXT NOT NULL DEFAULT '',
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (service, tag)
                    );
                    """
                )
                conn.commit()
            finally:
                conn.close()

    def record_audit(
        self,
        operator: str,
        action: str,
        *,
        target: str = "",
        tag: str = "",
        node_id: str = "",
        result: str = "succeeded",
        detail: str = "",
        auth_source: str = "local",
    ) -> int:
        ts = now_iso()
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    """
                    INSERT INTO audit_logs (ts, operator, action, target, tag, node_id, result, detail, auth_source)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (ts, operator, action, target, tag, node_id, result, detail[:500], auth_source),
                )
                conn.commit()
                return int(cur.lastrowid or 0)
            finally:
                conn.close()

    def list_audit(self, limit: int = 50) -> list[dict[str, Any]]:
        lim = max(1, min(200, int(limit)))
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?", (lim,)).fetchall()
            finally:
                conn.close()
        return [dict(r) for r in rows]

    @staticmethod
    def _row_to_config_override(row: sqlite3.Row | None, service: str, tag: str) -> dict[str, Any]:
        if row is None:
            return {
                "service": service,
                "tag": tag,
                "overrides": {},
                "raw_yaml": "",
                "updated_by": "",
                "updated_at": "",
            }
        ov: dict[str, str] = {}
        try:
            parsed = json.loads(row["overrides_json"] or "{}")
            if isinstance(parsed, dict):
                ov = {str(k).strip(): str(v) for k, v in parsed.items() if str(k).strip()}
        except ValueError:
            ov = {}
        return {
            "service": str(row["service"] or service),
            "tag": str(row["tag"] or tag),
            "overrides": ov,
            "raw_yaml": str(row["raw_yaml"] or ""),
            "updated_by": str(row["updated_by"] or ""),
            "updated_at": str(row["updated_at"] or ""),
        }

    def get_config_override(self, service: str, tag: str) -> dict[str, Any]:
        svc = str(service or "").strip()
        clean_tag = str(tag or "").strip()
        if not svc or not clean_tag:
            return self._row_to_config_override(None, svc, clean_tag)
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM config_overrides WHERE service = ? AND tag = ?",
                    (svc, clean_tag),
                ).fetchone()
            finally:
                conn.close()
        return self._row_to_config_override(row, svc, clean_tag)

    def set_config_override(
        self,
        service: str,
        tag: str,
        overrides: dict[str, str],
        *,
        raw_yaml: str = "",
        operator: str = "",
    ) -> dict[str, Any]:
        svc = str(service or "").strip()
        clean_tag = str(tag or "").strip()
        clean_map = {str(k).strip(): str(v) for k, v in (overrides or {}).items() if str(k).strip()}
        raw_text = str(raw_yaml or "")
        if not clean_map and not raw_text.strip():
            self.delete_config_override(svc, clean_tag)
            return self._row_to_config_override(None, svc, clean_tag)
        ts = now_iso()
        ov_json = json.dumps(clean_map, ensure_ascii=False, sort_keys=True)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO config_overrides (service, tag, overrides_json, raw_yaml, updated_by, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(service, tag) DO UPDATE SET
                        overrides_json=excluded.overrides_json,
                        raw_yaml=excluded.raw_yaml,
                        updated_by=excluded.updated_by,
                        updated_at=excluded.updated_at
                    """,
                    (svc, clean_tag, ov_json, raw_text, str(operator or "").strip(), ts),
                )
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM config_overrides WHERE service = ? AND tag = ?",
                    (svc, clean_tag),
                ).fetchone()
            finally:
                conn.close()
        return self._row_to_config_override(row, svc, clean_tag)

    def delete_config_override(self, service: str, tag: str) -> bool:
        svc = str(service or "").strip()
        clean_tag = str(tag or "").strip()
        if not svc or not clean_tag:
            return False
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "DELETE FROM config_overrides WHERE service = ? AND tag = ?",
                    (svc, clean_tag),
                )
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    def list_config_overrides(self, *, service: str = "", tag: str = "") -> list[dict[str, Any]]:
        clauses: list[str] = []
        vals: list[Any] = []
        if str(service or "").strip():
            clauses.append("service = ?")
            vals.append(str(service).strip())
        if str(tag or "").strip():
            clauses.append("tag = ?")
            vals.append(str(tag).strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    f"SELECT * FROM config_overrides {where} ORDER BY service ASC, tag ASC",
                    tuple(vals),
                ).fetchall()
            finally:
                conn.close()
        return [self._row_to_config_override(r, str(r["service"]), str(r["tag"])) for r in rows]

    @staticmethod
    def _hash_token(plaintext: str) -> str:
        return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()

    def create_personal_token(self, operator: str, label: str = "") -> dict[str, Any]:
        """Issue a new personal token; returns plaintext once alongside metadata."""
        token_id = secrets.token_hex(8)
        raw_secret = "lbt_" + secrets.token_urlsafe(24)
        token_hash = self._hash_token(raw_secret)
        created_at = now_iso()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO personal_tokens (token_id, operator, label, token_prefix, token_hash, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (token_id, operator, label[:80], raw_secret[:10], token_hash, created_at),
                )
                conn.commit()
            finally:
                conn.close()
        return {
            "token_id": token_id,
            "operator": operator,
            "label": label[:80],
            "token_prefix": raw_secret[:10],
            "token": raw_secret,
            "created_at": created_at,
        }

    def verify_personal_token(self, plaintext: str) -> dict[str, Any] | None:
        token_hash = self._hash_token(plaintext)
        now = now_iso()
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM personal_tokens WHERE token_hash = ? AND revoked_at = ''",
                    (token_hash,),
                ).fetchone()
                if not row:
                    return None
                conn.execute(
                    "UPDATE personal_tokens SET last_used_at = ? WHERE token_id = ?",
                    (now, row["token_id"]),
                )
                conn.commit()
                return {k: row[k] for k in ("token_id", "operator", "label", "token_prefix", "created_at")}
            finally:
                conn.close()

    def revoke_personal_token(self, token_id: str) -> bool:
        now = now_iso()
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "UPDATE personal_tokens SET revoked_at = ? WHERE token_id = ? AND revoked_at = ''",
                    (now, token_id),
                )
                conn.commit()
                return int(cur.rowcount or 0) > 0
            finally:
                conn.close()

    def get_personal_token(self, token_id: str) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT token_id, operator, label, token_prefix, created_at, revoked_at, last_used_at
                    FROM personal_tokens
                    WHERE token_id = ?
                    """,
                    (token_id,),
                ).fetchone()
            finally:
                conn.close()
        return dict(row) if row else None

    def list_personal_tokens(self, operator: str = "") -> list[dict[str, Any]]:
        op = operator.strip()
        with self._lock:
            conn = self._connect()
            try:
                if op:
                    rows = conn.execute(
                        """
                        SELECT token_id, operator, label, token_prefix, created_at, revoked_at, last_used_at
                        FROM personal_tokens
                        WHERE operator = ?
                        ORDER BY created_at DESC
                        """,
                        (op,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT token_id, operator, label, token_prefix, created_at, revoked_at, last_used_at
                        FROM personal_tokens
                        ORDER BY created_at DESC
                        """
                    ).fetchall()
            finally:
                conn.close()
        return [dict(r) for r in rows]

    @staticmethod
    def _row_to_config_override(row: sqlite3.Row | None, service: str, tag: str) -> dict[str, Any]:
        if row is None:
            return {
                "service": service,
                "tag": tag,
                "overrides": {},
                "raw_yaml": "",
                "updated_by": "",
                "updated_at": "",
            }
        ov: dict[str, str] = {}
        try:
            parsed = json.loads(row["overrides_json"] or "{}")
            if isinstance(parsed, dict):
                ov = {str(k).strip(): str(v) for k, v in parsed.items() if str(k).strip()}
        except ValueError:
            ov = {}
        return {
            "service": str(row["service"] or service),
            "tag": str(row["tag"] or tag),
            "overrides": ov,
            "raw_yaml": str(row["raw_yaml"] or ""),
            "updated_by": str(row["updated_by"] or ""),
            "updated_at": str(row["updated_at"] or ""),
        }

    def get_config_override(self, service: str, tag: str) -> dict[str, Any]:
        svc = str(service or "").strip()
        clean_tag = str(tag or "").strip()
        if not svc or not clean_tag:
            return self._row_to_config_override(None, svc, clean_tag)
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM config_overrides WHERE service = ? AND tag = ?",
                    (svc, clean_tag),
                ).fetchone()
            finally:
                conn.close()
        return self._row_to_config_override(row, svc, clean_tag)

    def set_config_override(
        self,
        service: str,
        tag: str,
        overrides: dict[str, str],
        *,
        raw_yaml: str = "",
        operator: str = "",
    ) -> dict[str, Any]:
        svc = str(service or "").strip()
        clean_tag = str(tag or "").strip()
        clean_map = {str(k).strip(): str(v) for k, v in (overrides or {}).items() if str(k).strip()}
        raw_text = str(raw_yaml or "")
        if not clean_map and not raw_text.strip():
            self.delete_config_override(svc, clean_tag)
            return self._row_to_config_override(None, svc, clean_tag)
        ts = now_iso()
        ov_json = json.dumps(clean_map, ensure_ascii=False, sort_keys=True)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO config_overrides (service, tag, overrides_json, raw_yaml, updated_by, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(service, tag) DO UPDATE SET
                        overrides_json=excluded.overrides_json,
                        raw_yaml=excluded.raw_yaml,
                        updated_by=excluded.updated_by,
                        updated_at=excluded.updated_at
                    """,
                    (svc, clean_tag, ov_json, raw_text, str(operator or "").strip(), ts),
                )
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM config_overrides WHERE service = ? AND tag = ?",
                    (svc, clean_tag),
                ).fetchone()
            finally:
                conn.close()
        return self._row_to_config_override(row, svc, clean_tag)

    def delete_config_override(self, service: str, tag: str) -> bool:
        svc = str(service or "").strip()
        clean_tag = str(tag or "").strip()
        if not svc or not clean_tag:
            return False
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "DELETE FROM config_overrides WHERE service = ? AND tag = ?",
                    (svc, clean_tag),
                )
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    def list_config_overrides(self, *, service: str = "", tag: str = "") -> list[dict[str, Any]]:
        clauses: list[str] = []
        vals: list[Any] = []
        if str(service or "").strip():
            clauses.append("service = ?")
            vals.append(str(service).strip())
        if str(tag or "").strip():
            clauses.append("tag = ?")
            vals.append(str(tag).strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    f"SELECT * FROM config_overrides {where} ORDER BY service ASC, tag ASC",
                    tuple(vals),
                ).fetchall()
            finally:
                conn.close()
        return [self._row_to_config_override(r, str(r["service"]), str(r["tag"])) for r in rows]

    def should_send_notification(self, dedup_key: str, cooldown_sec: int = 0) -> bool:
        key = dedup_key.strip()
        if not key:
            return True
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT sent_at FROM notify_dedup WHERE dedup_key = ?", (key,)).fetchone()
            finally:
                conn.close()
        if not row or not row["sent_at"]:
            return True
        if cooldown_sec <= 0:
            return False
        sent_dt = datetime.fromisoformat(str(row["sent_at"]))
        if sent_dt.tzinfo is None:
            sent_dt = sent_dt.replace(tzinfo=timezone.utc)
        elapsed = (datetime.now(timezone.utc) - sent_dt).total_seconds()
        return elapsed >= cooldown_sec

    def mark_notification_sent(self, dedup_key: str, detail: str = "") -> None:
        key = dedup_key.strip()
        if not key:
            return
        ts = now_iso()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO notify_dedup (dedup_key, sent_at, detail)
                    VALUES (?, ?, ?)
                    ON CONFLICT(dedup_key) DO UPDATE SET sent_at = excluded.sent_at, detail = excluded.detail
                    """,
                    (key, ts, detail[:240]),
                )
                conn.commit()
            finally:
                conn.close()

    def clear_notification_dedup_prefix(self, prefix: str) -> int:
        clean = prefix.strip()
        if not clean:
            return 0
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute("DELETE FROM notify_dedup WHERE dedup_key LIKE ?", (f"{clean}%",))
                conn.commit()
                return int(cur.rowcount or 0)
            finally:
                conn.close()

    def upsert_xxl_executor(self, service: str, tag: str, host: str, port: int, appname: str = "") -> None:
        ts = now_iso()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO xxl_executors (service, tag, host, port, appname, last_seen_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(service, tag) DO UPDATE SET
                        host = excluded.host,
                        port = excluded.port,
                        appname = excluded.appname,
                        last_seen_at = excluded.last_seen_at
                    """,
                    (service, tag, host, int(port), appname, ts),
                )
                conn.commit()
            finally:
                conn.close()

    def get_xxl_executor(self, service: str, tag: str) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM xxl_executors WHERE service = ? AND tag = ?",
                    (service, tag),
                ).fetchone()
            finally:
                conn.close()
        return dict(row) if row else None

    def create_xxl_job_run(self, service: str, tag: str, handler: str, log_id: int, params: str = "", operator: str = "") -> dict[str, Any]:
        ts = now_iso()
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    """
                    INSERT INTO xxl_job_runs (service, tag, handler, log_id, status, params, operator, started_at)
                    VALUES (?, ?, ?, ?, 'running', ?, ?, ?)
                    """,
                    (service, tag, handler, int(log_id), params, operator, ts),
                )
                conn.commit()
                row = conn.execute("SELECT * FROM xxl_job_runs WHERE run_id = ?", (int(cur.lastrowid),)).fetchone()
            finally:
                conn.close()
        assert row is not None
        return dict(row)

    def list_xxl_job_runs(self, service: str, tag: str, limit: int = 20) -> list[dict[str, Any]]:
        lim = max(1, min(100, int(limit)))
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM xxl_job_runs WHERE service = ? AND tag = ? ORDER BY run_id DESC LIMIT ?",
                    (service, tag, lim),
                ).fetchall()
            finally:
                conn.close()
        return [dict(r) for r in rows]

    @staticmethod
    def _row_to_config_override(row: sqlite3.Row | None, service: str, tag: str) -> dict[str, Any]:
        if row is None:
            return {
                "service": service,
                "tag": tag,
                "overrides": {},
                "raw_yaml": "",
                "updated_by": "",
                "updated_at": "",
            }
        ov: dict[str, str] = {}
        try:
            parsed = json.loads(row["overrides_json"] or "{}")
            if isinstance(parsed, dict):
                ov = {str(k).strip(): str(v) for k, v in parsed.items() if str(k).strip()}
        except ValueError:
            ov = {}
        return {
            "service": str(row["service"] or service),
            "tag": str(row["tag"] or tag),
            "overrides": ov,
            "raw_yaml": str(row["raw_yaml"] or ""),
            "updated_by": str(row["updated_by"] or ""),
            "updated_at": str(row["updated_at"] or ""),
        }

    def get_config_override(self, service: str, tag: str) -> dict[str, Any]:
        svc = str(service or "").strip()
        clean_tag = str(tag or "").strip()
        if not svc or not clean_tag:
            return self._row_to_config_override(None, svc, clean_tag)
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM config_overrides WHERE service = ? AND tag = ?",
                    (svc, clean_tag),
                ).fetchone()
            finally:
                conn.close()
        return self._row_to_config_override(row, svc, clean_tag)

    def set_config_override(
        self,
        service: str,
        tag: str,
        overrides: dict[str, str],
        *,
        raw_yaml: str = "",
        operator: str = "",
    ) -> dict[str, Any]:
        svc = str(service or "").strip()
        clean_tag = str(tag or "").strip()
        clean_map = {str(k).strip(): str(v) for k, v in (overrides or {}).items() if str(k).strip()}
        raw_text = str(raw_yaml or "")
        if not clean_map and not raw_text.strip():
            self.delete_config_override(svc, clean_tag)
            return self._row_to_config_override(None, svc, clean_tag)
        ts = now_iso()
        ov_json = json.dumps(clean_map, ensure_ascii=False, sort_keys=True)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO config_overrides (service, tag, overrides_json, raw_yaml, updated_by, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(service, tag) DO UPDATE SET
                        overrides_json=excluded.overrides_json,
                        raw_yaml=excluded.raw_yaml,
                        updated_by=excluded.updated_by,
                        updated_at=excluded.updated_at
                    """,
                    (svc, clean_tag, ov_json, raw_text, str(operator or "").strip(), ts),
                )
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM config_overrides WHERE service = ? AND tag = ?",
                    (svc, clean_tag),
                ).fetchone()
            finally:
                conn.close()
        return self._row_to_config_override(row, svc, clean_tag)

    def delete_config_override(self, service: str, tag: str) -> bool:
        svc = str(service or "").strip()
        clean_tag = str(tag or "").strip()
        if not svc or not clean_tag:
            return False
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "DELETE FROM config_overrides WHERE service = ? AND tag = ?",
                    (svc, clean_tag),
                )
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    def list_config_overrides(self, *, service: str = "", tag: str = "") -> list[dict[str, Any]]:
        clauses: list[str] = []
        vals: list[Any] = []
        if str(service or "").strip():
            clauses.append("service = ?")
            vals.append(str(service).strip())
        if str(tag or "").strip():
            clauses.append("tag = ?")
            vals.append(str(tag).strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    f"SELECT * FROM config_overrides {where} ORDER BY service ASC, tag ASC",
                    tuple(vals),
                ).fetchall()
            finally:
                conn.close()
        return [self._row_to_config_override(r, str(r["service"]), str(r["tag"])) for r in rows]

    def delete_xxl_executor(self, service: str, tag: str) -> int:
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute("DELETE FROM xxl_executors WHERE service = ? AND tag = ?", (service, tag))
                conn.commit()
                return int(cur.rowcount or 0)
            finally:
                conn.close()

    def update_xxl_job_run(
        self,
        run_id: int,
        *,
        status: str | None = None,
        handle_code: int | None = None,
        handle_msg: str | None = None,
        finished_at: str | None = None,
    ) -> dict[str, Any] | None:
        sets: list[str] = []
        vals: list[Any] = []
        if status is not None:
            sets.append("status = ?")
            vals.append(status)
        if handle_code is not None:
            sets.append("handle_code = ?")
            vals.append(int(handle_code))
        if handle_msg is not None:
            sets.append("handle_msg = ?")
            vals.append(handle_msg[:500])
        if finished_at is not None:
            sets.append("finished_at = ?")
            vals.append(finished_at)
        if not sets:
            return None
        vals.append(int(run_id))
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(f"UPDATE xxl_job_runs SET {', '.join(sets)} WHERE run_id = ?", tuple(vals))
                conn.commit()
                row = conn.execute("SELECT * FROM xxl_job_runs WHERE run_id = ?", (int(run_id),)).fetchone()
            finally:
                conn.close()
        return dict(row) if row else None

    def update_xxl_job_run_by_log_id(
        self,
        log_id: int,
        *,
        status: str,
        handle_code: int = 200,
        handle_msg: str = "",
        finished_at: str = "",
    ) -> dict[str, Any] | None:
        fin = finished_at or now_iso()
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT run_id FROM xxl_job_runs WHERE log_id = ? ORDER BY run_id DESC LIMIT 1", (int(log_id),)).fetchone()
                if not row:
                    return None
                rid = int(row["run_id"])
                conn.execute(
                    "UPDATE xxl_job_runs SET status = ?, handle_code = ?, handle_msg = ?, finished_at = ? WHERE run_id = ?",
                    (status, int(handle_code), handle_msg[:500], fin, rid),
                )
                conn.commit()
                updated = conn.execute("SELECT * FROM xxl_job_runs WHERE run_id = ?", (rid,)).fetchone()
            finally:
                conn.close()
        return dict(updated) if updated else None

    def mark_latest_running_xxl_run_killed(
        self,
        service: str,
        tag: str,
        handler: str,
        msg: str = "killed",
    ) -> dict[str, Any] | None:
        fin = now_iso()
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT run_id FROM xxl_job_runs WHERE service = ? AND tag = ? AND handler = ? AND status = 'running' ORDER BY run_id DESC LIMIT 1",
                    (service, tag, handler),
                ).fetchone()
                if not row:
                    return None
                rid = int(row["run_id"])
                conn.execute(
                    "UPDATE xxl_job_runs SET status = 'killed', handle_code = 500, handle_msg = ?, finished_at = ? WHERE run_id = ?",
                    (msg[:500], fin, rid),
                )
                conn.commit()
                updated = conn.execute("SELECT * FROM xxl_job_runs WHERE run_id = ?", (rid,)).fetchone()
            finally:
                conn.close()
        return dict(updated) if updated else None

    def upsert_job(
        self,
        job_id: str,
        *,
        kind: str = "",
        service: str = "",
        branch: str = "",
        tag: str = "",
        node_id: str = "",
        operator: str = "",
        status: str = "queued",
        stage: str = "",
        commit_sha: str = "",
        failure_summary: str = "",
    ) -> dict[str, Any]:
        ts = now_iso()
        with self._lock:
            conn = self._connect()
            try:
                existing = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                if existing is None:
                    conn.execute(
                        """
                        INSERT INTO jobs (job_id, kind, service, branch, tag, node_id, operator, status, stage, commit_sha, failure_summary, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (job_id, kind, service, branch, tag, node_id, operator, status, stage, commit_sha, failure_summary[:500], ts, ts),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE jobs
                        SET status = ?, stage = COALESCE(NULLIF(?, ''), stage),
                            commit_sha = COALESCE(NULLIF(?, ''), commit_sha),
                            failure_summary = COALESCE(NULLIF(?, ''), failure_summary),
                            updated_at = ?
                        WHERE job_id = ?
                        """,
                        (status, stage, commit_sha, failure_summary[:500], ts, job_id),
                    )
                conn.commit()
                row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            finally:
                conn.close()
        assert row is not None
        return dict(row)

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            finally:
                conn.close()
        return dict(row) if row else None

    def list_jobs(self, *, status: str = "", service: str = "", tag: str = "", limit: int = 50) -> list[dict[str, Any]]:
        clauses: list[str] = []
        vals: list[Any] = []
        if status:
            clauses.append("status = ?")
            vals.append(status)
        if service:
            clauses.append("service = ?")
            vals.append(service)
        if tag:
            clauses.append("tag = ?")
            vals.append(tag)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        lim = max(1, min(200, int(limit or 50)))
        vals.append(lim)
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(f"SELECT * FROM jobs {where} ORDER BY created_at DESC LIMIT ?", tuple(vals)).fetchall()
            finally:
                conn.close()
        return [dict(r) for r in rows]

    @staticmethod
    def _row_to_config_override(row: sqlite3.Row | None, service: str, tag: str) -> dict[str, Any]:
        if row is None:
            return {
                "service": service,
                "tag": tag,
                "overrides": {},
                "raw_yaml": "",
                "updated_by": "",
                "updated_at": "",
            }
        ov: dict[str, str] = {}
        try:
            parsed = json.loads(row["overrides_json"] or "{}")
            if isinstance(parsed, dict):
                ov = {str(k).strip(): str(v) for k, v in parsed.items() if str(k).strip()}
        except ValueError:
            ov = {}
        return {
            "service": str(row["service"] or service),
            "tag": str(row["tag"] or tag),
            "overrides": ov,
            "raw_yaml": str(row["raw_yaml"] or ""),
            "updated_by": str(row["updated_by"] or ""),
            "updated_at": str(row["updated_at"] or ""),
        }

    def get_config_override(self, service: str, tag: str) -> dict[str, Any]:
        svc = str(service or "").strip()
        clean_tag = str(tag or "").strip()
        if not svc or not clean_tag:
            return self._row_to_config_override(None, svc, clean_tag)
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM config_overrides WHERE service = ? AND tag = ?",
                    (svc, clean_tag),
                ).fetchone()
            finally:
                conn.close()
        return self._row_to_config_override(row, svc, clean_tag)

    def set_config_override(
        self,
        service: str,
        tag: str,
        overrides: dict[str, str],
        *,
        raw_yaml: str = "",
        operator: str = "",
    ) -> dict[str, Any]:
        svc = str(service or "").strip()
        clean_tag = str(tag or "").strip()
        clean_map = {str(k).strip(): str(v) for k, v in (overrides or {}).items() if str(k).strip()}
        raw_text = str(raw_yaml or "")
        if not clean_map and not raw_text.strip():
            self.delete_config_override(svc, clean_tag)
            return self._row_to_config_override(None, svc, clean_tag)
        ts = now_iso()
        ov_json = json.dumps(clean_map, ensure_ascii=False, sort_keys=True)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO config_overrides (service, tag, overrides_json, raw_yaml, updated_by, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(service, tag) DO UPDATE SET
                        overrides_json=excluded.overrides_json,
                        raw_yaml=excluded.raw_yaml,
                        updated_by=excluded.updated_by,
                        updated_at=excluded.updated_at
                    """,
                    (svc, clean_tag, ov_json, raw_text, str(operator or "").strip(), ts),
                )
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM config_overrides WHERE service = ? AND tag = ?",
                    (svc, clean_tag),
                ).fetchone()
            finally:
                conn.close()
        return self._row_to_config_override(row, svc, clean_tag)

    def delete_config_override(self, service: str, tag: str) -> bool:
        svc = str(service or "").strip()
        clean_tag = str(tag or "").strip()
        if not svc or not clean_tag:
            return False
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "DELETE FROM config_overrides WHERE service = ? AND tag = ?",
                    (svc, clean_tag),
                )
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    def list_config_overrides(self, *, service: str = "", tag: str = "") -> list[dict[str, Any]]:
        clauses: list[str] = []
        vals: list[Any] = []
        if str(service or "").strip():
            clauses.append("service = ?")
            vals.append(str(service).strip())
        if str(tag or "").strip():
            clauses.append("tag = ?")
            vals.append(str(tag).strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    f"SELECT * FROM config_overrides {where} ORDER BY service ASC, tag ASC",
                    tuple(vals),
                ).fetchall()
            finally:
                conn.close()
        return [self._row_to_config_override(r, str(r["service"]), str(r["tag"])) for r in rows]
