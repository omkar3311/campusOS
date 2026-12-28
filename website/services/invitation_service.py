"""Pending invitation and staged onboarding state management for CampusOS."""

from __future__ import annotations

import datetime
import json
import os
import secrets
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

from services.otp_service import hash_token, normalize_email


DEFAULT_INVITE_TTL_SECONDS = 3600 * 24  # 24 hours for directed invite links
DEFAULT_STAGED_SIGNUP_TTL_SECONDS = 900  # 15 minutes for staged form + OTP verification


def _now_utc() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _parse_iso(val: Any) -> Optional[datetime.datetime]:
    if isinstance(val, datetime.datetime):
        return val if val.tzinfo else val.replace(tzinfo=datetime.timezone.utc)
    if not val:
        return None
    s = str(val).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)


class _InvitationRepository:
    """Persistent repository for directed invitations and staged invite onboarding records."""

    def __init__(self, db_path: Optional[Path] = None, staging_dir: Optional[Path] = None):
        self._lock = threading.RLock()
        base_data = Path(__file__).resolve().parent.parent / "data"
        self._db_path = db_path or Path(os.getenv("OTP_SQLITE_PATH", str(base_data / "otp_store.sqlite3")))
        self._staging_dir = staging_dir or (base_data / "pending_uploads")
        self._supabase_checked = False
        self._use_supabase = False
        self._sqlite_initialized = False

    def _backend_mode(self) -> str:
        return os.getenv("OTP_STORE_BACKEND", "supabase").strip().lower()

    def _get_supabase(self):
        mode = self._backend_mode()
        if mode == "sqlite":
            return None
        from utils import supabase
        if mode == "supabase":
            return supabase
        if not self._supabase_checked:
            try:
                supabase.table("pending_invitations").select("id").limit(1).execute()
                self._use_supabase = True
            except Exception:
                self._use_supabase = False
            self._supabase_checked = True
        return supabase if self._use_supabase else None

    def _ensure_sqlite(self) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        if not self._sqlite_initialized:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pending_invitations (
                    id TEXT PRIMARY KEY,
                    invite_type TEXT NOT NULL,
                    college_id INTEGER NOT NULL,
                    classroom_id INTEGER,
                    invited_email TEXT NOT NULL,
                    invited_name TEXT,
                    invite_token_hash TEXT,
                    payload_json TEXT NOT NULL,
                    staged_file_path TEXT,
                    otp_id TEXT,
                    is_completed INTEGER NOT NULL DEFAULT 0,
                    completed_at TEXT,
                    expires_at TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_pending_invitations_token
                ON pending_invitations (invite_token_hash, is_completed)
                """
            )
            self._sqlite_initialized = True
        return conn

    def save_staged_file(self, filename: str, content: bytes) -> str:
        ext = Path(filename or "").suffix.lower()
        if ext not in {".png", ".jpg", ".jpeg", ".webp"}:
            ext = ".jpg"

        sb = self._get_supabase()
        if sb is not None:
            storage_path = f"pending_onboarding/{uuid.uuid4().hex}{ext}"
            content_type = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else "image/jpeg")
            sb.storage.from_("filestore").upload(
                path=storage_path,
                file=content,
                file_options={"content-type": content_type},
            )
            return f"supabase://{storage_path}"

        self._staging_dir.mkdir(parents=True, exist_ok=True)
        target = (self._staging_dir / f"{uuid.uuid4().hex}{ext}").resolve()
        if target.parent != self._staging_dir.resolve():
            raise ValueError("Invalid staged upload path")
        target.write_bytes(content)
        return str(target)

    def read_staged_file(self, staged_path: Optional[str]) -> Optional[bytes]:
        if not staged_path:
            return None
        if staged_path.startswith("supabase://"):
            sb = self._get_supabase()
            if sb is None:
                return None
            storage_path = staged_path[len("supabase://"):]
            try:
                data = sb.storage.from_("filestore").download(storage_path)
                return bytes(data) if data else None
            except Exception as exc:
                print("Error downloading staged onboarding file:", exc)
                return None
        p = Path(staged_path).resolve()
        if p.parent != self._staging_dir.resolve() or not p.is_file():
            return None
        return p.read_bytes()

    def delete_staged_file(self, staged_path: Optional[str]) -> None:
        if not staged_path:
            return
        if staged_path.startswith("supabase://"):
            sb = self._get_supabase()
            if sb is not None:
                storage_path = staged_path[len("supabase://"):]
                try:
                    sb.storage.from_("filestore").remove([storage_path])
                except Exception:
                    pass
            return
        try:
            p = Path(staged_path).resolve()
            if p.parent == self._staging_dir.resolve() and p.is_file():
                p.unlink(missing_ok=True)
        except Exception:
            pass

    def insert(self, record: Dict[str, Any]) -> None:
        sb = self._get_supabase()
        if sb is not None:
            sb.table("pending_invitations").insert(record).execute()
            return
        with self._lock:
            conn = self._ensure_sqlite()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    INSERT INTO pending_invitations (
                        id, invite_type, college_id, classroom_id, invited_email,
                        invited_name, invite_token_hash, payload_json, staged_file_path,
                        otp_id, is_completed, completed_at, expires_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record["id"],
                        record["invite_type"],
                        int(record["college_id"]),
                        record.get("classroom_id"),
                        record["invited_email"],
                        record.get("invited_name"),
                        record.get("invite_token_hash"),
                        record["payload_json"],
                        record.get("staged_file_path"),
                        record.get("otp_id"),
                        1 if record.get("is_completed") else 0,
                        record.get("completed_at"),
                        record["expires_at"],
                        record["created_at"],
                        record["updated_at"],
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def get_by_id(self, invite_id: str) -> Optional[Dict[str, Any]]:
        sb = self._get_supabase()
        if sb is not None:
            res = sb.table("pending_invitations").select("*").eq("id", invite_id).limit(1).execute()
            return res.data[0] if res.data else None
        with self._lock:
            conn = self._ensure_sqlite()
            try:
                row = conn.execute("SELECT * FROM pending_invitations WHERE id = ? LIMIT 1", (invite_id,)).fetchone()
                return dict(row) if row else None
            finally:
                conn.close()

    def get_by_token(self, token: str) -> Optional[Dict[str, Any]]:
        token_h = hash_token(token.strip())
        sb = self._get_supabase()
        if sb is not None:
            res = (
                sb.table("pending_invitations")
                .select("*")
                .eq("invite_token_hash", token_h)
                .limit(1)
                .execute()
            )
            return res.data[0] if res.data else None
        with self._lock:
            conn = self._ensure_sqlite()
            try:
                row = conn.execute(
                    "SELECT * FROM pending_invitations WHERE invite_token_hash = ? LIMIT 1",
                    (token_h,),
                ).fetchone()
                return dict(row) if row else None
            finally:
                conn.close()

    def update(self, invite_id: str, fields: Dict[str, Any]) -> None:
        fields = dict(fields)
        fields["updated_at"] = _now_utc().isoformat()
        sb = self._get_supabase()
        if sb is not None:
            sb.table("pending_invitations").update(fields).eq("id", invite_id).execute()
            return
        with self._lock:
            conn = self._ensure_sqlite()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cols = []
                vals = []
                for k, v in fields.items():
                    cols.append(f"{k} = ?")
                    if isinstance(v, bool):
                        vals.append(1 if v else 0)
                    else:
                        vals.append(v)
                vals.append(invite_id)
                conn.execute(f"UPDATE pending_invitations SET {', '.join(cols)} WHERE id = ?", vals)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def delete(self, invite_id: str) -> None:
        rec = self.get_by_id(invite_id)
        if rec and rec.get("staged_file_path"):
            self.delete_staged_file(rec.get("staged_file_path"))
        sb = self._get_supabase()
        if sb is not None:
            sb.table("pending_invitations").delete().eq("id", invite_id).execute()
            return
        with self._lock:
            conn = self._ensure_sqlite()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM pending_invitations WHERE id = ?", (invite_id,))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()


_invite_repo = _InvitationRepository()


def get_invitation_repository() -> _InvitationRepository:
    return _invite_repo


def create_directed_invitation(
    *,
    invite_type: str,
    college_id: int,
    invited_email: str,
    invited_name: Optional[str] = None,
    classroom_id: Optional[int] = None,
    ttl_seconds: int = DEFAULT_INVITE_TTL_SECONDS,
) -> tuple[str, str]:
    """Create a single-use directed invitation bound to an email, returning (invite_id, plain_token)."""
    now = _now_utc()
    invite_id = uuid.uuid4().hex
    plain_token = secrets.token_urlsafe(32)
    record = {
        "id": invite_id,
        "invite_type": invite_type,
        "college_id": int(college_id),
        "classroom_id": int(classroom_id) if classroom_id is not None else None,
        "invited_email": normalize_email(invited_email),
        "invited_name": (invited_name or "").strip() or None,
        "invite_token_hash": hash_token(plain_token),
        "payload_json": json.dumps({"directed": True}),
        "staged_file_path": None,
        "otp_id": None,
        "is_completed": False,
        "completed_at": None,
        "expires_at": (now + datetime.timedelta(seconds=ttl_seconds)).isoformat(),
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
    }
    _invite_repo.insert(record)
    return invite_id, plain_token


def get_valid_directed_invitation(
    token: str,
    *,
    invite_type: str,
    college_id: int,
    classroom_id: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    if not token or not token.strip():
        return None
    rec = _invite_repo.get_by_token(token)
    if not rec:
        return None
    if rec.get("invite_type") != invite_type:
        return None
    if int(rec.get("college_id", -1)) != int(college_id):
        return None
    if classroom_id is not None and rec.get("classroom_id") is not None:
        if int(rec["classroom_id"]) != int(classroom_id):
            return None
    if bool(rec.get("is_completed")):
        return None
    exp = _parse_iso(rec.get("expires_at"))
    if not exp or _now_utc() > exp:
        return None
    return rec


def stage_pending_onboarding(
    *,
    invite_type: str,
    college_id: int,
    invited_email: str,
    payload: Dict[str, Any],
    classroom_id: Optional[int] = None,
    invited_name: Optional[str] = None,
    staged_filename: Optional[str] = None,
    staged_bytes: Optional[bytes] = None,
    directed_invite_id: Optional[str] = None,
    ttl_seconds: int = DEFAULT_STAGED_SIGNUP_TTL_SECONDS,
) -> str:
    """Persist validated registration details on the server while awaiting OTP verification."""
    now = _now_utc()
    staged_path = None
    if staged_bytes:
        staged_path = _invite_repo.save_staged_file(staged_filename or "photo.jpg", staged_bytes)

    payload_copy = dict(payload)
    if directed_invite_id:
        payload_copy["directed_invite_id"] = directed_invite_id

    pending_id = uuid.uuid4().hex
    record = {
        "id": pending_id,
        "invite_type": invite_type,
        "college_id": int(college_id),
        "classroom_id": int(classroom_id) if classroom_id is not None else None,
        "invited_email": normalize_email(invited_email),
        "invited_name": (invited_name or "").strip() or None,
        "invite_token_hash": None,
        "payload_json": json.dumps(payload_copy),
        "staged_file_path": staged_path,
        "otp_id": None,
        "is_completed": False,
        "completed_at": None,
        "expires_at": (now + datetime.timedelta(seconds=ttl_seconds)).isoformat(),
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
    }
    _invite_repo.insert(record)
    return pending_id


def attach_otp_to_pending(pending_id: str, otp_id: str) -> None:
    _invite_repo.update(pending_id, {"otp_id": otp_id})


def get_pending_onboarding(pending_id: str, *, invite_type: str) -> Optional[Dict[str, Any]]:
    rec = _invite_repo.get_by_id((pending_id or "").strip())
    if not rec:
        return None
    if rec.get("invite_type") != invite_type:
        return None
    if bool(rec.get("is_completed")):
        return None
    exp = _parse_iso(rec.get("expires_at"))
    if not exp or _now_utc() > exp:
        return None
    try:
        rec["payload"] = json.loads(rec.get("payload_json") or "{}")
    except Exception:
        rec["payload"] = {}
    return rec


def read_pending_staged_bytes(rec: Dict[str, Any]) -> Optional[bytes]:
    return _invite_repo.read_staged_file(rec.get("staged_file_path"))


def mark_pending_completed(pending_id: str, directed_invite_id: Optional[str] = None) -> None:
    now_iso = _now_utc().isoformat()
    rec = _invite_repo.get_by_id(pending_id)
    _invite_repo.update(pending_id, {"is_completed": True, "completed_at": now_iso})
    if rec and rec.get("staged_file_path"):
        _invite_repo.delete_staged_file(rec.get("staged_file_path"))
    if directed_invite_id:
        _invite_repo.update(directed_invite_id, {"is_completed": True, "completed_at": now_iso})


def delete_pending_onboarding(pending_id: str) -> None:
    _invite_repo.delete(pending_id)
