"""Reusable 4-digit Email OTP generation, hashing, cooldown, and verification service."""

from __future__ import annotations

import datetime
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from auth import JWT_SECRET

OTP_PURPOSE_STUDENT_INVITE = "student_invite"
OTP_PURPOSE_TEACHER_INVITE = "teacher_invite"
OTP_PURPOSE_STUDENT_PASSWORD_RESET = "student_password_reset"
OTP_PURPOSE_STUDENT_SELF_PASSWORD = "student_self_password_change"
OTP_PURPOSE_HOD_LOGIN = "hod_login"

VALID_OTP_PURPOSES = {
    OTP_PURPOSE_STUDENT_INVITE,
    OTP_PURPOSE_TEACHER_INVITE,
    OTP_PURPOSE_STUDENT_PASSWORD_RESET,
    OTP_PURPOSE_STUDENT_SELF_PASSWORD,
    OTP_PURPOSE_HOD_LOGIN,
}

DEFAULT_OTP_EXPIRY_SECONDS = 300
DEFAULT_OTP_RESEND_COOLDOWN_SECONDS = 45
DEFAULT_OTP_MAX_ATTEMPTS = 5
DEFAULT_VERIFIED_TOKEN_TTL_SECONDS = 600


class OtpError(Exception):
    """Base error for OTP operations."""


class OtpCooldownError(OtpError):
    """Raised when a resend/new OTP is requested before the 45-second cooldown elapses."""

    def __init__(self, message: str, retry_after: int):
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


class OtpValidationError(OtpError):
    """Raised when OTP input is malformed, expired, mismatched, or already used."""

    def __init__(self, message: str, remaining_attempts: Optional[int] = None):
        super().__init__(message)
        self.remaining_attempts = remaining_attempts


class OtpAttemptsExceededError(OtpError):
    """Raised when maximum verification attempts are exhausted."""


@dataclass
class OtpChallenge:
    challenge_id: str
    purpose: str
    target_email: str
    masked_email: str
    subject_key: str
    expires_at: datetime.datetime
    resend_available_at: datetime.datetime
    cooldown_seconds: int
    expiry_seconds: int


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


def _otp_expiry_seconds() -> int:
    try:
        return max(60, int(os.getenv("OTP_EXPIRY_SECONDS", str(DEFAULT_OTP_EXPIRY_SECONDS))))
    except ValueError:
        return DEFAULT_OTP_EXPIRY_SECONDS


def _otp_cooldown_seconds() -> int:
    try:
        return max(10, int(os.getenv("OTP_RESEND_COOLDOWN_SECONDS", str(DEFAULT_OTP_RESEND_COOLDOWN_SECONDS))))
    except ValueError:
        return DEFAULT_OTP_RESEND_COOLDOWN_SECONDS


def _otp_max_attempts() -> int:
    try:
        return max(1, int(os.getenv("OTP_MAX_ATTEMPTS", str(DEFAULT_OTP_MAX_ATTEMPTS))))
    except ValueError:
        return DEFAULT_OTP_MAX_ATTEMPTS


def _hmac_key() -> bytes:
    secret = os.getenv("OTP_HMAC_SECRET", "").strip() or JWT_SECRET
    return secret.encode("utf-8")


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def mask_email(email: str) -> str:
    cleaned = (email or "").strip()
    if "@" not in cleaned:
        return "***"
    local, domain = cleaned.split("@", 1)
    if len(local) <= 2:
        masked_local = local[0] + "*" * max(1, len(local) - 1)
    else:
        masked_local = local[0] + "*" * (len(local) - 2) + local[-1]
    return f"{masked_local}@{domain}"


def generate_4digit_otp() -> str:
    """Cryptographically secure 4-digit numeric OTP using Python's secrets module."""
    return f"{secrets.randbelow(10000):04d}"


def hash_otp(otp_id: str, purpose: str, target_email: str, subject_key: str, otp_code: str, salt: str) -> str:
    payload = f"{otp_id}|{purpose}|{normalize_email(target_email)}|{subject_key}|{otp_code}|{salt}".encode("utf-8")
    return hmac.new(_hmac_key(), payload, hashlib.sha256).hexdigest()


