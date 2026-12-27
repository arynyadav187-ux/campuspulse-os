import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "campuspulse.db"


def _utc_iso():
    return datetime.now(timezone.utc).isoformat()


def connect():
    connection = sqlite3.connect(DB_PATH, timeout=15.0, check_same_thread=False)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 15000")
    return connection


def _add_column_if_missing(db, table, column, ddl):
    existing = {row["name"] for row in db.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in existing:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def init_db():
    now = _utc_iso()
    today = date.today().isoformat()
    yesterday = (date.today() - timedelta(days=1)).isoformat()

    with connect() as db:
        try:
            db.execute("PRAGMA journal_mode=WAL")
        except sqlite3.OperationalError:
            pass
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                identifier TEXT NOT NULL UNIQUE,
                full_name TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('student', 'warden', 'faculty')),
                department TEXT NOT NULL DEFAULT 'General',
                mobile TEXT NOT NULL,
                branch TEXT NOT NULL DEFAULT 'CSE',
                preferred_lang TEXT NOT NULL DEFAULT 'en',
                password_hash TEXT,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS staff_contacts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                department TEXT NOT NULL UNIQUE,
                role_label TEXT NOT NULL,
                name TEXT NOT NULL,
                phone TEXT NOT NULL,
                callmebot_apikey TEXT DEFAULT '',
                preferred_lang TEXT NOT NULL DEFAULT 'auto',
                is_escalation INTEGER NOT NULL DEFAULT 0,
                active INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tickets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category TEXT NOT NULL,
                urgency TEXT NOT NULL,
                location TEXT NOT NULL,
                building TEXT NOT NULL,
                floor TEXT NOT NULL DEFAULT 'Ground',
                description TEXT NOT NULL,
                spare_part TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'OPEN',
                report_count INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                sla_hours REAL NOT NULL,
                escalated_at TEXT,
                resolved_at TEXT,
                proof_note TEXT,
                photo_path TEXT,
                master_id INTEGER REFERENCES tickets(id)
            );
            CREATE TABLE IF NOT EXISTS whatsapp_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticket_id INTEGER REFERENCES tickets(id) ON DELETE SET NULL,
                recipient_name TEXT NOT NULL,
                recipient_role TEXT NOT NULL,
                department TEXT NOT NULL,
                phone TEXT NOT NULL,
                message TEXT NOT NULL,
                message_hi TEXT DEFAULT '',
                event_type TEXT NOT NULL,
                status TEXT NOT NULL,
                provider TEXT NOT NULL,
                lang TEXT NOT NULL DEFAULT 'en',
                wa_link TEXT NOT NULL,
                wa_link_hi TEXT DEFAULT '',
                error_note TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS automation_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                pipeline TEXT NOT NULL,
                step TEXT NOT NULL,
                status TEXT NOT NULL,
                summary TEXT NOT NULL,
                details_json TEXT DEFAULT '{}',
                ticket_id INTEGER REFERENCES tickets(id) ON DELETE SET NULL,
                duration_ms REAL NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS resources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                resource_type TEXT NOT NULL,
                building TEXT NOT NULL,
                latitude REAL NOT NULL,
                longitude REAL NOT NULL,
                status TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS students (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                roll_number TEXT NOT NULL UNIQUE,
                branch TEXT NOT NULL,
                attendance_present INTEGER NOT NULL DEFAULT 0,
                attendance_total INTEGER NOT NULL DEFAULT 0,
                mess_credits REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS outpasses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id INTEGER NOT NULL REFERENCES students(id),
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                reason TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'WARDEN_PENDING',
                skipped_meals INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS approvals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_name TEXT NOT NULL,
                roll_number TEXT NOT NULL,
                request_type TEXT NOT NULL,
                details TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'WARDEN_PENDING',
                created_at TEXT NOT NULL,
                document_path TEXT
            );
            CREATE TABLE IF NOT EXISTS lost_found (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                post_type TEXT NOT NULL,
                category TEXT NOT NULL,
                description TEXT NOT NULL,
                location TEXT NOT NULL,
                contact TEXT NOT NULL,
                photo_path TEXT,
                created_at TEXT NOT NULL,
                matched_post_id INTEGER REFERENCES lost_found(id)
            );
            CREATE TABLE IF NOT EXISTS notices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                raw_text TEXT NOT NULL,
                summary TEXT NOT NULL,
                deadlines TEXT NOT NULL,
                branches TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                alert_type TEXT NOT NULL,
                message TEXT NOT NULL,
                location TEXT NOT NULL,
                priority TEXT NOT NULL,
                created_at TEXT NOT NULL,
                acknowledged INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS meal_skips (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id INTEGER NOT NULL REFERENCES students(id),
                meal_date TEXT NOT NULL,
                meal TEXT NOT NULL,
                outpass_id INTEGER NOT NULL REFERENCES outpasses(id),
                UNIQUE(student_id, meal_date, meal)
            );
            CREATE TABLE IF NOT EXISTS surplus_food (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_name TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'Main Course',
                quantity_kg REAL NOT NULL,
                remaining_kg REAL NOT NULL,
                plates_total INTEGER NOT NULL,
                plates_left INTEGER NOT NULL,
                meal_type TEXT NOT NULL DEFAULT 'Lunch',
                location TEXT NOT NULL DEFAULT 'Central Mess',
                safe_until TEXT NOT NULL DEFAULT 'Today 10:30 PM',
                posted_by TEXT NOT NULL DEFAULT 'Mess Manager',
                status TEXT NOT NULL DEFAULT 'AVAILABLE',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS surplus_claims (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                surplus_id INTEGER NOT NULL REFERENCES surplus_food(id) ON DELETE CASCADE,
                student_id INTEGER NOT NULL,
                student_name TEXT NOT NULL,
                plates INTEGER NOT NULL DEFAULT 1,
                claimed_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS meal_opt_outs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id INTEGER NOT NULL,
                student_name TEXT NOT NULL,
                roll_number TEXT NOT NULL,
                meal_date TEXT NOT NULL,
                meal_type TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'STUDENT_OPT_OUT',
                rebate_credited REAL NOT NULL DEFAULT 35.0,
                created_at TEXT NOT NULL,
                UNIQUE(student_id, meal_date, meal_type)
            );
            CREATE TABLE IF NOT EXISTS mess_audits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                meal_date TEXT NOT NULL,
                meal_type TEXT NOT NULL,
                registered_count INTEGER NOT NULL,
                opted_out_count INTEGER NOT NULL,
                cooked_plates INTEGER NOT NULL,
                served_plates INTEGER NOT NULL,
                ghost_meals INTEGER NOT NULL,
                waste_kg REAL NOT NULL,
                saved_kg REAL NOT NULL,
                notes TEXT DEFAULT '',
                created_at TEXT NOT NULL
            );
            """
        )

        # Safe column migrations for existing v1/v2 campuspulse.db
        migrations = [
            ("users", "preferred_lang", "TEXT NOT NULL DEFAULT 'en'"),
            ("staff_contacts", "preferred_lang", "TEXT NOT NULL DEFAULT 'auto'"),
            ("whatsapp_logs", "message_hi", "TEXT DEFAULT ''"),
            ("whatsapp_logs", "wa_link_hi", "TEXT DEFAULT ''"),
            ("whatsapp_logs", "lang", "TEXT NOT NULL DEFAULT 'en'"),
            ("lost_found", "photo_path", "TEXT"),
            ("tickets", "reporter_user_id", "INTEGER"),
            ("tickets", "reporter_name", "TEXT DEFAULT 'Student'"),
            ("tickets", "reporter_mobile", "TEXT DEFAULT ''"),
            ("tickets", "assigned_department", "TEXT DEFAULT 'General Maintenance'"),
            ("tickets", "assigned_to_name", "TEXT DEFAULT 'Unassigned'"),
            ("tickets", "assigned_to_phone", "TEXT DEFAULT ''"),
            ("tickets", "proof_photo_path", "TEXT"),
            ("tickets", "whatsapp_dispatched", "INTEGER NOT NULL DEFAULT 0"),
            ("tickets", "escalated_to_chief_warden", "INTEGER NOT NULL DEFAULT 0"),
            ("tickets", "pipeline_trace", "TEXT DEFAULT '[]'"),
        ]
        for table, col, ddl in migrations:
            _add_column_if_missing(db, table, col, ddl)

        # Default settings
        defaults = [
            ("clock_offset_hours", "0"),
            ("auto_whatsapp_enabled", "1"),
            ("whatsapp_lang", "en"),
            ("registered_hostelers", "240"),
            ("hotspot_threshold", "3"),
            ("webhook_url", ""),
            ("last_weather_rain_alert", ""),
        ]
        for k, v in defaults:
            db.execute("INSERT OR IGNORE INTO settings(key, value) VALUES(?, ?)", (k, v))

        # Seed students
        if db.execute("SELECT COUNT(*) FROM students").fetchone()[0] == 0:
            db.executemany(
                """INSERT INTO students(name, roll_number, branch, attendance_present,
                   attendance_total, mess_credits) VALUES(?, ?, ?, ?, ?, ?)""",
                [
                    ("Aarav Singh", "2022CS001", "CSE", 68, 84, 125.0),
                    ("Meera Verma", "2022EC014", "ECE", 59, 80, 80.0),
                    ("Kabir Khan", "2023ME022", "ME", 42, 60, 45.0),
                ],
            )

        # Seed / ensure all RBAC worker accounts exist
        seed_users = [
            ("2022CS001", "Aarav Singh", "student", "Student", "9876543210", "CSE"),
            ("2022EC014", "Meera Verma", "student", "Student", "9876543211", "ECE"),
            ("2023ME022", "Kabir Khan", "student", "Student", "9876543212", "ME"),
            ("WARDEN01", "Dr. R. K. Verma", "warden", "Chief Warden", "9999900001", "ADMIN"),
            ("ADMIN01", "Hostel Admin Desk", "warden", "Administration", "9999900009", "ADMIN"),
            ("ELEC01", "Ramesh Kumar", "faculty", "Electrician", "9999900002", "MAINT"),
            ("PLUMB01", "Suresh Yadav", "faculty", "Plumber", "9999900003", "MAINT"),
            ("IT01", "Vikash Tiwari", "faculty", "IT/Wi-Fi", "9999900004", "IT"),
            ("MESS01", "Manoj Gupta", "faculty", "Mess Manager", "9999900005", "MESS"),
            ("AV01", "Deepak Mishra", "faculty", "Academic/AV", "9999900007", "ACAD"),
            ("GEN01", "Santosh Patel", "faculty", "General Maintenance", "9999900008", "MAINT"),
        ]
        for ident, name, role, dept, mob, br in seed_users:
            db.execute(
                """INSERT OR IGNORE INTO users(identifier, full_name, role, department, mobile, branch, preferred_lang, created_at)
                   VALUES(?, ?, ?, ?, ?, ?, 'en', ?)""",
                (ident, name, role, dept, mob, br, now),
            )

        # Seed editable Staff WhatsApp Directory
        seed_staff = [
            ("Electrician", "Electrical Maintenance", "Ramesh Kumar", "919999900002", "auto", 0),
            ("Plumber", "Plumbing & Water Supply", "Suresh Yadav", "919999900003", "auto", 0),
            ("IT/Wi-Fi", "Network & Wi-Fi Cell", "Vikash Tiwari", "919999900004", "auto", 0),
            ("Mess Manager", "Central Mess Operations", "Manoj Gupta", "919999900005", "auto", 0),
            ("Academic/AV", "Projector & Lab Support", "Deepak Mishra", "919999900007", "auto", 0),
            ("General Maintenance", "Estate, Carpentry & Civil", "Santosh Patel", "919999900008", "auto", 0),
            ("Caretaker", "50% SLA Escalation Lead", "Rajesh Verma (Caretaker)", "919999900010", "auto", 1),
            ("Chief Warden", "100% SLA Final Escalation", "Dr. R. K. Verma", "919999900001", "auto", 1),
            ("Security", "Campus Emergency / SOS", "MMMUT Security Control", "919999900011", "auto", 1),
        ]
        for dept, label, name, phone, lang, is_esc in seed_staff:
            db.execute(
                """INSERT OR IGNORE INTO staff_contacts(department, role_label, name, phone,
                   callmebot_apikey, preferred_lang, is_escalation, active, updated_at)
                   VALUES(?, ?, ?, ?, '', ?, ?, 1, ?)""",
                (dept, label, name, phone, lang, is_esc, now),
            )

        # Seed realistic surplus food trays (26.5 kg total)
        if db.execute("SELECT COUNT(*) FROM surplus_food").fetchone()[0] == 0:
            db.executemany(
                """INSERT INTO surplus_food(item_name, category, quantity_kg, remaining_kg,
                   plates_total, plates_left, meal_type, location, safe_until, posted_by, status, created_at)
                   VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'AVAILABLE', ?)""",
                [
                    ("Dal Tadka & Jeera Rice", "Main Course", 14.5, 14.5, 32, 32, "Lunch", "Central Mess · Counter 2", "Today 4:30 PM", "Manoj Gupta", now),
                    ("Poha, Jalebi & Sprouts", "Breakfast", 12.0, 12.0, 28, 28, "Breakfast", "Central Mess · Counter 1", "Today 2:00 PM", "Manoj Gupta", now),
                ],
            )

        # Seed sample mess audit history so wastage charts look alive
        if db.execute("SELECT COUNT(*) FROM mess_audits").fetchone()[0] == 0:
            db.executemany(
                """INSERT INTO mess_audits(meal_date, meal_type, registered_count, opted_out_count,
                   cooked_plates, served_plates, ghost_meals, waste_kg, saved_kg, notes, created_at)
                   VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (yesterday, "Breakfast", 240, 22, 218, 206, 12, 5.4, 9.9, "Weekend dip — 22 students opted out", now),
                    (yesterday, "Lunch", 240, 18, 222, 215, 7, 3.2, 8.1, "Rain alert reduced cooking by 15%", now),
                    (yesterday, "Dinner", 240, 31, 209, 198, 11, 5.0, 14.0, "Outpass sync prevented 31 ghost meals", now),
                    (today, "Breakfast", 240, 26, 214, 209, 5, 2.3, 11.7, "Morning hackathon crowd", now),
                ],
            )

        # Seed sample meal opt-outs for today so Ghost Meals Prevented shows live
        if db.execute("SELECT COUNT(*) FROM meal_opt_outs").fetchone()[0] == 0:
            db.executemany(
                """INSERT OR IGNORE INTO meal_opt_outs(student_id, student_name, roll_number,
                   meal_date, meal_type, source, rebate_credited, created_at)
                   VALUES(?, ?, ?, ?, ?, ?, 35.0, ?)""",
                [
                    (2, "Meera Verma", "2022EC014", today, "Lunch", "STUDENT_OPT_OUT", now),
                    (3, "Kabir Khan", "2023ME022", today, "Dinner", "OUTPASS", now),
                    (2, "Meera Verma", "2022EC014", today, "Dinner", "STUDENT_OPT_OUT", now),
                ],
            )

        # Seed / upgrade resources to real MMMUT Gorakhpur coordinates
        mmmut_resources = [
            ("Tagore Bhawan (Block A)", "hostel", "Tagore Bhawan", 26.7322, 83.4326, "Open"),
            ("Subhash Bhawan (Block B)", "hostel", "Subhash Bhawan", 26.7318, 83.4339, "Open"),
            ("Block C Lab 3", "study_room", "Academic Block C", 26.7310, 83.4335, "Available"),
            ("Seminar Hall B", "venue", "Academic Block B", 26.7306, 83.4342, "Available"),
            ("Central Mess", "mess", "Central Mess", 26.7326, 83.4334, "Open"),
            ("Water Cooler - Library", "water", "Library", 26.7302, 83.4325, "Operational"),
        ]
        count = db.execute("SELECT COUNT(*) FROM resources").fetchone()[0]
        if count == 0:
            db.executemany(
                """INSERT INTO resources(name, resource_type, building, latitude,
                   longitude, status) VALUES(?, ?, ?, ?, ?, ?)""",
                mmmut_resources,
            )
        else:
            old = db.execute("SELECT COUNT(*) FROM resources WHERE latitude BETWEEN 26.20 AND 26.30").fetchone()[0]
            if old > 0:
                db.execute("DELETE FROM resources")
                db.executemany(
                    """INSERT INTO resources(name, resource_type, building, latitude,
                       longitude, status) VALUES(?, ?, ?, ?, ?, ?)""",
                    mmmut_resources,
                )
