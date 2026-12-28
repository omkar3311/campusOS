"""Two-stage admission approval storage and lifecycle service for CampusOS."""

from __future__ import annotations

import datetime
import os
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from services.otp_service import normalize_email


APPROVAL_STATUS_PENDING = "pending"
APPROVAL_STATUS_APPROVED = "approved"
APPROVAL_STATUS_REJECTED = "rejected"


class ApprovalError(Exception):
    """Base exception for two-stage admission approval errors."""


class ApprovalConflictError(ApprovalError):
    """Raised when a duplicate pending/active request or stale transition occurs."""


class ApprovalNotFoundError(ApprovalError):
    """Raised when a pending approval record cannot be found."""


def _now_utc() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _now_iso() -> str:
    return _now_utc().isoformat()


class _ApprovalRepository:
    """
    Manages `campusos_pending` (student classroom approvals) and
    `campusos_teacher_pending` (teacher HOD approvals) across Supabase or SQLite fallback.
    """

    def __init__(self, db_path: Optional[Path] = None, staging_dir: Optional[Path] = None):
        self._lock = threading.RLock()
        base_data = Path(__file__).resolve().parent.parent / "data"
        self._db_path = db_path or Path(os.getenv("OTP_SQLITE_PATH", str(base_data / "otp_store.sqlite3")))
        self._staging_dir = staging_dir or (base_data / "approval_uploads")
        self._supabase_student_checked = False
        self._use_supabase_student = False
        self._supabase_teacher_checked = False
        self._use_supabase_teacher = False
        self._sqlite_initialized = False

    def _backend_mode(self) -> str:
        return os.getenv("OTP_STORE_BACKEND", "supabase").strip().lower()

    def _get_supabase_for(self, table_name: str):
        mode = self._backend_mode()
        if mode == "sqlite":
            return None
        from utils import supabase
        if mode == "supabase":
            return supabase

        if table_name == "campusos_pending":
            if not self._supabase_student_checked:
                try:
                    supabase.table("campusos_pending").select("id").limit(1).execute()
                    self._use_supabase_student = True
                except Exception:
                    self._use_supabase_student = False
                self._supabase_student_checked = True
            return supabase if self._use_supabase_student else None

        if not self._supabase_teacher_checked:
            try:
                supabase.table("campusos_teacher_pending").select("id").limit(1).execute()
                self._use_supabase_teacher = True
            except Exception:
                self._use_supabase_teacher = False
            self._supabase_teacher_checked = True
        return supabase if self._use_supabase_teacher else None

    def _ensure_sqlite(self) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        if not self._sqlite_initialized:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS campusos_pending (
                    id TEXT PRIMARY KEY,
                    college_id INTEGER NOT NULL,
                    class_id INTEGER NOT NULL,
                    student_name TEXT NOT NULL,
                    prn TEXT NOT NULL,
                    email TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    profile_image TEXT,
                    staged_file_path TEXT,
                    image_filename TEXT,
                    email_verified INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    reviewed_at TEXT,
                    reviewed_by TEXT,
                    rejection_reason TEXT,
                    notification_status TEXT DEFAULT 'sent',
                    notification_error TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_campusos_pending_class_status
                ON campusos_pending (college_id, class_id, status, created_at)
                """
            )
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS uq_campusos_pending_active_email
                ON campusos_pending (college_id, class_id, lower(email))
                WHERE status = 'pending'
                """
            )
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS uq_campusos_pending_active_prn
                ON campusos_pending (college_id, class_id, prn)
                WHERE status = 'pending'
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS campusos_teacher_pending (
                    id TEXT PRIMARY KEY,
                    college_id INTEGER NOT NULL,
                    teacher_name TEXT NOT NULL,
                    email TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    profile_image TEXT,
                    staged_file_path TEXT,
                    image_filename TEXT,
                    email_verified INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    reviewed_at TEXT,
                    reviewed_by TEXT,
                    rejection_reason TEXT,
                    notification_status TEXT DEFAULT 'sent',
                    notification_error TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_campusos_teacher_pending_college_status
                ON campusos_teacher_pending (college_id, status, created_at)
                """
            )
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS uq_campusos_teacher_pending_active_email
                ON campusos_teacher_pending (lower(email))
                WHERE status = 'pending'
                """
            )
            self._sqlite_initialized = True
        return conn

    def persist_photo(self, filename: str, content: bytes, folder_prefix: str = "pending_approvals") -> str:
        ext = Path(filename or "").suffix.lower()
        if ext not in {".png", ".jpg", ".jpeg", ".webp"}:
            ext = ".jpg"

        sb = self._get_supabase_for("campusos_pending")
        if sb is not None:
            storage_path = f"{folder_prefix}/{uuid.uuid4().hex}{ext}"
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
            raise ValueError("Invalid photo path")
        target.write_bytes(content)
        return str(target)

    def read_photo(self, staged_path: Optional[str]) -> Optional[bytes]:
        if not staged_path:
            return None
        if staged_path.startswith("supabase://"):
            sb = self._get_supabase_for("campusos_pending")
            if sb is None:
                return None
            storage_path = staged_path[len("supabase://"):]
            try:
                data = sb.storage.from_("filestore").download(storage_path)
                return bytes(data) if data else None
            except Exception as exc:
                print("Error downloading pending approval photo:", exc)
                return None
        p = Path(staged_path).resolve()
        if p.parent != self._staging_dir.resolve() or not p.is_file():
            return None
        return p.read_bytes()

    def remove_photo(self, staged_path: Optional[str]) -> None:
        if not staged_path:
            return
        if staged_path.startswith("supabase://"):
            sb = self._get_supabase_for("campusos_pending")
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

    # ------------------------------------------------------------------
    # Student Pending Approvals (campusos_pending)
    # ------------------------------------------------------------------
    def has_pending_student(self, college_id: int, class_id: int, email: str, prn: Optional[str] = None) -> tuple[bool, str]:
        email_norm = normalize_email(email)
        prn_clean = (prn or "").strip()
        sb = self._get_supabase_for("campusos_pending")
        if sb is not None:
            e_res = (
                sb.table("campusos_pending")
                .select("id")
                .eq("college_id", int(college_id))
                .eq("class_id", int(class_id))
                .eq("email", email_norm)
                .eq("status", APPROVAL_STATUS_PENDING)
                .limit(1)
                .execute()
            )
            if e_res.data:
                return True, "A pending student registration with this email is already awaiting approval."
            if prn_clean:
                p_res = (
                    sb.table("campusos_pending")
                    .select("id")
                    .eq("college_id", int(college_id))
                    .eq("class_id", int(class_id))
                    .eq("prn", prn_clean)
                    .eq("status", APPROVAL_STATUS_PENDING)
                    .limit(1)
                    .execute()
                )
                if p_res.data:
                    return True, "A pending student registration with this PRN is already awaiting approval."
            return False, ""

        with self._lock:
            conn = self._ensure_sqlite()
            try:
                row_e = conn.execute(
                    """
                    SELECT id FROM campusos_pending
                    WHERE college_id = ? AND class_id = ? AND lower(email) = ? AND status = 'pending'
                    LIMIT 1
                    """,
                    (int(college_id), int(class_id), email_norm),
                ).fetchone()
                if row_e:
                    return True, "A pending student registration with this email is already awaiting approval."
                if prn_clean:
                    row_p = conn.execute(
                        """
                        SELECT id FROM campusos_pending
                        WHERE college_id = ? AND class_id = ? AND prn = ? AND status = 'pending'
                        LIMIT 1
                        """,
                        (int(college_id), int(class_id), prn_clean),
                    ).fetchone()
                    if row_p:
                        return True, "A pending student registration with this PRN is already awaiting approval."
                return False, ""
            finally:
                conn.close()

    def create_pending_student(
        self,
        *,
        college_id: int,
        class_id: int,
        student_name: str,
        prn: str,
        email: str,
        password_hash: str,
        image_filename: str,
        image_bytes: bytes,
        profile_image: Optional[str] = None,
    ) -> Dict[str, Any]:
        email_norm = normalize_email(email)
        prn_clean = prn.strip()
        dup, msg = self.has_pending_student(college_id, class_id, email_norm, prn_clean)
        if dup:
            raise ApprovalConflictError(msg)

        pending_id = uuid.uuid4().hex
        staged_path = self.persist_photo(image_filename, image_bytes, folder_prefix="pending_students") if image_bytes else None
        now_iso = _now_iso()
        photo_ref = profile_image or f"/api/classroom/{int(class_id)}/pending-students/{pending_id}/photo"

        record = {
            "id": pending_id,
            "college_id": int(college_id),
            "class_id": int(class_id),
            "student_name": student_name.strip(),
            "prn": prn_clean,
            "email": email_norm,
            "password_hash": password_hash,
            "profile_image": photo_ref,
            "staged_file_path": staged_path,
            "image_filename": image_filename,
            "email_verified": True,
            "status": APPROVAL_STATUS_PENDING,
            "created_at": now_iso,
            "updated_at": now_iso,
            "reviewed_at": None,
            "reviewed_by": None,
            "rejection_reason": None,
            "notification_status": "sent",
            "notification_error": None,
        }

        sb = self._get_supabase_for("campusos_pending")
        if sb is not None:
            try:
                res = sb.table("campusos_pending").insert(record).execute()
                return res.data[0] if res.data else record
            except Exception as exc:
                self.remove_photo(staged_path)
                raise ApprovalConflictError("Unable to create pending student registration.") from exc

        with self._lock:
            conn = self._ensure_sqlite()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    INSERT INTO campusos_pending (
                        id, college_id, class_id, student_name, prn, email,
                        password_hash, profile_image, staged_file_path, image_filename,
                        email_verified, status, created_at, updated_at,
                        reviewed_at, reviewed_by, rejection_reason,
                        notification_status, notification_error
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record["id"],
                        record["college_id"],
                        record["class_id"],
                        record["student_name"],
                        record["prn"],
                        record["email"],
                        record["password_hash"],
                        record["profile_image"],
                        record["staged_file_path"],
                        record["image_filename"],
                        1,
                        record["status"],
                        record["created_at"],
                        record["updated_at"],
                        None,
                        None,
                        None,
                        record["notification_status"],
                        None,
                    ),
                )
                conn.execute("COMMIT")
                return record
            except sqlite3.IntegrityError as exc:
                conn.execute("ROLLBACK")
                self.remove_photo(staged_path)
                raise ApprovalConflictError("A pending student registration with this email or PRN already exists.") from exc
            except Exception:
                conn.execute("ROLLBACK")
                self.remove_photo(staged_path)
                raise
            finally:
                conn.close()

    def list_pending_students(self, college_id: int, class_id: int, status: str = APPROVAL_STATUS_PENDING) -> List[Dict[str, Any]]:
        sb = self._get_supabase_for("campusos_pending")
        if sb is not None:
            res = (
                sb.table("campusos_pending")
                .select("id, college_id, class_id, student_name, prn, email, profile_image, email_verified, status, created_at, updated_at, reviewed_at, reviewed_by, rejection_reason, notification_status")
                .eq("college_id", int(college_id))
                .eq("class_id", int(class_id))
                .eq("status", status)
                .order("created_at", desc=True)
                .execute()
            )
            return res.data or []

        with self._lock:
            conn = self._ensure_sqlite()
            try:
                rows = conn.execute(
                    """
                    SELECT id, college_id, class_id, student_name, prn, email, profile_image,
                           email_verified, status, created_at, updated_at, reviewed_at,
                           reviewed_by, rejection_reason, notification_status
                    FROM campusos_pending
                    WHERE college_id = ? AND class_id = ? AND status = ?
                    ORDER BY created_at DESC
                    """,
                    (int(college_id), int(class_id), status),
                ).fetchall()
                result = []
                for r in rows:
                    d = dict(r)
                    d["email_verified"] = bool(d.get("email_verified"))
                    result.append(d)
                return result
            finally:
                conn.close()

    def get_pending_student_by_id(self, pending_id: str) -> Optional[Dict[str, Any]]:
        sb = self._get_supabase_for("campusos_pending")
        if sb is not None:
            res = sb.table("campusos_pending").select("*").eq("id", pending_id).limit(1).execute()
            return res.data[0] if res.data else None

        with self._lock:
            conn = self._ensure_sqlite()
            try:
                row = conn.execute("SELECT * FROM campusos_pending WHERE id = ? LIMIT 1", (pending_id,)).fetchone()
                if not row:
                    return None
                d = dict(row)
                d["email_verified"] = bool(d.get("email_verified"))
                return d
            finally:
                conn.close()

    def update_pending_student(self, pending_id: str, fields: Dict[str, Any]) -> None:
        fields = dict(fields)
        fields["updated_at"] = _now_iso()
        sb = self._get_supabase_for("campusos_pending")
        if sb is not None:
            sb.table("campusos_pending").update(fields).eq("id", pending_id).execute()
            return

        with self._lock:
            conn = self._ensure_sqlite()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cols, vals = [], []
                for k, v in fields.items():
                    cols.append(f"{k} = ?")
                    vals.append((1 if v else 0) if isinstance(v, bool) else v)
                vals.append(pending_id)
                conn.execute(f"UPDATE campusos_pending SET {', '.join(cols)} WHERE id = ?", vals)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def transition_pending_student_status(
        self,
        *,
        pending_id: str,
        college_id: int,
        class_id: int,
        new_status: str,
        reviewed_by: str,
        rejection_reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Atomically transition a pending student request from `pending` to `approved` or `rejected`."""
        now_iso = _now_iso()
        with self._lock:
            rec = self.get_pending_student_by_id(pending_id)
            if not rec or int(rec.get("college_id", -1)) != int(college_id) or int(rec.get("class_id", -1)) != int(class_id):
                raise ApprovalNotFoundError("Pending student registration not found for this classroom.")
            if rec.get("status") != APPROVAL_STATUS_PENDING:
                raise ApprovalConflictError(f"This registration request has already been {rec.get('status')}.")

            upd = {
                "status": new_status,
                "reviewed_at": now_iso,
                "reviewed_by": reviewed_by,
                "rejection_reason": (rejection_reason or "").strip() or None,
            }
            sb = self._get_supabase_for("campusos_pending")
            if sb is not None:
                upd["updated_at"] = now_iso
                res = (
                    sb.table("campusos_pending")
                    .update(upd)
                    .eq("id", pending_id)
                    .eq("status", APPROVAL_STATUS_PENDING)
                    .execute()
                )
                if not res.data:
                    raise ApprovalConflictError("This registration request was already processed.")
                return res.data[0]

            conn = self._ensure_sqlite()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    """
                    UPDATE campusos_pending
                    SET status = ?, reviewed_at = ?, reviewed_by = ?, rejection_reason = ?, updated_at = ?
                    WHERE id = ? AND college_id = ? AND class_id = ? AND status = 'pending'
                    """,
                    (new_status, now_iso, reviewed_by, upd["rejection_reason"], now_iso, pending_id, int(college_id), int(class_id)),
                )
                if cur.rowcount == 0:
                    conn.execute("ROLLBACK")
                    raise ApprovalConflictError("This registration request was already processed.")
                conn.execute("COMMIT")
                rec.update(upd)
                return rec
            except ApprovalConflictError:
                raise
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # Teacher Pending Approvals (campusos_teacher_pending)
    # ------------------------------------------------------------------
    def has_pending_teacher(self, email: str) -> bool:
        email_norm = normalize_email(email)
        sb = self._get_supabase_for("campusos_teacher_pending")
        if sb is not None:
            res = (
                sb.table("campusos_teacher_pending")
                .select("id")
                .eq("email", email_norm)
                .eq("status", APPROVAL_STATUS_PENDING)
                .limit(1)
                .execute()
            )
            return bool(res.data)

        with self._lock:
            conn = self._ensure_sqlite()
            try:
                row = conn.execute(
                    "SELECT id FROM campusos_teacher_pending WHERE lower(email) = ? AND status = 'pending' LIMIT 1",
                    (email_norm,),
                ).fetchone()
                return bool(row)
            finally:
                conn.close()

    def create_pending_teacher(
        self,
        *,
        college_id: int,
        teacher_name: str,
        email: str,
        password_hash: str,
        image_filename: Optional[str] = None,
        image_bytes: Optional[bytes] = None,
    ) -> Dict[str, Any]:
        email_norm = normalize_email(email)
        if self.has_pending_teacher(email_norm):
            raise ApprovalConflictError("A faculty registration with this email is already awaiting HOD approval.")

        pending_id = uuid.uuid4().hex
        staged_path = self.persist_photo(image_filename or "teacher.jpg", image_bytes, folder_prefix="pending_teachers") if image_bytes else None
        now_iso = _now_iso()
        photo_ref = f"/api/staff/pending-teachers/{pending_id}/photo" if staged_path else None

        record = {
            "id": pending_id,
            "college_id": int(college_id),
            "teacher_name": teacher_name.strip(),
            "email": email_norm,
            "password_hash": password_hash,
            "profile_image": photo_ref,
            "staged_file_path": staged_path,
            "image_filename": image_filename,
            "email_verified": True,
            "status": APPROVAL_STATUS_PENDING,
            "created_at": now_iso,
            "updated_at": now_iso,
            "reviewed_at": None,
            "reviewed_by": None,
            "rejection_reason": None,
            "notification_status": "sent",
            "notification_error": None,
        }

        sb = self._get_supabase_for("campusos_teacher_pending")
        if sb is not None:
            try:
                res = sb.table("campusos_teacher_pending").insert(record).execute()
                return res.data[0] if res.data else record
            except Exception as exc:
                self.remove_photo(staged_path)
                raise ApprovalConflictError("Unable to create pending teacher registration.") from exc

        with self._lock:
            conn = self._ensure_sqlite()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    INSERT INTO campusos_teacher_pending (
                        id, college_id, teacher_name, email, password_hash,
                        profile_image, staged_file_path, image_filename,
                        email_verified, status, created_at, updated_at,
                        reviewed_at, reviewed_by, rejection_reason,
                        notification_status, notification_error
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record["id"],
                        record["college_id"],
                        record["teacher_name"],
                        record["email"],
                        record["password_hash"],
                        record["profile_image"],
                        record["staged_file_path"],
                        record["image_filename"],
                        1,
                        record["status"],
                        record["created_at"],
                        record["updated_at"],
                        None,
                        None,
                        None,
                        record["notification_status"],
                        None,
                    ),
                )
                conn.execute("COMMIT")
                return record
            except sqlite3.IntegrityError as exc:
                conn.execute("ROLLBACK")
                self.remove_photo(staged_path)
                raise ApprovalConflictError("A pending teacher registration with this email already exists.") from exc
            except Exception:
                conn.execute("ROLLBACK")
                self.remove_photo(staged_path)
                raise
            finally:
                conn.close()

    def list_pending_teachers(self, college_id: int, status: str = APPROVAL_STATUS_PENDING) -> List[Dict[str, Any]]:
        sb = self._get_supabase_for("campusos_teacher_pending")
        if sb is not None:
            res = (
                sb.table("campusos_teacher_pending")
                .select("id, college_id, teacher_name, email, profile_image, email_verified, status, created_at, updated_at, reviewed_at, reviewed_by, rejection_reason, notification_status")
                .eq("college_id", int(college_id))
                .eq("status", status)
                .order("created_at", desc=True)
                .execute()
            )
            return res.data or []

        with self._lock:
            conn = self._ensure_sqlite()
            try:
                rows = conn.execute(
                    """
                    SELECT id, college_id, teacher_name, email, profile_image,
                           email_verified, status, created_at, updated_at, reviewed_at,
                           reviewed_by, rejection_reason, notification_status
                    FROM campusos_teacher_pending
                    WHERE college_id = ? AND status = ?
                    ORDER BY created_at DESC
                    """,
                    (int(college_id), status),
                ).fetchall()
                result = []
                for r in rows:
                    d = dict(r)
                    d["email_verified"] = bool(d.get("email_verified"))
                    result.append(d)
                return result
            finally:
                conn.close()

    def get_pending_teacher_by_id(self, pending_id: str) -> Optional[Dict[str, Any]]:
        sb = self._get_supabase_for("campusos_teacher_pending")
        if sb is not None:
            res = sb.table("campusos_teacher_pending").select("*").eq("id", pending_id).limit(1).execute()
            return res.data[0] if res.data else None

        with self._lock:
            conn = self._ensure_sqlite()
            try:
                row = conn.execute("SELECT * FROM campusos_teacher_pending WHERE id = ? LIMIT 1", (pending_id,)).fetchone()
                if not row:
                    return None
                d = dict(row)
                d["email_verified"] = bool(d.get("email_verified"))
                return d
            finally:
                conn.close()

    def update_pending_teacher(self, pending_id: str, fields: Dict[str, Any]) -> None:
        fields = dict(fields)
        fields["updated_at"] = _now_iso()
        sb = self._get_supabase_for("campusos_teacher_pending")
        if sb is not None:
            sb.table("campusos_teacher_pending").update(fields).eq("id", pending_id).execute()
            return

        with self._lock:
            conn = self._ensure_sqlite()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cols, vals = [], []
                for k, v in fields.items():
                    cols.append(f"{k} = ?")
                    vals.append((1 if v else 0) if isinstance(v, bool) else v)
                vals.append(pending_id)
                conn.execute(f"UPDATE campusos_teacher_pending SET {', '.join(cols)} WHERE id = ?", vals)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def transition_pending_teacher_status(
        self,
        *,
        pending_id: str,
        college_id: int,
        new_status: str,
        reviewed_by: str,
        rejection_reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        now_iso = _now_iso()
        with self._lock:
            rec = self.get_pending_teacher_by_id(pending_id)
            if not rec or int(rec.get("college_id", -1)) != int(college_id):
                raise ApprovalNotFoundError("Pending teacher registration not found for this college.")
            if rec.get("status") != APPROVAL_STATUS_PENDING:
                raise ApprovalConflictError(f"This teacher registration has already been {rec.get('status')}.")

            upd = {
                "status": new_status,
                "reviewed_at": now_iso,
                "reviewed_by": reviewed_by,
                "rejection_reason": (rejection_reason or "").strip() or None,
            }
            sb = self._get_supabase_for("campusos_teacher_pending")
            if sb is not None:
                upd["updated_at"] = now_iso
                res = (
                    sb.table("campusos_teacher_pending")
                    .update(upd)
                    .eq("id", pending_id)
                    .eq("status", APPROVAL_STATUS_PENDING)
                    .execute()
                )
                if not res.data:
                    raise ApprovalConflictError("This teacher registration was already processed.")
                return res.data[0]

            conn = self._ensure_sqlite()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    """
                    UPDATE campusos_teacher_pending
                    SET status = ?, reviewed_at = ?, reviewed_by = ?, rejection_reason = ?, updated_at = ?
                    WHERE id = ? AND college_id = ? AND status = 'pending'
                    """,
                    (new_status, now_iso, reviewed_by, upd["rejection_reason"], now_iso, pending_id, int(college_id)),
                )
                if cur.rowcount == 0:
                    conn.execute("ROLLBACK")
                    raise ApprovalConflictError("This teacher registration was already processed.")
                conn.execute("COMMIT")
                rec.update(upd)
                return rec
            except ApprovalConflictError:
                raise
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()


_approval_repo = _ApprovalRepository()


def get_approval_repository() -> _ApprovalRepository:
    return _approval_repo
