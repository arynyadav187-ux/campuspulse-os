import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import Depends, Header, HTTPException

from database import connect

SESSION_HOURS = 24 * 7
VALID_LANGS = {"en", "hi", "hinglish"}


def _now_utc():
    return datetime.now(timezone.utc)


def normalize_mobile(raw: str) -> str:
    digits = re.sub(r"\D+", "", str(raw or ""))
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    return digits


def normalize_lang(raw: str) -> str:
    val = (raw or "en").strip().lower()
    return val if val in VALID_LANGS else "en"


def public_user(row) -> dict:
    return {
        "id": row["id"],
        "identifier": row["identifier"],
        "full_name": row["full_name"],
        "role": row["role"],
        "department": row["department"],
        "mobile": row["mobile"],
        "branch": row["branch"],
        "preferred_lang": row["preferred_lang"] if "preferred_lang" in row.keys() else "en",
    }


def create_session(user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    now = _now_utc()
    expires = now + timedelta(hours=SESSION_HOURS)
    with connect() as db:
        db.execute(
            "INSERT INTO sessions(token, user_id, created_at, expires_at) VALUES(?, ?, ?, ?)",
            (token, user_id, now.isoformat(), expires.isoformat()),
        )
    return token


def revoke_session(token: str):
    if not token:
        return
    with connect() as db:
        db.execute("DELETE FROM sessions WHERE token=?", (token,))


def authenticate_user(role: str, identifier: str, mobile: str, preferred_lang: Optional[str] = None) -> Optional[dict]:
    role = (role or "").strip().lower()
    ident = (identifier or "").strip().upper()
    mob = normalize_mobile(mobile)
    if role not in {"student", "warden", "faculty"} or not ident or len(mob) < 8:
        return None
    with connect() as db:
        row = db.execute(
            "SELECT * FROM users WHERE UPPER(identifier)=? AND role=? AND active=1",
            (ident, role),
        ).fetchone()
        if not row or normalize_mobile(row["mobile"]) != mob:
            return None
        if preferred_lang:
            lang = normalize_lang(preferred_lang)
            db.execute("UPDATE users SET preferred_lang=? WHERE id=?", (lang, row["id"]))
            row = db.execute("SELECT * FROM users WHERE id=?", (row["id"],)).fetchone()
    return public_user(row)


def update_user_language(user_id: int, preferred_lang: str) -> str:
    lang = normalize_lang(preferred_lang)
    with connect() as db:
        db.execute("UPDATE users SET preferred_lang=? WHERE id=?", (lang, user_id))
    return lang


def register_student(identifier: str, full_name: str, mobile: str, branch: str = "CSE", preferred_lang: str = "en") -> dict:
    ident = identifier.strip().upper()
    mob = normalize_mobile(mobile)
    name = full_name.strip() or f"Student {ident}"
    branch = (branch or "CSE").strip().upper()[:10]
    lang = normalize_lang(preferred_lang)
    if len(ident) < 4:
        raise HTTPException(422, "Roll number must be at least 4 characters.")
    if len(mob) < 10:
        raise HTTPException(422, "Enter a valid 10-digit mobile number.")
    now = _now_utc().isoformat()
    with connect() as db:
        existing = db.execute("SELECT id FROM users WHERE UPPER(identifier)=?", (ident,)).fetchone()
        if existing:
            raise HTTPException(409, "An account with this roll number already exists. Please sign in.")
        cur = db.execute(
            """INSERT INTO users(identifier, full_name, role, department, mobile, branch, preferred_lang, created_at)
               VALUES(?, ?, 'student', 'Student', ?, ?, ?, ?)""",
            (ident, name, mob, branch, lang, now),
        )
        db.execute(
            """INSERT OR IGNORE INTO students(name, roll_number, branch, attendance_present,
               attendance_total, mess_credits) VALUES(?, ?, ?, 60, 75, 0)""",
            (name, ident, branch),
        )
        row = db.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone()
    return public_user(row)


def _extract_token(authorization: Optional[str]) -> Optional[str]:
    if not authorization:
        return None
    parts = authorization.strip().split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return authorization.strip()


def get_optional_user(authorization: Optional[str] = Header(default=None)) -> Optional[dict]:
    token = _extract_token(authorization)
    if not token:
        return None
    with connect() as db:
        row = db.execute(
            """SELECT u.*, s.expires_at FROM sessions s
               JOIN users u ON u.id = s.user_id
               WHERE s.token = ? AND u.active = 1""",
            (token,),
        ).fetchone()
    if not row:
        return None
    if datetime.fromisoformat(row["expires_at"]) < _now_utc():
        revoke_session(token)
        return None
    user = public_user(row)
    user["token"] = token
    return user


def get_current_user(user: Optional[dict] = Depends(get_optional_user)) -> dict:
    if not user:
        raise HTTPException(401, "Authentication required. Please sign in.")
    return user


def require_roles(*allowed_roles: str):
    allowed = {r.lower() for r in allowed_roles}

    def dependency(user: dict = Depends(get_current_user)) -> dict:
        if user["role"].lower() not in allowed:
            raise HTTPException(
                403,
                f"Access denied. This action requires: {', '.join(sorted(allowed))}.",
            )
        return user

    return dependency
