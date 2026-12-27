import os
import re
import urllib.parse
from datetime import datetime, timezone
from typing import Optional

import requests

from database import connect

DEPT_HI = {
    "Electrician": "इलेक्ट्रीशियन (बिजली विभाग)",
    "Plumber": "प्लंबर (पानी एवं नल विभाग)",
    "IT/Wi-Fi": "आईटी / वाई-फाई विभाग",
    "Mess Manager": "मेस प्रबंधक (भोजन विभाग)",
    "Academic/AV": "प्रोजेक्टर / एवी सहायता",
    "General Maintenance": "सामान्य रखरखाव / बढ़ई विभाग",
    "Caretaker": "केयरटेकर",
    "Chief Warden": "चीफ वार्डन",
    "Security": "कैंपस सुरक्षा नियंत्रण",
}

URGENCY_HI = {
    "CRITICAL": "अति-आवश्यक (CRITICAL)",
    "HIGH": "उच्च (HIGH)",
    "NORMAL": "सामान्य (NORMAL)",
}


def _utc_iso():
    return datetime.now(timezone.utc).isoformat()


def normalize_phone(raw: str) -> str:
    digits = re.sub(r"\D+", "", str(raw or ""))
    cc = re.sub(r"\D+", "", os.getenv("DEFAULT_COUNTRY_CODE", "91")) or "91"
    if len(digits) == 10:
        return cc + digits
    return digits


def format_display_phone(phone: str) -> str:
    clean = normalize_phone(phone)
    if len(clean) == 12 and clean.startswith("91"):
        return f"+91 {clean[2:7]} {clean[7:]}"
    return f"+{clean}" if clean else "Not set"


def build_wa_link(phone: str, message: str) -> str:
    clean = normalize_phone(phone)
    if not clean:
        return ""
    return f"https://wa.me/{clean}?text={urllib.parse.quote(message)}"


def _get_setting(key: str, default: str = "") -> str:
    with connect() as db:
        row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def resolve_whatsapp_lang(staff_lang: Optional[str] = None, override_lang: Optional[str] = None) -> str:
    for candidate in (override_lang, staff_lang):
        c = (candidate or "").strip().lower()
        if c in {"en", "hi", "both"}:
            return c
    global_lang = _get_setting("whatsapp_lang", "en").strip().lower()
    return global_lang if global_lang in {"en", "hi", "both"} else "en"


def _fire_webhook(payload: dict):
    url = _get_setting("webhook_url", "").strip() or os.getenv("AUTOMATION_WEBHOOK_URL", "").strip()
    if not url:
        return
    try:
        requests.post(url, json=payload, timeout=3)
    except requests.RequestException:
        pass


def get_staff_contact(department: str) -> Optional[dict]:
    with connect() as db:
        row = db.execute(
            "SELECT * FROM staff_contacts WHERE LOWER(department)=LOWER(?) AND active=1",
            (department,),
        ).fetchone()
    return dict(row) if row else None