def hash_token(token: str) -> str:
    return hmac.new(_hmac_key(), token.encode("utf-8"), hashlib.sha256).hexdigest()


class _OtpRepository:
    """Storage abstraction supporting Supabase `email_otps` with automatic local SQLite fallback."""

    def __init__(self, db_path: Optional[Path] = None):
        self._lock = threading.RLock()
        default_path = Path(__file__).resolve().parent.parent / "data" / "otp_store.sqlite3"
        self._db_path = db_path or Path(os.getenv("OTP_SQLITE_PATH", str(default_path)))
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
                supabase.table("email_otps").select("id").limit(1).execute()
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
                CREATE TABLE IF NOT EXISTS email_otps (
                    id TEXT PRIMARY KEY,
                    purpose TEXT NOT NULL,
                    target_email TEXT NOT NULL,
                    subject_key TEXT NOT NULL,
                    user_id TEXT,
                    otp_hash TEXT NOT NULL,
                    otp_salt TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 5,
                    is_used INTEGER NOT NULL DEFAULT 0,
                    used_at TEXT,
                    expires_at TEXT NOT NULL,
                    resend_available_at TEXT NOT NULL,
                    verified_token_hash TEXT,
                    verified_token_expires_at TEXT,
                    verified_token_used INTEGER NOT NULL DEFAULT 0,
                    metadata_json TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_email_otps_lookup
                ON email_otps (purpose, subject_key, target_email, is_used, created_at)
                """
            )
            self._sqlite_initialized = True
        return conn

    def get_latest_active(self, purpose: str, subject_key: str, target_email: str) -> Optional[Dict[str, Any]]:
        email_norm = normalize_email(target_email)
        sb = self._get_supabase()
        if sb is not None:
            res = (
                sb.table("email_otps")
                .select("*")
                .eq("purpose", purpose)
                .eq("subject_key", subject_key)
                .eq("target_email", email_norm)
                .eq("is_used", False)
                .order("created_at", desc=True)
                .limit(1)
                .execute()
            )
            return res.data[0] if res.data else None

        with self._lock:
            conn = self._ensure_sqlite()
            try:
                row = conn.execute(
                    """
                    SELECT * FROM email_otps
                    WHERE purpose = ? AND subject_key = ? AND target_email = ? AND is_used = 0
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (purpose, subject_key, email_norm),
                ).fetchone()
                return dict(row) if row else None
            finally:
                conn.close()

    def get_by_id(self, otp_id: str) -> Optional[Dict[str, Any]]:
        sb = self._get_supabase()
        if sb is not None:
            res = sb.table("email_otps").select("*").eq("id", otp_id).limit(1).execute()
            return res.data[0] if res.data else None

        with self._lock:
            conn = self._ensure_sqlite()
            try:
                row = conn.execute("SELECT * FROM email_otps WHERE id = ? LIMIT 1", (otp_id,)).fetchone()
                return dict(row) if row else None
            finally:
                conn.close()

    def invalidate_active(self, purpose: str, subject_key: str, target_email: str) -> None:
        email_norm = normalize_email(target_email)
        now_iso = _now_utc().isoformat()
        sb = self._get_supabase()
        if sb is not None:
            (
                sb.table("email_otps")
                .update({"is_used": True, "used_at": now_iso, "updated_at": now_iso})
                .eq("purpose", purpose)
                .eq("subject_key", subject_key)
                .eq("target_email", email_norm)
                .eq("is_used", False)
                .execute()
            )
            return

        with self._lock:
            conn = self._ensure_sqlite()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    UPDATE email_otps
                    SET is_used = 1, used_at = ?, updated_at = ?
                    WHERE purpose = ? AND subject_key = ? AND target_email = ? AND is_used = 0
                    """,
                    (now_iso, now_iso, purpose, subject_key, email_norm),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def insert_record(self, record: Dict[str, Any]) -> None:
        sb = self._get_supabase()
        if sb is not None:
            sb.table("email_otps").insert(record).execute()
            return

        with self._lock:
            conn = self._ensure_sqlite()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    INSERT INTO email_otps (
                        id, purpose, target_email, subject_key, user_id,
                        otp_hash, otp_salt, attempts, max_attempts, is_used,
                        used_at, expires_at, resend_available_at,
                        verified_token_hash, verified_token_expires_at, verified_token_used,
                        metadata_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record["id"],
                        record["purpose"],
                        record["target_email"],
                        record["subject_key"],
                        record.get("user_id"),
                        record["otp_hash"],
                        record["otp_salt"],
                        int(record.get("attempts", 0)),
                        int(record.get("max_attempts", 5)),
                        1 if record.get("is_used") else 0,
                        record.get("used_at"),
                        record["expires_at"],
                        record["resend_available_at"],
                        record.get("verified_token_hash"),
                        record.get("verified_token_expires_at"),
                        1 if record.get("verified_token_used") else 0,
                        record.get("metadata_json"),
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

    def delete_record(self, otp_id: str) -> None:
        sb = self._get_supabase()
        if sb is not None:
            sb.table("email_otps").delete().eq("id", otp_id).execute()
            return

        with self._lock:
            conn = self._ensure_sqlite()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM email_otps WHERE id = ?", (otp_id,))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def update_record(self, otp_id: str, fields: Dict[str, Any]) -> None:
        fields = dict(fields)
        fields["updated_at"] = _now_utc().isoformat()
        sb = self._get_supabase()
        if sb is not None:
            sb.table("email_otps").update(fields).eq("id", otp_id).execute()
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
                vals.append(otp_id)
                conn.execute(f"UPDATE email_otps SET {', '.join(cols)} WHERE id = ?", vals)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def atomic_verify_and_consume(
        self,
        *,
        otp_id: str,
        purpose: str,
        subject_key: str,
        target_email: str,
        otp_code: str,
        issue_verified_token: bool = False,
        verified_token_ttl_seconds: int = DEFAULT_VERIFIED_TOKEN_TTL_SECONDS,
    ) -> Dict[str, Any]:
        """Atomically verify an OTP, increment attempts on mismatch, and consume on match."""
        email_norm = normalize_email(target_email)
        now = _now_utc()
        now_iso = now.isoformat()

        def _check_record(rec: Optional[Dict[str, Any]]) -> Dict[str, Any]:
            if not rec:
                raise OtpValidationError("Verification challenge not found. Please request a new OTP.")
            if rec.get("purpose") != purpose:
                raise OtpValidationError("This OTP cannot be used for this operation.")
            if rec.get("subject_key") != subject_key or normalize_email(rec.get("target_email", "")) != email_norm:
                raise OtpValidationError("This OTP does not match the requested account or email.")
            if bool(rec.get("is_used")):
                raise OtpValidationError("This OTP has already been used or invalidated. Please request a new OTP.")
            expires_at = _parse_iso(rec.get("expires_at"))
            if not expires_at or now > expires_at:
                self.update_record(otp_id, {"is_used": True, "used_at": now_iso})
                raise OtpValidationError("This OTP has expired. Please request a new code.")

            attempts = int(rec.get("attempts") or 0)
            max_attempts = int(rec.get("max_attempts") or _otp_max_attempts())
            if attempts >= max_attempts:
                self.update_record(otp_id, {"is_used": True, "used_at": now_iso})
                raise OtpAttemptsExceededError("Maximum verification attempts exceeded. Please request a new OTP.")

            expected_hash = hash_otp(
                otp_id=rec["id"],
                purpose=purpose,
                target_email=email_norm,
                subject_key=subject_key,
                otp_code=otp_code,
                salt=rec["otp_salt"],
            )
            if not hmac.compare_digest(expected_hash, rec["otp_hash"]):
                new_attempts = attempts + 1
                remaining = max(0, max_attempts - new_attempts)
                upd: Dict[str, Any] = {"attempts": new_attempts}
                if new_attempts >= max_attempts:
                    upd["is_used"] = True
                    upd["used_at"] = now_iso
                self.update_record(otp_id, upd)
                if new_attempts >= max_attempts:
                    raise OtpAttemptsExceededError("Maximum verification attempts exceeded. Please request a new OTP.")
                raise OtpValidationError(
                    f"Invalid OTP code. {remaining} attempt(s) remaining.",
                    remaining_attempts=remaining,
                )

            update_fields: Dict[str, Any] = {"is_used": True, "used_at": now_iso}
            plain_verified_token = None
            if issue_verified_token:
                plain_verified_token = secrets.token_urlsafe(32)
                update_fields["verified_token_hash"] = hash_token(plain_verified_token)
                update_fields["verified_token_expires_at"] = (
                    now + datetime.timedelta(seconds=verified_token_ttl_seconds)
                ).isoformat()
                update_fields["verified_token_used"] = False

            self.update_record(otp_id, update_fields)
            metadata = {}
            if rec.get("metadata_json"):
                try:
                    metadata = json.loads(rec["metadata_json"])
                except Exception:
                    metadata = {}
            return {
                "otp_id": rec["id"],
                "purpose": purpose,
                "target_email": email_norm,
                "subject_key": subject_key,
                "user_id": rec.get("user_id"),
                "metadata": metadata,
                "verified_token": plain_verified_token,
            }

        sb = self._get_supabase()
        if sb is not None:
            with self._lock:
                rec = self.get_by_id(otp_id)
                return _check_record(rec)

        with self._lock:
            rec = self.get_by_id(otp_id)
            return _check_record(rec)

    def consume_verified_token(
        self,
        *,
        verified_token: str,
        purpose: str,
        subject_key: str,
        target_email: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Consume a single-use post-OTP authorization token bound to purpose and subject."""
        if not verified_token or not verified_token.strip():
            raise OtpValidationError("OTP verification is required before completing this action.")

        token_h = hash_token(verified_token.strip())
        now = _now_utc()
        now_iso = now.isoformat()

        with self._lock:
            sb = self._get_supabase()
            if sb is not None:
                res = (
                    sb.table("email_otps")
                    .select("*")
                    .eq("verified_token_hash", token_h)
                    .eq("purpose", purpose)
                    .eq("subject_key", subject_key)
                    .limit(1)
                    .execute()
                )
                rec = res.data[0] if res.data else None
            else:
                conn = self._ensure_sqlite()
                try:
                    row = conn.execute(
                        """
                        SELECT * FROM email_otps
                        WHERE verified_token_hash = ? AND purpose = ? AND subject_key = ?
                        LIMIT 1
                        """,
                        (token_h, purpose, subject_key),
                    ).fetchone()
                    rec = dict(row) if row else None
                finally:
                    conn.close()

            if not rec:
                raise OtpValidationError("Invalid or missing OTP verification token.")
            if target_email is not None and normalize_email(rec.get("target_email", "")) != normalize_email(target_email):
                raise OtpValidationError("Verification token does not match the target email.")
            if bool(rec.get("verified_token_used")):
                raise OtpValidationError("This verification token has already been used.")
            exp = _parse_iso(rec.get("verified_token_expires_at"))
            if not exp or now > exp:
                raise OtpValidationError("OTP verification session expired. Please verify a new OTP.")

            self.update_record(rec["id"], {"verified_token_used": True})
            return rec


