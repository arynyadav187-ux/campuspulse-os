import json
import math
import os
import re
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

import requests
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from auth import (
    authenticate_user,
    create_session,
    get_current_user,
    get_optional_user,
    normalize_mobile,
    register_student,
    require_roles,
    revoke_session,
    update_user_language,
)
from automation import (
    GENERATED_DIR,
    check_overdue_outpasses,
    classify_ticket,
    current_time,
    escalate_ticket_to_chief_warden,
    generate_approval_pdf,
    generate_escalation_pdf,
    generate_executive_pdf,
    log_automation,
    notify_student_resolution,
    process_sla_jobs,
    run_ticket_pipeline,
    start_scheduler,
)
from database import BASE_DIR, connect, init_db
from whatsapp import (
    dispatch_whatsapp,
    format_display_phone,
    format_ghost_meal_alert_msg,
    format_sos_msg,
    format_surplus_rescue_msg,
    format_ticket_dispatch_msg,
    get_staff_contact,
    normalize_phone,
    resolve_whatsapp_lang,
)

load_dotenv(BASE_DIR / ".env")
STATIC_DIR = BASE_DIR / "static"
UPLOAD_DIR = BASE_DIR / "uploads"
STATIC_DIR.mkdir(exist_ok=True)
UPLOAD_DIR.mkdir(exist_ok=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    scheduler = start_scheduler()
    app.state.scheduler = scheduler
    yield
    if scheduler:
        scheduler.shutdown(wait=False)


app = FastAPI(
    title="CampusPulse OS v3",
    version="3.0.0",
    description="MMMUT Gorakhpur automated campus operations with RBAC, mandatory photo proof, multilingual UI/WhatsApp (EN/HI), Ghost Meal & Mess Wastage Solver, and Chief Warden SLA escalation.",
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.mount("/generated", StaticFiles(directory=str(GENERATED_DIR)), name="generated")
app.mount("/uploads", StaticFiles(directory=str(UPLOAD_DIR)), name="uploads")


# ---------- Request Models ----------

class LoginBody(BaseModel):
    role: str = Field(description="student | warden | faculty")
    identifier: str = Field(min_length=2, max_length=60)
    mobile: str = Field(min_length=8, max_length=20)
    preferred_lang: Optional[str] = "en"


class RegisterBody(BaseModel):
    identifier: str = Field(min_length=4, max_length=60)
    full_name: str = Field(min_length=2, max_length=120)
    mobile: str = Field(min_length=10, max_length=20)
    branch: str = "CSE"
    preferred_lang: str = "en"


class LanguageBody(BaseModel):
    preferred_lang: str


class TicketPreviewBody(BaseModel):
    description: str = ""
    location: str = ""


class TicketProof(BaseModel):
    proof_note: str = Field(min_length=3, max_length=1000)


class StaffContactBody(BaseModel):
    department: str = Field(min_length=2, max_length=80)
    role_label: str = Field(min_length=2, max_length=120)
    name: str = Field(min_length=2, max_length=120)
    phone: str = Field(min_length=8, max_length=25)
    callmebot_apikey: str = ""
    preferred_lang: str = "auto"
    is_escalation: bool = False


class StaffContactPatch(BaseModel):
    name: Optional[str] = None
    role_label: Optional[str] = None
    phone: Optional[str] = None
    callmebot_apikey: Optional[str] = None
    preferred_lang: Optional[str] = None
    active: Optional[bool] = None


class TestWhatsAppBody(BaseModel):
    phone: str = Field(min_length=8, max_length=25)
    name: str = "Judge Demo Recipient"
    department: str = "Demo Test"
    callmebot_apikey: str = ""
    lang: Optional[str] = None


class SettingsBody(BaseModel):
    auto_whatsapp_enabled: Optional[bool] = None
    whatsapp_lang: Optional[str] = None
    registered_hostelers: Optional[int] = Field(default=None, ge=10, le=5000)
    hotspot_threshold: Optional[int] = Field(default=None, ge=2, le=20)
    webhook_url: Optional[str] = None


class ApprovalBody(BaseModel):
    student_name: str
    roll_number: str
    request_type: str
    details: str


class OutpassBody(BaseModel):
    roll_number: str
    start_date: date
    end_date: date
    reason: str = Field(min_length=3, max_length=500)


class NoticeBody(BaseModel):
    text: str = Field(min_length=10, max_length=10000)


class SOSBody(BaseModel):
    message: str = "Emergency assistance requested"
    location: str = "MMMUT campus"


class ResourceBody(BaseModel):
    status: str


class SimulateBody(BaseModel):
    hours: float = Field(default=6, ge=0.5, le=72)


class ReassignBody(BaseModel):
    department: str


class MealOptOutBody(BaseModel):
    meal_date: Optional[str] = None
    meal_type: str = Field(description="Breakfast | Lunch | Snacks | Dinner")


class SurplusBody(BaseModel):
    item_name: str = Field(min_length=2, max_length=160)
    category: str = "Main Course"
    quantity_kg: float = Field(gt=0, le=500)
    plates_total: int = Field(gt=0, le=2000)
    meal_type: str = "Lunch"
    location: str = "Central Mess · Counter 1"
    safe_until: str = "Today 10:00 PM"
    broadcast: bool = True


class SurplusClaimBody(BaseModel):
    plates: int = Field(default=1, ge=1, le=5)


class MessAuditBody(BaseModel):
    meal_date: Optional[str] = None
    meal_type: str = "Lunch"
    cooked_plates: int = Field(ge=0, le=5000)
    served_plates: int = Field(ge=0, le=5000)
    notes: str = ""


# ---------- Helpers ----------

async def _save_uploaded_photo(photo: UploadFile, prefix: str) -> str:
    if not photo or not photo.filename:
        raise HTTPException(422, "Photo proof is mandatory. Please attach a JPG, PNG, or WebP image.")
    ext = Path(photo.filename).suffix.lower()
    if ext not in {".jpg", ".jpeg", ".png", ".webp"}:
        raise HTTPException(415, "Photo must be JPG, PNG, or WebP.")
    contents = await photo.read(8 * 1024 * 1024 + 1)
    if not contents:
        raise HTTPException(422, "Uploaded photo is empty. Please choose a valid image.")
    if len(contents) > 8 * 1024 * 1024:
        raise HTTPException(413, "Photo must be 8 MB or smaller.")
    filename = f"{prefix}_{datetime.now().strftime('%Y%m%d%H%M%S%f')}{ext}"
    (UPLOAD_DIR / filename).write_bytes(contents)
    return f"/uploads/{filename}"


def _maybe_ai_triage(description: str, location: str):
    provider = os.getenv("AI_PROVIDER", "gemini").lower()
    prompt = (
        "Classify this campus maintenance report (English, Hinglish, or Hindi). Return JSON only with fields "
        "category, urgency, spare_part. category must be one of Electrical, Plumbing, "
        "Wi-Fi, Mess, Academic/Projector, Energy Waste, General Maintenance; urgency "
        "must be CRITICAL, HIGH, or NORMAL. Focus on the actual PROBLEM, not the room name "
        "(e.g., 'mess fan broken' -> Electrical, 'washroom bulb fused' -> Electrical). "
        "Report: " + description + " Location: " + location
    )
    try:
        if provider == "groq" and os.getenv("GROQ_API_KEY"):
            response = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {os.environ['GROQ_API_KEY']}"},
                json={"model": "llama-3.1-8b-instant",
                      "messages": [{"role": "user", "content": prompt}],
                      "temperature": 0.1},
                timeout=8,
            )
            response.raise_for_status()
            payload = response.json()["choices"][0]["message"]["content"]
        elif provider == "gemini" and os.getenv("GEMINI_API_KEY"):
            response = requests.post(
                "https://generativelanguage.googleapis.com/v1beta/models/"
                "gemini-2.0-flash:generateContent",
                params={"key": os.environ["GEMINI_API_KEY"]},
                json={"contents": [{"parts": [{"text": prompt}]}],
                      "generationConfig": {"responseMimeType": "application/json"}},
                timeout=8,
            )
            response.raise_for_status()
            payload = response.json()["candidates"][0]["content"]["parts"][0]["text"]
        else:
            return None
        parsed = json.loads(payload)
        allowed = {"Electrical", "Plumbing", "Wi-Fi", "Mess", "Academic/Projector",
                   "Energy Waste", "General Maintenance"}
        urgency = str(parsed.get("urgency", "")).upper()
        if parsed.get("category") not in allowed or urgency not in {"CRITICAL", "HIGH", "NORMAL"}:
            return None
        return {**parsed, "urgency": urgency}
    except (requests.RequestException, KeyError, ValueError, TypeError):
        return None


def _decorate_ticket(ticket: dict) -> dict:
    now = current_time()
    created = datetime.fromisoformat(ticket["created_at"])
    deadline = created + timedelta(hours=ticket["sla_hours"])
    total_sec = max(1, int(ticket["sla_hours"] * 3600))
    remaining = max(0, int((deadline - now).total_seconds()))
    ticket["deadline_at"] = deadline.isoformat()
    ticket["remaining_seconds"] = remaining
    ticket["sla_progress_percent"] = min(100, round((total_sec - remaining) * 100 / total_sec, 1))
    ticket["assigned_display_phone"] = format_display_phone(ticket.get("assigned_to_phone", ""))
    try:
        ticket["pipeline_steps"] = json.loads(ticket.get("pipeline_trace") or "[]")
    except ValueError:
        ticket["pipeline_steps"] = []
    return ticket


def _decorate_wa(row: dict) -> dict:
    row["display_phone"] = format_display_phone(row.get("phone", ""))
    return row


def _require_mess_manager_or_warden(user: dict):
    if user["role"] == "warden":
        return
    if user["role"] == "faculty" and user["department"].lower() == "mess manager":
        return
    raise HTTPException(403, "Only Chief Warden or Mess Manager can manage mess inventory & audits.")


def _build_mess_summary(user: dict, meal_date_str: Optional[str] = None) -> dict:
    target_date = meal_date_str or current_time().date().isoformat()
    with connect() as db:
        reg_row = db.execute("SELECT value FROM settings WHERE key='registered_hostelers'").fetchone()
        registered = int(reg_row["value"]) if reg_row else 240
        opt_rows = db.execute(
            "SELECT * FROM meal_opt_outs WHERE meal_date=?", (target_date,)
        ).fetchall()
        skip_rows = db.execute(
            "SELECT * FROM meal_skips WHERE meal_date=?", (target_date,)
        ).fetchall()
        surplus_rows = db.execute(
            "SELECT * FROM surplus_food ORDER BY status ASC, id DESC LIMIT 30"
        ).fetchall()
        audit_rows = db.execute(
            "SELECT * FROM mess_audits ORDER BY id DESC LIMIT 14"
        ).fetchall()
        totals = db.execute(
            """SELECT COALESCE(SUM(ghost_meals),0) total_ghost,
               COALESCE(SUM(opted_out_count),0) total_prevented_audit,
               COALESCE(SUM(waste_kg),0) total_waste_kg,
               COALESCE(SUM(saved_kg),0) total_saved_kg FROM mess_audits"""
        ).fetchone()
        total_opt_outs_all = db.execute("SELECT COUNT(*) FROM meal_opt_outs").fetchone()[0]

    # Weather demand adjustment
    weather_adj = 0
    try:
        w = weather()
        weather_adj = w.get("meal_demand_adjustment_percent", 0)
    except Exception:
        weather_adj = 0

    meals = []
    my_opt_outs = []
    for mtype in ("Breakfast", "Lunch", "Snacks", "Dinner"):
        m_opts = [r for r in opt_rows if r["meal_type"].lower() == mtype.lower()]
        m_skips = [r for r in skip_rows if r["meal"].lower() == mtype.lower()]
        # Unique student skips
        opt_rolls = {r["roll_number"].upper() for r in m_opts}
        outpass_count = sum(1 for r in m_opts if r["source"] == "OUTPASS") + len(m_skips)
        voluntary_count = sum(1 for r in m_opts if r["source"] != "OUTPASS")
        prevented = len(opt_rolls) + len(m_skips)
        base_expected = max(0, registered - prevented)
        recommended = max(0, round(base_expected * (1 + weather_adj / 100.0)))
        food_saved_kg = round(prevented * 0.45, 2)
        money_saved_inr = round(prevented * 45.0, 0)
        is_mine = user["identifier"].upper() in opt_rolls
        if is_mine:
            my_opt_outs.append(mtype)
        meals.append({
            "meal_type": mtype,
            "meal_date": target_date,
            "registered": registered,
            "outpass_skips": outpass_count,
            "voluntary_opt_outs": voluntary_count,
            "ghost_meals_prevented": prevented,
            "weather_adj_pct": weather_adj,
            "recommended_plates": recommended,
            "food_saved_kg": food_saved_kg,
            "money_saved_inr": money_saved_inr,
            "i_opted_out": is_mine,
        })

    surplus_list = [dict(r) for r in surplus_rows]
    total_surplus_kg = round(sum(float(r["remaining_kg"]) for r in surplus_list if r["status"] == "AVAILABLE"), 1)
    today_prevented = sum(m["ghost_meals_prevented"] for m in meals)

    return {
        "date": target_date,
        "registered_hostelers": registered,
        "weather_adj_pct": weather_adj,
        "meals": meals,
        "my_opt_outs": my_opt_outs,
        "surplus_food": surplus_list,
        "total_surplus_kg": total_surplus_kg,
        "audits": [dict(r) for r in audit_rows],
        "stats": {
            "today_ghost_prevented": today_prevented,
            "today_food_saved_kg": round(today_prevented * 0.45, 1),
            "today_money_saved_inr": int(today_prevented * 45),
            "total_surplus_kg": total_surplus_kg,
            "lifetime_ghost_detected": int(totals["total_ghost"]),
            "lifetime_prevented": int(totals["total_prevented_audit"]) + total_opt_outs_all,
            "lifetime_waste_kg": round(float(totals["total_waste_kg"]), 1),
            "lifetime_saved_kg": round(float(totals["total_saved_kg"]) + total_opt_outs_all * 0.45, 1),
        },
    }


# ---------- Public / Home ----------

@app.get("/", include_in_schema=False)
def home():
    index_file = STATIC_DIR / "index.html"
    if not index_file.is_file():
        raise HTTPException(404, "Frontend static/index.html is missing.")
    return FileResponse(index_file)


@app.get("/api/health")
def health():
    return {"ok": True, "service": "CampusPulse OS v3", "clock": current_time().isoformat()}


# ---------- Auth & RBAC ----------

@app.post("/api/auth/login")
def login(body: LoginBody):
    user = authenticate_user(body.role, body.identifier, body.mobile, preferred_lang=body.preferred_lang)
    if not user:
        raise HTTPException(
            401,
            f"Invalid {body.role} ID or mobile number. Use a demo pill below or sign up as a new student.",
        )
    token = create_session(user["id"])
    return {"token": token, "user": user}


@app.post("/api/auth/register")
def register(body: RegisterBody):
    user = register_student(body.identifier, body.full_name, body.mobile, body.branch, preferred_lang=body.preferred_lang)
    token = create_session(user["id"])
    log_automation(
        "AUTH_PIPELINE", "Student Onboarding", "SUCCESS",
        f"New student {user['full_name']} ({user['identifier']}) registered [{user['preferred_lang'].upper()}].",
        duration_ms=0.9,
    )
    return {"token": token, "user": user}


@app.patch("/api/auth/language")
def set_language(body: LanguageBody, user: dict = Depends(get_current_user)):
    lang = update_user_language(user["id"], body.preferred_lang)
    return {"preferred_lang": lang}


@app.get("/api/auth/me")
def me(user: dict = Depends(get_current_user)):
    return {"user": {k: v for k, v in user.items() if k != "token"}}


@app.post("/api/auth/logout")
def logout(user: Optional[dict] = Depends(get_optional_user)):
    if user and user.get("token"):
        revoke_session(user["token"])
    return {"ok": True}


@app.get("/api/auth/demo-accounts")
def demo_accounts():
    return {
        "accounts": [
            {"role": "student", "label": "Aarav Singh", "identifier": "2022CS001", "mobile": "9876543210", "department": "CSE Student"},
            {"role": "warden", "label": "Dr. R. K. Verma", "identifier": "WARDEN01", "mobile": "9999900001", "department": "Chief Warden"},
            {"role": "faculty", "label": "Ramesh Kumar", "identifier": "ELEC01", "mobile": "9999900002", "department": "Electrician"},
            {"role": "faculty", "label": "Suresh Yadav", "identifier": "PLUMB01", "mobile": "9999900003", "department": "Plumber"},
            {"role": "faculty", "label": "Vikash Tiwari", "identifier": "IT01", "mobile": "9999900004", "department": "IT/Wi-Fi"},
            {"role": "faculty", "label": "Manoj Gupta", "identifier": "MESS01", "mobile": "9999900005", "department": "Mess Manager"},
            {"role": "faculty", "label": "Deepak Mishra", "identifier": "AV01", "mobile": "9999900007", "department": "Academic/AV"},
            {"role": "faculty", "label": "Santosh Patel", "identifier": "GEN01", "mobile": "9999900008", "department": "General Maintenance"},
        ]
    }


# ---------- Dashboard (Role-Aware) ----------

@app.get("/api/dashboard")
def dashboard(user: dict = Depends(get_current_user)):
    role = user["role"]
    with connect() as db:
        all_tickets = db.execute(
            "SELECT * FROM tickets WHERE master_id IS NULL ORDER BY created_at DESC"
        ).fetchall()
        resources = db.execute("SELECT * FROM resources ORDER BY id").fetchall()
        alerts = db.execute(
            "SELECT * FROM alerts WHERE acknowledged=0 ORDER BY created_at DESC LIMIT 30"
        ).fetchall()
        approvals = db.execute("SELECT * FROM approvals ORDER BY created_at DESC LIMIT 30").fetchall()
        outpasses = db.execute(
            """SELECT o.*, s.name AS student_name, s.roll_number FROM outpasses o
               JOIN students s ON s.id = o.student_id ORDER BY o.created_at DESC LIMIT 30"""
        ).fetchall()
        students = db.execute("SELECT * FROM students ORDER BY id").fetchall()
        notices = db.execute("SELECT * FROM notices ORDER BY created_at DESC LIMIT 10").fetchall()
        lost_found = db.execute("SELECT * FROM lost_found ORDER BY created_at DESC LIMIT 40").fetchall()
        staff_contacts = db.execute(
            "SELECT * FROM staff_contacts ORDER BY is_escalation ASC, id ASC"
        ).fetchall()
        wa_logs = db.execute(
            "SELECT * FROM whatsapp_logs ORDER BY id DESC LIMIT 60"
        ).fetchall()
        auto_runs = db.execute(
            "SELECT * FROM automation_runs ORDER BY id DESC LIMIT 60"
        ).fetchall()
        settings_rows = db.execute("SELECT key, value FROM settings").fetchall()
        wa_total = db.execute("SELECT COUNT(*) FROM whatsapp_logs").fetchone()[0]
        auto_total = db.execute("SELECT COUNT(*) FROM automation_runs").fetchone()[0]
        surplus_kg_row = db.execute(
            "SELECT COALESCE(SUM(remaining_kg), 0) FROM surplus_food WHERE status='AVAILABLE'"
        ).fetchone()
        today_opt_count = db.execute(
            "SELECT COUNT(*) FROM meal_opt_outs WHERE meal_date=?",
            (current_time().date().isoformat(),),
        ).fetchone()[0]

    decorated_tickets = [_decorate_ticket(dict(t)) for t in all_tickets]
    open_tickets = [t for t in decorated_tickets if t["status"] not in ("RESOLVED", "VERIFIED")]
    escalated_tickets = [t for t in decorated_tickets if t["status"] == "WARDEN_ESCALATED"]
    resolved_tickets = [t for t in decorated_tickets if t["status"] in ("RESOLVED", "VERIFIED")]

    dept_counts = {}
    for t in decorated_tickets:
        d = t.get("assigned_department") or t["category"]
        dept_counts[d] = dept_counts.get(d, 0) + 1

    # Role-filtered views (strict department match for workers!)
    my_tickets = decorated_tickets
    if role == "student":
        my_tickets = [
            t for t in decorated_tickets
            if t.get("reporter_user_id") == user["id"] or t.get("reporter_name") == user["full_name"]
        ]
    elif role == "faculty":
        user_dept = (user.get("department") or "").strip().lower()
        if user_dept and user_dept != "general":
            my_tickets = [
                t for t in decorated_tickets
                if (t.get("assigned_department") or "").strip().lower() == user_dept
            ]

    safe_contacts = []
    for c in staff_contacts:
        d = dict(c)
        d["display_phone"] = format_display_phone(d["phone"])
        if role != "warden":
            d["callmebot_apikey"] = "***" if d.get("callmebot_apikey") else ""
        safe_contacts.append(d)

    if role == "student":
        my_ids = {t["id"] for t in my_tickets}
        safe_wa = [
            _decorate_wa(dict(w)) for w in wa_logs
            if w["ticket_id"] in my_ids or normalize_mobile(w["phone"]) == normalize_mobile(user["mobile"])
        ]
    elif role == "faculty":
        user_dept = (user.get("department") or "").strip().lower()
        safe_wa = [
            _decorate_wa(dict(w)) for w in wa_logs
            if (w["department"] or "").strip().lower() == user_dept
            or normalize_mobile(w["phone"]) == normalize_mobile(user["mobile"])
        ]
    else:
        safe_wa = [_decorate_wa(dict(w)) for w in wa_logs]

    settings_map = {r["key"]: r["value"] for r in settings_rows}
    current_student = None
    if role == "student":
        current_student = next(
            (dict(s) for s in students if s["roll_number"].upper() == user["identifier"].upper()),
            None,
        )

    return {
        "user": {k: v for k, v in user.items() if k != "token"},
        "clock": current_time().isoformat(),
        "clock_offset_hours": float(settings_map.get("clock_offset_hours", "0")),
        "tickets": decorated_tickets,
        "my_tickets": my_tickets,
        "resources": [dict(r) for r in resources],
        "alerts": [dict(a) for a in alerts],
        "approvals": [dict(a) for a in approvals] if role != "faculty" else [],
        "outpasses": [dict(o) for o in outpasses] if role != "faculty" else [],
        "notices": [dict(n) for n in notices],
        "lost_found": [dict(l) for l in lost_found],
        "students": [dict(s) for s in students] if role == "warden" else ([current_student] if current_student else []),
        "current_student": current_student,
        "staff_contacts": safe_contacts,
        "whatsapp_logs": safe_wa,
        "automation_runs": [dict(r) for r in auto_runs],
        "settings": {
            "auto_whatsapp_enabled": settings_map.get("auto_whatsapp_enabled", "1") == "1",
            "whatsapp_lang": settings_map.get("whatsapp_lang", "en"),
            "registered_hostelers": int(settings_map.get("registered_hostelers", "240")),
            "hotspot_threshold": int(settings_map.get("hotspot_threshold", "3")),
            "webhook_url": settings_map.get("webhook_url", "") if role == "warden" else "",
        },
        "stats": {
            "total_incidents": len(decorated_tickets),
            "open_incidents": len(open_tickets),
            "escalated_incidents": len(escalated_tickets),
            "resolved_incidents": len(resolved_tickets),
            "total_reports": sum(t.get("report_count", 1) for t in decorated_tickets),
            "whatsapp_dispatches": wa_total,
            "automation_steps": auto_total,
            "surplus_kg": round(float(surplus_kg_row[0] or 0), 1),
            "lost_found_count": len(lost_found),
            "today_ghost_prevented": today_opt_count,
            "dept_breakdown": dept_counts,
        },
    }


# ---------- Tickets (Mandatory Photo!) ----------

@app.post("/api/tickets/preview")
def preview_ticket(body: TicketPreviewBody, user: dict = Depends(get_current_user)):
    """Live auto-routing preview while the user types."""
    res = classify_ticket(body.description, body.location)
    contact = get_staff_contact(res["department"])
    res["assigned_to_name"] = contact["name"] if contact else res["department"]
    return res


@app.post("/api/tickets")
def submit_ticket_json_blocked(user: dict = Depends(get_current_user)):
    raise HTTPException(
        422,
        "Photo proof is mandatory before submitting a problem. Please upload a photo.",
    )


@app.post("/api/tickets/photo")
async def submit_ticket_photo(
    description: str = Form(...),
    location: str = Form(...),
    building: Optional[str] = Form(None),
    floor: str = Form("Ground"),
    department_override: Optional[str] = Form(None),
    photo: UploadFile = File(...),
    user: dict = Depends(get_current_user),
):
    if len(description.strip()) < 3 or len(location.strip()) < 2:
        raise HTTPException(422, "Description and location are required.")
    photo_path = await _save_uploaded_photo(photo, "ticket")
    ai_result = _maybe_ai_triage(description.strip(), location.strip())
    outcome = run_ticket_pipeline(
        description=description.strip(),
        location=location.strip(),
        building=building,
        floor=floor.strip() or "Ground",
        photo_path=photo_path,
        reporter=user,
        ai_override=ai_result,
        department_override=department_override,
    )
    outcome["ticket"] = _decorate_ticket(outcome["ticket"])
    return outcome


@app.post("/api/tickets/{ticket_id}/start")
def start_ticket(ticket_id: int, user: dict = Depends(require_roles("faculty", "warden"))):
    with connect() as db:
        row = db.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Incident not found")
        db.execute("UPDATE tickets SET status='IN_PROGRESS' WHERE id=?", (ticket_id,))
        ticket = dict(db.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone())
    log_automation(
        "TICKET_PIPELINE", "Work Started", "SUCCESS",
        f"{user['full_name']} ({user['department']}) marked CP-{ticket_id} IN_PROGRESS.",
        ticket_id=ticket_id, duration_ms=0.5,
    )
    return {"ticket": _decorate_ticket(ticket)}


@app.post("/api/tickets/{ticket_id}/resolve")
def resolve_ticket(ticket_id: int, body: TicketProof, user: dict = Depends(require_roles("faculty", "warden"))):
    with connect() as db:
        row = db.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Incident not found")
        note = f"[{user['full_name']}] {body.proof_note.strip()}"
        db.execute(
            "UPDATE tickets SET status='RESOLVED', proof_note=?, resolved_at=? WHERE id=?",
            (note, current_time(db).isoformat(), ticket_id),
        )
        ticket = dict(db.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone())
    wa_log = notify_student_resolution(ticket)
    return {"ticket": _decorate_ticket(ticket), "whatsapp_dispatch": wa_log}


@app.post("/api/tickets/{ticket_id}/verify")
def verify_ticket(ticket_id: int, verified: bool = True, user: dict = Depends(require_roles("student", "warden"))):
    with connect() as db:
        row = db.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Incident not found")
        if row["status"] != "RESOLVED":
            raise HTTPException(409, "Only resolved incidents can be verified or reopened")
        status = "VERIFIED" if verified else "REOPENED"
        db.execute("UPDATE tickets SET status=? WHERE id=?", (status, ticket_id))
    log_automation(
        "RESOLUTION_LOOP", "Student Verification" if verified else "Ticket Reopened",
        "SUCCESS" if verified else "WARNING",
        f"CP-{ticket_id} marked {status} by {user['full_name']}.",
        ticket_id=ticket_id, duration_ms=0.6,
    )
    return {"id": ticket_id, "status": status}


@app.post("/api/tickets/{ticket_id}/escalate")
def force_escalate(ticket_id: int, user: dict = Depends(require_roles("warden", "faculty"))):
    res = escalate_ticket_to_chief_warden(ticket_id, reason=f"Manual escalation by {user['full_name']}")
    if not res:
        raise HTTPException(404, "Incident not found")
    res["ticket"] = _decorate_ticket(res["ticket"])
    return res


@app.post("/api/tickets/{ticket_id}/reassign")
def reassign_ticket(ticket_id: int, body: ReassignBody, user: dict = Depends(require_roles("warden", "faculty"))):
    contact = get_staff_contact(body.department)
    if not contact:
        raise HTTPException(404, f"Department '{body.department}' not found in directory.")
    with connect() as db:
        row = db.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Incident not found")
        db.execute(
            "UPDATE tickets SET assigned_department=?, assigned_to_name=?, assigned_to_phone=? WHERE id=?",
            (contact["department"], contact["name"], contact["phone"], ticket_id),
        )
        ticket = dict(db.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone())
    en_msg, hi_msg = format_ticket_dispatch_msg(ticket)
    wa_log = dispatch_whatsapp(
        contact["name"], contact["role_label"], contact["department"],
        contact["phone"], en_msg, "TICKET_REASSIGNED", message_hi=hi_msg,
        ticket_id=ticket_id, callmebot_apikey=contact.get("callmebot_apikey", ""),
        lang_mode=resolve_whatsapp_lang(staff_lang=contact.get("preferred_lang")),
    )
    log_automation(
        "TICKET_PIPELINE", "Reassigned to Worker", "SUCCESS",
        f"CP-{ticket_id} reassigned to {contact['department']} ({contact['name']}) & WhatsApp sent.",
        ticket_id=ticket_id, duration_ms=1.1,
    )
    return {"ticket": _decorate_ticket(ticket), "whatsapp_dispatch": wa_log}


@app.get("/api/tickets/{ticket_id}/escalation.pdf")
def escalation_pdf(ticket_id: int):
    with connect() as db:
        row = db.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Incident not found")
    path = generate_escalation_pdf(dict(row))
    return FileResponse(path, filename=path.name, media_type="application/pdf")


# ---------- Staff WhatsApp Directory & Automation Settings ----------

@app.get("/api/staff-contacts")
def list_staff_contacts(user: dict = Depends(get_current_user)):
    with connect() as db:
        rows = db.execute("SELECT * FROM staff_contacts ORDER BY is_escalation ASC, id ASC").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["display_phone"] = format_display_phone(d["phone"])
        if user["role"] != "warden":
            d["callmebot_apikey"] = "***" if d.get("callmebot_apikey") else ""
        out.append(d)
    return out


@app.post("/api/staff-contacts")
def add_staff_contact(body: StaffContactBody, user: dict = Depends(require_roles("warden"))):
    clean = normalize_phone(body.phone)
    plang = body.preferred_lang if body.preferred_lang in {"auto", "en", "hi", "both"} else "auto"
    now = current_time().isoformat()
    with connect() as db:
        try:
            cur = db.execute(
                """INSERT INTO staff_contacts(department, role_label, name, phone, callmebot_apikey,
                   preferred_lang, is_escalation, active, updated_at) VALUES(?, ?, ?, ?, ?, ?, ?, 1, ?)""",
                (body.department.strip(), body.role_label.strip(), body.name.strip(),
                 clean, body.callmebot_apikey.strip(), plang, int(body.is_escalation), now),
            )
        except Exception:
            raise HTTPException(409, "Department already exists. Edit its existing entry instead.")
        row = dict(db.execute("SELECT * FROM staff_contacts WHERE id=?", (cur.lastrowid,)).fetchone())
    row["display_phone"] = format_display_phone(row["phone"])
    return row


@app.patch("/api/staff-contacts/{contact_id}")
def update_staff_contact(contact_id: int, body: StaffContactPatch, user: dict = Depends(require_roles("warden"))):
    with connect() as db:
        row = db.execute("SELECT * FROM staff_contacts WHERE id=?", (contact_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Staff contact not found")
        name = body.name.strip() if body.name is not None else row["name"]
        role_label = body.role_label.strip() if body.role_label is not None else row["role_label"]
        phone = normalize_phone(body.phone) if body.phone is not None else row["phone"]
        cmb = body.callmebot_apikey.strip() if body.callmebot_apikey is not None else row["callmebot_apikey"]
        plang = body.preferred_lang if body.preferred_lang in {"auto", "en", "hi", "both"} else row["preferred_lang"]
        active = int(body.active) if body.active is not None else row["active"]
        db.execute(
            """UPDATE staff_contacts SET name=?, role_label=?, phone=?, callmebot_apikey=?,
               preferred_lang=?, active=?, updated_at=? WHERE id=?""",
            (name, role_label, phone, cmb, plang, active, current_time(db).isoformat(), contact_id),
        )
        updated = dict(db.execute("SELECT * FROM staff_contacts WHERE id=?", (contact_id,)).fetchone())
    updated["display_phone"] = format_display_phone(updated["phone"])
    log_automation(
        "DIRECTORY_SYNC", "Staff WhatsApp Updated", "SUCCESS",
        f"Updated {updated['department']} ({updated['name']}) → {updated['display_phone']} [WA: {plang.upper()}].",
        duration_ms=0.6,
    )
    return updated


@app.post("/api/whatsapp/test")
def test_whatsapp(body: TestWhatsAppBody, user: dict = Depends(require_roles("warden", "faculty"))):
    en_msg = (
        f"⚡ *CampusPulse OS — Live Automation Test*\n"
        f"Hello {body.name}! Your WhatsApp number is linked as *{body.department}* on MMMUT CampusPulse OS.\n"
        f"New student problems in this category will automatically route here."
    )
    hi_msg = (
        f"⚡ *CampusPulse OS — लाइव ऑटोमेशन टेस्ट*\n"
        f"नमस्ते {body.name}! आपका व्हाट्सएप नंबर MMMUT CampusPulse OS पर *{body.department}* के रूप में जुड़ गया है।\n"
        f"इस विभाग की नई छात्र शिकायतें अब सीधे आपको भेजी जाएँगी।"
    )
    lang_mode = resolve_whatsapp_lang(override_lang=body.lang)
    log = dispatch_whatsapp(
        recipient_name=body.name, recipient_role=body.department, department=body.department,
        phone=body.phone, message_en=en_msg, message_hi=hi_msg, event_type="TEST_PING",
        callmebot_apikey=body.callmebot_apikey, lang_mode=lang_mode,
    )
    log_automation(
        "WHATSAPP_ENGINE", "Test Dispatch Sent", "SUCCESS" if log["status"] in ("SENT_LIVE", "READY_WA_LINK") else "WARNING",
        f"Test WhatsApp [{lang_mode.upper()}] ({log['status']}) triggered for {body.name} ({log['display_phone']}).",
        duration_ms=1.0,
    )
    return log


@app.get("/api/whatsapp/logs")
def get_whatsapp_logs(limit: int = Query(default=50, ge=1, le=200), user: dict = Depends(get_current_user)):
    with connect() as db:
        rows = db.execute("SELECT * FROM whatsapp_logs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [_decorate_wa(dict(r)) for r in rows]


@app.patch("/api/automation/settings")
def update_settings(body: SettingsBody, user: dict = Depends(require_roles("warden"))):
    with connect() as db:
        if body.auto_whatsapp_enabled is not None:
            db.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('auto_whatsapp_enabled', ?)",
                       ("1" if body.auto_whatsapp_enabled else "0",))
        if body.whatsapp_lang in {"en", "hi", "both"}:
            db.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('whatsapp_lang', ?)",
                       (body.whatsapp_lang,))
        if body.registered_hostelers is not None:
            db.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('registered_hostelers', ?)",
                       (str(body.registered_hostelers),))
        if body.hotspot_threshold is not None:
            db.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('hotspot_threshold', ?)",
                       (str(body.hotspot_threshold),))
        if body.webhook_url is not None:
            db.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('webhook_url', ?)",
                       (body.webhook_url.strip(),))
    return {"ok": True}


