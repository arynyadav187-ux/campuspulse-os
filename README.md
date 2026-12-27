# CampusPulse OS v3 — MMMUT Gorakhpur

Final Day-2 hackathon build with:
- **Animated Intro GIF Splash** (`static/intro.gif` — isometric hostel courtyard with live pulsing pins) + progress bar + `Skip intro →`.
- **Glowing Constellation Particle-Network Background** + glassmorphic top-accent portal selector & top-nav dashboard matching your exact reference screenshots.
- **3-Language Support (`English`, `हिन्दी`, `Hinglish`)** selectable right on the login screen (saved per user) and switchable anytime in the header.
- **Mandatory Photo Proof** enforced on both frontend and backend for **Problem Reports** and **Lost & Found** posts.
- **Fixed Weighted NLP Routing** (whole-word matching, 3× description weight, English + Hinglish + Hindi Devanagari keywords) so `"mess hall fan broken"` routes to **Electrician** and `"Wi-Fi signal weak"` routes to **IT/Wi-Fi** — plus a live auto-assign preview with optional 1-click override.
- **Faculty Approval Removed**: outpasses and document approvals route straight to **Warden / Admin** (`403 Forbidden` for faculty/workers). Workers get a clean, focused maintenance queue + **Reassign** button.
- **Mess Food Wastage Solver & Ghost Meal Detector**: 1-tap `Skip Meal` opt-out (instant ₹35 rebate, prevents ghost meals), automatic outpass meal-skip sync, weather-adjusted recommended cooking plates, **Surplus Food Rescue Board** (26.5 kg seeded, 1-click student claim + WhatsApp NGO alert), and post-meal **Ghost Meal Audit** logger.
- **Hindi WhatsApp Messages**: switch global WhatsApp output between **English / हिन्दी / Bilingual (Both)**, set per-staff language in the directory, or click **हिन्दी WA ↗** on any bubble inside the live WhatsApp Outbox.

## Run Locally
```bash
pip install -r requirements.txt
uvicorn main:app --reload
```
Open **http://127.0.0.1:8000** (and run `python smoke_test.py` to verify all features).
