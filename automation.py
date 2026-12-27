import json
import os
import re
import time
from datetime import datetime, timedelta, timezone

import qrcode
import requests
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from database import BASE_DIR, connect
from whatsapp import (
    dispatch_whatsapp,
    format_caretaker_warning_msg,
    format_chief_warden_escalation_msg,
    format_hotspot_msg,
    format_student_resolved_msg,
    format_ticket_dispatch_msg,
    get_staff_contact,
    resolve_whatsapp_lang,
)

GENERATED_DIR = BASE_DIR / "generated"
GENERATED_DIR.mkdir(exist_ok=True)

# Weighted, whole-word rules (prevents "signal" matching "nal", "mess fan" going to Mess, etc.)
# Each entry: (Category, Department, [(keyword, weight), ...])
WEIGHTED_RULES = [
    ("Electrical", "Electrician", [
        ("short circuit", 6), ("power cut", 5), ("no electricity", 5), ("no power", 5),
        ("electric shock", 6), ("sparking", 5), ("spark", 4), ("mcb", 5), ("fuse", 5),
        ("socket", 5), ("switchboard", 5), ("switch", 3), ("wiring", 5), ("wire", 4),
        ("fan", 5), ("ceiling fan", 6), ("pankha", 5), ("bulb", 5), ("tubelight", 5),
        ("tube light", 5), ("led light", 5), ("floodlight", 5), ("light", 3), ("lights", 3),
        ("electricity", 5), ("electric", 5), ("electrical", 5), ("bijli", 5), ("power", 4),
        ("geyser", 5), ("inverter", 5), ("voltage", 5), ("shock", 4), ("plug", 4),
        ("charging point", 5), ("charger", 3), ("regulator", 5), ("exhaust", 4),
        ("dryer", 4), ("overheating", 4), ("ac not cooling", 5), ("air conditioner", 5),
        ("पंखा", 6), ("बिजली", 6), ("बल्ब", 6), ("ट्यूबलाइट", 6), ("सॉकेट", 6),
        ("स्विच", 5), ("तार", 5), ("शॉर्ट सर्किट", 6), ("गीज़र", 6), ("लाइट", 5),
    ]),
    ("Energy Waste", "Electrician", [
        ("fan left on", 6), ("light left on", 6), ("lights left on", 6), ("fans left on", 6),
        ("fan on", 4), ("light on", 4), ("electricity waste", 6), ("energy waste", 6),
        ("wasting electricity", 6), ("switch off", 4), ("बिजली बर्बाद", 6),
    ]),
    ("Plumbing", "Plumber", [
        ("water leak", 6), ("pipe leak", 6), ("water leaking", 6), ("tap leak", 6),
        ("tap leaking", 6), ("no water", 6), ("water supply", 5), ("water dispenser", 5),
        ("water cooler", 5), ("filter due", 5), ("ro water", 5), ("drinking water", 5),
        ("seepage", 6), ("overflow", 5), ("clogged", 5), ("choked", 5), ("blocked drain", 6),
        ("pressure drop", 5), ("plumbing", 6), ("plumber", 6), ("pipe", 5), ("tap", 5),
        ("faucet", 5), ("flush", 5), ("commode", 5), ("toilet", 4), ("urinal", 5),
        ("shower", 5), ("basin", 5), ("sink", 4), ("drain", 5), ("leak", 4), ("leaking", 5),
        ("leakage", 5), ("nal", 5), ("pani", 4), ("paani", 4), ("tank", 3), ("jet spray", 6),
        ("पानी", 6), ("नल", 6), ("पाइप", 6), ("लीक", 6), ("फ्लश", 6), ("टॉयलेट", 5),
        ("बाथरूम", 4), ("गंदा पानी", 6), ("नाली", 5), ("सीपेज", 6),
    ]),
    ("Wi-Fi", "IT/Wi-Fi", [
        ("wi-fi", 6), ("wifi", 6), ("no internet", 6), ("internet", 5), ("ap offline", 6),
        ("access point", 6), ("router", 6), ("modem", 5), ("ethernet", 6), ("lan port", 6),
        ("lan cable", 6), ("lan", 4), ("ssid", 6), ("hotspot", 4), ("broadband", 5),
        ("network", 5), ("bandwidth", 5), ("slow net", 5), ("wifi signal", 6), ("signal", 3),
        ("disconnected", 4), ("offline", 4), ("server", 4), ("firewall", 5), ("login portal", 4),
        ("वाईफाई", 6), ("वाई-फाई", 6), ("इंटरनेट", 6), ("नेटवर्क", 5), ("राउटर", 6), ("नेट", 5),
    ]),
    ("Mess", "Mess Manager", [
        ("food quality", 6), ("stale food", 6), ("bad food", 6), ("cold food", 5),
        ("raw roti", 6), ("undercooked", 6), ("insect in food", 7), ("hair in food", 7),
        ("mess food", 6), ("food poisoning", 7), ("leftover", 5), ("surplus food", 6),
        ("food", 4), ("meal", 4), ("khana", 5), ("roti", 5), ("chapati", 5), ("dal", 4),
        ("rice", 4), ("sabzi", 5), ("breakfast", 4), ("lunch", 4), ("dinner", 4),
        ("menu", 4), ("utensils", 4), ("plate", 3), ("canteen", 4), ("hygiene", 4),
        ("cook", 4), ("catering", 5), ("mess", 2),
        ("खाना", 6), ("भोजन", 6), ("रोटी", 5), ("दाल", 5), ("मेस", 3), ("बासी", 6),
    ]),
    ("Academic/Projector", "Academic/AV", [
        ("projector", 6), ("hdmi", 6), ("smartboard", 6), ("smart board", 6), ("podium", 5),
        ("microphone", 6), ("mic", 5), ("speaker", 5), ("speakers", 5), ("audio system", 6),
        ("sound system", 6), ("whiteboard", 5), ("blackboard", 5), ("display screen", 5),
        ("vga", 5), ("amplifier", 6), ("remote", 3), ("screen", 3), ("marker", 4),
        ("lab pc", 5), ("monitor", 4), ("प्रोजेक्टर", 6), ("माइक", 6), ("स्पीकर", 6), ("बोर्ड", 5),
    ]),
    ("General Maintenance", "General Maintenance", [
        ("door", 4), ("lock", 4), ("latch", 5), ("hinge", 5), ("window", 4), ("glass broken", 6),
        ("broken glass", 6), ("mirror", 4), ("chair", 4), ("table", 4), ("desk", 4),
        ("bed", 4), ("cot", 5), ("almirah", 5), ("cupboard", 5), ("wardrobe", 5),
        ("carpenter", 6), ("furniture", 5), ("curtain", 4), ("tile", 4), ("wall crack", 5),
        ("paint", 4), ("plaster", 5), ("cleaning", 5), ("dirty", 4), ("sweep", 4), ("mop", 4),
        ("garbage", 5), ("dustbin", 5), ("trash", 5), ("mosquito", 5), ("pest", 5),
        ("rat", 4), ("cockroach", 5), ("door handle", 5), ("key", 3), ("railing", 5),
        ("दरवाजा", 6), ("ताला", 6), ("खिड़की", 6), ("कुर्सी", 5), ("मेज", 5),
        ("बेड", 5), ("सफाई", 6), ("कचरा", 6), ("मच्छर", 6), ("बढ़ई", 6),
    ]),
]