@app.post("/api/automation/sweep")
def run_sweep(user: dict = Depends(require_roles("warden"))):
    escalated = process_sla_jobs()
    overdue = check_overdue_outpasses()
    log_automation(
        "SCHEDULER", "Manual Automation Sweep", "SUCCESS",
        f"Checked SLA watchdog ({len(escalated)} updated) and overdue outpasses ({overdue} updated).",
        duration_ms=1.8,
    )
    return {"escalated_ticket_ids": escalated, "overdue_outpasses": overdue}


# ---------- Mess Food Wastage Solver & Ghost Meal ----------

@app.get("/api/mess/summary")
def mess_summary(meal_date: Optional[str] = None, user: dict = Depends(get_current_user)):
    return _build_mess_summary(user, meal_date_str=meal_date)


@app.post("/api/mess/opt-out")
def toggle_meal_opt_out(body: MealOptOutBody, user: dict = Depends(require_roles("student"))):
    mtype = body.meal_type.strip().capitalize()
    if mtype not in {"Breakfast", "Lunch", "Snacks", "Dinner"}:
        raise HTTPException(422, "meal_type must be Breakfast, Lunch, Snacks, or Dinner.")
    target_date = body.meal_date or current_time().date().isoformat()
    now = current_time().isoformat()
    with connect() as db:
        student = db.execute(
            "SELECT * FROM students WHERE UPPER(roll_number)=UPPER(?)", (user["identifier"],)
        ).fetchone()
        if not student:
            raise HTTPException(404, "Student profile not found.")
        existing = db.execute(
            "SELECT * FROM meal_opt_outs WHERE student_id=? AND meal_date=? AND meal_type=?",
            (student["id"], target_date, mtype),
        ).fetchone()
        if existing:
            db.execute("DELETE FROM meal_opt_outs WHERE id=?", (existing["id"],))
            db.execute("UPDATE students SET mess_credits=MAX(0, mess_credits-?) WHERE id=?",
                       (existing["rebate_credited"], student["id"]))
            opted_out = False
            delta = -float(existing["rebate_credited"])
        else:
            db.execute(
                """INSERT INTO meal_opt_outs(student_id, student_name, roll_number, meal_date,
                   meal_type, source, rebate_credited, created_at) VALUES(?, ?, ?, ?, ?, 'STUDENT_OPT_OUT', 35.0, ?)""",
                (student["id"], student["name"], student["roll_number"], target_date, mtype, now),
            )
            db.execute("UPDATE students SET mess_credits=mess_credits+35.0 WHERE id=?", (student["id"],))
            opted_out = True
            delta = 35.0
        new_credit = db.execute("SELECT mess_credits FROM students WHERE id=?", (student["id"],)).fetchone()[0]
    log_automation(
        "GHOST_MEAL_SOLVER", "Meal Opt-Out Toggled", "SUCCESS",
        f"{user['full_name']} {'skipped' if opted_out else 're-joined'} {mtype} ({target_date}). "
        f"{'Prevented 1 ghost meal (0.45 kg) & credited ₹35.' if opted_out else 'Reverted ₹35 rebate.'}",
        duration_ms=0.8,
    )
    return {"opted_out": opted_out, "meal_type": mtype, "meal_date": target_date,
            "rebate_delta": delta, "mess_credits": new_credit}