_repo = _OtpRepository()


def get_otp_repository() -> _OtpRepository:
    return _repo


def create_otp_challenge(
    *,
    purpose: str,
    target_email: str,
    subject_key: str,
    send_email_fn: Callable[[str], None],
    user_id: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
    force_check_cooldown: bool = True,
) -> OtpChallenge:
    """
    Create a 4-digit OTP challenge, enforce 45s resend cooldown, invalidate previous OTPs,
    persist cryptographic hash, and send email via `send_email_fn(otp_code)`.
    Rolls back the new OTP record if `send_email_fn` raises an exception.
    """
    if purpose not in VALID_OTP_PURPOSES:
        raise ValueError(f"Unsupported OTP purpose: {purpose}")

    email_norm = normalize_email(target_email)
    if not email_norm or "@" not in email_norm:
        raise OtpValidationError("A valid email address is required for OTP verification.")

    now = _now_utc()
    expiry_sec = _otp_expiry_seconds()
    cooldown_sec = _otp_cooldown_seconds()
    max_attempts = _otp_max_attempts()

    with _repo._lock:
        if force_check_cooldown:
            existing = _repo.get_latest_active(purpose, subject_key, email_norm)
            if existing:
                resend_at = _parse_iso(existing.get("resend_available_at"))
                if resend_at and now < resend_at:
                    remaining = int((resend_at - now).total_seconds() + 0.999)
                    raise OtpCooldownError(
                        f"Please wait {remaining} seconds before requesting a new OTP.",
                        retry_after=remaining,
                    )

        # Invalidate any active previous OTP for the same purpose + subject + email
        _repo.invalidate_active(purpose, subject_key, email_norm)

        otp_id = uuid.uuid4().hex
        otp_code = generate_4digit_otp()
        salt = secrets.token_hex(16)
        otp_hash = hash_otp(otp_id, purpose, email_norm, subject_key, otp_code, salt)

        expires_at = now + datetime.timedelta(seconds=expiry_sec)
        resend_available_at = now + datetime.timedelta(seconds=cooldown_sec)

        record = {
            "id": otp_id,
            "purpose": purpose,
            "target_email": email_norm,
            "subject_key": subject_key,
            "user_id": str(user_id) if user_id is not None else None,
            "otp_hash": otp_hash,
            "otp_salt": salt,
            "attempts": 0,
            "max_attempts": max_attempts,
            "is_used": False,
            "used_at": None,
            "expires_at": expires_at.isoformat(),
            "resend_available_at": resend_available_at.isoformat(),
            "verified_token_hash": None,
            "verified_token_expires_at": None,
            "verified_token_used": False,
            "metadata_json": json.dumps(metadata) if metadata else None,
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
        }
        _repo.insert_record(record)

    # Deliver outside DB write lock (or clean up if delivery fails)
    try:
        send_email_fn(otp_code)
    except Exception:
        _repo.delete_record(otp_id)
        raise

    return OtpChallenge(
        challenge_id=otp_id,
        purpose=purpose,
        target_email=email_norm,
        masked_email=mask_email(email_norm),
        subject_key=subject_key,
        expires_at=expires_at,
        resend_available_at=resend_available_at,
        cooldown_seconds=cooldown_sec,
        expiry_seconds=expiry_sec,
    )