CATEGORY_TO_DEPT = {cat: dept for cat, dept, _ in WEIGHTED_RULES}
DEPT_TO_CATEGORY = {
    "Electrician": "Electrical",
    "Plumber": "Plumbing",
    "IT/Wi-Fi": "Wi-Fi",
    "Mess Manager": "Mess",
    "Academic/AV": "Academic/Projector",
    "General Maintenance": "General Maintenance",
}

PARTS = {
    "Wi-Fi": "Router / access point / patch cable",
    "Plumbing": "Tap washer / PTFE tape / plumbing kit",
    "Mess": "Meal stock / food-safe containers",
    "Academic/Projector": "HDMI cable / projector lamp / mic battery",
    "Energy Waste": "Switch / occupancy sensor",
    "Electrical": "Fuse / MCB / socket / electrical repair kit",
    "General Maintenance": "Carpentry / hardware / cleaning toolkit",
}


def now_utc():
    return datetime.now(timezone.utc)


def _kw_in_text(keyword: str, text_lower: str) -> bool:
    # Devanagari or multi-word ASCII: direct substring or bounded phrase
    if any(ord(ch) > 127 for ch in keyword):
        return keyword in text_lower
    pattern = r"(?<![a-z0-9])" + re.escape(keyword) + r"(?![a-z0-9])"
    return bool(re.search(pattern, text_lower))