@app.post("/api/mess/surplus")
def post_surplus(body: SurplusBody, user: dict = Depends(get_current_user)):
    _require_mess_manager_or_warden(user)
    now = current_time().isoformat()
    with connect() as db:
        cur = db.execute(
            """INSERT INTO surplus_food(item_name, category, quantity_kg, remaining_kg,
               plates_total, plates_left, meal_type, location, safe_until, posted_by, status, created_at)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'AVAILABLE', ?)""",
            (body.item_name.strip(), body.category, body.quantity_kg, body.quantity_kg,
             body.plates_total, body.plates_total, body.meal_type, body.location.strip(),
             body.safe_until.strip(), user["full_name"], now),
        )
        row = dict(db.execute("SELECT * FROM surplus_food WHERE id=?", (cur.lastrowid,)).fetchone())
        db.execute(
            """INSERT INTO alerts(alert_type, message, location, priority, created_at)
               VALUES('FOOD_RESCUE', ?, ?, 'HIGH', ?)""",
            (f"Surplus food: {body.item_name} ({body.quantity_kg:.1f} kg, {body.plates_total} plates) available until {body.safe_until}.",
             body.location, now),
        )
    wa_log = None
    if body.broadcast:
        warden = get_staff_contact("Chief Warden") or get_staff_contact("Mess Manager")
        if warden and warden.get("phone"):
            en, hi = format_surplus_rescue_msg(body.item_name, body.quantity_kg, body.plates_total, body.location, body.safe_until)
            wa_log = dispatch_whatsapp(
                warden["name"], "Food Rescue / NGO", "Mess Manager", warden["phone"],
                en, "FOOD_RESCUE", message_hi=hi,
                callmebot_apikey=warden.get("callmebot_apikey", ""),
            )
    log_automation(
        "MESS_WASTAGE_SOLVER", "Surplus Food Posted", "SUCCESS",
        f"Posted {body.quantity_kg:.1f} kg of {body.item_name} ({body.plates_total} plates) for rescue.",
        duration_ms=1.1,
    )
    return {"surplus": row, "whatsapp_dispatch": wa_log}