def verify_otp_challenge(
    *,
    challenge_id: str,
    purpose: str,
    subject_key: str,
    target_email: str,
    otp_code: str,
    issue_verified_token: bool = False,
) -> Dict[str, Any]:
    """Validate a 4-digit OTP code against a challenge and consume it on success."""
    cleaned_code = re.sub(r"\s+", "", otp_code or "")
    if not re.fullmatch(r"\d{4}", cleaned_code):
        raise OtpValidationError("Please enter a valid 4-digit numeric OTP.")

    return _repo.atomic_verify_and_consume(
        otp_id=(challenge_id or "").strip(),
        purpose=purpose,
        subject_key=subject_key,
        target_email=target_email,
        otp_code=cleaned_code,
        issue_verified_token=issue_verified_token,
    )


def get_challenge_cooldown_remaining(challenge_id: str) -> int:
    rec = _repo.get_by_id((challenge_id or "").strip())
    if not rec:
        return 0
    resend_at = _parse_iso(rec.get("resend_available_at"))
    if not resend_at:
        return 0
    now = _now_utc()
    if now >= resend_at:
        return 0
    return max(1, int((resend_at - now).total_seconds() + 0.999))


def get_challenge_record(challenge_id: str) -> Optional[Dict[str, Any]]:
    return _repo.get_by_id((challenge_id or "").strip())


def consume_verified_authorization_token(
    *,
    verified_token: str,
    purpose: str,
    subject_key: str,
    target_email: Optional[str] = None,
) -> Dict[str, Any]:
    return _repo.consume_verified_token(
        verified_token=verified_token,
        purpose=purpose,
        subject_key=subject_key,
        target_email=target_email,
    )