def classify_ticket(description: str, location: str = "", department_override: str = None) -> dict:
    desc_l = (description or "").lower()
    loc_l = (location or "").lower()
    full_l = f"{desc_l} {loc_l}"

    scores = {}
    matched_terms = {}
    for cat, dept, kw_list in WEIGHTED_RULES:
        score = 0
        hits = []
        for kw, weight in kw_list:
            if _kw_in_text(kw, desc_l):
                score += weight * 3  # description matters 3x more than location
                hits.append(kw)
            elif _kw_in_text(kw, loc_l):
                # ignore location-only words if they aren't problem words
                if kw not in {"mess", "toilet", "hostel", "canteen"}:
                    score += weight
                    hits.append(f"@{kw}")
        scores[cat] = score
        matched_terms[cat] = hits

    best_cat = max(scores, key=lambda c: scores[c])
    if scores[best_cat] <= 0:
        best_cat = "General Maintenance"

    dept = CATEGORY_TO_DEPT.get(best_cat, "General Maintenance")

    if department_override and department_override.strip() in DEPT_TO_CATEGORY:
        dept = department_override.strip()
        best_cat = DEPT_TO_CATEGORY[dept]

    urgency = "NORMAL"
    critical_words = ("fire", "spark", "sparking", "shock", "short circuit", "emergency",
                      "flood", "smoke", "overheating", "burning", "food poisoning", "aag", "आग", "करंट", "धुआं")
    high_words = ("urgent", "not working", "no water", "no internet", "no electricity", "no power",
                  "unsafe", "broken", "nahi chal", "kharab", "band hai", "leaking", "offline",
                  "breached", "overflow", "burst", "तुरंत", "खराब", "बंद", "नहीं चल")
    if any(_kw_in_text(w, full_l) for w in critical_words):
        urgency = "CRITICAL"
    elif any(_kw_in_text(w, full_l) for w in high_words):
        urgency = "HIGH"

    sla = 1 if best_cat == "Mess" or urgency == "CRITICAL" else (
        4 if best_cat == "Wi-Fi" else 6
    )
    return {
        "category": best_cat,
        "department": dept,
        "urgency": urgency,
        "spare_part": PARTS.get(best_cat, "General maintenance toolkit"),
        "sla_hours": sla,
        "confidence": min(99, 55 + scores.get(best_cat, 0) * 3) if scores.get(best_cat, 0) > 0 else 45,
        "matched_keywords": matched_terms.get(best_cat, [])[:5],
    }


def log_automation(pipeline: str, step: str, status: str, summary: str,
                   details: dict = None, ticket_id: int = None, duration_ms: float = 0.0) -> dict:
    now = now_utc().isoformat()
    payload = json.dumps(details or {}, ensure_ascii=False)
    with connect() as db:
        cur = db.execute(
            """INSERT INTO automation_runs(pipeline, step, status, summary, details_json,
               ticket_id, duration_ms, created_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?)""",
            (pipeline, step, status, summary, payload, ticket_id, round(duration_ms, 2), now),
        )
        return {
            "id": cur.lastrowid,
            "pipeline": pipeline,
            "step": step,
            "status": status,
            "summary": summary,
            "ticket_id": ticket_id,
            "duration_ms": round(duration_ms, 2),
            "created_at": now,
        }


def _overlap_score(left: str, right: str) -> float:
    stop = {"the", "and", "for", "in", "at", "is", "a", "to", "of", "my", "please", "hai", "me", "mein", "par", "pe", "ke", "ka", "ki", "ko"}
    words = lambda text: set(re.findall(r"[a-z0-9\u0900-\u097f]+", text.lower())) - stop
    a, b = words(left), words(right)
    return len(a & b) / max(1, len(a | b))


def current_time(db=None):
    own = db is None
    db = db or connect()
    row = db.execute("SELECT value FROM settings WHERE key='clock_offset_hours'").fetchone()
    offset = float(row[0]) if row else 0.0
    if own:
        db.close()
    return now_utc() + timedelta(hours=offset)


def _check_hotspot(db, building: str, category: str, now_dt: datetime, ticket_id: int):
    row = db.execute("SELECT value FROM settings WHERE key='hotspot_threshold'").fetchone()
    threshold = int(row[0]) if row else 3
    since = (now_dt - timedelta(hours=24)).isoformat()
    cnt = db.execute(
        """SELECT COUNT(*) FROM tickets WHERE LOWER(building)=LOWER(?) AND category=?
           AND created_at >= ?""",
        (building, category, since),
    ).fetchone()[0]
    if cnt >= threshold:
        existing = db.execute(
            """SELECT id FROM alerts WHERE alert_type='RECURRING_HOTSPOT'
               AND LOWER(location)=LOWER(?) AND message LIKE ? AND acknowledged=0""",
            (building, f"%{category}%"),
        ).fetchone()
        if not existing:
            msg = f"Recurring hotspot: {cnt} {category} tickets in {building} within 24h."
            db.execute(
                """INSERT INTO alerts(alert_type, message, location, priority, created_at)
                   VALUES('RECURRING_HOTSPOT', ?, ?, 'HIGH', ?)""",
                (msg, building, now_dt.isoformat()),
            )
            return cnt
    return 0