@app.post("/api/mess/surplus/{surplus_id}/claim")
def claim_surplus(surplus_id: int, body: SurplusClaimBody, user: dict = Depends(require_roles("student"))):
    now = current_time().isoformat()
    with connect() as db:
        row = db.execute("SELECT * FROM surplus_food WHERE id=?", (surplus_id,)).fetchone()
        if not row or row["status"] != "AVAILABLE" or row["plates_left"] <= 0:
            raise HTTPException(409, "This surplus tray has already been fully claimed.")
        take = min(body.plates, row["plates_left"])
        kg_per_plate = row["quantity_kg"] / max(1, row["plates_total"])
        new_plates = row["plates_left"] - take
        new_kg = max(0.0, round(row["remaining_kg"] - take * kg_per_plate, 2))
        new_status = "CLAIMED" if new_plates == 0 else "AVAILABLE"
        db.execute(
            "UPDATE surplus_food SET plates_left=?, remaining_kg=?, status=? WHERE id=?",
            (new_plates, new_kg, new_status, surplus_id),
        )
        db.execute(
            "INSERT INTO surplus_claims(surplus_id, student_id, student_name, plates, claimed_at) VALUES(?, ?, ?, ?, ?)",
            (surplus_id, user["id"], user["full_name"], take, now),
        )
        updated = dict(db.execute("SELECT * FROM surplus_food WHERE id=?", (surplus_id,)).fetchone())
    return {"surplus": updated, "claimed_plates": take}