def dispatch_whatsapp(
    recipient_name: str,
    recipient_role: str,
    department: str,
    phone: str,
    message_en: str,
    event_type: str,
    message_hi: str = "",
    ticket_id: Optional[int] = None,
    callmebot_apikey: str = "",
    lang_mode: Optional[str] = None,
) -> dict:
    clean_phone = normalize_phone(phone)
    active_lang = resolve_whatsapp_lang(override_lang=lang_mode)
    hi_text = message_hi or message_en

    if active_lang == "hi":
        final_msg = hi_text
    elif active_lang == "both":
        final_msg = f"{hi_text}\n\n━━━━━━━━━━━━━━\n\n{message_en}"
    else:
        final_msg = message_en

    wa_link = build_wa_link(clean_phone, final_msg)
    wa_link_hi = build_wa_link(clean_phone, hi_text)
    status = "READY_WA_LINK"
    provider = "wa.me-deeplink"
    error_note = ""

    auto_enabled = _get_setting("auto_whatsapp_enabled", "1") == "1"

    if not clean_phone:
        status = "NO_PHONE"
        error_note = "No phone number configured for this recipient."
    elif auto_enabled:
        sid = os.getenv("TWILIO_ACCOUNT_SID", "").strip()
        tok = os.getenv("TWILIO_AUTH_TOKEN", "").strip()
        tw_from = os.getenv("TWILIO_WHATSAPP_FROM", "").strip()
        cmb_key = (callmebot_apikey or "").strip() or os.getenv("CALLMEBOT_DEFAULT_APIKEY", "").strip()

        if sid and tok and tw_from:
            provider = "twilio"
            try:
                resp = requests.post(
                    f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
                    auth=(sid, tok),
                    data={"From": tw_from, "To": f"whatsapp:+{clean_phone}", "Body": final_msg},
                    timeout=8,
                )
                if resp.status_code in (200, 201):
                    status = "SENT_LIVE"
                else:
                    status = "FAILED_FALLBACK_LINK"
                    error_note = f"Twilio {resp.status_code}: {resp.text[:160]}"
            except requests.RequestException as exc:
                status = "FAILED_FALLBACK_LINK"
                error_note = str(exc)[:160]
        elif cmb_key:
            provider = "callmebot"
            try:
                resp = requests.get(
                    "https://api.callmebot.com/whatsapp.php",
                    params={"phone": f"+{clean_phone}", "text": final_msg, "apikey": cmb_key},
                    timeout=8,
                )
                if resp.status_code == 200 and ("queued" in resp.text.lower() or "sent" in resp.text.lower()):
                    status = "SENT_LIVE"
                else:
                    status = "FAILED_FALLBACK_LINK"
                    error_note = f"CallMeBot: {resp.text[:160]}"
            except requests.RequestException as exc:
                status = "FAILED_FALLBACK_LINK"
                error_note = str(exc)[:160]

    now = _utc_iso()
    with connect() as db:
        cur = db.execute(
            """INSERT INTO whatsapp_logs(ticket_id, recipient_name, recipient_role, department,
               phone, message, message_hi, event_type, status, provider, lang, wa_link, wa_link_hi, error_note, created_at)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                ticket_id, recipient_name, recipient_role, department, clean_phone,
                final_msg, hi_text, event_type, status, provider, active_lang,
                wa_link, wa_link_hi, error_note, now,
            ),
        )
        row = dict(db.execute("SELECT * FROM whatsapp_logs WHERE id=?", (cur.lastrowid,)).fetchone())

    row["display_phone"] = format_display_phone(clean_phone)

    _fire_webhook({
        "source": "CampusPulse OS v3",
        "event": event_type,
        "ticket_id": ticket_id,
        "recipient": recipient_name,
        "department": department,
        "phone": clean_phone,
        "lang": active_lang,
        "status": status,
        "message": final_msg,
        "wa_link": wa_link,
        "timestamp": now,
    })

    return row


# ---------- Bilingual Message Formatters ----------

def format_ticket_dispatch_msg(ticket: dict) -> tuple[str, str]:
    dept = ticket.get("assigned_department", "")
    dept_hi = DEPT_HI.get(dept, dept)
    urg_hi = URGENCY_HI.get(ticket["urgency"], ticket["urgency"])
    en = (
        f"🚨 *CampusPulse OS — New Maintenance Task*\n"
        f"Ticket: *CP-{ticket['id']}* | Priority: *{ticket['urgency']}*\n"
        f"Department: {dept} ({ticket['category']})\n"
        f"Location: {ticket['location']} (Floor: {ticket['floor']})\n"
        f"Issue: {ticket['description']}\n"
        f"Suggested Part: {ticket['spare_part']}\n"
        f"Reported by: {ticket.get('reporter_name', 'Student')}\n"
        f"⏱️ SLA Deadline: *{ticket['sla_hours']}h*\n\n"
        f"Please resolve and upload proof on your CampusPulse Worker Dashboard."
    )
    hi = (
        f"🚨 *CampusPulse OS — नया मेंटेनेंस कार्य*\n"
        f"टिकट नंबर: *CP-{ticket['id']}* | प्राथमिकता: *{urg_hi}*\n"
        f"विभाग: {dept_hi}\n"
        f"स्थान: {ticket['location']} (मंज़िल: {ticket['floor']})\n"
        f"समस्या: {ticket['description']}\n"
        f"संभावित सामान: {ticket['spare_part']}\n"
        f"शिकायतकर्ता: {ticket.get('reporter_name', 'छात्र')}\n"
        f"⏱️ समय सीमा (SLA): *{ticket['sla_hours']} घंटे*\n\n"
        f"कृपया कार्य पूरा करें और CampusPulse वर्कर डैशबोर्ड पर प्रमाण (Proof) अपलोड करें।"
    )
    return en, hi


def format_caretaker_warning_msg(ticket: dict, elapsed_hours: float) -> tuple[str, str]:
    dept = ticket.get("assigned_department", "")
    en = (
        f"⚠️ *CampusPulse OS — 50% SLA Warning*\n"
        f"Ticket *CP-{ticket['id']}* ({ticket['category']}) has been open for *{elapsed_hours:.1f}h* "
        f"(SLA: {ticket['sla_hours']}h).\n"
        f"Location: {ticket['location']}\n"
        f"Assigned To: {ticket.get('assigned_to_name', 'Staff')} ({dept})\n"
        f"Issue: {ticket['description']}\n\n"
        f"Please follow up immediately before it auto-escalates to the Chief Warden."
    )
    hi = (
        f"⚠️ *CampusPulse OS — 50% समय सीमा चेतावनी*\n"
        f"टिकट *CP-{ticket['id']}* ({ticket['category']}) पिछले *{elapsed_hours:.1f} घंटे* से लंबित है "
        f"(कुल समय सीमा: {ticket['sla_hours']} घंटे)।\n"
        f"स्थान: {ticket['location']}\n"
        f"जिम्मेदार कर्मी: {ticket.get('assigned_to_name', 'स्टाफ')} ({DEPT_HI.get(dept, dept)})\n"
        f"समस्या: {ticket['description']}\n\n"
        f"कृपया तुरंत कार्रवाई कराएँ, अन्यथा यह अपने आप चीफ वार्डन को भेज दिया जाएगा।"
    )
    return en, hi


def format_chief_warden_escalation_msg(ticket: dict, elapsed_hours: float) -> tuple[str, str]:
    dept = ticket.get("assigned_department", "")
    en = (
        f"🔴 *URGENT ESCALATION — CHIEF WARDEN*\n"
        f"Ticket *CP-{ticket['id']}* has *BREACHED SLA* and remains unresolved!\n"
        f"Department: {dept} — {ticket.get('assigned_to_name', 'Staff')}\n"
        f"Location: {ticket['location']} (Floor: {ticket['floor']})\n"
        f"Elapsed: *{elapsed_hours:.1f}h* / SLA: {ticket['sla_hours']}h\n"
        f"Reports Clustered: {ticket.get('report_count', 1)}\n"
        f"Issue: {ticket['description']}\n\n"
        f"📄 Official Escalation PDF has been generated in the Warden Dashboard."
    )
    hi = (
        f"🔴 *अत्यावश्यक एस्केलेशन — चीफ वार्डन*\n"
        f"टिकट *CP-{ticket['id']}* की *समय सीमा (SLA) समाप्त हो चुकी है* और समस्या अभी तक हल नहीं हुई है!\n"
        f"विभाग: {DEPT_HI.get(dept, dept)} — {ticket.get('assigned_to_name', 'स्टाफ')}\n"
        f"स्थान: {ticket['location']} (मंज़िल: {ticket['floor']})\n"
        f"बीता हुआ समय: *{elapsed_hours:.1f} घंटे* / सीमा: {ticket['sla_hours']} घंटे\n"
        f"कुल शिकायतें: {ticket.get('report_count', 1)}\n"
        f"समस्या: {ticket['description']}\n\n"
        f"📄 आधिकारिक एस्केलेशन PDF वार्डन डैशबोर्ड में तैयार कर दी गई है।"
    )
    return en, hi


def format_student_resolved_msg(ticket: dict) -> tuple[str, str]:
    name = ticket.get("reporter_name", "Student")
    en = (
        f"✅ *CampusPulse OS — Issue Marked Resolved*\n"
        f"Hi {name}, your ticket *CP-{ticket['id']}* ({ticket['category']} · {ticket['location']}) "
        f"has been marked *RESOLVED*.\n"
        f"Proof Note: {ticket.get('proof_note', 'Completed')}\n\n"
        f"Please open your Student Dashboard to *Verify* or *Reopen* this ticket."
    )
    hi = (
        f"✅ *CampusPulse OS — आपकी समस्या हल हो गई*\n"
        f"नमस्ते {name}, आपका टिकट *CP-{ticket['id']}* ({ticket['location']}) *पूर्ण (RESOLVED)* चिह्नित किया गया है।\n"
        f"प्रमाण नोट: {ticket.get('proof_note', 'कार्य पूर्ण')}\n\n"
        f"कृपया अपने स्टूडेंट डैशबोर्ड पर जाकर इसे *सत्यापित (Verify)* करें या *पुनः खोलें (Reopen)*।"
    )
    return en, hi


def format_hotspot_msg(building: str, category: str, count: int) -> tuple[str, str]:
    en = (
        f"📊 *CampusPulse OS — Recurring Hotspot Detected*\n"
        f"*{count} separate {category} issues* reported at *{building}* in the last 24 hours.\n"
        f"Automated preventive inspection is recommended."
    )
    hi = (
        f"📊 *CampusPulse OS — बार-बार होने वाली समस्या का अलर्ट*\n"
        f"पिछले 24 घंटों में *{building}* में *{category} की {count} अलग शिकायतें* दर्ज हुई हैं।\n"
        f"कृपया निवारक निरीक्षण (Preventive Inspection) करवाएँ।"
    )
    return en, hi


def format_sos_msg(location: str, message: str, reporter_name: str, mobile: str) -> tuple[str, str]:
    en = (
        f"🆘 *EMERGENCY SOS — MMMUT CAMPUS*\n"
        f"Triggered by: *{reporter_name}* ({mobile or 'N/A'})\n"
        f"Location: *{location}*\n"
        f"Message: {message}\n\n"
        f"Immediate physical response required!"
    )
    hi = (
        f"🆘 *आपातकालीन SOS — MMMUT कैंपस*\n"
        f"भेजने वाला: *{reporter_name}* ({mobile or 'N/A'})\n"
        f"स्थान: *{location}*\n"
        f"संदेश: {message}\n\n"
        f"कृपया तुरंत सहायता के लिए पहुँचें!"
    )
    return en, hi


def format_surplus_rescue_msg(item_name: str, remaining_kg: float, plates_left: int, location: str, safe_until: str) -> tuple[str, str]:
    en = (
        f"🍱 *CampusPulse OS — Surplus Food Rescue*\n"
        f"Item: *{item_name}*\n"
        f"Available: *{remaining_kg:.1f} kg* (~{plates_left} plates)\n"
        f"Location: {location}\n"
        f"Safe until: *{safe_until}*\n\n"
        f"Claim via Student Portal or coordinate NGO pickup to prevent food waste!"
    )
    hi = (
        f"🍱 *CampusPulse OS — अतिरिक्त भोजन बचाव अलर्ट*\n"
        f"भोजन: *{item_name}*\n"
        f"उपलब्ध मात्रा: *{remaining_kg:.1f} किग्रा* (~{plates_left} प्लेट)\n"
        f"स्थान: {location}\n"
        f"कब तक ताज़ा: *{safe_until}*\n\n"
        f"भोजन की बर्बादी रोकने के लिए छात्र पोर्टल से क्लेम करें या NGO से संपर्क करें!"
    )
    return en, hi


def format_ghost_meal_alert_msg(meal_type: str, ghost_meals: int, waste_kg: float) -> tuple[str, str]:
    en = (
        f"👻 *CampusPulse OS — High Ghost Meal Alert*\n"
        f"Meal: *{meal_type}*\n"
        f"Unannounced Ghost Meals: *{ghost_meals} students* did not show up or opt out.\n"
        f"Estimated Waste: *{waste_kg:.1f} kg* (~₹{int(ghost_meals * 45)}).\n\n"
        f"Remind hostelers to use the 1-tap 'Skip Meal' toggle for instant ₹35 rebate."
    )
    hi = (
        f"👻 *CampusPulse OS — अधिक घोस्ट मील चेतावनी*\n"
        f"भोजन समय: *{meal_type}*\n"
        f"बिना सूचना अनुपस्थित (Ghost Meals): *{ghost_meals} छात्र* खाना खाने नहीं आए।\n"
        f"अनुमानित बर्बादी: *{waste_kg:.1f} किग्रा* (~₹{int(ghost_meals * 45)})।\n\n"
        f"छात्रों को ₹35 रिबेट के लिए 'Skip Meal' विकल्प उपयोग करने हेतु सूचित करें।"
    )
    return en, hi
