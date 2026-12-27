"""End-to-end smoke checks for CampusPulse OS v3."""
import io
import tempfile
from pathlib import Path
from PIL import Image

import database


def _dummy_png():
    buf = io.BytesIO()
    Image.new("RGB", (40, 40), (77, 227, 177)).save(buf, format="PNG")
    buf.seek(0)
    return buf


def main():
    with tempfile.TemporaryDirectory(prefix="campuspulse-v3-") as temp_dir:
        orig = database.DB_PATH
        database.DB_PATH = Path(temp_dir) / "smoke.sqlite3"
        try:
            from fastapi.testclient import TestClient
            import main as app_module

            with TestClient(app_module.app) as client:
                # 1. Login with Hindi preference
                s = client.post("/api/auth/login", json={
                    "role": "student", "identifier": "2022CS001", "mobile": "9876543210", "preferred_lang": "hi"
                })
                assert s.status_code == 200 and s.json()["user"]["preferred_lang"] == "hi"
                sh = {"Authorization": f"Bearer {s.json()['token']}"}

                w = client.post("/api/auth/login", json={
                    "role": "warden", "identifier": "WARDEN01", "mobile": "9999900001"
                })
                wh = {"Authorization": f"Bearer {w.json()['token']}"}

                e = client.post("/api/auth/login", json={
                    "role": "faculty", "identifier": "ELEC01", "mobile": "9999900002"
                })
                eh = {"Authorization": f"Bearer {e.json()['token']}"}

                # 2. Switch WhatsApp to Hindi globally
                assert client.patch("/api/automation/settings", json={"whatsapp_lang": "hi"}, headers=wh).status_code == 200

                # 3. Mandatory photo check on tickets
                assert client.post("/api/tickets", json={}, headers=sh).status_code == 422
                assert client.post("/api/tickets/photo", data={"description": "fan broken", "location": "Block A"}, headers=sh).status_code == 422

                # 4. Smart routing test: "Mess hall fan not working" -> Electrician (NOT Mess Manager!)
                t1 = client.post(
                    "/api/tickets/photo",
                    data={"description": "Mess hall ceiling fan not working", "location": "Central Mess", "floor": "Ground"},
                    files={"photo": ("fan.png", _dummy_png(), "image/png")},
                    headers=sh,
                )
                assert t1.status_code == 200, t1.text
                payload = t1.json()
                assert payload["ticket"]["assigned_department"] == "Electrician"
                assert "नया मेंटेनेंस कार्य" in payload["whatsapp_dispatch"]["message"]
                assert payload["ticket"]["photo_path"].startswith("/uploads/")

                # 5. Smart routing test: "Wi-Fi signal weak" -> IT/Wi-Fi (NOT Plumber via 'nal'!)
                prev = client.post("/api/tickets/preview", json={"description": "Wi-Fi signal very weak", "location": "Block C"}, headers=sh)
                assert prev.json()["department"] == "IT/Wi-Fi"

                # 6. Mandatory photo on Lost & Found
                assert client.post("/api/lost-found", data={"post_type": "lost", "category": "keys", "description": "room key", "location": "Mess", "contact": "9876543210"}, headers=sh).status_code == 422
                lf = client.post(
                    "/api/lost-found",
                    data={"post_type": "lost", "category": "keys", "description": "room key", "location": "Mess", "contact": "9876543210"},
                    files={"photo": ("key.png", _dummy_png(), "image/png")},
                    headers=sh,
                )
                assert lf.status_code == 200 and lf.json()["post"]["photo_path"]

                # 7. Approval removed from faculty (403), Warden approves directly (200)
                ap = client.post("/api/approvals", json={
                    "student_name": "Aarav Singh", "roll_number": "2022CS001", "request_type": "Bonafide Certificate", "details": "Bank"
                }, headers=sh)
                assert ap.json()["status"] == "WARDEN_PENDING"
                aid = ap.json()["id"]
                assert client.post(f"/api/approvals/{aid}/advance", headers=eh).status_code == 403
                assert client.post(f"/api/approvals/{aid}/advance", headers=wh).status_code == 200

                # 8. Ghost Meal opt-out & surplus claim
                ms = client.get("/api/mess/summary", headers=sh).json()
                assert ms["total_surplus_kg"] > 0
                opt = client.post("/api/mess/opt-out", json={"meal_type": "Dinner"}, headers=sh)
                assert opt.status_code == 200 and opt.json()["opted_out"] is True
                sid = ms["surplus_food"][0]["id"]
                cl = client.post(f"/api/mess/surplus/{sid}/claim", json={"plates": 1}, headers=sh)
                assert cl.status_code == 200

                # 9. +6h Chief Warden escalation + Hindi WhatsApp
                sim = client.post("/api/demo/simulate", json={"hours": 6}, headers=wh)
                assert sim.status_code == 200 and payload["ticket"]["id"] in sim.json()["escalated_ticket_ids"]

                print("ALL V3 SMOKE TESTS PASSED!")
        finally:
            database.DB_PATH = orig


if __name__ == "__main__":
    main()