@app.post("/api/mess/surplus/{surplus_id}/broadcast")
def broadcast_surplus(surplus_id: int, user: dict = Depends(get_current_user)):
    _require_mess_manager_or_warden(user)
    with connect() as db:
        row = db.execute("SELECT * FROM surplus_food WHERE id=?", (surplus_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Surplus item not found.")
    contact = get_staff_contact("Mess Manager") or get_staff_contact("Chief Warden")
    if not contact:
        raise HTTPException(404, "No Mess/Warden contact configured.")
    en, hi = format_surplus_rescue_msg(row["item_name"], row["remaining_kg"], row["plates_left"], row["location"], row["safe_until"])
    wa_log = dispatch_whatsapp(
        contact["name"], "Food Rescue Alert", "Mess Manager", contact["phone"],
        en, "FOOD_RESCUE", message_hi=hi, callmebot_apikey=contact.get("callmebot_apikey", ""),
    )
    return {"whatsapp_dispatch": wa_log}


@app.post("/api/mess/audit")
def log_mess_audit(body: MessAuditBody, user: dict = Depends(get_current_user)):
    _require_mess_manager_or_warden(user)
    target_date = body.meal_date or current_time().date().isoformat()
    mtype = body.meal_type.strip().capitalize()
    now = current_time().isoformat()
    with connect() as db:
        reg_row = db.execute("SELECT value FROM settings WHERE key='registered_hostelers'").fetchone()
        registered = int(reg_row["value"]) if reg_row else 240
        opted_out = db.execute(
            "SELECT COUNT(*) FROM meal_opt_outs WHERE meal_date=? AND LOWER(meal_type)=LOWER(?)",
            (target_date, mtype),
        ).fetchone()[0]
        ghost_meals = max(0, body.cooked_plates - body.served_plates)
        waste_kg = round(ghost_meals * 0.45, 2)
        saved_kg = round(opted_out * 0.45, 2)
        cur = db.execute(
            """INSERT INTO mess_audits(meal_date, meal_type, registered_count, opted_out_count,
               cooked_plates, served_plates, ghost_meals, waste_kg, saved_kg, notes, created_at)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (target_date, mtype, registered, opted_out, body.cooked_plates, body.served_plates,
             ghost_meals, waste_kg, saved_kg, body.notes.strip(), now),
        )
        audit = dict(db.execute("SELECT * FROM mess_audits WHERE id=?", (cur.lastrowid,)).fetchone())
    wa_log = None
    if ghost_meals >= 15:
        warden = get_staff_contact("Chief Warden")
        if warden and warden.get("phone"):
            en, hi = format_ghost_meal_alert_msg(mtype, ghost_meals, waste_kg)
            wa_log = dispatch_whatsapp(
                warden["name"], warden["role_label"], "Chief Warden", warden["phone"],
                en, "GHOST_MEAL_ALERT", message_hi=hi,
                callmebot_apikey=warden.get("callmebot_apikey", ""),
            )
    log_automation(
        "GHOST_MEAL_SOLVER", "Post-Meal Audit Logged", "WARNING" if ghost_meals >= 15 else "SUCCESS",
        f"{mtype} ({target_date}): cooked {body.cooked_plates}, served {body.served_plates} → {ghost_meals} ghost meals ({waste_kg} kg waste), {saved_kg} kg saved via opt-outs.",
        duration_ms=1.1,
    )
    return {"audit": audit, "whatsapp_dispatch": wa_log}


# ---------- Weather ----------

@app.get("/api/weather")
def weather():
    latitude = os.getenv("CAMPUS_LATITUDE", "26.7314")
    longitude = os.getenv("CAMPUS_LONGITUDE", "83.4331")
    try:
        response = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={"latitude": latitude, "longitude": longitude,
                    "current": "temperature_2m,precipitation,weather_code"},
            timeout=4,
        )
        response.raise_for_status()
        current = response.json()["current"]
        raining = float(current.get("precipitation", 0)) > 0 or current.get("weather_code") in (51, 53, 55, 61, 63, 65, 80, 81, 82)
        return {
            "source": "Open-Meteo",
            "location": "MMMUT Gorakhpur",
            "current": current,
            "meal_demand_adjustment_percent": -15 if raining else 0,
            "message": "Rain detected: -15% mess demand" if raining else "Clear weather: normal headcount",
        }
    except (requests.RequestException, KeyError, ValueError, TypeError):
        return {
            "source": "fallback",
            "location": "MMMUT Gorakhpur",
            "current": None,
            "meal_demand_adjustment_percent": 0,
            "message": "Baseline headcount active",
        }


# ---------- Outpasses & Approvals (Warden-ONLY Approval!) ----------

@app.post("/api/outpasses")
def create_outpass(body: OutpassBody, user: dict = Depends(get_current_user)):
    if body.end_date < body.start_date:
        raise HTTPException(422, "End date must be on or after start date")
    if (body.end_date - body.start_date).days > 31:
        raise HTTPException(422, "Outpass duration cannot exceed 32 days")
    roll = user["identifier"] if user["role"] == "student" else body.roll_number
    now = current_time().isoformat()
    with connect() as db:
        student = db.execute("SELECT * FROM students WHERE UPPER(roll_number)=UPPER(?)", (roll,)).fetchone()
        if not student:
            raise HTTPException(404, "Student roll number not found")
        cursor = db.execute(
            """INSERT INTO outpasses(student_id, start_date, end_date, reason, status, created_at)
               VALUES(?, ?, ?, ?, 'WARDEN_PENDING', ?)""",
            (student["id"], body.start_date.isoformat(), body.end_date.isoformat(), body.reason, now),
        )
        outpass_id = cursor.lastrowid
        skipped = 0
        current = body.start_date
        while current <= body.end_date:
            for meal in ("Breakfast", "Lunch", "Dinner"):
                cur = db.execute(
                    """INSERT OR IGNORE INTO meal_skips(student_id, meal_date, meal, outpass_id)
                       VALUES(?, ?, ?, ?)""",
                    (student["id"], current.isoformat(), meal, outpass_id),
                )
                if cur.rowcount:
                    skipped += 1
            current += timedelta(days=1)
        credit = round(skipped * 35.0, 2)
        db.execute("UPDATE outpasses SET skipped_meals=? WHERE id=?", (skipped, outpass_id))
        db.execute("UPDATE students SET mess_credits=mess_credits+? WHERE id=?", (credit, student["id"]))
        outpass = dict(db.execute("SELECT * FROM outpasses WHERE id=?", (outpass_id,)).fetchone())
        outpass["mess_rebate_credited"] = credit
    log_automation(
        "OUTPASS_SYNC", "Ghost Meal & Rebate Auto-Sync", "SUCCESS",
        f"Outpass #{outpass_id} ({roll}): auto-skipped {skipped} meals & credited ₹{credit}. Routed directly to Warden.",
        duration_ms=1.3,
    )
    return outpass


@app.post("/api/outpasses/{outpass_id}/advance")
def approve_outpass(outpass_id: int, user: dict = Depends(require_roles("warden"))):
    with connect() as db:
        row = db.execute("SELECT * FROM outpasses WHERE id=?", (outpass_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Outpass not found")
        if row["status"] == "OVERDUE":
            raise HTTPException(409, "Overdue outpass cannot be approved")
        db.execute("UPDATE outpasses SET status='APPROVED' WHERE id=?", (outpass_id,))
    log_automation("OUTPASS_SYNC", "Warden Approved Outpass", "SUCCESS",
                   f"Outpass #{outpass_id} approved directly by {user['full_name']}.", duration_ms=0.6)
    return {"id": outpass_id, "status": "APPROVED"}


@app.post("/api/outpasses/{outpass_id}/reject")
def reject_outpass(outpass_id: int, user: dict = Depends(require_roles("warden"))):
    with connect() as db:
        row = db.execute("SELECT * FROM outpasses WHERE id=?", (outpass_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Outpass not found")
        db.execute("UPDATE outpasses SET status='REJECTED' WHERE id=?", (outpass_id,))
    return {"id": outpass_id, "status": "REJECTED"}


@app.post("/api/approvals")
def create_approval(body: ApprovalBody, user: dict = Depends(get_current_user)):
    allowed = {"Outpass", "Bonafide Certificate", "Internship NOC", "Venue Booking"}
    if body.request_type not in allowed:
        raise HTTPException(422, f"Request type must be one of: {', '.join(sorted(allowed))}")
    with connect() as db:
        cursor = db.execute(
            """INSERT INTO approvals(student_name, roll_number, request_type, details,
               status, created_at) VALUES(?, ?, ?, ?, 'WARDEN_PENDING', ?)""",
            (body.student_name, body.roll_number, body.request_type, body.details,
             current_time(db).isoformat()),
        )
        return dict(db.execute("SELECT * FROM approvals WHERE id=?", (cursor.lastrowid,)).fetchone())


@app.post("/api/approvals/{approval_id}/advance")
def approve_request(approval_id: int, user: dict = Depends(require_roles("warden"))):
    with connect() as db:
        row = db.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Approval request not found")
        if row["status"] == "APPROVED":
            return dict(row)
        db.execute("UPDATE approvals SET status='APPROVED' WHERE id=?", (approval_id,))
        approved = dict(db.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone())
        path = generate_approval_pdf(approved)
        db.execute("UPDATE approvals SET document_path=? WHERE id=?", (path.name, approval_id))
        approved["document_path"] = path.name
    log_automation("APPROVAL_CHAIN", "Warden QR PDF Generated", "SUCCESS",
                   f"Generated signed QR PDF ({path.name}) for {approved['request_type']} #{approval_id}.", duration_ms=1.5)
    return approved


@app.post("/api/approvals/{approval_id}/reject")
def reject_approval(approval_id: int, user: dict = Depends(require_roles("warden"))):
    with connect() as db:
        row = db.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Approval request not found")
        db.execute("UPDATE approvals SET status='REJECTED' WHERE id=?", (approval_id,))
    return {"id": approval_id, "status": "REJECTED"}


# ---------- Attendance ----------

@app.get("/api/attendance/{roll_number}")
def attendance(roll_number: str, user: dict = Depends(get_current_user)):
    with connect() as db:
        student = db.execute("SELECT * FROM students WHERE UPPER(roll_number)=UPPER(?)", (roll_number,)).fetchone()
    if not student:
        raise HTTPException(404, "Student roll number not found")
    present, total = student["attendance_present"], student["attendance_total"]
    percent = round(present * 100 / total, 1) if total else 0
    needed = max(0, math.ceil((0.75 * total - present) / 0.25)) if total else 0
    return {"roll_number": student["roll_number"], "name": student["name"], "present": present, "total": total,
            "percentage": percent, "classes_needed_for_75_percent": needed,
            "meets_75_percent": percent >= 75}


# ---------- Notices (Warden Only) ----------

@app.post("/api/notices")
def digest_notice(body: NoticeBody, user: dict = Depends(require_roles("warden"))):
    text = body.text.strip()
    sentences = re.split(r"(?<=[.!?])\s+", text)
    dates = re.findall(
        r"\b(?:\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?|(?:\d{1,2}\s+)?(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2},?\s+\d{4})\b",
        text, flags=re.I,
    )
    branches = sorted(set(re.findall(r"\b(?:CSE|ECE|ME|CE|EE|IT|MCA|MBA)\b", text, re.I)))
    result = {"summary": sentences[0][:300], "deadlines": dates, "branches": branches}
    with connect() as db:
        cursor = db.execute(
            "INSERT INTO notices(raw_text, summary, deadlines, branches, created_at) VALUES(?, ?, ?, ?, ?)",
            (text, result["summary"], json.dumps(dates), json.dumps(branches), current_time(db).isoformat()),
        )
    result["id"] = cursor.lastrowid
    return result


# ---------- Lost & Found (Smart Matcher + Mandatory Photo + Safe SQLite!) ----------

from difflib import SequenceMatcher

LF_STOPWORDS = {
    "the", "a", "an", "my", "mine", "i", "me", "is", "was", "were", "are", "be", "been",
    "in", "at", "on", "near", "from", "to", "of", "for", "with", "by", "and", "or", "it",
    "this", "that", "these", "those", "have", "has", "had", "lost", "found", "missing",
    "item", "thing", "something", "some", "please", "call", "contact", "number", "no",
    "help", "very", "colour", "color", "kept", "left", "dropped", "got", "saw", "around",
    "block", "room", "floor", "hostel", "campus", "bhawan", "bhavan", "mmmut", "college",
    "mess", "central", "library", "canteen", "lab", "gate", "ground", "corridor", "hall",
    "seminar", "class", "classroom", "washroom", "bathroom", "toilet", "stair", "stairs",
    "parking", "road", "lawn", "park", "auditorium", "academic", "office", "desk", "table",
    "tagore", "subhash", "raman", "tilak", "vs", "sarojini", "kalpana", "north", "south",
    "मेस", "लाइब्रेरी", "कैंटीन", "कमरा", "हॉस्टल", "गेट", "लैब", "मैदान", "क्लास",
    "mera", "meri", "mere", "kho", "gaya", "gayi", "gaye", "mila", "mili", "mile", "hai",
    "tha", "thi", "ko", "ke", "ka", "ki", "se", "mein", "par", "pe", "pass", "koi", "ek",
    "मेरा", "मेरी", "खो", "गया", "गई", "मिला", "मिली", "है", "के", "का", "की", "में", "पर", "पास",
}

LF_COLORS = {
    "black", "white", "blue", "red", "green", "yellow", "brown", "grey", "gray",
    "silver", "gold", "golden", "pink", "purple", "orange", "navy", "maroon", "beige",
    "kala", "kali", "safed", "neela", "neeli", "laal", "lal", "hara", "peela", "bhura",
    "काला", "काली", "सफेद", "नीला", "लाल", "हरा", "पीला",
}

LF_SYNONYM_GROUPS = {
    "key": {"key", "chabi", "chaabi", "keychain", "keyring", "roomkey", "lockkey", "चाबी", "ताली"},
    "id_card": {"id", "idcard", "icard", "identity", "rollcard", "collegeid", "studentcard", "smartcard", "badge", "aadhar", "aadhaar", "pan", "license", "licence", "card", "आईडी", "कार्ड", "पहचान"},
    "wallet": {"wallet", "purse", "pouch", "batua", "moneybag", "बटुआ", "पर्स"},
    "phone": {"phone", "mobile", "smartphone", "cell", "cellphone", "iphone", "android", "redmi", "realme", "samsung", "oneplus", "poco", "vivo", "oppo", "nokia", "motorola", "moto", "मोबाइल", "फोन", "फ़ोन"},
    "earbuds": {"earbud", "earphone", "airpod", "tws", "headphone", "headset", "neckband", "buds", "earpiece", "boat", "realme", "oneplus", "noise", "इयरफोन", "ईयरफोन", "हेडफोन", "बड्स"},
    "charger": {"charger", "adapter", "adaptor", "cable", "typec", "usb", "powerbank", "charging", "brick", "चार्जर", "केबल", "पावरबैंक"},
    "bottle": {"bottle", "flask", "milton", "cello", "tumbler", "sipper", "waterbottle", "thermos", "बोतल", "बॉटल", "फ्लास्क"},
    "bag": {"bag", "backpack", "rucksack", "schoolbag", "laptopbag", "kitbag", "tote", "handbag", "बैग", "बस्ता"},
    "watch": {"watch", "smartwatch", "wristwatch", "fitbit", "ghadi", "घड़ी"},
    "glasses": {"glass", "glasses", "spectacle", "spec", "goggle", "sunglass", "eyewear", "chashma", "chasma", "चश्मा"},
    "laptop": {"laptop", "macbook", "chromebook", "thinkpad", "ideapad", "pavilion", "inspiron", "vivobook", "लैपटॉप"},
    "book": {"book", "notebook", "copy", "register", "diary", "note", "textbook", "folder", "file", "किताब", "कॉपी", "नोटबुक", "डायरी", "रजिस्टर"},
    "calculator": {"calculator", "calc", "casio", "कैलकुलेटर"},
    "umbrella": {"umbrella", "chata", "chhata", "छाता"},
    "jacket": {"jacket", "hoodie", "sweater", "coat", "shawl", "cap", "muffler", "blazer", "जैकेट", "हुडी", "स्वेटर", "टोपी"},
    "jewelry": {"ring", "chain", "bracelet", "pendant", "earring", "anklet", "bangle", "अंगूठी", "चैन", "ब्रेसलेट"},
    "pendrive": {"pendrive", "flashdrive", "usbdrive", "ssd", "hdd", "harddisk", "sdcard", "memorycard", "पेनड्राइव"},
    "cycle": {"cycle", "bicycle", "bike", "साइकिल"},
    "shoe": {"shoe", "slipper", "sandal", "chappal", "footwear", "जूता", "चप्पल"},
    "helmet": {"helmet", "हेलमेट"},
}

LF_TERM_TO_CONCEPT = {}
for _concept, _terms in LF_SYNONYM_GROUPS.items():
    for _t in _terms:
        LF_TERM_TO_CONCEPT.setdefault(_t, set()).add(_concept)

# Strip non-brand words that collide across categories
_AMBIGUOUS_BRANDS = {"realme", "oneplus", "noise", "lock"}
for _b in _AMBIGUOUS_BRANDS:
    LF_TERM_TO_CONCEPT.pop(_b, None)


def _lf_singular(tok: str) -> str:
    if len(tok) <= 3 or any(ord(c) > 127 for c in tok):
        return tok
    if tok.endswith("ies") and len(tok) > 4:
        return tok[:-3] + "y"
    if tok.endswith(("ches", "shes", "xes", "sses")):
        return tok[:-2]
    if tok.endswith("s") and not tok.endswith(("ss", "us", "is", "as")):
        return tok[:-1]
    return tok


def _lf_normalize_text(text: str) -> list[str]:
    raw = re.findall(r"[a-z0-9\u0900-\u097f]+", (text or "").lower())
    out = []
    for tok in raw:
        s = _lf_singular(tok)
        if s and s not in LF_STOPWORDS:
            out.append(s)
    # Also glue common two-word phrases (e.g., "id card" -> "idcard", "power bank" -> "powerbank", "water bottle" -> "waterbottle", "pen drive" -> "pendrive")
    joined = re.sub(r"[^a-z0-9\u0900-\u097f]+", "", (text or "").lower())
    for compound in ("idcard", "icard", "powerbank", "waterbottle", "pendrive", "flashdrive", "roomkey", "laptopbag", "smartwatch", "keychain"):
        if compound in joined and compound not in out:
            out.append(compound)
    return out


def _lf_concepts(tokens: list[str]) -> set[str]:
    found = set()
    for t in tokens:
        if t in LF_TERM_TO_CONCEPT:
            found |= LF_TERM_TO_CONCEPT[t]
    return found


def _lf_match_score(a: dict, b: dict) -> tuple[float, list[str]]:
    """Score how strongly a lost post and found post describe the same item.
    Requires at least one genuine item/category signal (colors/location alone never trigger a match).
    """
    a_cat = _lf_normalize_text(a.get("category", ""))
    b_cat = _lf_normalize_text(b.get("category", ""))
    a_desc = _lf_normalize_text(a.get("description", ""))
    b_desc = _lf_normalize_text(b.get("description", ""))
    _generic_loc = {"the", "a", "an", "in", "at", "on", "near", "from", "to", "of", "and", "or", "pass", "के", "पास", "में", "पर"}
    a_loc = {_lf_singular(t) for t in re.findall(r"[a-z0-9\u0900-\u097f]+", (a.get("location") or "").lower()) if t not in _generic_loc and len(t) >= 2}
    b_loc = {_lf_singular(t) for t in re.findall(r"[a-z0-9\u0900-\u097f]+", (b.get("location") or "").lower()) if t not in _generic_loc and len(t) >= 2}

    a_all = a_cat + a_desc
    b_all = b_cat + b_desc

    a_colors = {t for t in a_all if t in LF_COLORS}
    b_colors = {t for t in b_all if t in LF_COLORS}
    loc_tokens = a_loc | b_loc
    a_core = {t for t in a_all if t not in LF_COLORS and t not in loc_tokens and len(t) >= 2}
    b_core = {t for t in b_all if t not in LF_COLORS and t not in loc_tokens and len(t) >= 2}

    a_cat_concepts = _lf_concepts(a_cat)
    b_cat_concepts = _lf_concepts(b_cat)
    a_concepts = _lf_concepts(a_all)
    b_concepts = _lf_concepts(b_all)

    score = 0.0
    reasons = []

    # 1. Shared synonym concepts (handles EN/Hinglish/Hindi + wallet/purse, phone/mobile, earbuds/earphone, id card/icard)
    shared_cat_concepts = a_cat_concepts & b_cat_concepts
    shared_concepts = a_concepts & b_concepts
    if shared_cat_concepts:
        score += 8.0 * len(shared_cat_concepts)
        reasons.extend(sorted(shared_cat_concepts))
    elif shared_concepts:
        score += 6.0 * len(shared_concepts)
        reasons.extend(sorted(shared_concepts))

    # 2. Exact normalized non-color words (covers brands, names, roll numbers, unique traits)
    exact_core = a_core & b_core
    # Avoid double-counting concepts already added when word == concept name
    new_exact = [w for w in sorted(exact_core) if not (LF_TERM_TO_CONCEPT.get(w, set()) & shared_concepts)]
    if new_exact:
        score += 4.0 * min(len(new_exact), 3)
        reasons.extend(new_exact[:3])

    # 3. Fuzzy typo match (e.g., "botle" <-> "bottle", "walet" <-> "wallet", "chargar" <-> "charger")
    if score == 0:
        for wa in a_core:
            if len(wa) < 4:
                continue
            for wb in b_core:
                if len(wb) < 4:
                    continue
                if SequenceMatcher(None, wa, wb).ratio() >= 0.80:
                    score += 4.0
                    reasons.append(f"{wa}~{wb}")
                    break
            if score > 0:
                break

    # Reject if no real item match (prevents "black bag near mess" matching "black bottle near mess")
    if score < 4.0:
        return 0.0, []

    # 4. Bonus points for matching color & location
    shared_colors = sorted(a_colors & b_colors)
    if shared_colors:
        score += 1.5 * min(len(shared_colors), 2)
        reasons.append(shared_colors[0])

    shared_locs = sorted(a_loc & b_loc)
    if shared_locs:
        score += 1.5
        reasons.append(f"@{shared_locs[0]}")

    return round(score, 2), reasons[:5]


def _find_best_lf_match(candidate: dict, opposing_rows: list) -> tuple[Optional[dict], float, list[str]]:
    best_row, best_score, best_reasons = None, 0.0, []
    for row in opposing_rows:
        rd = dict(row)
        sc, reasons = _lf_match_score(candidate, rd)
        if sc > best_score:
            best_row, best_score, best_reasons = rd, sc, reasons
    return best_row, best_score, best_reasons


def _notify_lf_match(new_post: dict, match_post: dict, reasons: list[str]) -> list[dict]:
    reason_str = ", ".join(reasons) if reasons else new_post["category"]
    log_automation(
        "COMMUNITY_MATCH", "Lost & Found Auto-Match", "SUCCESS",
        f"Matched #{new_post['id']} ({new_post['post_type'].upper()}: {new_post['category']}) "
        f"↔ #{match_post['id']} ({match_post['post_type'].upper()}: {match_post['category']}) [{reason_str}].",
        duration_ms=0.8,
    )
    wa_logs = []
    # Notify existing poster
    if re.search(r"\d{10}", str(match_post.get("contact", ""))):
        en = (
            f"🔎 *CampusPulse OS — Lost & Found Match!*\n"
            f"A matching *{new_post['post_type'].upper()}* post (#{new_post['id']}) was added!\n"
            f"Item: *{new_post['category']}* — {new_post['description']}\n"
            f"Location: {new_post['location']}\n"
            f"Matched on: {reason_str}\n"
            f"Contact: *{new_post['contact']}*"
        )
        hi = (
            f"🔎 *CampusPulse OS — खोया-पाया मिलान!*\n"
            f"आपकी पोस्ट से मिलती-जुलती *{new_post['post_type'].upper()}* पोस्ट (#{new_post['id']}) मिली है!\n"
            f"वस्तु: *{new_post['category']}* — {new_post['description']}\n"
            f"स्थान: {new_post['location']}\n"
            f"संपर्क नंबर: *{new_post['contact']}*"
        )
        wa_logs.append(dispatch_whatsapp(
            "Campus Student", "Student", "Lost & Found", match_post["contact"],
            en, "LOST_FOUND_MATCH", message_hi=hi,
        ))
    # Also notify the new poster (if different mobile number)
    new_mob = normalize_mobile(new_post.get("contact", ""))
    old_mob = normalize_mobile(match_post.get("contact", ""))
    if re.search(r"\d{10}", str(new_post.get("contact", ""))) and new_mob != old_mob:
        en2 = (
            f"🔎 *CampusPulse OS — Instant Match Found!*\n"
            f"Your *{new_post['post_type'].upper()}* post (#{new_post['id']}) matched existing post *#{match_post['id']}*!\n"
            f"Item: *{match_post['category']}* — {match_post['description']}\n"
            f"Location: {match_post['location']}\n"
            f"Contact: *{match_post['contact']}*"
        )
        hi2 = (
            f"🔎 *CampusPulse OS — तुरंत मिलान हो गया!*\n"
            f"आपकी पोस्ट (#{new_post['id']}) पहले की पोस्ट *#{match_post['id']}* से मेल खाती है!\n"
            f"वस्तु: *{match_post['category']}* — {match_post['description']}\n"
            f"स्थान: {match_post['location']}\n"
            f"संपर्क नंबर: *{match_post['contact']}*"
        )
        wa_logs.append(dispatch_whatsapp(
            "Campus Student", "Student", "Lost & Found", new_post["contact"],
            en2, "LOST_FOUND_MATCH", message_hi=hi2,
        ))
    return wa_logs


@app.get("/api/lost-found")
def list_lost_found(user: dict = Depends(get_current_user)):
    with connect() as db:
        return [dict(row) for row in db.execute("SELECT * FROM lost_found ORDER BY id DESC")]


@app.post("/api/lost-found")
async def create_lost_found(
    post_type: str = Form(...),
    category: str = Form(...),
    description: str = Form(...),
    location: str = Form(...),
    contact: str = Form(...),
    photo: UploadFile = File(...),
    user: dict = Depends(get_current_user),
):
    ptype = post_type.strip().lower()
    if ptype not in {"lost", "found"}:
        raise HTTPException(422, "post_type must be lost or found")
    if len(category.strip()) < 2 or len(description.strip()) < 2 or len(location.strip()) < 2:
        raise HTTPException(422, "Category, description, and location are required.")
    photo_path = await _save_uploaded_photo(photo, "lf")
    opposing = "found" if ptype == "lost" else "lost"
    candidate = {
        "post_type": ptype,
        "category": category.strip(),
        "description": description.strip(),
        "location": location.strip(),
        "contact": contact.strip(),
    }

    # Commit INSERT + UPDATE first BEFORE calling log_automation / dispatch_whatsapp!
    # (Calling those inside `with connect() as db:` caused SQLite "database is locked"!)
    with connect() as db:
        rows = db.execute(
            "SELECT * FROM lost_found WHERE LOWER(TRIM(post_type))=? AND matched_post_id IS NULL ORDER BY id DESC",
            (opposing,),
        ).fetchall()
        match, match_score, match_reasons = _find_best_lf_match(candidate, rows)
        cursor = db.execute(
            """INSERT INTO lost_found(post_type, category, description, location, contact,
               photo_path, created_at, matched_post_id) VALUES(?, ?, ?, ?, ?, ?, ?, ?)""",
            (ptype, candidate["category"], candidate["description"], candidate["location"],
             candidate["contact"], photo_path, current_time(db).isoformat(), match["id"] if match else None),
        )
        post_id = cursor.lastrowid
        if match:
            db.execute("UPDATE lost_found SET matched_post_id=? WHERE id=?", (post_id, match["id"]))
            match["matched_post_id"] = post_id
        new_post = dict(db.execute("SELECT * FROM lost_found WHERE id=?", (post_id,)).fetchone())

    wa_logs = []
    if match:
        wa_logs = _notify_lf_match(new_post, match, match_reasons)

    return {
        "post": new_post,
        "match": match,
        "match_score": match_score,
        "match_reasons": match_reasons,
        "whatsapp_dispatches": wa_logs,
    }


@app.post("/api/lost-found/rematch")
def rematch_lost_found(user: dict = Depends(get_current_user)):
    """Retroactively scan all unmatched Lost & Found rows and link best-scoring pairs."""
    pairs_to_notify = []
    with connect() as db:
        lost_rows = [dict(r) for r in db.execute(
            "SELECT * FROM lost_found WHERE LOWER(TRIM(post_type))='lost' AND matched_post_id IS NULL ORDER BY id DESC"
        ).fetchall()]
        found_rows = [dict(r) for r in db.execute(
            "SELECT * FROM lost_found WHERE LOWER(TRIM(post_type))='found' AND matched_post_id IS NULL ORDER BY id DESC"
        ).fetchall()]

        scored_edges = []
        for lrow in lost_rows:
            for frow in found_rows:
                sc, reasons = _lf_match_score(lrow, frow)
                if sc >= 4.0:
                    scored_edges.append((sc, lrow, frow, reasons))
        scored_edges.sort(key=lambda x: x[0], reverse=True)

        used_lost, used_found = set(), set()
        for sc, lrow, frow, reasons in scored_edges:
            if lrow["id"] in used_lost or frow["id"] in used_found:
                continue
            db.execute("UPDATE lost_found SET matched_post_id=? WHERE id=?", (frow["id"], lrow["id"]))
            db.execute("UPDATE lost_found SET matched_post_id=? WHERE id=?", (lrow["id"], frow["id"]))
            used_lost.add(lrow["id"])
            used_found.add(frow["id"])
            lrow["matched_post_id"] = frow["id"]
            frow["matched_post_id"] = lrow["id"]
            pairs_to_notify.append((lrow, frow, sc, reasons))

    for lrow, frow, sc, reasons in pairs_to_notify:
        _notify_lf_match(frow, lrow, reasons)

    return {
        "matched_pairs_count": len(pairs_to_notify),
        "pairs": [
            {"lost_id": l["id"], "found_id": f["id"], "score": sc, "reasons": r}
            for l, f, sc, r in pairs_to_notify
        ],
    }


@app.post("/api/lost-found/{post_id}/unmatch")
def unmatch_lost_found(post_id: int, user: dict = Depends(get_current_user)):
    with connect() as db:
        row = db.execute("SELECT * FROM lost_found WHERE id=?", (post_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Lost & Found post not found.")
        partner_id = row["matched_post_id"]
        db.execute("UPDATE lost_found SET matched_post_id=NULL WHERE id=?", (post_id,))
        if partner_id:
            db.execute("UPDATE lost_found SET matched_post_id=NULL WHERE id=?", (partner_id,))
    return {"ok": True, "unmatched": [post_id] + ([partner_id] if partner_id else [])}


# ---------- SOS, Alerts, Resources ----------

@app.post("/api/sos")
def sos(body: SOSBody, user: dict = Depends(get_current_user)):
    with connect() as db:
        cursor = db.execute(
            """INSERT INTO alerts(alert_type, message, location, priority, created_at)
               VALUES('SOS', ?, ?, 'CRITICAL', ?)""",
            (f"[{user['full_name']}] {body.message}", body.location, current_time(db).isoformat()),
        )
    wa_logs = []
    for dept in ("Chief Warden", "Security"):
        contact = get_staff_contact(dept)
        if contact and contact.get("phone"):
            en, hi = format_sos_msg(body.location, body.message, user["full_name"], user["mobile"])
            wa_logs.append(dispatch_whatsapp(
                contact["name"], contact["role_label"], dept, contact["phone"],
                en, "SOS_EMERGENCY", message_hi=hi, callmebot_apikey=contact.get("callmebot_apikey", ""),
                lang_mode=resolve_whatsapp_lang(staff_lang=contact.get("preferred_lang")),
            ))
    log_automation("SOS_PIPELINE", "Emergency Broadcast", "ESCALATED",
                   f"SOS by {user['full_name']} at {body.location}. Fired {len(wa_logs)} critical WhatsApp alert(s).",
                   duration_ms=1.5)
    return {"id": cursor.lastrowid, "status": "logged", "priority": "CRITICAL", "whatsapp_dispatches": wa_logs}


@app.post("/api/alerts/{alert_id}/acknowledge")
def acknowledge_alert(alert_id: int, user: dict = Depends(require_roles("warden", "faculty"))):
    with connect() as db:
        cursor = db.execute("UPDATE alerts SET acknowledged=1 WHERE id=?", (alert_id,))
        if not cursor.rowcount:
            raise HTTPException(404, "Alert not found")
    return {"id": alert_id, "acknowledged": True}


# ---------- Time-Travel & Judge Demo ----------

@app.post("/api/demo/simulate")
def simulate_hours(body: SimulateBody = SimulateBody(), user: dict = Depends(require_roles("warden"))):
    hours = body.hours
    with connect() as db:
        db.execute("UPDATE settings SET value=CAST(value AS REAL)+? WHERE key='clock_offset_hours'", (hours,))
        simulated_now = current_time(db)
    escalated = process_sla_jobs()
    overdue = check_overdue_outpasses()
    report = generate_executive_pdf()
    log_automation(
        "TIME_TRAVEL", f"Simulated +{hours:g}h", "SUCCESS",
        f"Advanced demo clock by +{hours:g}h. {len(escalated)} ticket(s) escalated, {overdue} outpass(es) overdue.",
        duration_ms=2.2,
    )
    return {
        "simulated_time": simulated_now.isoformat(),
        "hours_advanced": hours,
        "escalated_ticket_ids": escalated,
        "overdue_outpasses": overdue,
        "executive_report": report.name,
        "report_url": f"/generated/{report.name}",
    }


@app.post("/api/demo/reset-clock")
def reset_clock(user: dict = Depends(require_roles("warden"))):
    with connect() as db:
        db.execute("UPDATE settings SET value='0' WHERE key='clock_offset_hours'")
    return {"ok": True, "clock": current_time().isoformat()}


@app.post("/api/demo/executive-pdf")
def create_exec_pdf(user: dict = Depends(require_roles("warden"))):
    report = generate_executive_pdf()
    return {"filename": report.name, "report_url": f"/generated/{report.name}"}