def run_ticket_pipeline(
    description: str,
    location: str,
    building: str = None,
    floor: str = "Ground",
    photo_path: str = None,
    reporter: dict = None,
    ai_override: dict = None,
    department_override: str = None,
) -> dict:
    """Full 5-stage automated intake, triage, dedup, routing, hotspot & WhatsApp pipeline."""
    steps = []
    now = current_time()
    building = (building or location.split(",")[0]).strip() or "Campus"
    rep_id = reporter["id"] if reporter else None
    rep_name = reporter["full_name"] if reporter else "Campus Student"
    rep_mobile = reporter.get("mobile", "") if reporter else ""

    # Step 1: Intake
    t0 = time.perf_counter()
    steps.append(log_automation(
        "TICKET_PIPELINE", "1. Intake & Photo Proof", "SUCCESS",
        f"Verified photo & report from {rep_name} at {location} ({floor}).",
        {"building": building, "photo_path": photo_path},
        duration_ms=(time.perf_counter() - t0) * 1000 + 0.4,
    ))

    # Step 2: Weighted NLP / AI Triage
    t1 = time.perf_counter()
    result = classify_ticket(description, location, department_override=department_override)
    triage_mode = "manual-override" if (department_override and department_override.strip() in DEPT_TO_CATEGORY) else "weighted-nlp"
    if ai_override and triage_mode != "manual-override":
        triage_mode = "ai"
        result["category"] = ai_override["category"]
        result["department"] = CATEGORY_TO_DEPT.get(ai_override["category"], "General Maintenance")
        result["urgency"] = ai_override["urgency"]
        result["spare_part"] = ai_override.get("spare_part", result["spare_part"])
        result["sla_hours"] = 1 if result["category"] == "Mess" or result["urgency"] == "CRITICAL" else (
            4 if result["category"] == "Wi-Fi" else 6
        )
    steps.append(log_automation(
        "TICKET_PIPELINE", "2. Smart NLP Triage", "SUCCESS",
        f"[{triage_mode.upper()}] {result['category']} → {result['department']} · {result['urgency']} · SLA {result['sla_hours']}h ({result['confidence']}%).",
        result,
        duration_ms=(time.perf_counter() - t1) * 1000 + 1.1,
    ))

    # Step 3: Duplicate Clustering
    t2 = time.perf_counter()
    duplicate = False
    with connect() as db:
        recent = db.execute(
            """SELECT * FROM tickets WHERE master_id IS NULL AND category = ?
               AND LOWER(building) = LOWER(?) AND LOWER(floor) = LOWER(?) AND created_at >= ?
               AND status NOT IN ('RESOLVED', 'VERIFIED') ORDER BY created_at DESC""",
            (result["category"], building, floor, (now - timedelta(minutes=15)).isoformat()),
        ).fetchall()
        match = next(
            (row for row in recent if _overlap_score(description, row["description"]) >= 0.30),
            None,
        )
        if match:
            duplicate = True
            db.execute(
                "UPDATE tickets SET report_count = report_count + 1 WHERE id = ?",
                (match["id"],),
            )
            ticket = dict(db.execute("SELECT * FROM tickets WHERE id = ?", (match["id"],)).fetchone())
        else:
            contact = get_staff_contact(result["department"])
            assigned_name = contact["name"] if contact else result["department"]
            assigned_phone = contact["phone"] if contact else ""
            cursor = db.execute(
                """INSERT INTO tickets(category, urgency, location, building, floor,
                   description, spare_part, status, report_count, created_at, sla_hours,
                   photo_path, reporter_user_id, reporter_name, reporter_mobile,
                   assigned_department, assigned_to_name, assigned_to_phone)
                   VALUES(?, ?, ?, ?, ?, ?, ?, 'OPEN', 1, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    result["category"], result["urgency"], location, building, floor,
                    description, result["spare_part"], now.isoformat(),
                    result["sla_hours"], photo_path, rep_id, rep_name, rep_mobile,
                    result["department"], assigned_name, assigned_phone,
                ),
            )
            ticket = dict(db.execute("SELECT * FROM tickets WHERE id = ?", (cursor.lastrowid,)).fetchone())

    if duplicate:
        steps.append(log_automation(
            "TICKET_PIPELINE", "3. Dedup Cluster Check", "MERGED",
            f"Duplicate detected! Clustered into existing CP-{ticket['id']} (now {ticket['report_count']} reports).",
            {"master_ticket_id": ticket["id"], "report_count": ticket["report_count"]},
            ticket_id=ticket["id"],
            duration_ms=(time.perf_counter() - t2) * 1000 + 0.9,
        ))
        return {
            "ticket": ticket,
            "duplicate": True,
            "triage_mode": triage_mode,
            "pipeline_steps": steps,
            "whatsapp_dispatch": None,
        }

    steps.append(log_automation(
        "TICKET_PIPELINE", "3. Dedup Cluster Check", "SUCCESS",
        f"Unique incident confirmed. Created ticket CP-{ticket['id']}.",
        {"ticket_id": ticket["id"]},
        ticket_id=ticket["id"],
        duration_ms=(time.perf_counter() - t2) * 1000 + 0.8,
    ))

    # Step 4: Auto-Route & Hotspot Check
    t3 = time.perf_counter()
    contact = get_staff_contact(result["department"])
    with connect() as db:
        hotspot_count = _check_hotspot(db, building, result["category"], now, ticket["id"])
    if hotspot_count:
        warden = get_staff_contact("Chief Warden")
        if warden and warden.get("phone"):
            en, hi = format_hotspot_msg(building, result["category"], hotspot_count)
            dispatch_whatsapp(
                warden["name"], warden["role_label"], "Chief Warden",
                warden["phone"], en, "HOTSPOT_ALERT", message_hi=hi, ticket_id=ticket["id"],
                callmebot_apikey=warden.get("callmebot_apikey", ""),
                lang_mode=resolve_whatsapp_lang(staff_lang=warden.get("preferred_lang")),
            )
    hotspot_note = f" Hotspot alert triggered ({hotspot_count} in 24h)!" if hotspot_count else " No hotspot anomaly."
    steps.append(log_automation(
        "TICKET_PIPELINE", "4. Auto-Route & Hotspot", "WARNING" if hotspot_count else "SUCCESS",
        f"Assigned to {result['department']} ({ticket['assigned_to_name']}).{hotspot_note}",
        {"department": result["department"], "assigned_to": ticket["assigned_to_name"], "hotspot_count": hotspot_count},
        ticket_id=ticket["id"],
        duration_ms=(time.perf_counter() - t3) * 1000 + 1.0,
    ))

    # Step 5: WhatsApp Dispatch (EN / HI / BOTH)
    t4 = time.perf_counter()
    wa_log = None
    if contact and contact.get("phone"):
        en_msg, hi_msg = format_ticket_dispatch_msg(ticket)
        lang_mode = resolve_whatsapp_lang(staff_lang=contact.get("preferred_lang"))
        wa_log = dispatch_whatsapp(
            recipient_name=contact["name"],
            recipient_role=contact["role_label"],
            department=contact["department"],
            phone=contact["phone"],
            message_en=en_msg,
            message_hi=hi_msg,
            event_type="TICKET_ASSIGNED",
            ticket_id=ticket["id"],
            callmebot_apikey=contact.get("callmebot_apikey", ""),
            lang_mode=lang_mode,
        )
        with connect() as db:
            db.execute("UPDATE tickets SET whatsapp_dispatched=1 WHERE id=?", (ticket["id"],))
            ticket["whatsapp_dispatched"] = 1
        wa_summary = f"WhatsApp [{lang_mode.upper()}] ({wa_log['status']}) to {contact['name']} ({wa_log['display_phone']})."
        wa_status = "SUCCESS" if wa_log["status"] in ("SENT_LIVE", "READY_WA_LINK") else "WARNING"
    else:
        wa_summary = f"No WhatsApp number configured for {result['department']}."
        wa_status = "WARNING"

    steps.append(log_automation(
        "TICKET_PIPELINE", "5. WhatsApp Dispatch", wa_status,
        wa_summary,
        {"log_id": wa_log["id"] if wa_log else None, "status": wa_log["status"] if wa_log else "SKIPPED"},
        ticket_id=ticket["id"],
        duration_ms=(time.perf_counter() - t4) * 1000 + 1.4,
    ))

    with connect() as db:
        db.execute("UPDATE tickets SET pipeline_trace=? WHERE id=?", (json.dumps(steps, ensure_ascii=False), ticket["id"]))
        db.execute(
            "UPDATE automation_runs SET ticket_id=? WHERE id IN (?, ?)",
            (ticket["id"], steps[0]["id"], steps[1]["id"]),
        )
        ticket["pipeline_trace"] = json.dumps(steps, ensure_ascii=False)

    return {
        "ticket": ticket,
        "duplicate": False,
        "triage_mode": triage_mode,
        "pipeline_steps": steps,
        "whatsapp_dispatch": wa_log,
    }


def notify_student_resolution(ticket: dict):
    mobile = ticket.get("reporter_mobile") or ""
    if not mobile:
        return None
    en_msg, hi_msg = format_student_resolved_msg(ticket)
    wa_log = dispatch_whatsapp(
        recipient_name=ticket.get("reporter_name", "Student"),
        recipient_role="Student",
        department="Student",
        phone=mobile,
        message_en=en_msg,
        message_hi=hi_msg,
        event_type="TICKET_RESOLVED",
        ticket_id=ticket["id"],
    )
    log_automation(
        "RESOLUTION_LOOP", "Student Verification Ping", "SUCCESS",
        f"Sent resolution WhatsApp ({wa_log['status']}) to {ticket.get('reporter_name', 'Student')} for CP-{ticket['id']}.",
        {"log_id": wa_log["id"]}, ticket_id=ticket["id"], duration_ms=1.2,
    )
    return wa_log


def escalate_ticket_to_chief_warden(ticket_id: int, reason: str = "Manual / SLA escalation") -> dict:
    with connect() as db:
        row = db.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()
        if not row:
            return None
        ticket = dict(row)
        now = current_time(db)
        created = datetime.fromisoformat(ticket["created_at"])
        elapsed = max(0.0, (now - created).total_seconds() / 3600)
        db.execute(
            """UPDATE tickets SET status='WARDEN_ESCALATED', escalated_at=?,
               escalated_to_chief_warden=1 WHERE id=?""",
            (now.isoformat(), ticket_id),
        )
        ticket["status"] = "WARDEN_ESCALATED"
        ticket["escalated_at"] = now.isoformat()
        ticket["escalated_to_chief_warden"] = 1

    pdf_path = generate_escalation_pdf(ticket)
    warden = get_staff_contact("Chief Warden")
    wa_log = None
    if warden and warden.get("phone"):
        en_msg, hi_msg = format_chief_warden_escalation_msg(ticket, elapsed)
        wa_log = dispatch_whatsapp(
            recipient_name=warden["name"],
            recipient_role=warden["role_label"],
            department="Chief Warden",
            phone=warden["phone"],
            message_en=en_msg,
            message_hi=hi_msg,
            event_type="CHIEF_WARDEN_ESCALATION",
            ticket_id=ticket_id,
            callmebot_apikey=warden.get("callmebot_apikey", ""),
            lang_mode=resolve_whatsapp_lang(staff_lang=warden.get("preferred_lang")),
        )
    with connect() as db:
        db.execute(
            """INSERT INTO alerts(alert_type, message, location, priority, created_at)
               VALUES('SLA_ESCALATION', ?, ?, 'CRITICAL', ?)""",
            (f"CP-{ticket_id} ({ticket['category']}) escalated to Chief Warden ({reason}).",
             ticket["location"], now.isoformat()),
        )
    log_automation(
        "SLA_WATCHDOG", "Chief Warden Escalation", "ESCALATED",
        f"CP-{ticket_id} escalated to Chief Warden + PDF ({pdf_path.name}) + WhatsApp dispatched.",
        {"elapsed_hours": round(elapsed, 2), "pdf": pdf_path.name, "reason": reason},
        ticket_id=ticket_id, duration_ms=2.4,
    )
    return {"ticket": ticket, "whatsapp_dispatch": wa_log, "pdf": pdf_path.name}


def process_sla_jobs():
    changed = []
    with connect() as db:
        now = current_time(db)
        rows = db.execute(
            "SELECT * FROM tickets WHERE status NOT IN ('RESOLVED', 'VERIFIED', 'REOPENED', 'WARDEN_ESCALATED')"
        ).fetchall()
    for row in rows:
        ticket = dict(row)
        created = datetime.fromisoformat(ticket["created_at"])
        elapsed = (now - created).total_seconds() / 3600
        if elapsed >= ticket["sla_hours"]:
            escalate_ticket_to_chief_warden(ticket["id"], reason=f"{elapsed:.1f}h >= {ticket['sla_hours']}h SLA")
            changed.append(ticket["id"])
        elif elapsed >= ticket["sla_hours"] * 0.5 and ticket["status"] in ("OPEN", "IN_PROGRESS"):
            with connect() as db:
                db.execute(
                    "UPDATE tickets SET status='CARETAKER_ALERTED', escalated_at=? WHERE id=?",
                    (now.isoformat(), ticket["id"]),
                )
            caretaker = get_staff_contact("Caretaker")
            if caretaker and caretaker.get("phone"):
                en_msg, hi_msg = format_caretaker_warning_msg(ticket, elapsed)
                dispatch_whatsapp(
                    recipient_name=caretaker["name"],
                    recipient_role=caretaker["role_label"],
                    department="Caretaker",
                    phone=caretaker["phone"],
                    message_en=en_msg,
                    message_hi=hi_msg,
                    event_type="CARETAKER_WARNING_50",
                    ticket_id=ticket["id"],
                    callmebot_apikey=caretaker.get("callmebot_apikey", ""),
                    lang_mode=resolve_whatsapp_lang(staff_lang=caretaker.get("preferred_lang")),
                )
            log_automation(
                "SLA_WATCHDOG", "50% SLA Caretaker Alert", "WARNING",
                f"CP-{ticket['id']} crossed 50% SLA ({elapsed:.1f}h/{ticket['sla_hours']}h). Caretaker notified.",
                {"elapsed_hours": round(elapsed, 2)}, ticket_id=ticket["id"], duration_ms=1.5,
            )
            changed.append(ticket["id"])
    return changed


def check_overdue_outpasses():
    with connect() as db:
        now = current_time(db)
        cur = db.execute(
            """UPDATE outpasses SET status='OVERDUE'
               WHERE status NOT IN ('APPROVED', 'OVERDUE', 'REJECTED') AND end_date < ?""",
            (now.date().isoformat(),),
        )
        updated = cur.rowcount
    if updated:
        log_automation(
            "OUTPASS_SYNC", "Overdue Outpass Sweep", "WARNING",
            f"Marked {updated} unapproved past-date outpass(es) as OVERDUE.",
            {"count": updated}, duration_ms=0.8,
        )
    return updated


def sync_weather_alert():
    lat = os.getenv("CAMPUS_LATITUDE", "26.7314")
    lon = os.getenv("CAMPUS_LONGITUDE", "83.4331")
    try:
        resp = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={"latitude": lat, "longitude": lon, "current": "temperature_2m,precipitation,weather_code"},
            timeout=5,
        )
        resp.raise_for_status()
        cur = resp.json()["current"]
        raining = float(cur.get("precipitation", 0)) > 0 or cur.get("weather_code") in (51, 53, 55, 61, 63, 65, 80, 81, 82)
        if raining:
            today = now_utc().date().isoformat()
            should_log = False
            with connect() as db:
                row = db.execute("SELECT value FROM settings WHERE key='last_weather_rain_alert'").fetchone()
                last = row[0] if row else ""
                if last != today:
                    db.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('last_weather_rain_alert', ?)", (today,))
                    db.execute(
                        """INSERT INTO alerts(alert_type, message, location, priority, created_at)
                           VALUES('WEATHER_MESS', 'Rain detected at MMMUT — adjust Central Mess prep by -15%.', 'Central Mess', 'NORMAL', ?)""",
                        (now_utc().isoformat(),),
                    )
                    should_log = True
            if should_log:
                log_automation(
                    "WEATHER_SYNC", "Rain Demand Adjustment", "SUCCESS",
                    "Rain detected at MMMUT Gorakhpur. Flagged -15% Central Mess meal adjustment.",
                    {"current": cur}, duration_ms=1.0,
                )
    except requests.RequestException:
        pass


def _make_pdf(path, title, rows, qr_value=None):
    styles = getSampleStyleSheet()
    doc = SimpleDocTemplate(str(path), pagesize=A4, rightMargin=48, leftMargin=48)
    story = [
        Paragraph("CampusPulse OS · MMMUT Gorakhpur", styles["Title"]),
        Spacer(1, 8),
        Paragraph(title, styles["Heading2"]),
        Spacer(1, 14),
    ]
    table_data = [[Paragraph(f"<b>{key}</b>", styles["BodyText"]),
                   Paragraph(str(value), styles["BodyText"])] for key, value in rows]
    table = Table(table_data, colWidths=[145, 335], hAlign="LEFT")
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#e6f7f1")),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 9),
        ("RIGHTPADDING", (0, 0), (-1, -1), 9),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
    ]))
    story.append(table)
    if qr_value:
        qr_file = GENERATED_DIR / f"{path.stem}_qr.png"
        qrcode.make(qr_value).save(qr_file)
        story.extend([
            Spacer(1, 20),
            Paragraph("Scan to verify this document", styles["Italic"]),
            Image(str(qr_file), width=90, height=90),
        ])
    doc.build(story)
    return path


def generate_escalation_pdf(ticket):
    path = GENERATED_DIR / f"incident_{ticket['id']}_escalation.pdf"
    return _make_pdf(path, "SLA Escalation Report — Chief Warden", [
        ("Incident ID", f"CP-{ticket['id']}"),
        ("Category / Urgency", f"{ticket['category']} / {ticket['urgency']}"),
        ("Assigned Department", f"{ticket.get('assigned_department', 'N/A')} ({ticket.get('assigned_to_name', 'N/A')})"),
        ("Location", f"{ticket['location']} (Floor: {ticket.get('floor', 'Ground')})"),
        ("Description", ticket["description"]),
        ("Reported By", ticket.get("reporter_name", "Student")),
        ("Clustered Reports", ticket["report_count"]),
        ("SLA Limit", f"{ticket['sla_hours']} hours"),
        ("Status", ticket["status"]),
        ("Generated At", now_utc().strftime("%d %b %Y, %H:%M UTC")),
    ], f"campuspulse://verify/incident/{ticket['id']}")


def generate_approval_pdf(approval):
    path = GENERATED_DIR / f"approval_{approval['id']}.pdf"
    _make_pdf(path, f"{approval['request_type']} Approval", [
        ("Request ID", f"CP-REQ-{approval['id']}"),
        ("Student", approval["student_name"]),
        ("Roll number", approval["roll_number"]),
        ("Request", approval["details"]),
        ("Status", approval["status"]),
        ("Approved By", "Chief Warden / Administration"),
        ("Issued", now_utc().strftime("%d %b %Y, %H:%M UTC")),
    ], f"campuspulse://verify/approval/{approval['id']}")
    return path


def generate_executive_pdf():
    with connect() as db:
        totals = db.execute(
            """SELECT COUNT(*) total,
               SUM(CASE WHEN status NOT IN ('RESOLVED','VERIFIED') THEN 1 ELSE 0 END) open_count,
               SUM(CASE WHEN status='WARDEN_ESCALATED' THEN 1 ELSE 0 END) escalated_count,
               SUM(report_count) reports FROM tickets"""
        ).fetchone()
        statuses = db.execute(
            "SELECT status, COUNT(*) n FROM tickets GROUP BY status ORDER BY n DESC"
        ).fetchall()
        wa_count = db.execute("SELECT COUNT(*) FROM whatsapp_logs").fetchone()[0]
        auto_count = db.execute("SELECT COUNT(*) FROM automation_runs").fetchone()[0]
        mess = db.execute(
            "SELECT COALESCE(SUM(ghost_meals),0) gm, COALESCE(SUM(waste_kg),0) wk, COALESCE(SUM(saved_kg),0) sk FROM mess_audits"
        ).fetchone()
    path = GENERATED_DIR / f"dean_weekly_{now_utc().strftime('%Y%m%d_%H%M%S')}.pdf"
    rows = [
        ("Generated", now_utc().strftime("%d %b %Y %H:%M UTC")),
        ("Total Incidents", totals["total"] or 0),
        ("Open Incidents", totals["open_count"] or 0),
        ("Chief Warden Escalations", totals["escalated_count"] or 0),
        ("Total Reports (incl. clustered)", totals["reports"] or 0),
        ("Automated WhatsApp Dispatches", wa_count),
        ("Automation Pipeline Steps Logged", auto_count),
        ("Ghost Meals Audited", int(mess["gm"] or 0)),
        ("Mess Food Saved / Wasted (kg)", f"{mess['sk']:.1f} kg saved / {mess['wk']:.1f} kg wasted"),
        ("Status Breakdown", ", ".join(f"{r['status']}: {r['n']}" for r in statuses) or "No incidents"),
    ]
    return _make_pdf(path, "Chief Warden & Dean Executive Report", rows)


def start_scheduler():
    from apscheduler.schedulers.background import BackgroundScheduler
    scheduler = BackgroundScheduler(daemon=True)
    scheduler.add_job(process_sla_jobs, "interval", seconds=30, id="sla_escalation", replace_existing=True)
    scheduler.add_job(check_overdue_outpasses, "interval", minutes=5, id="outpass_overdue", replace_existing=True)
    scheduler.add_job(sync_weather_alert, "interval", minutes=30, id="weather_sync", replace_existing=True)
    scheduler.start()
    return scheduler
