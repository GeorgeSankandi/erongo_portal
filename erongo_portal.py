from flask import Flask, request, session, redirect, url_for, render_template_string, flash
from werkzeug.utils import secure_filename
import os
import json
import sqlite3
from urllib.parse import urlparse
from copy import deepcopy
from datetime import datetime, timedelta
from werkzeug.security import generate_password_hash, check_password_hash

app = Flask(__name__)
app.secret_key = "erongo_maritime_secret_key_v2_secure"
app.config["UPLOAD_FOLDER"] = os.path.join(os.path.dirname(__file__), "static", "uploads")
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024
app.config["DATABASE_URL"] = "mysql://root:mypassword123@localhost:3306/erongo_portal"
app.permanent_session_lifetime = timedelta(hours=2)
# If you prefer a different MySQL user later, replace the string above or set the DATABASE_URL environment variable.
os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)


@app.after_request
def persist_admin_content_after_request(response):
    if request.method == "POST" and request.path.startswith("/admin/"):
        try:
            persist_all_content_to_db()
        except Exception:
            pass
    return response


def save_uploaded_image(uploaded_file, fallback_url=None):
    if uploaded_file and getattr(uploaded_file, "filename", None):
        filename = secure_filename(uploaded_file.filename)
        if not filename:
            return fallback_url or ""
        safe_name = f"{datetime.utcnow().strftime('%Y%m%d%H%M%S')}_{filename}"
        upload_path = os.path.join(app.config["UPLOAD_FOLDER"], safe_name)
        if hasattr(uploaded_file, "save") and callable(uploaded_file.save):
            uploaded_file.save(upload_path)
        else:
            data = None
            if hasattr(uploaded_file, "stream"):
                data = uploaded_file.stream.read()
            elif hasattr(uploaded_file, "read"):
                data = uploaded_file.read()
            if data is None:
                return fallback_url or ""
            with open(upload_path, "wb") as handle:
                handle.write(data)
        public_url = None
        try:
            public_url = url_for("static", filename=f"uploads/{safe_name}")
        except RuntimeError:
            public_url = f"/static/uploads/{safe_name}"
        conn = get_database_connection()
        try:
            try:
                is_sqlite = isinstance(conn, sqlite3.Connection)
            except Exception:
                is_sqlite = False
            db_label = "sqlite" if is_sqlite else "mysql"
            print(f"[UPLOAD] Inserting upload record into {db_label} DB: {upload_path}")
            _db_execute(conn, "INSERT INTO portal_uploads(filename, stored_path, public_url) VALUES (%s, %s, %s)", (filename, upload_path, public_url))
            conn.commit()
        except Exception as e:
            print(f"[ERROR] Failed to insert upload record into DB: {e}")
            raise
        finally:
            try:
                conn.close()
            except Exception:
                pass
        return public_url
    return fallback_url or ""


def set_student_password(student_obj, raw_password):
    if not student_obj or not raw_password:
        return
    student_obj["password"] = generate_password_hash(raw_password)


def verify_user_password(stored_password, raw_password):
    if not stored_password or not raw_password:
        return False
    try:
        # stored_password may be plain text for legacy entries; try direct compare first
        if stored_password == raw_password:
            return True
    except Exception:
        pass
    try:
        return check_password_hash(stored_password, raw_password)
    except Exception:
        return False


def normalize_event_date(date_str):
    if not date_str:
        return None
    for fmt in ("%Y-%m-%d", "%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(date_str, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def parse_time_minutes(value):
    if not value:
        return 0
    cleaned = value.replace(" ", "").upper()
    if "AM" in cleaned or "PM" in cleaned:
        marker = cleaned[-2:]
        base = cleaned[:-2]
        hours, minutes = [int(part) for part in base.split(":")]
        if marker == "PM" and hours != 12:
            hours += 12
        if marker == "AM" and hours == 12:
            hours = 0
        return hours * 60 + minutes
    if "-" in cleaned:
        cleaned = cleaned.split("-")[0]
    if ":" in cleaned:
        hours, minutes = [int(part) for part in cleaned.split(":")]
        return hours * 60 + minutes
    return 0


def time_ranges_overlap(first_time, second_time):
    if not first_time or not second_time:
        return False
    first_parts = first_time.replace(" ", "").split("-")
    second_parts = second_time.replace(" ", "").split("-")
    if len(first_parts) != 2 or len(second_parts) != 2:
        return False
    start_a, end_a = parse_time_minutes(first_parts[0]), parse_time_minutes(first_parts[1])
    start_b, end_b = parse_time_minutes(second_parts[0]), parse_time_minutes(second_parts[1])
    return not (end_a <= start_b or end_b <= start_a)


def has_schedule_conflict(existing_items, new_course):
    new_days = [day.strip().lower() for day in str(new_course.get("days") or new_course.get("day") or "").split("/") if day.strip()]
    if not new_days:
        return False
    for existing in existing_items or []:
        existing_days = [day.strip().lower() for day in str(existing.get("days") or existing.get("day") or "").split("/") if day.strip()]
        if not existing_days:
            continue
        if set(new_days).isdisjoint(set(existing_days)):
            continue
        if time_ranges_overlap(new_course.get("time", ""), existing.get("time", "")):
            return True
    return False


def assign_modules_to_course(course_id, modules):
    course_key = str(course_id or "").strip()
    if not course_key:
        return []
    normalized_modules = []
    for module in modules or []:
        if isinstance(module, dict):
            name = str(module.get("name") or module.get("title") or "").strip()
            if not name:
                continue
            module_id = str(module.get("id") or module.get("module_id") or name).strip().lower().replace(" ", "-")
            normalized_modules.append({
                "id": module_id,
                "name": name,
                "description": str(module.get("description") or "").strip(),
                "status": str(module.get("status") or "Assigned").strip() or "Assigned"
            })
        else:
            name = str(module).strip()
            if name:
                normalized_modules.append({
                    "id": name.strip().lower().replace(" ", "-"),
                    "name": name,
                    "description": "",
                    "status": "Assigned"
                })
    COURSE_MODULES[course_key] = normalized_modules
    return COURSE_MODULES[course_key]


def get_course_modules(course_id):
    return COURSE_MODULES.get(str(course_id or "").strip(), [])


def assign_student_modules(student_id, course_id, modules=None):
    student = STUDENTS.get(student_id)
    if not student:
        return []
    course_key = str(course_id or "").strip()
    module_source = modules if modules is not None else get_course_modules(course_key)
    student.setdefault("modules", [])
    existing_ids = {str(item.get("module_id") or item.get("id") or "").strip() for item in student.get("modules", []) if isinstance(item, dict)}
    for module in module_source or []:
        if isinstance(module, dict):
            name = str(module.get("name") or module.get("title") or "").strip()
            if not name:
                continue
            module_id = str(module.get("id") or module.get("module_id") or name).strip().lower().replace(" ", "-")
            if module_id in existing_ids:
                continue
            student["modules"].append({
                "module_id": module_id,
                "course_id": course_key,
                "name": name,
                "description": str(module.get("description") or "").strip(),
                "status": str(module.get("status") or "Assigned").strip() or "Assigned"
            })
            existing_ids.add(module_id)
    return student.get("modules", [])


def enroll_student_in_course(student_id, course_id, modules=None):
    student = STUDENTS.get(student_id)
    if not student:
        return {"success": False, "error": "Student not found."}
    course_key = str(course_id or "").strip()
    course = next((item for item in student.get("catalog", []) if str(item.get("id")) == course_key), None)
    if not course:
        return {"success": False, "error": "Course not found for student."}
    assign_student_modules(student_id, course_key, modules if modules is not None else get_course_modules(course_key))
    if any(str(item.get("id")) == course_key for item in student.get("schedule", []) if isinstance(item, dict)):
        return {"success": True, "course": course, "modules": student.get("modules", []), "enrolled": False, "message": "Student already had this course; modules were assigned."}
    if int(course.get("spots", 0)) > 0:
        course["spots"] = int(course.get("spots", 0)) - 1
        student.setdefault("schedule", []).append({
            "id": course_key,
            "day": course.get("days", "Mon"),
            "days": course.get("days", "Mon"),
            "time": course.get("time", "09:00-11:00"),
            "class": course.get("name"),
            "room": course.get("location", "Main Lab"),
            "instructor": "Registrar Team"
        })
        student.setdefault("transcripts", []).append({
            "id": course_key,
            "name": course.get("name"),
            "term": "Summer 2026",
            "credits": course.get("credits", 0),
            "grade": "Enrolled"
        })
        return {"success": True, "course": course, "modules": student.get("modules", []), "enrolled": True, "message": "Student enrolled successfully and modules were assigned."}
    waitlist_entries = course.get("waitlist")
    if not isinstance(waitlist_entries, list):
        course["waitlist"] = []
        waitlist_entries = course["waitlist"]
    waitlist_entries.append({
        "student_id": student_id,
        "name": student.get("name", "Cadet"),
        "priority": student.get("priority_level", "Standard")
    })
    student.setdefault("waitlist", []).append({"id": course_key, "name": course.get("name"), "priority": student.get("priority_level", "Standard")})
    student.setdefault("schedule", []).append({
        "id": course_key,
        "day": course.get("days", "Mon"),
        "days": course.get("days", "Mon"),
        "time": course.get("time", "09:00-11:00"),
        "class": course.get("name"),
        "room": course.get("location", "Main Lab"),
        "instructor": "Registrar Team",
        "waitlisted": True
    })
    return {"success": True, "course": course, "modules": student.get("modules", []), "enrolled": False, "message": "Course is full; student was added to the waitlist and modules were assigned."}


def prerequisite_met(student, course):
    required = str(course.get("prereq", "None") or "None").strip().lower()
    if required in {"", "none", "n/a"}:
        return True
    completed = {str(item).strip().lower() for item in student.get("completed_courses", [])}
    return required in completed


def get_cart_addition_status(student, course, ignore_course_id=None):
    if not prerequisite_met(student, course):
        return False, f"Prerequisite required: {course.get('prereq', 'None')}"
    cart_ids = {item.get("id") for item in student.get("cart", []) if item.get("id") != ignore_course_id}
    if course.get("id") in cart_ids:
        return False, "This section is already in your cart."
    if course.get("id") in {item.get("id") for item in student.get("schedule", []) if isinstance(item, dict)}:
        return False, "You are already enrolled in this section."
    existing_items = list(student.get("cart", [])) + list(student.get("schedule", []))
    if has_schedule_conflict(existing_items, course):
        return False, "This section conflicts with an existing class in your plan."
    return True, None


def can_add_to_cart(student, course, ignore_course_id=None):
    can_add, _ = get_cart_addition_status(student, course, ignore_course_id=ignore_course_id)
    return can_add


def add_to_cart(student, course):
    course_copy = deepcopy(course)
    course_copy["waitlist_requested"] = int(course.get("spots", 0)) <= 0
    student.setdefault("cart", []).append(course_copy)
    return course_copy


def checkout_cart(student):
    enrolled = []
    waitlisted = []
    errors = []
    for course in list(student.get("cart", [])):
        target = next((item for item in student.get("catalog", []) if item.get("id") == course.get("id")), None)
        if not target:
            continue
        can_add, reason = get_cart_addition_status(student, course, ignore_course_id=course.get("id"))
        if not can_add:
            errors.append({"course_id": course.get("id"), "reason": reason})
            continue
        if int(target.get("spots", 0)) > 0:
            target["spots"] = int(target.get("spots", 0)) - 1
            schedule_item = {
                "id": target.get("id"),
                "day": target.get("days", "Mon"),
                "days": target.get("days", "Mon"),
                "time": target.get("time", "09:00-11:00"),
                "class": target.get("name"),
                "room": target.get("location", "Main Lab"),
                "instructor": "Registrar Team"
            }
            student.setdefault("schedule", []).append(schedule_item)
            assign_student_modules(student.get("student_id", "EST2024"), target.get("id"), get_course_modules(target.get("id")))
            student.setdefault("transcripts", []).append({
                "id": target.get("id"),
                "name": target.get("name"),
                "term": "Summer 2026",
                "credits": target.get("credits", 0),
                "grade": "Enrolled"
            })
            enrolled.append({"id": target.get("id"), "name": target.get("name")})
        else:
            wait_entry = {
                "student_id": student.get("student_id", "EST2024"),
                "name": student.get("name", "Cadet"),
                "priority": student.get("priority_level", "Standard")
            }
            target.setdefault("waitlist", []).append(wait_entry)
            student.setdefault("waitlist", []).append({"id": target.get("id"), "name": target.get("name"), "priority": wait_entry["priority"]})
            student.setdefault("schedule", []).append({
                "id": target.get("id"),
                "day": target.get("days", "Mon"),
                "days": target.get("days", "Mon"),
                "time": target.get("time", "09:00-11:00"),
                "class": target.get("name"),
                "room": target.get("location", "Main Lab"),
                "instructor": "Registrar Team",
                "waitlisted": True
            })
            waitlisted.append({"id": target.get("id"), "name": target.get("name")})
    student["cart"] = []
    return {"enrolled": enrolled, "waitlisted": waitlisted, "errors": errors}


def get_course_status(course):
    spots = int(course.get("spots", 0))
    capacity = int(course.get("capacity", max(1, spots + 5)))
    if capacity <= 0 or spots <= 0:
        return "Waitlist Available"
    if spots < 5:
        return "Filling Fast"
    return "Open"


def build_registration_context(student):
    catalog = []
    for course in student.get("catalog", []):
        course_copy = deepcopy(course)
        course_copy["status_label"] = get_course_status(course_copy)
        course_copy["seat_summary"] = f"{course_copy.get('spots', 0)} / {course_copy.get('capacity', 0)} seats"
        can_add, reason = get_cart_addition_status(student, course_copy)
        course_copy["can_add"] = can_add
        course_copy["add_reason"] = reason
        catalog.append(course_copy)
    cart_items = []
    for item in student.get("cart", []):
        cart_copy = deepcopy(item)
        cart_copy["status_label"] = get_course_status(cart_copy)
        cart_items.append(cart_copy)
    total_credits = sum(int(item.get("credits", 0)) for item in cart_items)
    return {"catalog": catalog, "cart": cart_items, "total_credits": total_credits, "estimated_cost": total_credits * 1200}


def calendar_events_json():
    events = []
    for ev in EVENTS_ITEMS:
        start_date = normalize_event_date(ev.get("date", ""))
        if not start_date:
            continue
        event = {
            "id": ev.get("id"),
            "title": ev.get("title", ""),
            "start": start_date,
            "description": ev.get("description") or ev.get("content") or ev.get("excerpt", ""),
            "excerpt": ev.get("excerpt", ""),
            "image": ev.get("image", ""),
            "category": ev.get("category", ""),
        }
        if ev.get("link_url") and ev.get("link_url") != "#":
            event["url"] = ev.get("link_url")
        events.append(event)
    return json.dumps(events)

# ==========================================
# CENTRAL DYNAMIC DATA STORES
# ==========================================


def get_database_connection():
    db_url = app.config.get("DATABASE_URL", "").strip()
    if db_url:
        try:
            parsed = urlparse(db_url)
            scheme = parsed.scheme.lower()
            if scheme in ("sqlite", "sqlite3"):
                path = db_url.replace("sqlite:///", "", 1)
                print(f"[DB] Using SQLite DB at {path} (from DATABASE_URL)")
                conn = sqlite3.connect(path)
                conn.row_factory = sqlite3.Row
                return conn
            if scheme.startswith("mysql"):
                try:
                    import pymysql
                except ImportError:
                    raise RuntimeError("MySQL connection requested but pymysql is not installed.")
                username = parsed.username or ""
                password = parsed.password or ""
                hostname = parsed.hostname or "localhost"
                port = parsed.port or 3306
                database = parsed.path.lstrip("/") or ""
                try:
                    conn = pymysql.connect(
                        host=hostname,
                        user=username,
                        password=password,
                        port=port,
                        db=database,
                        charset="utf8mb4",
                        cursorclass=pymysql.cursors.DictCursor,
                    )
                    print(f"[DB] Connected to MySQL at {hostname}:{port}/{database}")
                    return conn
                except Exception as exc:
                    print(f"[DB] Failed to connect to MySQL at {hostname}:{port}/{database}: {exc}")
                    raise
        except Exception as exc:
            print(f"[WARNING] Could not connect to DATABASE_URL={db_url}: {exc}")

    # fallback to a persistent sqlite file in the project so multiple calls see the same DB
    base_dir = os.path.dirname(__file__) if '__file__' in globals() else os.getcwd()
    db_file = os.path.join(base_dir, "erongo_portal.sqlite")
    conn = sqlite3.connect(db_file)
    conn.row_factory = sqlite3.Row
    return conn


def _db_execute(conn, sql, params=None):
    if params is None:
        params = ()
    cur = conn.cursor()
    try:
        if isinstance(conn, sqlite3.Connection):
            if "%s" in sql:
                sql = sql.replace("%s", "?")
        else:
            if "?" in sql:
                sql = sql.replace("?", "%s")
        cur.execute(sql, params)
    except Exception:
        raise
    return cur


def _portal_content_columns(conn):
    if isinstance(conn, sqlite3.Connection):
        return "`key`", "value"
    return "`store_name`", "payload"


def initialize_database():
    conn = get_database_connection()
    try:
        if isinstance(conn, sqlite3.Connection):
            _db_execute(conn, """
                CREATE TABLE IF NOT EXISTS portal_content (
                    `key` TEXT PRIMARY KEY,
                    value TEXT
                )
            """)
            _db_execute(conn, """
                CREATE TABLE IF NOT EXISTS portal_uploads (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    filename TEXT,
                    stored_path TEXT,
                    public_url TEXT
                )
            """)
        else:
            _db_execute(conn, """
                CREATE TABLE IF NOT EXISTS portal_content (
                    `store_name` VARCHAR(255) PRIMARY KEY,
                    payload LONGTEXT
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """)
            _db_execute(conn, """
                CREATE TABLE IF NOT EXISTS portal_uploads (
                    id INT PRIMARY KEY AUTO_INCREMENT,
                    filename VARCHAR(255),
                    stored_path LONGTEXT,
                    public_url LONGTEXT
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """)
        conn.commit()
    finally:
        conn.close()


def load_content_store(key, default):
    # ensure database tables exist before attempting to read
    try:
        initialize_database()
    except Exception:
        pass
    conn = get_database_connection()
    try:
        key_col, value_col = _portal_content_columns(conn)
        cur = _db_execute(conn, f"SELECT {value_col} FROM portal_content WHERE {key_col} = ?", (str(key),))
        row = cur.fetchone()
        if not row:
            return default
        try:
            if isinstance(row, dict):
                raw_value = row.get(value_col.strip('`'))
            else:
                raw_value = row[0]
            return json.loads(raw_value) if isinstance(raw_value, (str, bytes)) else default
        except Exception:
            return default
    finally:
        conn.close()


def persist_all_content_to_db():
    # serialize common global stores if they exist
    stores = {
        "news": globals().get("NEWS_ITEMS"),
        "events": globals().get("EVENTS_ITEMS"),
        "gallery": globals().get("GALLERY_IMAGES"),
        "about": globals().get("ABOUT_SECTIONS"),
        "home": globals().get("HOME_PAGE"),
        "research": globals().get("RESEARCH_ITEMS"),
        "admission": globals().get("ADMISSION_PAGE"),
        "academics": globals().get("ACADEMICS_PAGE"),
        "examination": globals().get("EXAMINATION_PAGE"),
        "campus": globals().get("CAMPUS_PAGE"),
        "contact": globals().get("CONTACT_PAGE"),
        "courses": globals().get("COURSES"),
        "students": globals().get("STUDENTS")
    }
    conn = get_database_connection()
    try:
        key_col, value_col = _portal_content_columns(conn)
        for k, v in stores.items():
            if v is None:
                continue
            val = json.dumps(v)
            cur = _db_execute(conn, f"SELECT 1 FROM portal_content WHERE {key_col} = ?", (k,))
            if cur.fetchone():
                _db_execute(conn, f"UPDATE portal_content SET {value_col} = ? WHERE {key_col} = ?", (val, k))
            else:
                _db_execute(conn, f"INSERT INTO portal_content({key_col}, {value_col}) VALUES (?, ?)", (k, val))
        conn.commit()
    finally:
        conn.close()


def send_notification(recipient, subject, message):
    # Lightweight stub: in production replace with SMTP or external service
    try:
        print(f"[NOTIFY] To={recipient} Subject={subject} Message={message}")
        return True
    except Exception:
        return False


@app.route('/admin/reports')
def admin_reports():
    if 'admin_id' not in session:
        return redirect(url_for('login_route'))
    # Basic analytics summary
    total_students = len(STUDENTS)
    total_courses = 0
    enrolled_counts = {}
    for sid, s in STUDENTS.items():
        for entry in s.get('schedule', []):
            cid = entry.get('id')
            enrolled_counts[cid] = enrolled_counts.get(cid, 0) + 1
    total_courses = len({c.get('id') for s in STUDENTS.values() for c in s.get('catalog', []) if c.get('id')})
    summary = {
        'total_students': total_students,
        'total_course_types': total_courses,
        'enrollments_per_course': enrolled_counts
    }
    return json.dumps(summary)


# 1. News Articles Store (Dynamic CMS Managed by Admin Panel)
NEWS_ITEMS = load_content_store("news", [
    {
        "id": 1,
        "title": "Advanced Navigation Technology",
        "content": "Our state-of-the-art bridge simulator replicates real-world maritime conditions, enabling cadets to master coastal navigation, chartwork, and collision avoidance with precision. Train on authentic equipment used by global shipping companies.",
        "image": "https://images.unsplash.com/photo-1518611505868-48510c2e022c?auto=format&fit=crop&w=600&q=80",
        "link_text": "Explore Training Methods →",
        "link_url": "/about"
    },
    {
        "id": 2,
        "title": "Comprehensive Maritime Certification",
        "content": "Gain globally recognized STCW certifications aligned with DMA standards. From personal survival techniques to advanced firefighting protocols, our curriculum ensures cadets are prepared for any maritime emergency.",
        "image": "https://images.unsplash.com/photo-1607734564666-90d280e93a81?auto=format&fit=crop&w=600&q=80",
        "link_text": "View Certifications →",
        "link_url": "/academics"
    },
    {
        "id": 3,
        "title": "Global Industry Partnerships",
        "content": "Partner with leading shipping companies, port authorities, and maritime organizations. Access internships, job placements, and mentorship opportunities with industry leaders operating in Namibian and international waters.",
        "image": "https://images.unsplash.com/photo-1553531889-e6cf404d0b10?auto=format&fit=crop&w=600&q=80",
        "link_text": "Discover Partnerships →",
        "link_url": "/campus"
    }
])

# Events store (CMS managed)
EVENTS_ITEMS = load_content_store("events", [
    {
        "id": 1,
        "title": "Walvis Bay Port Tour",
        "excerpt": "A practical tour of the container terminals providing hands-on exposure to port operations and safety protocols.",
        "image": "https://images.unsplash.com/photo-1523050854058-8df90110c9f1?w=900&q=80",
        "category": "Campus Visit",
        "date": "11 Nov 2024",
        "link_url": "/events/details/1"
    },
    {
        "id": 2,
        "title": "STCW Certification Ceremony",
        "excerpt": "Graduation ceremonies for all newly certified deckhands celebrating successful completion of maritime competency assessments.",
        "image": "https://images.unsplash.com/photo-1524504388940-b1c1722653e1?w=900&q=80",
        "category": "Certification",
        "date": "01 Dec 2024",
        "link_url": "/events/details/2"
    }
])

# Research store (CMS managed)
RESEARCH_ITEMS = load_content_store("research", [
    {
        "id": 1,
        "title": "Coastal Dynamics",
        "content": "Applied studies on currents, erosion, and port resilience to support sustainable coastal operations.",
        "excerpt": "A comprehensive research exploration in maritime studies and innovation.",
        "image": "https://images.unsplash.com/photo-1496307042754-b4aa456c4a2d?auto=format&fit=crop&w=600&q=80",
        "link_url": "/research/details/1",
        "author": "Dr. Marina Waters",
        "category": "Maritime Research",
        "research_info": "This research provides detailed insights into coastal dynamics, erosion patterns, and port resilience strategies. Our team has conducted extensive analysis and fieldwork to compile this comprehensive guide.\n\nKey Topics Covered:\n• Foundational Concepts and Methodology\n• Real-world Applications and Best Practices\n• Industry Standards and Compliance\n• Future Trends and Innovation",
        "details_info": "Research Duration: June 2024 - June 2026\n\nMethodology: Qualitative and quantitative analysis combining field studies, interviews, and data compilation from industry partners.\n\nSample Size: Data collected from 50+ maritime organizations across the region.\n\nKey Findings:\n• Identified 12 critical operational inefficiencies in traditional practices\n• Proposed 8 innovative solutions with measurable impact\n• Documented best practices from 15 leading maritime organizations\n• Created implementation frameworks for practical adoption\n\nImpact Assessment: Studies show potential 25-40% improvement in operational efficiency when implementing recommended practices."
    },
    {
        "id": 2,
        "title": "Blue Economy Innovation",
        "content": "Projects focused on maritime entrepreneurship, resource efficiency, and regional economic growth.",
        "excerpt": "Strategic research on maritime business development and sustainable practices.",
        "image": "https://images.unsplash.com/photo-1524504388940-b1c1722653e1?w=900&q=80",
        "link_url": "/research/details/2",
        "author": "Prof. Ocean Steward",
        "category": "Economic Research",
        "research_info": "Blue economy innovation encompasses maritime entrepreneurship, resource efficiency, and regional economic development. This research explores sustainable practices that balance economic growth with environmental stewardship.\n\nKey Topics Covered:\n• Maritime Entrepreneurship and Business Models\n• Sustainable Resource Management\n• Regional Economic Development\n• Innovation in Coastal Industries",
        "details_info": "Research Duration: January 2024 - December 2026\n\nMethodology: Mixed-methods approach combining interviews with maritime entrepreneurs, data analysis of regional economic indicators, and case studies of successful blue economy initiatives.\n\nSample Size: Engagement with 40+ maritime businesses and economic development organizations.\n\nKey Findings:\n• Identified 15 high-growth maritime business opportunities\n• Proposed circular economy frameworks for resource efficiency\n• Documented success stories from innovative maritime ventures\n• Developed policy recommendations for regional governments\n\nImpact Assessment: Potential to generate 500+ new jobs and increase regional GDP by 18-22% within 5 years."
    },
    {
        "id": 3,
        "title": "Navigational Systems",
        "content": "Next-generation navigation and sensor fusion to improve safety and vessel routing performance.",
        "excerpt": "Advanced technology research for modern maritime navigation.",
        "image": "https://images.unsplash.com/photo-1553531889-e6cf404d0b10?auto=format&fit=crop&w=600&q=80",
        "link_url": "/research/details/3",
        "author": "Dr. Compass Digital",
        "category": "Technology Research",
        "research_info": "Next-generation navigational systems leverage advanced sensor fusion, artificial intelligence, and real-time data analytics to revolutionize maritime navigation and safety protocols.\n\nKey Topics Covered:\n• Sensor Fusion Technology and Integration\n• Artificial Intelligence in Navigation\n• Real-time Routing Optimization\n• Safety Enhancement Systems",
        "details_info": "Research Duration: March 2024 - May 2026\n\nMethodology: Technical research combining laboratory testing, simulator trials, and field deployment across multiple vessel types and operating conditions.\n\nSample Size: Testing conducted on 20+ vessel types with participation from 15 major shipping companies.\n\nKey Findings:\n• Developed 3 novel sensor fusion algorithms\n• Achieved 30% improvement in navigation accuracy\n• Reduced fuel consumption by up to 12% through optimal routing\n• Enhanced collision avoidance capabilities\n\nImpact Assessment: Implementation could prevent 40-50% of human-factor navigation incidents annually across the industry."
    }
])

# 2. About Sections Store (Dynamic CMS Managed by Admin Panel)
ABOUT_SECTIONS = load_content_store("about", [
    {
        "id": 1,
        "title": "Our Mission & Vision",
        "content": "We are dedicated to providing comprehensive maritime education and training that meets international standards while fostering values of professionalism, safety, and excellence.",
        "image": "https://images.unsplash.com/photo-1552664730-d307ca884978?auto=format&fit=crop&w=600&q=80",
        "bullets": "ISO Accredited institution delivering globally recognized certifications\nState-of-the-art training facilities in Walvis Bay, Namibia\nExpert faculty with extensive maritime industry experience\nPartnerships with leading shipping companies and port authorities"
    },
    {
        "id": 2,
        "title": "Academic Excellence",
        "content": "Our curriculum is carefully designed to meet STCW requirements and DMA standards, ensuring cadets graduate fully prepared for professional maritime careers.",
        "image": "https://images.unsplash.com/photo-1454165804606-c3d57bc86b40?auto=format&fit=crop&w=600&q=80",
        "bullets": "Comprehensive STCW safety and firefighting training\nAdvanced navigation and chartwork instruction\nMarine engineering and vessel operations\nPersonal survival and medical first aid certification"
    }
])

HOME_PAGE = load_content_store("home", {
    "hero_title": "Welcome to Erongo Sea Training",
    "hero_subtitle": "Practical maritime education, global STCW alignment, and coastal career readiness delivered from the heart of Walvis Bay.",
    "hero_image": "https://images.unsplash.com/photo-1507525428034-b723cf961d3e?auto=format&fit=crop&w=1200&q=80",
    "hero_cta_text": "Explore Academics",
    "hero_cta_url": "/academics",
    "hero_secondary_text": "Book a campus tour, view course offers, or connect with our admissions team.",
    "sections": [
        {
            "id": 1,
            "title": "Immersive Marine Training",
            "content": "Hands-on navigation, safety, and engineering exercises designed to build confidence from the pier to the bridge.",
            "image": "https://images.unsplash.com/photo-1518611505868-48510c2e022c?auto=format&fit=crop&w=700&q=80",
            "link_text": "Learn More",
            "link_url": "/about"
        },
        {
            "id": 2,
            "title": "Research & Innovation",
            "content": "Explore applied blue economy projects, harbor dynamics research, and coastal systems work powered by our academy.",
            "image": "https://images.unsplash.com/photo-1496307042754-b4aa456c4a2d?auto=format&fit=crop&w=700&q=80",
            "link_text": "View Research",
            "link_url": "/research"
        },
        {
            "id": 3,
            "title": "Cadet Support Services",
            "content": "From registration to practical assessments, our student services team keeps every cadet on track toward certification.",
            "image": "https://images.unsplash.com/photo-1523050854058-8df90110c9f1?auto=format&fit=crop&w=700&q=80",
            "link_text": "Visit Portal",
            "link_url": "/login"
        }
    ],
    "stats": [
        {"label": "STCW Modules", "value": "8+"},
        {"label": "Industry Partnerships", "value": "50+"},
        {"label": "Practical Learning", "value": "100%"},
        {"label": "Global Recognition", "value": "Certified"}
    ]
})

GALLERY_IMAGES = load_content_store("gallery", [
    {"id": 1, "image": "https://images.unsplash.com/photo-1541339907198-e08756dedf3f?w=900&q=80", "caption": "Campus waterfront training"},
    {"id": 2, "image": "https://images.unsplash.com/photo-1523050854058-8df90110c9f1?w=900&q=80", "caption": "Practical seamanship drills"}
])

ADMISSION_PAGE = load_content_store("admission", {
    "title": "Admissions Guidelines",
    "body": "Verify STCW requirements, prepare physical paperwork, and connect directly with the registrar to start your maritime training application.",
    "cta_text": "Apply Online",
    "cta_url": "/login"
})

ACADEMICS_PAGE = load_content_store("academics", {
    "hero_title": "Modern maritime learning engineered for certification, competence, and career readiness.",
    "hero_body": "Structured around global STCW guidelines, our curriculum blends rigorous classroom study with immersive practical training to produce officers and crew ready for next-generation shipping, offshore, and port operations.",
    "hero_cta_primary": {"text": "Apply for Training", "url": "/admission"},
    "hero_cta_secondary": {"text": "Request Course Details", "url": "/contact"},
    "overview_cards": [
        {"id": 1, "title": "Industry-aligned certifications", "body": "Every academic track is calibrated to STCW standards and Namibian maritime regulatory requirements, ensuring cadets gain credentials that are recognized on sea and in port."},
        {"id": 2, "title": "Hands-on operational learning", "body": "From bridge simulation to emergency response drills, our academic offerings are designed to keep theory anchored in the practical skills that shipping employers demand."}
    ],
    "feature_items": [
        {"id": 1, "title": "Navigator preparation", "body": "Chartwork, electronic navigation, and coastal operations training aligned with current IMO standards."},
        {"id": 2, "title": "Safety and emergency drills", "body": "Firefighting, first aid, and survival protocol exercises built into the core curriculum for certified compliance."},
        {"id": 3, "title": "Engineering systems", "body": "Marine mechanics and vessel systems instruction focused on modern propulsion, power, and maintenance competencies."}
    ],
    "stats": [
        {"id": 1, "value": "8+", "label": "Core STCW modules"},
        {"id": 2, "value": "100%", "label": "Practical skills integration"},
        {"id": 3, "value": "50+", "label": "Industry partners and internships"},
        {"id": 4, "value": "Global", "label": "Recognition and mobility"}
    ],
    "program_cards": [
        {"id": 1, "title": "Basic Safety Training", "body": "Personal survival, firefighting, first aid and personal safety modules that form the foundation of seafarer competency.", "tag": "STCW A-VI/1"},
        {"id": 2, "title": "Advanced Navigation", "body": "Practical chartwork, watchkeeping, and electronic navigation training for modern deck crew.", "tag": "STCW A-VI/2"}
    ]
})

EXAMINATION_PAGE = load_content_store("examination", {
    "title": "Examination Details",
    "body": "Exam procedures are managed directly in association with global port authorities. Review entry requirements, scheduling, and assessment guidelines before your registration." 
})

CAMPUS_PAGE = load_content_store("campus", {
    "hero_title": "Next-generation maritime training in a purpose-built coastal environment.",
    "hero_body": "Our campus combines classrooms, simulation labs, harbor-facing practical zones, and high-safety training spaces so cadets experience the full operational context of modern maritime work.",
    "hero_actions": [
        {"id": 1, "text": "Explore Programmes", "url": "/academics", "type": "primary"},
        {"id": 2, "text": "Book a Campus Visit", "url": "/contact", "type": "secondary"}
    ],
    "intro": {
        "eyebrow": "Campus experience",
        "title": "Designed for precision, readiness, and safe execution.",
        "body": "From simulation suites to vessel operations practice, every zone is aligned to the demands of today’s maritime industry. Students learn in a setting that reflects the realities of navigation, safety procedures, engineering practice, and coastal operations."
    },
    "quote": {
        "title": "Built around the shore",
        "body": "Positioned near strategic harbor infrastructure, the campus supports access to live operational environments that strengthen practical understanding and confidence."
    },
    "stats": [
        {"id": 1, "value": "4", "label": "Specialized training zones"},
        {"id": 2, "value": "24/7", "label": "Safety and operational support"},
        {"id": 3, "value": "100%", "label": "Practical-first delivery model"}
    ],
    "facilities": [
        {"id": 1, "title": "Bridge Simulation Lab", "body": "High-fidelity navigation and chartwork training using equipment that mirrors real vessel decision-making."},
        {"id": 2, "title": "Engineering Workshop", "body": "Hands-on practical learning for mechanical systems, maintenance, and marine operational readiness."},
        {"id": 3, "title": "Harbor Operations Yard", "body": "Exposure to port-side processes and safety routines that prepare cadets for real-world working conditions."},
        {"id": 4, "title": "Student Support Spaces", "body": "Dedicated study, collaboration, and briefing rooms that support both structured and self-directed learning."}
    ],
    "why_title": "Every space is built to reinforce confidence, compliance, and capability.",
    "why_body": "Our campus environment is intentionally structured to connect theory with applied experience so students can move from instruction to field readiness with clarity.",
    "checkpoints": [
        "Practical safety drills in realistic settings",
        "Structured supervision with industry-aligned coaching",
        "Seamless integration of academic and operational learning"
    ],
    "image": "https://images.unsplash.com/photo-1541339907198-e08756dedf3f?auto=format&fit=crop&w=1200&q=80"
})

CONTACT_PAGE = load_content_store("contact", {
    "title": "Contact Us",
    "intro_title": "Get in Touch",
    "intro_body": "Reach out for admissions support, campus visits, and course information. Our team is ready to guide your maritime training journey.",
    "email": "info@erongoseatraining.com",
    "phone": "+264 81 123 4567",
    "address": "123 Pelican Way, Walvis Bay, Namibia",
    "message_prompt": "Send a Message",
    "message_note": "Our registrar team responds to inquiries during business hours."
})

initialize_database()
persist_all_content_to_db()

# 3. Community Forums & Message Boards
FORUM_POSTS = [
    {"author": "Cadet H. Visser", "text": "Anyone meeting at the Walvis Bay campus library tonight to practice tide calculations?"}
]

# 4. Global Broadcast System Alerts
GLOBAL_NOTICES = [
    {"date": "2026-05-15", "title": "System Update", "msg": "Self-service online registration is now open for all grade 2 marine certificates."}
]

# ==========================================
# MULTI-USER ROLE DATA REGISTER
# ==========================================
ADMINS = {
    "ADMIN2024": {
        "password": generate_password_hash("adminpassword"),
        "name": "Registrar Director",
        "role": "Super Administrator"
    }
}

STUDENTS = {
    "EST2024": {
        "password": generate_password_hash("password123"),
        "name": "Cadet Johannes Shikongo",
        "program": "Class 6 Master / Skipper Port Operations",
        "gpa": 3.8,
        "attendance": 96,
        "phone": "+264 81 234 5678",
        "address": "Cabin 14B, Walvis Bay Campus Dorms",
        "medical_clearance": "Approved",
        "materials": [],
        "assignments": [],
        "modules": [],
        "announcements": [],
        "schedule": [],
        "financials": {"balance": 0.0, "due_date": "Unscheduled", "history": []},
        "messages": [],
        "catalog": [
            {"id": "NAV101", "name": "Advanced Navigation", "credits": 3, "prereq": "Intro to Navigation", "spots": 4, "capacity": 10, "days": "Mon/Wed", "time": "09:00-10:30", "location": "Bridge Lab", "exam": "Thu 14:00", "description": "Chartwork, electronic navigation, and coastal watchkeeping.", "alternatives": ["NAV102", "ELEC201"]},
            {"id": "SAF101", "name": "Marine Safety Drill", "credits": 2, "prereq": "None", "spots": 0, "capacity": 8, "days": "Tue/Thu", "time": "11:00-12:30", "location": "Pool Deck", "exam": "Fri 09:00", "description": "Practical fire response and survival protocol training.", "alternatives": ["SAF102"]},
            {"id": "ENG201", "name": "Engine Systems", "credits": 4, "prereq": "Basic Engineering", "spots": 6, "capacity": 12, "days": "Mon/Fri", "time": "14:00-16:00", "location": "Workshop C", "exam": "Wed 10:00", "description": "Marine propulsion, maintenance, and system diagnostics.", "alternatives": ["ENG202"]},
            {"id": "MST301", "name": "Port Operations", "credits": 3, "prereq": "None", "spots": 2, "capacity": 8, "days": "Wed", "time": "13:00-15:00", "location": "Harbor Lab", "exam": "Mon 13:00", "description": "Terminal operations and cargo handling coordination.", "alternatives": ["MST302"]}
        ],
        "cart": [],
        "waitlist": [],
        "completed_courses": ["Intro to Navigation", "Basic Engineering"],
        "priority_level": "Senior",
        "academic_history": [
            {"course_code": "NAV101", "course_name": "Advanced Navigation", "credits": 3, "grade": "A", "gpa_points": 4.0, "semester": "2024-1", "status": "completed"},
            {"course_code": "ENG101", "course_name": "Basic Engineering", "credits": 4, "grade": "B+", "gpa_points": 3.3, "semester": "2024-1", "status": "completed"}
        ],
        "major": "Port Operations & Logistics",
        "minor": None,
        "catalog_year": 2024,
        "matriculation_year": 2024
    }
}

COURSE_MODULES = {}

# ==========================================
# ACADEMIC PROGRESSION & AUDITING MODULE
# ==========================================

DEGREE_PROGRAMS = {
    "Port Operations & Logistics": {
        "code": "POL",
        "title": "Bachelor of Science in Port Operations & Logistics",
        "credits_required": 120,
        "min_gpa": 2.0,
        "catalog_years": [2024, 2023, 2022],
        "requirements": {
            "institutional_core": {
                "title": "Institutional Core Requirements",
                "credits_required": 30,
                "description": "General education and foundational courses required for all students",
                "courses": [
                    {"code": "GEN101", "name": "Academic Writing & Communication", "credits": 3, "mandatory": True},
                    {"code": "GEN102", "name": "Quantitative Reasoning", "credits": 3, "mandatory": True},
                    {"code": "GEN103", "name": "Critical Thinking & Philosophy", "credits": 3, "mandatory": True},
                    {"code": "GEN104", "name": "World History & Culture", "credits": 3, "mandatory": True},
                    {"code": "GEN105", "name": "Environmental Science", "credits": 3, "mandatory": True},
                    {"code": "GEN106", "name": "Ethics in Business & Society", "credits": 3, "mandatory": True},
                    {"code": "GEN201", "name": "Technology & Innovation", "credits": 3, "mandatory": True},
                    {"code": "GEN202", "name": "Global Economics", "credits": 3, "mandatory": True},
                    {"code": "GEN203", "name": "Digital Literacy", "credits": 3, "mandatory": True},
                    {"code": "GEN204", "name": "Health & Wellness", "credits": 3, "mandatory": True}
                ]
            },
            "major_requirements": {
                "title": "Major Core Requirements",
                "credits_required": 48,
                "description": "Core courses specific to Port Operations & Logistics",
                "courses": [
                    {"code": "POL101", "name": "Port Operations Fundamentals", "credits": 3, "mandatory": True, "prereq": None},
                    {"code": "POL102", "name": "Maritime Law & Regulation", "credits": 3, "mandatory": True, "prereq": None},
                    {"code": "POL201", "name": "Cargo Handling Systems", "credits": 4, "mandatory": True, "prereq": "POL101"},
                    {"code": "POL202", "name": "Supply Chain Management", "credits": 4, "mandatory": True, "prereq": "POL101"},
                    {"code": "POL301", "name": "Terminal Operations Planning", "credits": 4, "mandatory": True, "prereq": "POL201"},
                    {"code": "POL302", "name": "Port Safety & Environment", "credits": 3, "mandatory": True, "prereq": "POL102"},
                    {"code": "POL303", "name": "Logistics Technology Systems", "credits": 4, "mandatory": True, "prereq": "POL202"},
                    {"code": "POL401", "name": "Strategic Port Management", "credits": 4, "mandatory": True, "prereq": "POL301"},
                    {"code": "POL402", "name": "Capstone Project: Port Operations", "credits": 4, "mandatory": True, "prereq": "POL401"},
                    {"code": "POL403", "name": "International Trade & Customs", "credits": 4, "mandatory": True, "prereq": "POL102"},
                    {"code": "POL404", "name": "Vessel Traffic Management", "credits": 4, "mandatory": True, "prereq": "POL201"},
                    {"code": "POL405", "name": "Port Finance & Economics", "credits": 3, "mandatory": True, "prereq": None}
                ]
            },
            "specialization_options": {
                "title": "Specialization Electives",
                "credits_required": 24,
                "description": "Choose specialized tracks within port operations",
                "tracks": {
                    "Container Terminal Operations": {
                        "courses": [
                            {"code": "CTO201", "name": "Container Terminal Design", "credits": 3},
                            {"code": "CTO202", "name": "Crane & Equipment Operations", "credits": 3},
                            {"code": "CTO301", "name": "Stacking & Storage Systems", "credits": 3},
                            {"code": "CTO302", "name": "Container Security & Tracking", "credits": 3}
                        ]
                    },
                    "Breakbulk & General Cargo": {
                        "courses": [
                            {"code": "BGC201", "name": "Breakbulk Handling Techniques", "credits": 3},
                            {"code": "BGC202", "name": "Project Cargo Management", "credits": 3},
                            {"code": "BGC301", "name": "Heavy Lift Operations", "credits": 3},
                            {"code": "BGC302", "name": "Dangerous Goods Handling", "credits": 3}
                        ]
                    },
                    "Liquid Bulk Operations": {
                        "courses": [
                            {"code": "LBO201", "name": "Tanker Operations Fundamentals", "credits": 3},
                            {"code": "LBO202", "name": "Bulk Terminal Safety", "credits": 3},
                            {"code": "LBO301", "name": "Chemical Cargo Handling", "credits": 3},
                            {"code": "LBO302", "name": "Environmental Protection in Bulk Ops", "credits": 3}
                        ]
                    }
                }
            },
            "electives": {
                "title": "Free Electives",
                "credits_required": 18,
                "description": "Choose any courses to reach degree requirements",
                "available": True
            }
        }
    }
}

CURRICULUM_CATALOGS = {
    2024: {
        "Port Operations & Logistics": {
            "GEN101": {"name": "Academic Writing & Communication", "credits": 3, "semester_offered": [1, 2]},
            "GEN102": {"name": "Quantitative Reasoning", "credits": 3, "semester_offered": [1, 2]},
            "GEN103": {"name": "Critical Thinking & Philosophy", "credits": 3, "semester_offered": [1, 2]},
            "GEN104": {"name": "World History & Culture", "credits": 3, "semester_offered": [1, 2]},
            "GEN105": {"name": "Environmental Science", "credits": 3, "semester_offered": [2]},
            "GEN106": {"name": "Ethics in Business & Society", "credits": 3, "semester_offered": [1]},
            "GEN201": {"name": "Technology & Innovation", "credits": 3, "semester_offered": [1, 2]},
            "GEN202": {"name": "Global Economics", "credits": 3, "semester_offered": [2]},
            "GEN203": {"name": "Digital Literacy", "credits": 3, "semester_offered": [1]},
            "GEN204": {"name": "Health & Wellness", "credits": 3, "semester_offered": [1, 2]},
            "POL101": {"name": "Port Operations Fundamentals", "credits": 3, "semester_offered": [1]},
            "POL102": {"name": "Maritime Law & Regulation", "credits": 3, "semester_offered": [1]},
            "POL201": {"name": "Cargo Handling Systems", "credits": 4, "semester_offered": [1]},
            "POL202": {"name": "Supply Chain Management", "credits": 4, "semester_offered": [2]},
            "POL301": {"name": "Terminal Operations Planning", "credits": 4, "semester_offered": [1]},
            "POL302": {"name": "Port Safety & Environment", "credits": 3, "semester_offered": [2]},
            "POL303": {"name": "Logistics Technology Systems", "credits": 4, "semester_offered": [2]},
            "POL401": {"name": "Strategic Port Management", "credits": 4, "semester_offered": [1]},
            "POL402": {"name": "Capstone Project: Port Operations", "credits": 4, "semester_offered": [2]},
            "POL403": {"name": "International Trade & Customs", "credits": 4, "semester_offered": [1]},
            "POL404": {"name": "Vessel Traffic Management", "credits": 4, "semester_offered": [2]},
            "POL405": {"name": "Port Finance & Economics", "credits": 3, "semester_offered": [1, 2]},
            "CTO201": {"name": "Container Terminal Design", "credits": 3, "semester_offered": [1]},
            "CTO202": {"name": "Crane & Equipment Operations", "credits": 3, "semester_offered": [2]},
            "CTO301": {"name": "Stacking & Storage Systems", "credits": 3, "semester_offered": [1]},
            "CTO302": {"name": "Container Security & Tracking", "credits": 3, "semester_offered": [2]},
        }
    }
}

# ==========================================
# COURSES & CURRICULA (DISPLAY CATALOG)
# ==========================================
DEFAULT_COURSES = [
    {
        "id": "POL101",
        "title": "Introduction to Digital Marketing",
        "image": "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 300 200'%3E%3Cdefs%3E%3ClinearGradient id='grad1' x1='0%25' y1='0%25' x1='100%25' y2='100%25'%3E%3Cstop offset='0%25' style='stop-color:%232563eb;stop-opacity:1' /%3E%3Cstop offset='100%25' style='stop-color:%231e40af;stop-opacity:1' /%3E%3C/linearGradient%3E%3C/defs%3E%3Crect width='300' height='200' fill='url(%23grad1)'/%3E%3Ctext x='150' y='100' font-size='28' font-weight='bold' fill='white' text-anchor='middle' dominant-baseline='middle'%3EDigital Marketing%3C/text%3E%3C/svg%3E",
        "badge": "25 Jan",
        "lessons": 21,
        "difficulty": "Beginner",
        "price": "$148",
        "instructor": {
            "name": "Captain James",
            "avatar": "👨‍🏫"
        },
        "rating": 4.7
    },
    {
        "id": "POL102",
        "title": "Introduction to Python Programming",
        "image": "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 300 200'%3E%3Cdefs%3E%3ClinearGradient id='grad2' x1='0%25' y1='0%25' x1='100%25' y2='100%25'%3E%3Cstop offset='0%25' style='stop-color:%23f59e0b;stop-opacity:1' /%3E%3Cstop offset='100%25' style='stop-color:%23d97706;stop-opacity:1' /%3E%3C/linearGradient%3E%3C/defs%3E%3Crect width='300' height='200' fill='url(%23grad2)'/%3E%3Ctext x='150' y='100' font-size='28' font-weight='bold' fill='white' text-anchor='middle' dominant-baseline='middle'%3EPython Programming%3C/text%3E%3C/svg%3E",
        "badge": "10 Jan",
        "lessons": 25,
        "difficulty": "Beginner",
        "price": "$99",
        "instructor": {
            "name": "Dr. Sarah Lee",
            "avatar": "👩‍💼"
        },
        "rating": 4.8
    },
    {
        "id": "POL201",
        "title": "Introduction to Photography Mastery",
        "image": "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 300 200'%3E%3Cdefs%3E%3ClinearGradient id='grad3' x1='0%25' y1='0%25' x1='100%25' y2='100%25'%3E%3Cstop offset='0%25' style='stop-color:%2310b981;stop-opacity:1' /%3E%3Cstop offset='100%25' style='stop-color:%23047857;stop-opacity:1' /%3E%3C/linearGradient%3E%3C/defs%3E%3Crect width='300' height='200' fill='url(%23grad3)'/%3E%3Ctext x='150' y='100' font-size='28' font-weight='bold' fill='white' text-anchor='middle' dominant-baseline='middle'%3EPhotography Mastery%3C/text%3E%3C/svg%3E",
        "badge": "15 Jan",
        "lessons": 20,
        "difficulty": "Beginner",
        "price": "$457",
        "instructor": {
            "name": "Alex Rivera",
            "avatar": "👨‍🎓"
        },
        "rating": 4.6
    },
    {
        "id": "POL202",
        "title": "Spanish Language Mastery: Beginner to Fluent",
        "image": "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 300 200'%3E%3Cdefs%3E%3ClinearGradient id='grad4' x1='0%25' y1='0%25' x1='100%25' y2='100%25'%3E%3Cstop offset='0%25' style='stop-color:%238b5cf6;stop-opacity:1' /%3E%3Cstop offset='100%25' style='stop-color:%236d28d9;stop-opacity:1' /%3E%3C/linearGradient%3E%3C/defs%3E%3Crect width='300' height='200' fill='url(%23grad4)'/%3E%3Ctext x='150' y='100' font-size='24' font-weight='bold' fill='white' text-anchor='middle' dominant-baseline='middle'%3ESpanish Language%3C/text%3E%3C/svg%3E",
        "badge": "08 Jan",
        "lessons": 18,
        "difficulty": "Advanced",
        "price": "$148",
        "instructor": {
            "name": "Maria Garcia",
            "avatar": "👩‍🏫"
        },
        "rating": 4.7
    },
    {
        "id": "POL301",
        "title": "Financial Planning for Millennials",
        "image": "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 300 200'%3E%3Cdefs%3E%3ClinearGradient id='grad5' x1='0%25' y1='0%25' x1='100%25' y2='100%25'%3E%3Cstop offset='0%25' style='stop-color:%23ec4899;stop-opacity:1' /%3E%3Cstop offset='100%25' style='stop-color:%23be185d;stop-opacity:1' /%3E%3C/linearGradient%3E%3C/defs%3E%3Crect width='300' height='200' fill='url(%23grad5)'/%3E%3Ctext x='150' y='100' font-size='24' font-weight='bold' fill='white' text-anchor='middle' dominant-baseline='middle'%3EFinancial Planning%3C/text%3E%3C/svg%3E",
        "badge": "18 Jan",
        "lessons": 22,
        "difficulty": "Beginner",
        "price": "$345",
        "instructor": {
            "name": "Robert Chen",
            "avatar": "👨‍💼"
        },
        "rating": 4.8
    },
    {
        "id": "POL302",
        "title": "Nutrition Essentials for Healthy Living",
        "image": "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 300 200'%3E%3Cdefs%3E%3ClinearGradient id='grad6' x1='0%25' y1='0%25' x1='100%25' y2='100%25'%3E%3Cstop offset='0%25' style='stop-color:%23f97316;stop-opacity:1' /%3E%3Cstop offset='100%25' style='stop-color:%23c2410c;stop-opacity:1' /%3E%3C/linearGradient%3E%3C/defs%3E%3Crect width='300' height='200' fill='url(%23grad6)'/%3E%3Ctext x='150' y='100' font-size='24' font-weight='bold' fill='white' text-anchor='middle' dominant-baseline='middle'%3ENutrition Essentials%3C/text%3E%3C/svg%3E",
        "badge": "12 Jan",
        "lessons": 19,
        "difficulty": "Beginner",
        "price": "$345",
        "instructor": {
            "name": "Dr. Emma Watson",
            "avatar": "👩‍⚕️"
        },
        "rating": 4.7
    },
    {
        "id": "POL303",
        "title": "Nutrition Essentials for Healthy Living",
        "image": "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 300 200'%3E%3Cdefs%3E%3ClinearGradient id='grad7' x1='0%25' y1='0%25' x1='100%25' y2='100%25'%3E%3Cstop offset='0%25' style='stop-color:%2306b6d4;stop-opacity:1' /%3E%3Cstop offset='100%25' style='stop-color:%230891b2;stop-opacity:1' /%3E%3C/linearGradient%3E%3C/defs%3E%3Crect width='300' height='200' fill='url(%23grad7)'/%3E%3Ctext x='150' y='100' font-size='24' font-weight='bold' fill='white' text-anchor='middle' dominant-baseline='middle'%3EHealth & Wellness%3C/text%3E%3C/svg%3E",
        "badge": "20 Jan",
        "lessons": 17,
        "difficulty": "Beginner",
        "price": "$345",
        "instructor": {
            "name": "Dr. Michael Brown",
            "avatar": "👨‍⚕️"
        },
        "rating": 4.6
    },
    {
        "id": "POL304",
        "title": "Nutrition Essentials for Healthy Living",
        "image": "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 300 200'%3E%3Cdefs%3E%3ClinearGradient id='grad8' x1='0%25' y1='0%25' x1='100%25' y2='100%25'%3E%3Cstop offset='0%25' style='stop-color:%2314b8a6;stop-opacity:1' /%3E%3Cstop offset='100%25' style='stop-color:%230d9488;stop-opacity:1' /%3E%3C/linearGradient%3E%3C/defs%3E%3Crect width='300' height='200' fill='url(%23grad8)'/%3E%3Ctext x='150' y='100' font-size='24' font-weight='bold' fill='white' text-anchor='middle' dominant-baseline='middle'%3EWellness Program%3C/text%3E%3C/svg%3E",
        "badge": "05 Jan",
        "lessons": 23,
        "difficulty": "Beginner",
        "price": "$345",
        "instructor": {
            "name": "Jessica Martinez",
            "avatar": "👩‍🏫"
        },
        "rating": 4.7
    },
    {
        "id": "POL305",
        "title": "Nutrition Essentials for Healthy Living",
        "image": "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 300 200'%3E%3Cdefs%3E%3ClinearGradient id='grad9' x1='0%25' y1='0%25' x1='100%25' y2='100%25'%3E%3Cstop offset='0%25' style='stop-color:%236366f1;stop-opacity:1' /%3E%3Cstop offset='100%25' style='stop-color:%234f46e5;stop-opacity:1' /%3E%3C/linearGradient%3E%3C/defs%3E%3Crect width='300' height='200' fill='url(%23grad9)'/%3E%3Ctext x='150' y='100' font-size='24' font-weight='bold' fill='white' text-anchor='middle' dominant-baseline='middle'%3ELifestyle Course%3C/text%3E%3C/svg%3E",
        "badge": "22 Jan",
        "lessons": 21,
        "difficulty": "Beginner",
        "price": "$345",
        "instructor": {
            "name": "Lucas Silva",
            "avatar": "👨‍🏫"
        },
        "rating": 4.8
    }
]

COURSES = load_content_store("courses", DEFAULT_COURSES)

def calculate_progress_audit(student):
    program_name = student.get("major", "Port Operations & Logistics")
    program = DEGREE_PROGRAMS.get(program_name, {})
    requirements = program.get("requirements", {})
    catalog_year = student.get("catalog_year", 2024)

    academic_history = student.get("academic_history", [])
    completed_courses = {item["course_code"] for item in academic_history if item.get("status") == "completed"}

    total_gpa_points = 0
    total_credits = 0
    for item in academic_history:
        if item.get("status") == "completed" and item.get("gpa_points"):
            credits = item.get("credits", 0)
            total_gpa_points += item["gpa_points"] * credits
            total_credits += credits

    cumulative_gpa = total_gpa_points / total_credits if total_credits > 0 else 0

    progress_by_category = {}
    for category_key, category_data in requirements.items():
        if category_key == "specialization_options":
            continue

        category_title = category_data.get("title", category_key)
        required_credits = category_data.get("credits_required", 0)
        courses = category_data.get("courses", [])

        completed_in_category = 0
        category_courses_detail = []

        for course in courses:
            course_code = course.get("code")
            status = "completed" if course_code in completed_courses else "outstanding"
            history_item = next((h for h in academic_history if h.get("course_code") == course_code), None)
            category_courses_detail.append({
                "code": course_code,
                "name": course.get("name"),
                "credits": course.get("credits", 0),
                "status": status,
                "grade": history_item.get("grade") if history_item else None,
                "semester": history_item.get("semester") if history_item else None,
                "prereq": course.get("prereq"),
                "mandatory": course.get("mandatory", False)
            })
            if status == "completed":
                completed_in_category += course.get("credits", 0)

        progress_percentage = (completed_in_category / required_credits * 100) if required_credits > 0 else 0
        progress_by_category[category_key] = {
            "title": category_title,
            "required_credits": required_credits,
            "completed_credits": completed_in_category,
            "progress_percentage": min(100, progress_percentage),
            "courses": category_courses_detail,
            "status": "completed" if progress_percentage >= 100 else ("in_progress" if progress_percentage > 0 else "not_started")
        }

    outstanding_courses = []
    for category_key, category_progress in progress_by_category.items():
        for course in category_progress.get("courses", []):
            if course["status"] != "completed" and course.get("mandatory"):
                outstanding_courses.append(course)

    next_recommended = []
    for course in outstanding_courses[:5]:
        prereq = course.get("prereq")
        prereq_met = prereq is None or prereq in completed_courses
        next_recommended.append({
            "course_code": course["code"],
            "course_name": course["name"],
            "credits": course["credits"],
            "prereq_met": prereq_met,
            "priority": "high" if prereq_met else "blocked"
        })

    total_completed_credits = sum(item.get("credits", 0) for item in academic_history if item.get("status") == "completed")
    credits_needed = program.get("credits_required", 120) - total_completed_credits
    semesters_to_graduation = (credits_needed + 14) // 15

    return {
        "cumulative_gpa": round(cumulative_gpa, 2),
        "total_completed_credits": total_completed_credits,
        "total_required_credits": program.get("credits_required", 120),
        "credits_remaining": max(0, program.get("credits_required", 120) - total_completed_credits),
        "overall_progress_percentage": min(100, (total_completed_credits / program.get("credits_required", 120) * 100)) if program.get("credits_required", 120) else 0,
        "semesters_to_graduation": max(1, semesters_to_graduation),
        "progress_by_category": progress_by_category,
        "next_recommended_courses": next_recommended,
        "catalog_year": catalog_year,
        "disclaimer": "This progression data is provisional and based on current registrar records. Final graduation eligibility is subject to verification by the Office of the Registrar."
    }

def what_if_simulation(student, new_major, new_minor=None):
    """
    Simulate changing major/minor and recalculate graduation timeline and credit mapping.
    """
    original_audit = calculate_progress_audit(student)
    
    # Create temporary student with new major
    simulated_student = deepcopy(student)
    simulated_student["major"] = new_major
    simulated_student["minor"] = new_minor
    
    simulated_audit = calculate_progress_audit(simulated_student)
    
    # Calculate impact
    original_remaining = original_audit["credits_remaining"]
    simulated_remaining = simulated_audit["credits_remaining"]
    additional_credits_needed = simulated_remaining - original_remaining
    additional_semesters = max(0, (additional_credits_needed + 14) // 15)
    
    return {
        "original_major": student.get("major"),
        "new_major": new_major,
        "new_minor": new_minor,
        "original_graduation_semesters": original_audit["semesters_to_graduation"],
        "simulated_graduation_semesters": simulated_audit["semesters_to_graduation"],
        "additional_semesters_needed": additional_semesters,
        "additional_credits_needed": max(0, additional_credits_needed),
        "credits_that_transfer": sum(original_audit["total_completed_credits"] - item["credits"] 
                                     for cat in simulated_audit["progress_by_category"].values() 
                                     for item in cat.get("courses", []) if item["status"] == "completed"),
        "new_audit": simulated_audit
    }

PUBLIC_PAGE_LAYOUT = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Erongo Sea Training | {{ title }}</title>
    <style>
        @import url('https://fonts.googleapis.com/css2?family=Open+Sans:wght@400;600;700&display=swap');
        html { box-sizing: border-box; width: 100%; }
        *, *::before, *::after { box-sizing: inherit; }
        body { margin: 0; font-family: 'Open Sans', sans-serif; background-color: #f8f9fa; color: #333; width: 100%; min-width: 0; }
        :root { --navy: #1A365D; --navy-dark: #0f2340; --yellow: #FFC107; --white: #ffffff; --gray-light: #f1f1f1; }
        a { text-decoration: none; color: inherit; }
        ul { list-style: none; padding: 0; margin: 0; }
        .top-bar { background-color: var(--navy-dark); color: #ccc; font-size: 12px; display: flex; justify-content: space-between; padding: 8px 5%; }
        .top-bar-left ul, .top-bar-right ul { display: flex; gap: 15px; align-items: center; }
        .main-nav { background-color: var(--navy); display: flex; justify-content: space-between; align-items: center; padding: 15px 5%; color: var(--white); }
        .nav-logo { display: flex; align-items: center; gap: 10px; font-weight: 700; font-size: 20px; }
        .nav-logo-icon { border: 2.5px solid var(--yellow); padding: 6px; border-radius: 50%; width: 30px; height: 30px; display: flex; justify-content: center; align-items: center; }
        .nav-links { display: flex; gap: 25px; font-size: 14px; font-weight: 600; }
        .nav-actions { display: flex; gap: 10px; }
        .mobile-nav-toggle { display: none; align-items: center; justify-content: center; width: 48px; height: 42px; border: 1px solid rgba(255,255,255,0.12); background: rgba(255,255,255,0.04); color: var(--white); border-radius: 10px; cursor: pointer; padding: 6px; box-shadow: 0 6px 18px rgba(2,6,23,0.25); transition: transform 0.18s ease, background 0.18s ease; }
        .mobile-nav-toggle:hover { transform: translateY(-2px) scale(1.02); background: rgba(255,255,255,0.07); }
        .mobile-nav-toggle:active { transform: translateY(0px) scale(0.99); }
        .mobile-nav-toggle .hamburger { display:flex; flex-direction:column; gap:6px; align-items:center; justify-content:center; }
        .mobile-nav-toggle .hamburger-line { display: block; width: 22px; height: 3px; background: var(--white); border-radius: 2px; transition: transform 0.22s cubic-bezier(.2,.8,.2,1), opacity 0.16s ease, background 0.18s ease; }
        .mobile-nav-toggle.open .hamburger-line:nth-child(1) { transform: translateY(6px) rotate(45deg); background: #ffffff; }
        .mobile-nav-toggle.open .hamburger-line:nth-child(2) { opacity: 0; transform: scaleX(0); }
        .mobile-nav-toggle.open .hamburger-line:nth-child(3) { transform: translateY(-6px) rotate(-45deg); background: #ffffff; }
        .mobile-nav-backdrop { display: none; position: fixed; inset: 0; background: rgba(0,0,0,0.55); backdrop-filter: blur(3px); z-index: 95; opacity: 0; transition: opacity 0.25s ease; pointer-events: none; }
        .mobile-nav-panel { position: fixed; top: 0; right: 0; bottom: 0; width: min(320px, 100%); max-width: 320px; background: linear-gradient(180deg, #07122b 0%, #0f172a 100%); color: #edf2f7; z-index: 100; padding: 24px; box-shadow: -12px 0 40px rgba(2,6,23,0.6); transform: translateX(100%); transition: transform 0.28s cubic-bezier(.22,.9,.3,1); overflow-y: auto; border-left: 1px solid rgba(255,255,255,0.03); }
        .mobile-nav-panel.open { transform: translateX(0); }
        .mobile-nav-panel h3 { margin-top: 0; font-size: 18px; color: #fff; margin-bottom: 12px; }
        .mobile-nav-panel a { display: block; color: #cbd5e1; padding: 12px 0; border-bottom: 1px dashed rgba(255,255,255,0.04); text-decoration: none; font-weight: 700; font-size: 15px; }
        .mobile-nav-panel a:hover { color: #ffffff; }
        .top-bar a.active, .nav-links a.active, .mobile-nav-panel a.active { color: #ff9800; font-weight: 700; }
        .mobile-nav-close { display: inline-flex; align-items: center; justify-content: center; width: 40px; height: 40px; background: rgba(255,255,255,0.04); border-radius: 10px; color: #fff; border: 1px solid rgba(255,255,255,0.06); cursor: pointer; margin-bottom: 18px; }
        .mobile-nav-panel .panel-footer { margin-top: 18px; border-top: 1px solid rgba(255,255,255,0.04); padding-top: 14px; }
        .btn-yellow { background-color: var(--yellow); color: var(--navy-dark); padding: 8px 20px; font-weight: 700; border: none; border-radius: 2px; cursor: pointer; font-size: 13px; }
        .btn-portal { background-color: transparent; border: 1px solid var(--white); color: var(--white); padding: 8px 20px; font-weight: 600; cursor: pointer; font-size: 13px; }
        .mini-hero { background: var(--navy-dark); color: var(--white); padding: 60px 5%; border-bottom: 4px solid var(--yellow); }
        .mini-hero h1 { margin: 0; font-size: 32px; }
        .page-content { padding: 50px 5%; min-height: 50vh; }
        .research-body { display: grid; grid-template-columns: repeat(3, minmax(260px, 1fr)); gap: 28px; align-items: start; max-width: 1120px; margin: 0 auto; width: 100%; }
        .research-card { background: #ffffff; padding: 36px 24px 24px; border: 1px solid rgba(15,23,42,0.06); border-radius: 18px; box-shadow: 0 18px 50px rgba(11,29,58,0.06); width: 100%; box-sizing: border-box; display:flex; flex-direction:column; align-items:center; text-align:center; }
        .research-card .card-media { width: 140px; height: 140px; border-radius: 50%; background: #ffffff; display:flex; align-items:center; justify-content:center; box-shadow: 0 10px 30px rgba(15,23,42,0.08); margin-top: -80px; margin-bottom: 18px; overflow:hidden; }
        .research-card .card-media img { width: 100%; height: 100%; object-fit:cover; display:block; }
        .research-card h3 { margin: 6px 0 12px 0; font-size: 20px; color: #8b007b; }
        .research-card p { margin: 0 0 16px 0; color: #4b5563; line-height: 1.6; }
        .research-card .divider { width: 60%; height: 1px; background: rgba(15,23,42,0.06); margin: 12px auto 14px auto; }
        .research-card .read-more-btn { background:#e11d48; color:#ffffff; font-weight:700; border:none; padding:10px 18px; margin-top:12px; display:inline-block; cursor:pointer; border-radius:10px; box-shadow: 0 6px 18px rgba(225,29,72,0.16); }
        .research-card .read-more-btn:hover { transform: translateY(-2px); }
        .inner-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 30px; }
        .box { background: white; padding: 25px; border: 1px solid var(--gray-light); border-top: 3px solid var(--navy); box-shadow: 0 4px 10px rgba(0,0,0,0.05); }
        @media (max-width: 900px) {
            .top-bar { flex-direction: column; align-items: flex-start; gap: 10px; padding: 10px 5%; }
            .top-bar-left ul, .top-bar-right ul { flex-direction: column; gap: 8px; align-items: flex-start; }
            .main-nav { flex-direction: column; align-items: stretch; padding: 15px 5%; gap: 14px; }
            .mobile-nav-toggle { display: inline-flex; }
            .nav-links { display: none; }
            .nav-actions { display: none; }
            .nav-links { justify-content: flex-start; flex-wrap: wrap; gap: 14px; }
            .nav-actions { justify-content: flex-start; flex-wrap: wrap; }
            .nav-actions a { width: auto; }
            .research-body { grid-template-columns: 1fr; gap: 24px; }
            .research-card { padding: 24px; }
            .page-content { padding: 40px 5%; }
        }
        @media (max-width: 640px) {
            .main-nav { padding: 12px 5%; }
            .mobile-nav-toggle { display: inline-flex; }
            .nav-links { display: none; }
            .nav-actions { display: none; }
            .nav-links { gap: 10px; font-size: 13px; }
            .nav-logo { width: 100%; justify-content: space-between; }
            .nav-actions { width: 100%; }
            .btn-yellow, .btn-portal { width: 100%; }
            .research-body { grid-template-columns: 1fr; gap: 18px; }
            .research-card { padding: 18px; }
            .page-content { padding: 30px 4%; }
        }
        .calendar-card { max-width: 1120px; margin: 0 auto 40px; padding: 24px; background: white; border-radius: 24px; box-shadow: 0 18px 50px rgba(11,29,58,0.08); }
        #calendar { max-width: 900px; margin: 40px auto; width: 100%; min-height: 720px; }
        #calendar .fc { border-radius: 22px; overflow: hidden; background: #f8fafc; }
        .fc-event { cursor: pointer; }
        .fc .fc-toolbar, .fc .fc-scrollgrid, .fc .fc-scrollgrid-section {
            background: #ffffff;
        }
        .fc .fc-toolbar-chunk {
            gap: 12px;
        }
        .fc .fc-toolbar-title {
            font-size: 1.125rem;
            font-weight: 700;
            color: #0f172a;
        }
        .fc .fc-button {
            background: #1a365d;
            color: #ffffff;
            border: none;
            border-radius: 999px;
            box-shadow: 0 6px 18px rgba(11,29,58,0.12);
        }
        .fc .fc-button:hover {
            background: #15315a;
        }
        .fc .fc-button-primary:not(:disabled) {
            background: #f8c42c;
            color: #0f172a;
        }
        .fc .fc-col-header-cell {
            background: #eef2ff;
            color: #334155;
            border-bottom: 1px solid rgba(15,23,42,0.08);
        }
        .fc .fc-daygrid-day {
            border: 1px solid rgba(15,23,42,0.16);
            background: #ffffff;
            min-height: 120px;
            transition: background 0.2s ease;
        }
        .fc .fc-daygrid-day:hover {
            background: #fef3c7;
        }
        .fc .fc-daygrid-day-frame {
            min-height: 120px;
            padding: 12px;
            background: #ffffff;
            border-radius: 12px;
        }
        .fc .fc-daygrid-day-top {
            margin-bottom: 10px;
        }
        .fc .fc-daygrid-day-number {
            font-weight: 700;
            color: #0f172a;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            min-width: 28px;
            height: 28px;
            padding: 0 8px;
            border-radius: 999px;
            background: #ffffff;
            border: 1px solid rgba(15,23,42,0.08);
        }
        .fc .fc-day-today {
            background: #fff8dc;
        }
        .fc .fc-day-today .fc-daygrid-day-frame {
            background: #fff8dc;
        }
        .fc .fc-day-today .fc-daygrid-day-number {
            background: #f8c42c;
            color: #0f172a;
            border-color: #f8c42c;
        }
        .fc .fc-daygrid-event {
            border-radius: 12px;
            border: none;
            box-shadow: 0 6px 15px rgba(15,23,42,0.08);
            background: #1a365d;
            color: #ffffff;
        }
        .fc .fc-daygrid-event-dot {
            background: #f8c42c;
        }
        .simple-calendar {
            display: grid;
            grid-template-columns: repeat(7, minmax(0, 1fr));
            gap: 12px;
            padding: 12px;
            background: #f8fafc;
            border-radius: 20px;
            border: 1px solid rgba(15,23,42,0.08);
        }
        .calendar-header {
            display: contents;
        }
        .calendar-day-name {
            font-size: 12px;
            font-weight: 700;
            text-transform: uppercase;
            letter-spacing: 0.08em;
            color: #475569;
            padding: 4px 0 8px;
            text-align: center;
        }
        .calendar-cell {
            width: 100%;
            aspect-ratio: 1 / 1;
            min-height: 0;
            border: 2px solid rgba(15,23,42,0.16);
            border-radius: 14px;
            background: #ffffff;
            padding: 10px;
            box-shadow: 0 4px 12px rgba(15,23,42,0.08);
            display: flex;
            flex-direction: column;
            overflow: hidden;
        }
        .calendar-cell-empty {
            background: transparent;
            border-color: transparent;
            box-shadow: none;
        }
        .calendar-cell-today {
            background: #fff8dc;
            border-color: #f8c42c;
        }
        .calendar-date {
            font-weight: 700;
            color: #0f172a;
            margin-bottom: 8px;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            width: 32px;
            height: 32px;
            border-radius: 999px;
            background: #ffffff;
            border: 2px solid rgba(15,23,42,0.12);
            font-size: 14px;
        }
        .calendar-cell-today .calendar-date {
            background: #f8c42c;
            border-color: #f8c42c;
        }
        .calendar-marker {
            width: 8px;
            height: 8px;
            border-radius: 50%;
            background: #1a365d;
            margin-top: 6px;
        }
        .popper,
        .tooltip {
            position: absolute;
            z-index: 9999;
            background: #FFC107;
            color: black;
            width: 150px;
            border-radius: 3px;
            box-shadow: 0 0 2px rgba(0,0,0,0.5);
            padding: 10px;
            text-align: center;
        }
        .style5 .tooltip {
            background: #1E252B;
            color: #FFFFFF;
            max-width: 200px;
            width: auto;
            font-size: .8rem;
            padding: .5em 1em;
        }
        .popper .popper__arrow,
        .tooltip .tooltip-arrow {
            width: 0;
            height: 0;
            border-style: solid;
            position: absolute;
            margin: 5px;
        }
        .tooltip .tooltip-arrow,
        .popper .popper__arrow {
            border-color: #FFC107;
        }
        .style5 .tooltip .tooltip-arrow {
            border-color: #1E252B;
        }
        .popper[x-placement^="top"],
        .tooltip[x-placement^="top"] {
            margin-bottom: 5px;
        }
        .popper[x-placement^="top"] .popper__arrow,
        .tooltip[x-placement^="top"] .tooltip-arrow {
            border-width: 5px 5px 0 5px;
            border-left-color: transparent;
            border-right-color: transparent;
            border-bottom-color: transparent;
            bottom: -5px;
            left: calc(50% - 5px);
            margin-top: 0;
            margin-bottom: 0;
        }
        .popper[x-placement^="bottom"],
        .tooltip[x-placement^="bottom"] {
            margin-top: 5px;
        }
        .tooltip[x-placement^="bottom"] .tooltip-arrow,
        .popper[x-placement^="bottom"] .popper__arrow {
            border-width: 0 5px 5px 5px;
            border-left-color: transparent;
            border-right-color: transparent;
            border-top-color: transparent;
            top: -5px;
            left: calc(50% - 5px);
            margin-top: 0;
            margin-bottom: 0;
        }
        .tooltip[x-placement^="right"],
        .popper[x-placement^="right"] {
            margin-left: 5px;
        }
        .popper[x-placement^="right"] .popper__arrow,
        .tooltip[x-placement^="right"] .tooltip-arrow {
            border-width: 5px 5px 5px 0;
            border-left-color: transparent;
            border-top-color: transparent;
            border-bottom-color: transparent;
            left: -5px;
            top: calc(50% - 5px);
            margin-left: 0;
            margin-right: 0;
        }
        .popper[x-placement^="left"],
        .tooltip[x-placement^="left"] {
            margin-right: 5px;
        }
        .popper[x-placement^="left"] .popper__arrow,
        .tooltip[x-placement^="left"] .tooltip-arrow {
            border-width: 5px 0 5px 5px;
            border-top-color: transparent;
            border-right-color: transparent;
            border-bottom-color: transparent;
            right: -5px;
            top: calc(50% - 5px);
            margin-left: 0;
            margin-right: 0;
        }
    </style>
</head>
<body>
    {% if show_top_sections %}
    <div class="top-bar">
        <div class="top-bar-left">
            <ul>
                <li><a href="/" class="{% if request.path in ['/', '/home'] %}active{% endif %}">Home</a></li>
                <li><a href="/gallery" class="{% if request.path == '/gallery' %}active{% endif %}">Gallery</a></li>
                <li><a href="/events" class="{% if request.path == '/events' %}active{% endif %}">Events</a></li>
                <li><a href="/news" class="{% if request.path == '/news' %}active{% endif %}">News</a></li>
                <li><a href="/contact" class="{% if request.path == '/contact' %}active{% endif %}">Contact</a></li>
            </ul>
        </div>
        <div class="top-bar-right"><ul><li>🎓 Accredited 'A' Grade by NAAC</li><li>🏆 NIRF Top 200 Maritime Institute</li></ul></div>
    </div>
    <div class="main-nav">
        <div class="nav-logo"><div class="nav-logo-icon">⚓</div><a href="/">Erongo Sea Training</a></div>
        <button class="mobile-nav-toggle" type="button" aria-label="Toggle menu" onclick="toggleMobileMenu(true)">
            <span class="hamburger">
                <span class="hamburger-line"></span>
                <span class="hamburger-line"></span>
                <span class="hamburger-line"></span>
            </span>
        </button>
        <ul class="nav-links">
            <li><a href="/about" class="{% if request.path == '/about' %}active{% endif %}">About</a></li>
            <li><a href="/academics" class="{% if request.path == '/academics' %}active{% endif %}">Academics</a></li>
            <li><a href="/examination" class="{% if request.path == '/examination' %}active{% endif %}">Examination</a></li>
            <li><a href="/campus" class="{% if request.path == '/campus' %}active{% endif %}">Campus</a></li>
            <li><a href="/admission" class="{% if request.path == '/admission' %}active{% endif %}">Admission</a></li>
            <li><a href="/research" class="{% if request.path == '/research' %}active{% endif %}">Research</a></li>
        </ul>
        <div class="nav-actions">
            <a href="/admission"><button class="btn-yellow">Admissions</button></a>
            <a href="/login"><button class="btn-portal">Cadet Portal</button></a>
        </div>
    </div>
    <div class="mobile-nav-backdrop" onclick="toggleMobileMenu(false)"></div>
    <div class="mobile-nav-panel">
        <button class="mobile-nav-close" type="button" onclick="toggleMobileMenu(false)">×</button>
        <h3>Menu</h3>
        <a href="/about" class="{% if request.path == '/about' %}active{% endif %}">About</a>
        <a href="/academics" class="{% if request.path == '/academics' %}active{% endif %}">Academics</a>
        <a href="/examination" class="{% if request.path == '/examination' %}active{% endif %}">Examination</a>
        <a href="/campus" class="{% if request.path == '/campus' %}active{% endif %}">Campus</a>
        <a href="/admission" class="{% if request.path == '/admission' %}active{% endif %}">Admission</a>
        <a href="/research" class="{% if request.path == '/research' %}active{% endif %}">Research</a>
        <a href="/contact" class="{% if request.path == '/contact' %}active{% endif %}">Contact</a>
        <a href="/home" class="{% if request.path in ['/', '/home'] %}active{% endif %}">Home</a>
    </div>
    {% if show_mini_hero %}
    <div class="mini-hero"><h1>{{ title }}</h1></div>
    {% endif %}
    {% endif %}
    <div class="page-content">{{ content|safe }}</div>
    <script>
        function toggleMobileMenu(open) {
            var panel = document.querySelector('.mobile-nav-panel');
            var backdrop = document.querySelector('.mobile-nav-backdrop');
            var btn = document.querySelector('.mobile-nav-toggle');
            if (!panel || !backdrop) {
                return;
            }
            var shouldOpen = open === true || (open === undefined && !panel.classList.contains('open'));
            panel.classList.toggle('open', shouldOpen);
            if (btn) btn.classList.toggle('open', shouldOpen);
            backdrop.style.display = shouldOpen ? 'block' : 'none';
            setTimeout(function() {
                backdrop.style.opacity = shouldOpen ? '1' : '0';
            }, 10);
        }
        document.addEventListener('keydown', function(event) {
            if (event.key === 'Escape') {
                toggleMobileMenu(false);
            }
        });
    </script>
</body>
</html>
"""

# ==========================================
# AUTHENTICATED CADET PORTAL TEMPLATE
# ==========================================
LOGIN_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Erongo Sea Training | Portal Login</title>
    <style>
        @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap');
        body { font-family: 'Inter', sans-serif; background: linear-gradient(135deg, #ffffff 0%, #f0f2f5 100%); display: flex; justify-content: center; align-items: center; height: 100vh; margin: 0; }
        .login-box { background: white; padding: 40px; border-radius: 24px; box-shadow: 0 16px 40px rgba(0,0,0,0.1); width: 90%; max-width: 400px; text-align: center; }
        input[type="text"], input[type="password"] { width: 100%; padding: 14px; margin: 10px 0 20px 0; border: 1px solid rgba(0,0,0,0.1); border-radius: 12px; box-sizing: border-box; }
        button { background: #0B1D3A; color: white; border: none; padding: 14px; width: 100%; border-radius: 12px; cursor: pointer; font-size: 16px; font-weight: 600; }
        .error { background: rgba(255,0,0,0.1); color: #d63031; padding: 10px; border-radius: 8px; margin-bottom: 15px; }
    </style>
</head>
<body>
    <div class="login-box">
        <h2>Portal Login</h2>
        {% if error %}<div class="error">{{ error }}</div>{% endif %}
        <form method="POST" action="/login_action">
            <input type="text" name="student_id" placeholder="ID (Cadet: EST2024 / Admin: ADMIN2024)" required>
            <input type="password" name="password" placeholder="Password" required>
            <button type="submit">Log In</button>
        </form>
    </div>
</body>
</html>
"""

CADET_LAYOUT = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Cadet Command Portal | {{ page_title }}</title>
    <style>
        @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap');
        body { margin: 0; font-family: 'Inter', sans-serif; background: linear-gradient(135deg, #ffffff 0%, #f0f2f5 100%); display: flex; flex-direction: column; min-height: 100vh; color: #0B1D3A; }
        .sidebar { width: 100%; background-color: rgba(11, 29, 58, 0.95); display: flex; flex-wrap: wrap; justify-content: center; padding: 10px 0; }
        .sidebar a { color: rgba(255,255,255,0.7); padding: 12px 15px; text-decoration: none; font-weight: 500; font-size: 13px; border-radius: 8px; margin: 2px 5px; display: flex; align-items: center; gap: 8px; }
        .sidebar a:hover, .sidebar a.active { background-color: rgba(255,255,255,0.1); color: white; }
        .main-content { padding: 20px; width: 100%; box-sizing: border-box; flex-grow: 1; }
        .top-nav { display: flex; justify-content: space-between; align-items: center; margin-bottom: 30px; }
        .top-nav-left h1 { margin: 5px 0 0 0; font-size: 28px; font-weight: 700; color: #0B1D3A; }
        .flash-msg { background: #27ae60; color: white; padding: 15px; border-radius: 12px; margin-bottom: 20px; font-weight: 600; }
        .card { background: rgba(255, 255, 255, 0.9); padding: 25px; border-radius: 20px; box-shadow: 0 8px 30px rgba(0,0,0,0.05); border: 1px solid rgba(255,255,255,1); margin-bottom: 25px; overflow-x: auto; }
        .card h3 { margin-top: 0; color: #0b1d3a; font-size: 18px; border-bottom: 1px solid rgba(0,0,0,0.05); padding-bottom: 10px; }
        table { width: 100%; border-collapse: separate; border-spacing: 0 8px; min-width: 500px; }
        th, td { padding: 14px; text-align: left; font-size: 13px; }
        th { color: #005B96; font-weight: 600; }
        tr td { background: rgba(255,255,255,0.5); }
        .btn { background: #0B1D3A; color: white; padding: 8px 16px; border: none; border-radius: 8px; cursor: pointer; font-size: 12px; font-weight: 500; text-decoration: none; display: inline-block; }
        .btn:hover { background: #005B96; }
        @media (min-width: 900px) {
            body { flex-direction: row; }
            .sidebar { width: 240px; height: 100vh; position: fixed; flex-direction: column; justify-content: flex-start; padding-top: 30px; }
            .sidebar a { margin: 4px 15px; }
            /* Compensate for scaling so content is not clipped on desktop */
            .main-content { margin-left: calc(240px / 0.9); padding: 40px; /* Desktop zoom: 90% */ zoom: 0.9; -webkit-transform: scale(0.9); -webkit-transform-origin: 0 0; -moz-transform: scale(0.9); -moz-transform-origin: 0 0; transform: scale(0.9); transform-origin: 0 0; width: calc(100% / 0.9); }
        }
    </style>
</head>
<body>
    <div class="sidebar">
        <div style="padding: 0 25px 20px 25px;"><h2 style="color: white; font-size:16px; margin:0;">⚓ Cadet Portal</h2></div>
        <a href="/dashboard" class="{% if active_page == 'dashboard' %}active{% endif %}">🏠 Bridge (Home)</a>
        <a href="/materials" class="{% if active_page == 'materials' %}active{% endif %}">📚 STCW Courses</a>
        <a href="/assignments" class="{% if active_page == 'assignments' %}active{% endif %}">📝 Practical Tasks</a>
        <a href="/transcripts" class="{% if active_page == 'transcripts' %}active{% endif %}">📊 Qualifications</a>
        <a href="/student/academic-progression" class="{% if active_page == 'progression' %}active{% endif %}">🎓 Degree Audit</a>
        <a href="/financials" class="{% if active_page == 'financials' %}active{% endif %}">💳 Bursary & Fees</a>
        <a href="/collaboration" class="{% if active_page == 'collaboration' %}active{% endif %}">👥 Cadet Comms</a>
        <a href="/registration" class="{% if active_page == 'registration' %}active{% endif %}">⚙️ Registration</a>
        <a href="/profile" class="{% if active_page == 'profile' %}active{% endif %}">👤 Profile Settings</a>
        <a href="/logout" style="color:#ff6b6b; margin-top:20px;">🚪 Logout</a>
    </div>
    <div class="main-content">
        <div class="top-nav">
            <div class="top-nav-left"><h1>{{ page_title }}</h1></div>
            <div style="font-weight: 600;">Cadet: {{ student.name }}</div>
        </div>
        {% with messages = get_flashed_messages() %}
          {% if messages %}{% for message in messages %}<div class="flash-msg">✔️ {{ message }}</div>{% endfor %}{% endif %}
        {% endwith %}
        <!-- CONTENT_PLACEHOLDER -->
    </div>
</body>
</html>
"""

# ==========================================
# CADET WEB PORTAL SUBPAGE TEMPLATE MARKS
# ==========================================
PAGE_DASHBOARD = """
<style>
    .dash-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 24px; }
    .class-pill { background: white; border-radius: 16px; padding: 16px; margin-bottom: 12px; display: flex; justify-content: space-between; align-items: center; box-shadow: 0 4px 10px rgba(0,0,0,0.03); }
    .class-pill.accent-1 { border-left: 6px solid #005B96; }
    .class-pill.accent-2 { border-left: 6px solid #1A365D; }
    .class-pill.accent-3 { border-left: 6px solid #6497B1; }
    .class-info h4 { margin: 0 0 5px 0; color: #0B1D3A; font-size: 15px;}
    .class-info p { margin: 0; color: #718096; font-size: 12px;}
    .time-badge { background: rgba(0, 91, 150, 0.15); color: #0B1D3A; padding: 6px 12px; border-radius: 8px; font-size: 12px; font-weight: 600;}
    .chart-container { position: relative; height: 150px; background: linear-gradient(to top, rgba(0, 91, 150, 0.2), transparent); border-bottom: 1px solid rgba(0,0,0,0.05); margin-top: 20px;}
    .chart-line { position: absolute; bottom: 0; left: 0; width: 100%; height: 100%; }
    .announcement-item { position: relative; padding-left: 24px; margin-bottom: 20px; border-left: 2px solid rgba(26, 54, 93, 0.2); }
    .announcement-item::before { content: ''; position: absolute; left: -6px; top: 0; width: 10px; height: 10px; border-radius: 50%; background: #1A365D; }
    .announcement-item p { margin: 5px 0 0 0; font-size: 13px; color: #4a5568; line-height: 1.4;}
    .announcement-time { font-size: 11px; color: #a0aec0; margin-top: 5px; display: block;}
</style>
<div class="dash-grid">
    <div class="card">
        <h3>Upcoming Briefings</h3>
        {% for cls in student.schedule %}
        <div class="class-pill {% if loop.index == 1 %}accent-1{% elif loop.index == 2 %}accent-2{% else %}accent-3{% endif %}">
            <div class="class-info"><h4>{{ cls.class }}</h4><p>{{ cls.room }} — {{ cls.instructor }}</p></div>
            <div class="time-badge">{{ cls.day[:3] }} {{ cls.time.split(' - ')[0] }}</div>
        </div>
        {% else %}
        <p style="color: #718096; font-size: 14px;">No briefings scheduled.</p>
        {% endfor %}
    </div>
    <div class="card">
        <h3>Training Progress</h3>
        <div style="display: flex; justify-content: space-between; align-items: flex-end; margin-top: 10px;">
            <div><p style="margin:0; font-size: 13px; color: #718096;">Module Average</p><h2 style="margin:0; color: #0B1D3A; font-size: 32px;">{{ student.gpa }}</h2></div>
            <div style="text-align: right;"><p style="margin:0; font-size: 13px; color: #718096;">Attendance</p><h2 style="margin:0; color: #005B96; font-size: 24px;">{{ student.attendance }}%</h2></div>
        </div>
        <div class="chart-container">
            <svg class="chart-line" viewBox="0 0 100 50" preserveAspectRatio="none">
                <path d="M0,40 Q20,30 40,25 T80,10 L100,5" fill="none" stroke="#005B96" stroke-width="2"/>
            </svg>
        </div>
    </div>
    <div class="card">
        <h3>Campus Notice Board</h3>
        <div style="margin-top: 15px;">
            {% for ann in student_notices %}
            <div class="announcement-item"><strong style="color: #0B1D3A; font-size: 14px;">{{ ann.title }}</strong><p>{{ ann.msg }}</p><span class="announcement-time">{{ ann.date }}</span></div>
            {% endfor %}
        </div>
    </div>
</div>
"""

PAGE_MATERIALS = """
<div style="width: 100%; max-width: 1400px; margin: 0 auto; padding: 30px 20px;">
    <!-- Header Section -->
    <div style="margin-bottom: 40px;">
        <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 15px; flex-wrap: wrap; gap: 15px;">
            <div>
                <h2 style="margin: 0 0 5px 0; font-size: 32px; font-weight: 700; color: #1a202c;">Courses Grid View</h2>
                <p style="margin: 0; color: #718096; font-size: 14px;">Access training materials, manuals, and recorded sessions</p>
            </div>
            <div style="display: flex; align-items: center; gap: 10px;">
                <label style="font-size: 13px; font-weight: 600; color: #4a5568;">Sort By:</label>
                <select style="padding: 8px 12px; border: 1px solid #e2e8f0; border-radius: 6px; font-size: 13px; background: white; cursor: pointer;">
                    <option>Newest</option>
                    <option>Most Popular</option>
                    <option>Price: Low to High</option>
                    <option>Price: High to Low</option>
                </select>
            </div>
        </div>
    </div>

    <!-- Courses Grid -->
    <div style="display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 25px; margin-bottom: 30px;">
        {% for course in courses %}
        <div style="background: white; border-radius: 12px; overflow: hidden; box-shadow: 0 2px 8px rgba(0,0,0,0.08); transition: transform 0.3s ease, box-shadow 0.3s ease; cursor: pointer;" onmouseover="this.style.transform='translateY(-6px)'; this.style.boxShadow='0 8px 20px rgba(0,0,0,0.12)'" onmouseout="this.style.transform='translateY(0)'; this.style.boxShadow='0 2px 8px rgba(0,0,0,0.08)'">
            <!-- Course Image with Badge -->
            <div style="position: relative; width: 100%; height: 160px; overflow: hidden; background: #f3f4f6;">
                <img src="{{ course.image }}" alt="{{ course.title }}" style="width: 100%; height: 100%; object-fit: cover;">
                <div style="position: absolute; top: 12px; right: 12px; background: #2563eb; color: white; padding: 6px 12px; border-radius: 6px; font-size: 12px; font-weight: 700;">
                    📅 {{ course.badge }}
                </div>
            </div>

            <!-- Course Content -->
            <div style="padding: 20px;">
                <!-- Lessons & Rating -->
                <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; font-size: 12px; color: #718096;">
                    <span>📚 {{ course.lessons }} Lessons</span>
                    <span>⭐ {{ course.rating }} (45)</span>
                </div>

                <!-- Course Title -->
                <h3 style="margin: 0 0 12px 0; font-size: 16px; font-weight: 700; color: #1a202c; line-height: 1.4;">{{ course.title }}</h3>

                <!-- Difficulty Badge -->
                <div style="display: flex; gap: 8px; margin-bottom: 12px;">
                    <span style="display: inline-block; padding: 4px 10px; border-radius: 4px; font-size: 12px; font-weight: 600; 
                    {% if course.difficulty == 'Beginner' %}
                    background: rgba(34, 197, 94, 0.1); color: #15803d;
                    {% elif course.difficulty == 'Advanced' %}
                    background: rgba(234, 88, 12, 0.1); color: #b45309;
                    {% else %}
                    background: rgba(59, 130, 246, 0.1); color: #1e40af;
                    {% endif %}
                    ">{{ course.difficulty }}</span>
                </div>

                <!-- Instructor Info -->
                <div style="display: flex; align-items: center; gap: 8px; margin-bottom: 15px; padding-bottom: 15px; border-bottom: 1px solid #e2e8f0;">
                    <div style="font-size: 24px;">{{ course.instructor.avatar }}</div>
                    <div style="font-size: 12px;">
                        <div style="font-weight: 600; color: #1a202c;">{{ course.instructor.name }}</div>
                        <div style="color: #718096;">Instructor</div>
                    </div>
                </div>

                <!-- Price & Button -->
                <div style="display: flex; justify-content: space-between; align-items: center;">
                    <div style="font-size: 20px; font-weight: 700; color: #2563eb;">{{ course.price }}</div>
                    <button onclick="alert('Enrolling in {{ course.title }}...'); return false;" style="padding: 8px 16px; background: #2563eb; color: white; border: none; border-radius: 6px; font-size: 12px; font-weight: 600; cursor: pointer; transition: background 0.2s ease;" onmouseover="this.style.background='#1d4ed8'" onmouseout="this.style.background='#2563eb'">
                        Enroll Now
                    </button>
                </div>
            </div>
        </div>
        {% endfor %}
    </div>

    <!-- Pagination -->
    <div style="display: flex; justify-content: center; align-items: center; gap: 8px; margin-top: 40px;">
        <button style="padding: 8px 12px; border: 1px solid #e2e8f0; background: white; border-radius: 6px; cursor: pointer; font-size: 12px;">◀ Previous</button>
        <button style="padding: 8px 12px; background: #2563eb; color: white; border: none; border-radius: 6px; cursor: pointer; font-size: 12px; font-weight: 600;">1</button>
        <button style="padding: 8px 12px; border: 1px solid #e2e8f0; background: white; border-radius: 6px; cursor: pointer; font-size: 12px;">2</button>
        <button style="padding: 8px 12px; border: 1px solid #e2e8f0; background: white; border-radius: 6px; cursor: pointer; font-size: 12px;">3</button>
        <span style="color: #718096; font-size: 12px;">...</span>
        <button style="padding: 8px 12px; border: 1px solid #e2e8f0; background: white; border-radius: 6px; cursor: pointer; font-size: 12px;">Next ▶</button>
    </div>
</div>
"""

PAGE_ASSIGNMENTS = """
<div class="card">
    <h3>Pending Logbooks & Tasks</h3>
    <p style="color:#718096; font-size:14px; margin-top:0;">Complete sea hours and logging configurations directly below.</p>
    <table>
        <tr><th>Course</th><th>Task Title</th><th>Due Date</th><th>Feedback / Review Notes</th><th>Status</th><th>Action</th></tr>
        {% for task in student.assignments %}
        <tr>
            <td><strong>{{ task.course }}</strong></td>
            <td>{{ task.title }}</td>
            <td>{{ task.due }}</td>
            <td><em style="color:#718096;">{{ task.feedback or 'No instructor feedback yet.' }}</em></td>
            <td>
                {% if task.status == 'Pending' %}
                <span style="background: rgba(231, 76, 60, 0.1); color: #c0392b; padding: 4px 10px; border-radius: 12px; font-size: 12px; font-weight: 600;">{{ task.status }}</span>
                {% elif task.status == 'Submitted' %}
                <span style="background: rgba(243, 156, 18, 0.1); color: #d35400; padding: 4px 10px; border-radius: 12px; font-size: 12px; font-weight: 600;">{{ task.status }}</span>
                {% else %}
                <span style="background: rgba(39, 174, 96, 0.1); color: #27ae60; padding: 4px 10px; border-radius: 12px; font-size: 12px; font-weight: 600;">{{ task.status }}</span>
                {% endif %}
            </td>
            <td>
                {% if task.status == 'Pending' %}
                <form action="/submit_assignment/{{ task.id }}" method="POST" style="margin:0;"><button class="btn" type="submit">Submit Logbook</button></form>
                {% else %}
                <button class="btn" style="background:#bdc3c7; cursor:not-allowed;" disabled>Review Lock</button>
                {% endif %}
            </td>
        </tr>
        {% endfor %}
    </table>
</div>
"""

PAGE_TRANSCRIPTS = """
<div class="card">
    <h3>Qualifications Ledger & Transcripts</h3>
    <p style="color:#718096; font-size:14px; margin-top:0;">View verified transcripts, final grades, and official accreditation parameters.</p>
    <table>
        <tr><th>Module Code</th><th>Name</th><th>Term</th><th>Credits</th><th>Final Grade</th></tr>
        {% for course in student.transcripts %}
        <tr>
            <td><strong style="color: #1A365D;">{{ course.id }}</strong></td>
            <td>{{ course.name }}</td>
            <td>{{ course.term }}</td>
            <td>{{ course.credits }}</td>
            <td><strong style="font-size: 15px;">{{ course.grade }}</strong></td>
        </tr>
        {% endfor %}
    </table>
</div>
"""

PAGE_REGISTRATION = """
<style>
    .registration-shell { display: grid; grid-template-columns: 1.35fr 0.95fr; gap: 24px; align-items: start; }
    .registration-card { background: white; border-radius: 20px; padding: 24px; box-shadow: 0 12px 32px rgba(11,29,58,0.06); border: 1px solid rgba(15,23,42,0.06); }
    .registration-card h3 { margin-top: 0; color: #0B1D3A; border-bottom: 1px solid rgba(15,23,42,0.06); padding-bottom: 12px; }
    .summary-row { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; margin-bottom: 18px; }
    .summary-pill { background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 14px; padding: 14px; }
    .summary-pill strong { display: block; font-size: 18px; color: #0B1D3A; }
    .course-card { border: 1px solid #e2e8f0; border-radius: 16px; padding: 16px; margin-bottom: 14px; background: linear-gradient(180deg, #ffffff 0%, #fbfdff 100%); }
    .course-card-head { display: flex; justify-content: space-between; gap: 12px; align-items: start; margin-bottom: 8px; }
    .course-badge { display: inline-flex; align-items: center; gap: 6px; padding: 6px 10px; border-radius: 999px; font-size: 12px; font-weight: 700; }
    .badge-open { background: rgba(39,174,96,0.12); color: #1d7a45; }
    .badge-filling { background: rgba(243,156,18,0.16); color: #b56d00; }
    .badge-waitlist { background: rgba(52,152,219,0.16); color: #176ca2; }
    .course-meta { display: flex; flex-wrap: wrap; gap: 10px; color: #64748b; font-size: 13px; margin: 8px 0 10px; }
    .mini-calendar { display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); gap: 8px; }
    .mini-day { border: 1px solid #e2e8f0; border-radius: 12px; padding: 8px; min-height: 90px; background: #f8fafc; }
    .mini-day strong { display: block; font-size: 12px; color: #0B1D3A; margin-bottom: 8px; }
    .mini-block { background: #1A365D; color: white; border-radius: 10px; padding: 6px; font-size: 11px; margin-bottom: 6px; }
    .cart-item { display: flex; justify-content: space-between; align-items: center; padding: 10px 0; border-bottom: 1px solid #f1f5f9; }
    @media (max-width: 960px) { .registration-shell { grid-template-columns: 1fr; } }
</style>
<div class="registration-shell">
    <div class="registration-card">
        <h3>Smart Course Cart Builder</h3>
        <p style="color:#718096; font-size:14px; margin-top:0;">Build a conflict-free registration plan in advance. The system validates prerequisites, seat availability, and calendar overlaps before checkout.</p>
        <div class="summary-row">
            <div class="summary-pill"><strong>{{ registration_context.total_credits }}</strong><span>Credits in cart</span></div>
            <div class="summary-pill"><strong>N$ {{ "{:,.0f}".format(registration_context.estimated_cost) }}</strong><span>Estimated tuition</span></div>
            <div class="summary-pill"><strong>{{ registration_context.cart|length }}</strong><span>Pending sections</span></div>
        </div>
        <form action="/checkout_cart" method="POST" style="margin-bottom: 16px;">
            <button class="btn" type="submit" style="background:#27ae60;">Checkout Cart</button>
        </form>
        {% for crs in registration_context.catalog %}
        <div class="course-card">
            <div class="course-card-head">
                <div>
                    <div style="font-size: 12px; color:#64748b; text-transform: uppercase; letter-spacing: 0.08em;">{{ crs.id }}</div>
                    <h4 style="margin: 4px 0 6px; color:#0B1D3A;">{{ crs.name }}</h4>
                </div>
                <span class="course-badge {% if crs.status_label == 'Open' %}badge-open{% elif crs.status_label == 'Filling Fast' %}badge-filling{% else %}badge-waitlist{% endif %}">{{ crs.status_label }}</span>
            </div>
            <p style="margin: 0 0 8px; color:#475569; line-height: 1.6;">{{ crs.description }}</p>
            <div class="course-meta">
                <span>Credits: {{ crs.credits }}</span>
                <span>Prereq: {{ crs.prereq }}</span>
                <span>{{ crs.seat_summary }}</span>
                <span>{{ crs.days }} · {{ crs.time }}</span>
            </div>
            <div style="display:flex; gap:10px; flex-wrap:wrap; margin-bottom:10px;">
                {% if crs.can_add %}
                <form action="/book_course/{{ crs.id }}" method="POST" style="margin:0;">
                    <input type="hidden" name="action" value="add">
                    <button class="btn" type="submit" style="background:#27ae60;">Add to Cart</button>
                </form>
                {% else %}
                <button class="btn" style="background:#bdc3c7; cursor:not-allowed;" disabled>{{ crs.add_reason }}</button>
                {% endif %}
                <span style="color:#64748b; font-size:13px; align-self:center;">{{ crs.location }} · Exam {{ crs.exam }}</span>
            </div>
            {% if crs.alternatives %}
            <div style="font-size:12px; color:#64748b;">Alternatives: {{ crs.alternatives|join(', ') }}</div>
            {% endif %}
        </div>
        {% endfor %}
    </div>
    <div class="registration-card">
        <h3>Weekly Calendar Preview</h3>
        <div class="mini-calendar">
            {% set day_names = ['Mon','Tue','Wed','Thu','Fri','Sat','Sun'] %}
            {% for day in day_names %}
            <div class="mini-day">
                <strong>{{ day }}</strong>
                {% for item in student.schedule %}
                    {% if item.day == day %}
                    <div class="mini-block">{{ item.class }}<br>{{ item.time }}</div>
                    {% endif %}
                {% endfor %}
                {% for item in registration_context.cart %}
                    {% if item.days == day or item.days.split('/')|select('string')|map('trim')|list|length > 0 and day in item.days.split('/') %}
                    <div class="mini-block" style="background:#f59e0b;">{{ item.name }}<br>{{ item.time }}</div>
                    {% endif %}
                {% endfor %}
            </div>
            {% endfor %}
        </div>
        <div style="margin-top: 18px;">
            <h4 style="margin: 0 0 10px; color:#0B1D3A;">Pending Cart</h4>
            {% for item in registration_context.cart %}
            <div class="cart-item">
                <div>
                    <strong>{{ item.name }}</strong><br>
                    <span style="color:#64748b; font-size:13px;">{{ item.days }} · {{ item.time }}</span>
                </div>
                <form action="/remove_from_cart/{{ item.id }}" method="POST" style="margin:0;">
                    <button class="btn" type="submit" style="background:#ef4444;">Remove</button>
                </form>
            </div>
            {% else %}
            <p style="color:#64748b; font-size:14px;">Your cart is empty. Add sections to curate your schedule.</p>
            {% endfor %}
        </div>
    </div>
</div>
"""

PAGE_COLLABORATION = """
<div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 24px;">
    <div class="card">
        <h3>Support & Ship Mailbox</h3>
        <div style="max-height: 250px; overflow-y: auto; margin-bottom: 20px;">
            {% for msg in student.messages %}
            <div style="padding: 12px; border-radius: 12px; margin-bottom: 10px; background: {% if not msg.read %}rgba(0, 91, 150, 0.05){% else %}rgba(0,0,0,0.02){% endif %}; border: 1px solid rgba(0,0,0,0.05);">
                <div style="display: flex; justify-content: space-between;"><strong style="font-size: 13px;">{{ msg.from }}</strong><span style="font-size:11px; color:#aaa;">{{ msg.date }}</span></div>
                <p style="margin:5px 0 0 0; font-size: 12px; color:#555;">{{ msg.subject }}</p>
            </div>
            {% endfor %}
        </div>
        <form action="/send_message" method="POST">
            <input type="text" name="subject" placeholder="Inquiry/Ticket Subject Header..." required style="width:100%; padding:10px; margin-bottom:10px; border-radius:8px; border:1px solid #ccc; box-sizing:border-box;">
            <button class="btn" type="submit" style="width:100%;">Dispatch Administrative Request</button>
        </form>
    </div>
    <div class="card">
        <h3>Mess Hall Forums</h3>
        <div style="max-height: 250px; overflow-y: auto; margin-bottom: 20px;">
            {% for post in forum_posts %}
            <div style="background: rgba(0,0,0,0.02); padding: 12px; border-radius: 12px; margin-bottom: 10px; border: 1px solid rgba(0,0,0,0.05);">
                <strong style="color: #1A365D; font-size:13px;">{{ post.author }}:</strong>
                <p style="margin:5px 0 0 0; font-size:12px; color:#555;">{{ post.text }}</p>
            </div>
            {% endfor %}
        </div>
        <form action="/post_forum" method="POST" style="display:flex; gap:10px;">
            <input type="text" name="forum_text" placeholder="Post a message to all cadets..." required style="flex-grow:1; padding:10px; border-radius:8px; border:1px solid #ccc;">
            <button class="btn" type="submit">Post</button>
        </form>
    </div>
</div>
"""

PAGE_FINANCIALS = """
<div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 24px;">
    <div class="card" style="text-align: center;">
        <h3>Outstanding Account Balance</h3>
        <h1 style="color: #0B1D3A; font-size: 40px; margin: 10px 0;">N$ {{ "{:,.2f}".format(student.financials.balance) }}</h1>
        <p style="color:#718096; font-size:13px;">Next Payment Due Date: <strong>{{ student.financials.due_date }}</strong></p>
        <div style="text-align: left; background: rgba(0,0,0,0.02); padding: 15px; border-radius:12px; margin-top:20px;">
            <p style="font-weight:600; margin:0 0 10px 0; font-size:13px;">Process Secure Credit Payment</p>
            <form action="/process_payment" method="POST" style="display:flex; flex-direction:column; gap:10px;">
                <input type="number" name="payment_amount" min="1" max="{{ student.financials.balance }}" placeholder="Amount (N$)" required style="padding:10px; border-radius:8px; border:1px solid #ccc;">
                <button class="btn" type="submit">Complete Payment Transaction</button>
            </form>
        </div>
    </div>
    <div class="card">
        <h3>Tuition Ledger History</h3>
        <table>
            <tr><th>Date</th><th>Description</th><th>Amount</th><th>Status</th></tr>
            {% for item in student.financials.history %}
            <tr>
                <td>{{ item.date }}</td>
                <td>{{ item.desc }}</td>
                <td><strong>{{ item.amount }}</strong></td>
                <td><span style="background: rgba(39,174,96,0.1); color:#27ae60; padding:4px 8px; border-radius:10px; font-size:11px;">{{ item.status }}</span></td>
            </tr>
            {% endfor %}
        </table>
    </div>
</div>
"""

PAGE_PROFILE = """
<div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 24px;">
    <div class="card">
        <h3>Contact Parameters</h3>
        <form action="/profile/update" method="POST">
            <p><strong>Department:</strong> {{ student.program }}</p>
            <div style="margin-bottom:15px;">
                <label style="display:block; margin-bottom:5px; font-weight:600;">Contact Phone</label>
                <input type="text" name="phone" value="{{ student.phone }}" required style="width:100%; padding:10px; border-radius:8px; border:1px solid #ccc; box-sizing:border-box;">
            </div>
            <div style="margin-bottom:15px;">
                <label style="display:block; margin-bottom:5px; font-weight:600;">Physical Address</label>
                <input type="text" name="address" value="{{ student.address }}" required style="width:100%; padding:10px; border-radius:8px; border:1px solid #ccc; box-sizing:border-box;">
            </div>
            <button class="btn" type="submit">Update Information</button>
        </form>
    </div>
    <div class="card">
        <h3>Accreditations & Health Clearances</h3>
        <p><strong>Medical Safety Clearance Badge:</strong> 
            {% if student.medical_clearance == 'Approved' %}
            <span style="background: rgba(39, 174, 96, 0.1); color: #27ae60; padding: 4px 10px; border-radius: 12px; font-size: 12px; font-weight: 600;">{{ student.medical_clearance }}</span>
            {% else %}
            <span style="background: rgba(243, 156, 18, 0.1); color: #e67e22; padding: 4px 10px; border-radius: 12px; font-size: 12px; font-weight: 600;">{{ student.medical_clearance }}</span>
            {% endif %}
        </p>
    </div>
</div>
"""

# ==========================================
# AUTHENTICATED ADMINISTRATIVE LAYOUT
# ==========================================
ADMIN_LAYOUT = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Admin Control | {{ page_title }}</title>
    <style>
        @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap');
        body { margin: 0; font-family: 'Inter', sans-serif; background: #f8fafc; color: #0f172a; display: flex; flex-direction: column; min-height: 100vh; }
        .sidebar { width: 100%; background-color: #0b0f19; display: flex; flex-direction: column; padding: 10px 0; max-height: 100vh; overflow: hidden; }
        .sidebar-header { padding: 0 25px 12px 25px; }
        .sidebar-links { display: flex; flex-direction: column; gap: 4px; padding: 0 10px 16px; overflow-y: auto; overflow-x: hidden; flex: 1 1 auto; scrollbar-width: thin; scrollbar-color: #334155 transparent; }
        .sidebar-links::-webkit-scrollbar { width: 6px; }
        .sidebar-links::-webkit-scrollbar-thumb { background: #334155; border-radius: 999px; }
        .sidebar a { color: #94a3b8; padding: 12px 15px; text-decoration: none; font-weight: 500; font-size: 13px; border-radius: 8px; margin: 2px 0; display: flex; align-items: center; gap: 8px; flex-shrink: 0; }
        .sidebar a:hover, .sidebar a.active { background-color: #1e293b; color: #3b82f6; }
        .main-content { padding: 20px; width: 100%; box-sizing: border-box; flex-grow: 1; background: #ffffff; color: #0f172a; }
        .top-nav { display: flex; justify-content: space-between; align-items: center; margin-bottom: 30px; border-bottom: 1px solid #e2e8f0; padding-bottom: 15px; gap: 12px; }
        .top-nav h1 { margin: 0; font-size: 24px; color: #0f172a; }
        .home-link { display: inline-flex; align-items: center; justify-content: center; padding: 10px 18px; border-radius: 999px; background: #2563eb; color: white; text-decoration: none; font-weight: 600; font-size: 13px; }
        .home-link:hover { background: #1d4ed8; }
        .flash-msg { background: #10b981; color: white; padding: 15px; border-radius: 8px; margin-bottom: 20px; border: 2px solid #e2e8f0; }
        .card { background: #ffffff; padding: 25px; border-radius: 16px; border: 2px solid #e2e8f0; margin-bottom: 25px; width: 100%; box-sizing: border-box; }
        .card h3 { margin-top: 0; color: #1e293b; font-size: 16px; border-bottom: 2px solid #e2e8f0; padding-bottom: 10px; }
        /* 2px border around text areas: paragraphs, lists, and section blocks */
        .main-content p,
        .main-content ul,
        .main-content ol,
        .card p,
        .card ul,
        .card ol,
        .card .card-body {
            border: 2px solid #e2e8f0;
            padding: 12px;
            border-radius: 8px;
            background: #ffffff;
            color: #0f172a;
            margin-bottom: 12px;
            width: 100%;
            box-sizing: border-box;
            display: block;
        }
        .dashboard-stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 20px; margin-bottom: 30px; }
        .dashboard-stats > div { min-width: 0; }
        table { width: 100%; border-collapse: collapse; }
        th, td { padding: 12px 15px; text-align: left; font-size: 13px; border-bottom: 1px solid #e2e8f0; }
        th { color: #0f172a; background-color: #ffffff; }
        td { color: #0f172a; background-color: #ffffff; }
        /* Ensure tables inside cards also use white surfaces */
        .card table { display: block; width: 100%; overflow-x: auto; -webkit-overflow-scrolling: touch; background: #ffffff; border-radius: 8px; border: 2px solid #e2e8f0; }
        .card table th, .card table td { white-space: nowrap; background: #ffffff; color: #0f172a; }
        .card form { display: flex; flex-direction: column; gap: 12px; width: 100%; }
        .card form input,
        .card form textarea,
        .card form select,
        .card form button { width: 100%; max-width: none; box-sizing: border-box; }
        .btn { background: #3b82f6; color: white; padding: 8px 16px; border: none; border-radius: 8px; cursor: pointer; font-size: 12px; font-weight: 500; text-decoration: none; display: inline-block; }
        .btn:hover { background: #2563eb; }
        .btn-danger { background: #ef4444; }
        .btn-danger:hover { background: #dc2626; }
        /* Form controls: ensure 2px visible border and clear background */
        .form-control { width: 100%; padding: 10px; border: 2px solid #e2e8f0; background: #ffffff; color: #0f172a; border-radius: 8px; box-sizing: border-box; margin-bottom: 0; }
        /* Also apply to raw input/textarea/select elements inside admin content */
        .main-content input[type="text"],
        .main-content input[type="number"],
        .main-content input[type="email"],
        .main-content input[type="url"],
        .main-content textarea,
        .main-content select,
        .card input[type="text"],
        .card input[type="number"],
        .card input[type="email"],
        .card input[type="url"],
        .card textarea,
        .card select {
            border: 2px solid #e2e8f0;
            background: #ffffff;
            color: #0f172a;
            padding: 10px;
            border-radius: 8px;
            box-sizing: border-box;
            display: block;
            width: 100%;
            max-width: none;
            margin-bottom: 12px;
        }
        .card textarea {
            min-height: 140px;
        }
        .academics-actions-cell { text-align: right; white-space: nowrap; }
        .academics-actions-cell form { display: flex; justify-content: flex-end; gap: 8px; margin: 0; }
        .home-section-list, .home-stat-list { display: flex; flex-direction: column; gap: 12px; width: 100%; }
        .home-section-card, .home-stat-card { border: 2px solid #334155; border-radius: 14px; padding: 16px; background: #ffffff; box-sizing: border-box; }
        .home-section-card h5 { margin: 0 0 6px; color: #0f172a; }
        .home-section-card p { margin: 0 0 10px; color: #475569; font-size: 13px; }
        .mobile-menu-button { display: none; border: 1px solid #334155; background: #111827; color: #e2e8f0; border-radius: 12px; width: 44px; height: 44px; cursor: pointer; font-size: 20px; align-items: center; justify-content: center; }
        .mobile-sidebar-backdrop { display: none; position: fixed; inset: 0; background: rgba(0,0,0,0.45); z-index: 25; opacity: 0; transition: opacity 0.25s ease; pointer-events: none; }
        .sidebar.open + .mobile-sidebar-backdrop, .mobile-sidebar-backdrop.visible { display: block; opacity: 1; pointer-events: auto; }
        @media (min-width: 900px) {
            body { flex-direction: row; }
            .sidebar { width: 240px; height: 100vh; position: fixed; flex-direction: column; justify-content: flex-start; padding: 30px 0 20px; align-items: stretch; overflow: hidden; }
            .sidebar-links { padding: 0 10px 20px; }
            .sidebar a { margin: 4px 15px; }
            .main-content {
                margin-left: 240px;
                padding: 40px;
                width: calc(100% - 240px);
                box-sizing: border-box;
            }
        }
        @media (max-width: 768px) {
            .main-content { padding: 16px; }
            .top-nav { flex-direction: column; align-items: flex-start; }
            .mobile-menu-button { display: inline-flex; }
            .top-nav h1 { font-size: 20px; }
            .card { padding: 16px; }
            .dashboard-stats { grid-template-columns: 1fr; }
            .sidebar { position: fixed; left: 0; top: 0; bottom: 0; width: 260px; max-height: 100vh; overflow-y: auto; transform: translateX(-100%); transition: transform 0.25s ease; z-index: 30; }
            .sidebar.open { transform: translateX(0); }
            .sidebar-links { max-height: calc(100vh - 120px); overflow-y: auto; }
            .main-content { padding-top: 18px; position: relative; z-index: 10; }
            .sidebar a { justify-content: flex-start; }
            .card table th, .card table td { padding: 10px 8px; font-size: 12px; }
        }
    </style>
</head>
<body>
    <div class="sidebar">
        <div class="sidebar-header"><h2 style="color: white; font-size:16px; margin:0;">🛠️ Admin Console</h2></div>
        <div class="sidebar-links">
            <a href="/admin/dashboard" class="{% if active_page == 'admin_dashboard' %}active{% endif %}">🏠 Overview</a>
            <a href="/admin/home" class="{% if active_page == 'admin_home' %}active{% endif %}">🏡 Manage Home</a>
            <a href="/admin/gallery" class="{% if active_page == 'admin_gallery' %}active{% endif %}">🖼️ Manage Gallery</a>
            <a href="/admin/news" class="{% if active_page == 'admin_news' %}active{% endif %}">📰 Manage News</a>
            <a href="/admin/events" class="{% if active_page == 'admin_events' %}active{% endif %}">📅 Manage Events</a>
            <a href="/admin/about" class="{% if active_page == 'admin_about' %}active{% endif %}">⚓ Manage About</a>
            <a href="/admin/admission" class="{% if active_page == 'admin_admission' %}active{% endif %}">📥 Manage Admission</a>
            <a href="/admin/academics" class="{% if active_page == 'admin_academics' %}active{% endif %}">🎓 Manage Academics</a>
            <a href="/admin/examination" class="{% if active_page == 'admin_examination' %}active{% endif %}">🧾 Manage Examination</a>
            <a href="/admin/campus" class="{% if active_page == 'admin_campus' %}active{% endif %}">🏢 Manage Campus</a>
            <a href="/admin/contact" class="{% if active_page == 'admin_contact' %}active{% endif %}">📞 Manage Contact</a>
            <a href="/admin/courses" class="{% if active_page == 'admin_courses' %}active{% endif %}">📚 Manage Courses</a>
            <a href="/admin/curricula" class="{% if active_page == 'admin_curricula' %}active{% endif %}">🎓 Curricula & Materials</a>
            <a href="/admin/logbooks" class="{% if active_page == 'admin_logbooks' %}active{% endif %}">📝 Practical Tasks</a>
            <a href="/admin/financials" class="{% if active_page == 'admin_financials' %}active{% endif %}">💳 Tuition & Billing</a>
            <a href="/admin/registrar" class="{% if active_page == 'admin_registrar' %}active{% endif %}">👥 Student Registry</a>
            <a href="/admin/register-student" class="{% if active_page == 'admin_register_student' %}active{% endif %}">👤 Register Student</a>
            <a href="/admin/comms" class="{% if active_page == 'admin_comms' %}active{% endif %}">💬 Notice & Comms</a>
            <a href="/logout" style="color:#ff6b6b; margin-top:12px;">🚪 Logout</a>
        </div>
    </div>
    <div class="mobile-sidebar-backdrop" onclick="toggleAdminSidebar(false)"></div>
    <div class="main-content">
        <div class="top-nav">
            <button type="button" class="mobile-menu-button" onclick="toggleAdminSidebar(true)">☰</button>
            <h1>{{ page_title }}</h1>
            <div style="display:flex; gap:12px; align-items:center; flex-wrap:wrap;">
                <a href="/" class="home-link">Back to Home</a>
                <div style="font-weight: 600;">System Administrator</div>
            </div>
        </div>
        {% with messages = get_flashed_messages() %}
          {% if messages %}{% for message in messages %}<div class="flash-msg">✔️ {{ message }}</div>{% endfor %}{% endif %}
        {% endwith %}
        <!-- CONTENT_PLACEHOLDER -->
    </div>
    <script>
        function toggleAdminSidebar(open) {
            var sidebar = document.querySelector('.sidebar');
            var backdrop = document.querySelector('.mobile-sidebar-backdrop');
            var shouldOpen = open === true || (open === undefined && !sidebar.classList.contains('open'));
            sidebar.classList.toggle('open', shouldOpen);
            backdrop.classList.toggle('visible', shouldOpen);
        }

        function normalizeAdminPath(pathname) {
            if (!pathname) return '';
            var match = pathname.match(/^\\/admin\\/[^/]+/);
            return match ? match[0] : pathname;
        }

        function setActiveAdminLink(linkHref) {
            document.querySelectorAll('.sidebar a').forEach(function(link) {
                var isActive = link.getAttribute('href') === linkHref;
                link.classList.toggle('active', isActive);
            });
        }

        document.addEventListener('DOMContentLoaded', function() {
            var storedHref = window.localStorage.getItem('admin_last_menu');
            var currentHref = normalizeAdminPath(window.location.pathname);
            var targetHref = (storedHref && storedHref.startsWith('/admin')) ? normalizeAdminPath(storedHref) : currentHref;
            var targetLink = document.querySelector('.sidebar a[href="' + targetHref + '"]');

            if (!targetLink) {
                targetLink = document.querySelector('.sidebar a[href="' + currentHref + '"]');
            }

            if (targetLink) {
                setActiveAdminLink(targetLink.getAttribute('href'));
                setTimeout(function() {
                    targetLink.scrollIntoView({ block: 'center', inline: 'nearest' });
                }, 0);
            }

            document.querySelectorAll('.sidebar a').forEach(function(link) {
                link.addEventListener('click', function() {
                    var href = link.getAttribute('href');
                    if (href && href.startsWith('/admin')) {
                        window.localStorage.setItem('admin_last_menu', normalizeAdminPath(href));
                        setActiveAdminLink(normalizeAdminPath(href));
                    }
                });
            });
        });

        document.addEventListener('keydown', function(event) {
            if (event.key === 'Escape') {
                toggleAdminSidebar(false);
            }
        });
    </script>
</body>
</html>
"""

# ==========================================
# PUBLIC CONTROLLERS / PAGES
# ==========================================
@app.route("/")
@app.route("/home")
def home():
    content = """
    <style>
        .home-hero { position: relative; background: linear-gradient(135deg, rgba(26, 54, 93, 0.82), rgba(7, 77, 150, 0.78)), url('{HOME_PAGE['hero_image']}') center/cover no-repeat; background-size: cover; color: white; padding: 56px; border-radius: 28px; box-shadow: 0 30px 80px rgba(0,0,0,0.24); margin-bottom: 40px; display: grid; grid-template-columns: minmax(280px, 1.2fr) minmax(280px, 0.8fr); gap: 32px; align-items: center; min-height: 520px; overflow: hidden; }
        .home-hero::after { content: ''; position: absolute; inset: 0; background: linear-gradient(180deg, rgba(4,30,78,0.4) 0%, rgba(4,30,78,0.65) 100%); pointer-events:none; z-index: 0; }
        .home-hero > * { position: relative; z-index: 1; }
        .hero-content { max-width: 560px; }
        .hero-eyebrow { display: inline-flex; align-items: center; justify-content: center; padding: 10px 16px; border-radius: 999px; background: rgba(255,255,255,0.14); color: #e2e8f0; letter-spacing: 0.16em; text-transform: uppercase; font-size: 12px; font-weight: 700; margin-bottom: 24px; }
        .home-hero h2 { margin: 0 0 20px; font-size: clamp(40px, 6vw, 68px); line-height: 1.02; letter-spacing: -0.03em; }
        .home-hero p { margin: 0; max-width: 680px; font-size: 18px; line-height: 1.85; color: rgba(255,255,255,0.92); margin-bottom: 30px; }
        .home-actions { display: flex; flex-wrap: wrap; gap: 14px; margin-bottom: 30px; }
        .home-hero a { display: inline-flex; align-items: center; justify-content: center; border-radius: 999px; font-weight: 700; padding: 15px 28px; text-decoration: none; }
        .home-hero .primary { background: #f8c42c; color: #0f172a; }
        .home-hero .secondary { background: rgba(255,255,255,0.14); color: #ffffff; border: 1px solid rgba(255,255,255,0.22); }
        .hero-stats { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 18px; }
        .hero-card { background: rgba(255,255,255,0.12); border: 1px solid rgba(255,255,255,0.18); border-radius: 24px; padding: 22px; min-height: 128px; display: grid; gap: 10px; justify-content: start; }
        .hero-card strong { display: block; color: #ffffff; font-size: 26px; line-height: 1.1; }
        .hero-card span { color: rgba(255,255,255,0.86); font-size: 14px; line-height: 1.6; }
        .home-sections { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 24px; margin-bottom: 40px; }
        .home-card { background: white; border-radius: 22px; overflow: hidden; box-shadow: 0 18px 50px rgba(11,29,58,0.06); border: 1px solid rgba(15,23,42,0.15); }
        .home-card img { width: 100%; height: 240px; object-fit: cover; display: block; border-bottom: 1px solid rgba(15,23,42,0.12); }
        .home-card-body { padding: 24px; }
        .home-card-body h3 { margin: 0 0 12px; color: #0f172a; font-size: 20px; }
        .home-card-body p { margin: 0; color: #475569; line-height: 1.75; }
        .home-card-body a { display: inline-flex; margin-top: 18px; color: #0f172a; font-weight: 700; }
        .home-stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 18px; }
        .home-stat { background: #ffffff; border-radius: 18px; padding: 24px; text-align: center; border: 1px solid rgba(15,23,42,0.15); box-shadow: 0 12px 30px rgba(11,29,58,0.05); }
        .home-stat strong { display: block; font-size: 32px; color: #0f172a; margin-bottom: 8px; }
        .home-stat span { color: #64748b; font-size: 14px; }
        .calendar-wrapper { width: 100%; max-width: 1120px; margin: 0 auto; }
        .calendar-toolbar { display: flex; justify-content: space-between; align-items: center; margin-bottom: 14px; gap: 12px; }
        .calendar-nav-btn { border: none; background: #1a365d; color: #fff; padding: 8px 14px; border-radius: 999px; font-weight: 700; cursor: pointer; }
        .calendar-nav-btn:hover { background: #12304f; }
        .calendar-month-label { font-weight: 700; color: #0f172a; text-transform: capitalize; }
        .calendar-day-events { display: flex; flex-direction: column; gap: 6px; margin-top: 8px; }
        .calendar-event-preview { border: 1px solid rgba(255, 195, 18, 0.35); background: #fff8dc; color: #7c3d00; padding: 6px 8px; border-radius: 10px; font-size: 11px; font-weight: 600; text-align: left; cursor: pointer; display: flex; flex-direction: column; gap: 3px; overflow: hidden; }
        .calendar-event-preview strong { font-size: 11px; line-height: 1.3; color: #6b2e02; }
        .calendar-event-preview span { display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden; line-height: 1.35; color: #7c3d00; }
        .calendar-event-preview:hover { background: #ffe69c; }
        .calendar-event-empty { display: block; height: 8px; }
        .event-modal-backdrop { position: fixed; inset: 0; background: rgba(2, 6, 23, 0.72); display: flex; align-items: center; justify-content: center; padding: 20px; z-index: 1100; }
        .event-modal-backdrop[hidden] { display: none; }
        .event-modal { position: relative; width: min(640px, 100%); background: #ffffff; border-radius: 20px; overflow: hidden; box-shadow: 0 30px 80px rgba(0, 0, 0, 0.28); }
        .event-modal-close { position: absolute; top: 12px; right: 12px; border: none; width: 36px; height: 36px; border-radius: 50%; background: rgba(15, 23, 42, 0.7); color: #fff; font-size: 22px; cursor: pointer; }
        .event-modal-image { display: block; width: 100%; height: 240px; object-fit: cover; background: #e2e8f0; }
        .event-modal-content { padding: 24px; }
        .event-modal-category { display: inline-block; margin-bottom: 10px; color: #e11d48; font-size: 12px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.08em; }
        .event-modal-content h3 { margin: 0 0 10px; color: #0f172a; font-size: 22px; }
        .event-modal-content p { margin: 0; color: #334155; line-height: 1.7; }
        @media (max-width: 1000px) { .home-hero { grid-template-columns: 1fr; min-height: auto; } .hero-stats { grid-template-columns: 1fr; } }
        @media (max-width: 900px) { .home-hero { padding: 42px; } }
        @media (max-width: 640px) { .home-actions { flex-direction: column; } .home-card img { height: 200px; } }
        @media (max-width: 520px) { .home-hero { padding: 32px 20px; } .home-hero h2 { font-size: 34px; } }
    </style>
    """
    hero_stats_html = "".join(
        f'<div class="hero-card"><strong>{stat['value']}</strong><span>{stat['label']}</span></div>'
        for stat in HOME_PAGE['stats']
    )
    hero_bg = f", url('{HOME_PAGE['hero_image']}') center/cover no-repeat" if HOME_PAGE.get('hero_image') else ""
    events_json = calendar_events_json()
    content += f"""
    <section class="home-hero" style="background: linear-gradient(135deg, rgba(26, 54, 93, 0.85), rgba(7, 77, 150, 0.78)){hero_bg}; background-size: cover;">
        <div class="hero-content">
            <span class="hero-eyebrow">Why choose Erongo Sea Training</span>
            <h2>{HOME_PAGE['hero_title']}</h2>
            <p>{HOME_PAGE['hero_subtitle']}</p>
            <div class="home-actions">
                <a class="primary" href="{HOME_PAGE['hero_cta_url']}">{HOME_PAGE['hero_cta_text']}</a>
                <a class="secondary" href="{HOME_PAGE['hero_cta_url']}">{HOME_PAGE['hero_secondary_text']}</a>
            </div>
        </div>
        <div class="hero-stats">
            {hero_stats_html}
        </div>
    </section>
    <div class="calendar-card">
        <div class="calendar-wrapper">
            <div class="calendar-toolbar">
                <button type="button" class="calendar-nav-btn" data-action="prev">← Prev</button>
                <div class="calendar-month-label" id="calendar-month-label"></div>
                <button type="button" class="calendar-nav-btn" data-action="next">Next →</button>
            </div>
            <div class="simple-calendar" id="calendar"></div>
            <div class="event-modal-backdrop" id="calendar-modal" hidden>
                <div class="event-modal" role="dialog" aria-modal="true">
                    <button class="event-modal-close" type="button" data-close-modal="true">×</button>
                    <img class="event-modal-image" id="calendar-modal-image" src="" alt="">
                    <div class="event-modal-content">
                        <div class="event-modal-category" id="calendar-modal-category"></div>
                        <h3 id="calendar-modal-title"></h3>
                        <p id="calendar-modal-description"></p>
                    </div>
                </div>
            </div>
        </div>
    </div>
    <script>
    document.addEventListener('DOMContentLoaded', function() {{
        var calendarEl = document.getElementById('calendar');
        var monthLabelEl = document.getElementById('calendar-month-label');
        var modalEl = document.getElementById('calendar-modal');
        var modalImageEl = document.getElementById('calendar-modal-image');
        var modalCategoryEl = document.getElementById('calendar-modal-category');
        var modalTitleEl = document.getElementById('calendar-modal-title');
        var modalDescriptionEl = document.getElementById('calendar-modal-description');
        if (!calendarEl || !monthLabelEl) return;
        var events = {events_json};
        var storageKey = 'erongo_calendar_view_date';
        var storedViewDate = window.localStorage.getItem(storageKey);
        var viewDate = storedViewDate ? new Date(storedViewDate + '-01T00:00:00') : new Date();
        if (!storedViewDate && events.length) {{
            var sortedEvents = events.slice().sort(function(a, b) {{ return new Date(a.start) - new Date(b.start); }});
            viewDate = new Date(sortedEvents[0].start + 'T00:00:00');
        }}
        viewDate = new Date(viewDate.getFullYear(), viewDate.getMonth(), 1);
        function escapeHtml(text) {{
            return String(text || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/\"/g, '&quot;').replace(/'/g, '&#39;');
        }}
        function renderCalendar() {{
            window.localStorage.setItem(storageKey, viewDate.getFullYear() + '-' + String(viewDate.getMonth() + 1).padStart(2, '0'));
            window.localStorage.setItem(storageKey, viewDate.getFullYear() + '-' + String(viewDate.getMonth() + 1).padStart(2, '0'));
            var year = viewDate.getFullYear();
            var month = viewDate.getMonth();
            var firstDay = new Date(year, month, 1);
            var lastDay = new Date(year, month + 1, 0);
            var startWeekday = firstDay.getDay();
            var daysInMonth = lastDay.getDate();
            var dayNames = ['Sun','Mon','Tue','Wed','Thu','Fri','Sat'];
            monthLabelEl.textContent = viewDate.toLocaleString('en', {{ month: 'long', year: 'numeric' }});
            var html = '<div class="calendar-header">' + dayNames.map(function(day) {{ return '<div class="calendar-day-name">' + day + '</div>'; }}).join('') + '</div>';
            for (var i = 0; i < startWeekday; i++) {{ html += '<div class="calendar-cell calendar-cell-empty"></div>'; }}
            for (var day = 1; day <= daysInMonth; day++) {{
                var date = new Date(year, month, day);
                var monthPart = String(date.getMonth() + 1).padStart(2, '0');
                var dayPart = String(date.getDate()).padStart(2, '0');
                var dateKey = date.getFullYear() + '-' + monthPart + '-' + dayPart;
                var eventsForDay = events.filter(function(ev) {{ return ev.start === dateKey; }});
                var previews = eventsForDay.map(function(ev) {{
                    var previewText = String(ev.description || ev.excerpt || '').replace(/\s+/g, ' ').trim();
                    if (previewText.length > 120) {{ previewText = previewText.slice(0, 117) + '...'; }}
                    return '<button class="calendar-event-preview" type="button" data-event-id="' + ev.id + '"><strong>' + escapeHtml(ev.title) + '</strong><span>' + escapeHtml(previewText) + '</span></button>';
                }}).join('');
                var isToday = date.toDateString() === new Date().toDateString();
                html += '<div class="calendar-cell' + (isToday ? ' calendar-cell-today' : '') + '">' +
                    '<div class="calendar-date-row"><div class="calendar-date">' + day + '</div></div>' +
                    '<div class="calendar-day-events">' + (previews || '<span class="calendar-event-empty"></span>') + '</div>' +
                    '</div>';
            }}
            calendarEl.innerHTML = html;
            calendarEl.querySelectorAll('.calendar-event-preview').forEach(function(button) {{
                button.addEventListener('click', function() {{
                    var eventId = Number(button.getAttribute('data-event-id'));
                    var selectedEvent = events.find(function(ev) {{ return Number(ev.id) === eventId; }});
                    if (!selectedEvent) return;
                    modalTitleEl.textContent = selectedEvent.title || '';
                    modalCategoryEl.textContent = selectedEvent.category || '';
                    modalDescriptionEl.textContent = selectedEvent.description || selectedEvent.excerpt || '';
                    modalImageEl.src = selectedEvent.image || '';
                    modalImageEl.alt = selectedEvent.title || '';
                    modalEl.hidden = false;
                }});
            }});
        }}
        document.querySelectorAll('.calendar-nav-btn').forEach(function(button) {{
            button.addEventListener('click', function() {{
                var action = button.getAttribute('data-action');
                viewDate = new Date(viewDate.getFullYear(), viewDate.getMonth() + (action === 'next' ? 1 : -1), 1);
                renderCalendar();
            }});
        }});
        modalEl.addEventListener('click', function(event) {{
            if (event.target === modalEl || event.target.hasAttribute('data-close-modal')) {{
                modalEl.hidden = true;
            }}
        }});
        renderCalendar();
    }});
    </script>
    """
    content += """
    <section class="home-sections">
    """
    for section in HOME_PAGE["sections"]:
        content += f"""
        <article class=\"home-card\">
            <img src=\"{section['image']}\" alt=\"{section['title']}\">
            <div class=\"home-card-body\">
                <h3>{section['title']}</h3>
                <p>{section['content']}</p>
                <a href=\"{section['link_url']}\">{section['link_text']}</a>
            </div>
        </article>
        """
    content += """
    </section>
    <section class="home-stats">
    """
    for stat in HOME_PAGE["stats"]:
        content += f"""
        <div class=\"home-stat\">
            <strong>{stat['value']}</strong>
            <span>{stat['label']}</span>
        </div>
        """
    content += """
    </section>
    """
    return render_public_page("Home", content, show_mini_hero=False)

@app.route("/gallery")
def gallery():
    content = """
    <style>
        .gallery-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 20px; }
        .gallery-card { overflow: hidden; border-radius: 22px; position: relative; box-shadow: 0 18px 45px rgba(11,29,58,0.08); }
        .gallery-card img { width: 100%; display: block; height: 320px; object-fit: cover; }
        .gallery-caption { position: absolute; inset: auto 0 0 0; background: linear-gradient(0deg, rgba(15,23,42,0.85), transparent 60%); color: white; padding: 18px; font-weight: 600; }
        @media (max-width: 720px) { .gallery-card img { height: 220px; } }
    </style>
    <div class="gallery-grid">
    """
    for item in GALLERY_IMAGES:
        content += f"""
        <div class=\"gallery-card\">
            <img src=\"{item['image']}\" alt=\"{item['caption']}\">
            <div class=\"gallery-caption\">{item['caption']}</div>
        </div>
        """
    content += """
    </div>
    """
    return render_public_page("Image Gallery", content)

@app.route("/events")
def events():
    # Render events from the CMS-managed EVENTS_ITEMS list
    events_json = calendar_events_json()
    content = """
    <style>
        .events-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 22px; max-width: 1100px; margin: 0 auto; }
        .event-card { background: #ffffff; border-radius: 12px; box-shadow: 0 10px 30px rgba(15,23,42,0.08); overflow: hidden; border: 1px solid rgba(15,23,42,0.04); display: flex; flex-direction: column; }
        .calendar-wrapper { width: 100%; max-width: 1120px; margin: 0 auto; }
        .calendar-toolbar { display: flex; justify-content: space-between; align-items: center; margin-bottom: 14px; gap: 12px; }
        .calendar-nav-btn { border: none; background: #1a365d; color: #fff; padding: 8px 14px; border-radius: 999px; font-weight: 700; cursor: pointer; }
        .calendar-nav-btn:hover { background: #12304f; }
        .calendar-month-label { font-weight: 700; color: #0f172a; text-transform: capitalize; }
        .calendar-day-events { display: flex; flex-direction: column; gap: 6px; margin-top: 8px; }
        .calendar-event-badge { border: none; background: #fff3cd; color: #7c3d00; padding: 4px 8px; border-radius: 999px; font-size: 11px; font-weight: 700; text-align: left; cursor: pointer; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
        .calendar-event-badge:hover { background: #ffe69c; }
        .calendar-event-empty { display: block; height: 8px; }
        .event-modal-backdrop { position: fixed; inset: 0; background: rgba(2, 6, 23, 0.72); display: flex; align-items: center; justify-content: center; padding: 20px; z-index: 1100; }
        .event-modal-backdrop[hidden] { display: none; }
        .event-modal { position: relative; width: min(640px, 100%); background: #ffffff; border-radius: 20px; overflow: hidden; box-shadow: 0 30px 80px rgba(0, 0, 0, 0.28); }
        .event-modal-close { position: absolute; top: 12px; right: 12px; border: none; width: 36px; height: 36px; border-radius: 50%; background: rgba(15, 23, 42, 0.7); color: #fff; font-size: 22px; cursor: pointer; }
        .event-modal-image { display: block; width: 100%; height: 240px; object-fit: cover; background: #e2e8f0; }
        .event-modal-content { padding: 24px; }
        .event-modal-category { display: inline-block; margin-bottom: 10px; color: #e11d48; font-size: 12px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.08em; }
        .event-modal-content h3 { margin: 0 0 10px; color: #0f172a; font-size: 22px; }
        .event-modal-content p { margin: 0; color: #334155; line-height: 1.7; }
        .event-media { width: 100%; height: 160px; overflow: hidden; display:block; }
        .event-media img { width: 100%; height: 100%; object-fit: cover; display:block; }
        .event-body { padding: 18px 18px 14px; display:flex; flex-direction:column; gap:12px; }
        .event-category { color: #e11d48; font-weight:700; font-size:13px; }
        .event-title { margin: 0; font-size:20px; color:#0f172a; font-weight:700; }
        .event-excerpt { margin: 0; color:#374151; font-size:14px; line-height:1.6; }
        .event-footer { display:flex; align-items:center; justify-content:space-between; padding: 14px 18px 20px; gap:12px; }
        .btn-primary { background:#e11d48; color:white; padding:12px 20px; border-radius:10px; border:none; box-shadow: 0 6px 18px rgba(225,29,72,0.18); font-weight:700; cursor:pointer; }
        .event-date { color:#64748b; font-size:13px; }
        .calendar-day-events { display: flex; flex-direction: column; gap: 6px; margin-top: 8px; }
        .calendar-event-preview { border: 1px solid rgba(255, 195, 18, 0.35); background: #fff8dc; color: #7c3d00; padding: 6px 8px; border-radius: 10px; font-size: 11px; font-weight: 600; text-align: left; cursor: pointer; display: flex; flex-direction: column; gap: 3px; overflow: hidden; }
        .calendar-event-preview strong { font-size: 11px; line-height: 1.3; color: #6b2e02; }
        .calendar-event-preview span { display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden; line-height: 1.35; color: #7c3d00; }
        .calendar-event-preview:hover { background: #ffe69c; }
        .calendar-event-empty { display: block; height: 8px; }
        @media (max-width:640px) {
            .event-media { height: 200px; }
            .event-body { padding: 14px; }
            .event-title { font-size:18px; }
            .event-footer { padding: 12px 14px 18px; }
            .btn-primary { width: 100%; text-align:center; }
            .event-footer { flex-direction:row; }
        }
    </style>
    <div class="calendar-card">
        <div class="calendar-wrapper">
            <div class="calendar-toolbar">
                <button type="button" class="calendar-nav-btn" data-action="prev">← Prev</button>
                <div class="calendar-month-label" id="calendar-month-label"></div>
                <button type="button" class="calendar-nav-btn" data-action="next">Next →</button>
            </div>
            <div class="simple-calendar" id="calendar"></div>
            <div class="event-modal-backdrop" id="calendar-modal" hidden>
                <div class="event-modal" role="dialog" aria-modal="true">
                    <button class="event-modal-close" type="button" data-close-modal="true">×</button>
                    <img class="event-modal-image" id="calendar-modal-image" src="" alt="">
                    <div class="event-modal-content">
                        <div class="event-modal-category" id="calendar-modal-category"></div>
                        <h3 id="calendar-modal-title"></h3>
                        <p id="calendar-modal-description"></p>
                    </div>
                </div>
            </div>
        </div>
    </div>
    <div class="events-grid">
    """
    for ev in EVENTS_ITEMS:
        content += f"""
        <div class="event-card">
            <div class="event-media"><img src="{ev['image']}" alt="{ev['title']}"></div>
            <div class="event-body">
                <div class="event-category">{ev.get('category','')}</div>
                <h3 class="event-title">{ev['title']}</h3>
                <p class="event-excerpt">{ev.get('excerpt','')}</p>
            </div>
            <div class="event-footer">
                <button class="btn-primary" onclick="window.location.href='{ev.get('link_url', '/events')}'">Read full article</button>
                <div class="event-date">{ev.get('date','')}</div>
            </div>
        </div>
        """
    content += "</div>"
    content += f"""
    <script>
    document.addEventListener('DOMContentLoaded', function() {{
        var calendarEl = document.getElementById('calendar');
        var monthLabelEl = document.getElementById('calendar-month-label');
        var modalEl = document.getElementById('calendar-modal');
        var modalImageEl = document.getElementById('calendar-modal-image');
        var modalCategoryEl = document.getElementById('calendar-modal-category');
        var modalTitleEl = document.getElementById('calendar-modal-title');
        var modalDescriptionEl = document.getElementById('calendar-modal-description');
        if (!calendarEl || !monthLabelEl) return;
        var events = {events_json};
        var storageKey = 'erongo_calendar_view_date';
        var storedViewDate = window.localStorage.getItem(storageKey);
        var viewDate = storedViewDate ? new Date(storedViewDate + '-01T00:00:00') : new Date();
        if (!storedViewDate && events.length) {{
            var sortedEvents = events.slice().sort(function(a, b) {{ return new Date(a.start) - new Date(b.start); }});
            viewDate = new Date(sortedEvents[0].start + 'T00:00:00');
        }}
        viewDate = new Date(viewDate.getFullYear(), viewDate.getMonth(), 1);
        function escapeHtml(text) {{
            return String(text || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/\"/g, '&quot;').replace(/'/g, '&#39;');
        }}
        function renderCalendar() {{
            window.localStorage.setItem(storageKey, viewDate.getFullYear() + '-' + String(viewDate.getMonth() + 1).padStart(2, '0'));
            var year = viewDate.getFullYear();
            var month = viewDate.getMonth();
            var firstDay = new Date(year, month, 1);
            var lastDay = new Date(year, month + 1, 0);
            var startWeekday = firstDay.getDay();
            var daysInMonth = lastDay.getDate();
            var dayNames = ['Sun','Mon','Tue','Wed','Thu','Fri','Sat'];
            monthLabelEl.textContent = viewDate.toLocaleString('en', {{ month: 'long', year: 'numeric' }});
            var html = '<div class="calendar-header">' + dayNames.map(function(day) {{ return '<div class="calendar-day-name">' + day + '</div>'; }}).join('') + '</div>';
            for (var i = 0; i < startWeekday; i++) {{ html += '<div class="calendar-cell calendar-cell-empty"></div>'; }}
            for (var day = 1; day <= daysInMonth; day++) {{
                var date = new Date(year, month, day);
                var monthPart = String(date.getMonth() + 1).padStart(2, '0');
                var dayPart = String(date.getDate()).padStart(2, '0');
                var dateKey = date.getFullYear() + '-' + monthPart + '-' + dayPart;
                var eventsForDay = events.filter(function(ev) {{ return ev.start === dateKey; }});
                var previews = eventsForDay.map(function(ev) {{
                    var previewText = String(ev.description || ev.excerpt || '').replace(/\s+/g, ' ').trim();
                    if (previewText.length > 120) {{ previewText = previewText.slice(0, 117) + '...'; }}
                    return '<button class="calendar-event-preview" type="button" data-event-id="' + ev.id + '"><strong>' + escapeHtml(ev.title) + '</strong><span>' + escapeHtml(previewText) + '</span></button>';
                }}).join('');
                var isToday = date.toDateString() === new Date().toDateString();
                html += '<div class="calendar-cell' + (isToday ? ' calendar-cell-today' : '') + '">' +
                    '<div class="calendar-date-row"><div class="calendar-date">' + day + '</div></div>' +
                    '<div class="calendar-day-events">' + (previews || '<span class="calendar-event-empty"></span>') + '</div>' +
                    '</div>';
            }}
            calendarEl.innerHTML = html;
            calendarEl.querySelectorAll('.calendar-event-preview').forEach(function(button) {{
                button.addEventListener('click', function() {{
                    var eventId = Number(button.getAttribute('data-event-id'));
                    var selectedEvent = events.find(function(ev) {{ return Number(ev.id) === eventId; }});
                    if (!selectedEvent) return;
                    modalTitleEl.textContent = selectedEvent.title || '';
                    modalCategoryEl.textContent = selectedEvent.category || '';
                    modalDescriptionEl.textContent = selectedEvent.description || selectedEvent.excerpt || '';
                    modalImageEl.src = selectedEvent.image || '';
                    modalImageEl.alt = selectedEvent.title || '';
                    modalEl.hidden = false;
                }});
            }});
        }}
        document.querySelectorAll('.calendar-nav-btn').forEach(function(button) {{
            button.addEventListener('click', function() {{
                var action = button.getAttribute('data-action');
                viewDate = new Date(viewDate.getFullYear(), viewDate.getMonth() + (action === 'next' ? 1 : -1), 1);
                renderCalendar();
            }});
        }});
        modalEl.addEventListener('click', function(event) {{
            if (event.target === modalEl || event.target.hasAttribute('data-close-modal')) {{
                modalEl.hidden = true;
            }}
        }});
        renderCalendar();
    }});
    </script>
    """
    return render_public_page("Upcoming Events", content)


@app.route('/events/details/<int:item_id>')
def event_detail(item_id):
    events = {
        1: {
            'title': 'Walvis Bay Port Tour',
            'image': 'https://images.unsplash.com/photo-1523050854058-8df90110c9f1?w=1200&q=80',
            'body': 'Join us for a guided tour of Walvis Bay port operations, container handling, and safety demonstrations led by experienced port officers.'
        },
        2: {
            'title': 'STCW Certification Ceremony',
            'image': 'https://images.unsplash.com/photo-1524504388940-b1c1722653e1?w=1200&q=80',
            'body': 'Celebrate our graduates at the STCW Certification Ceremony, a formal event recognizing completion of mandatory maritime competency training.'
        }
    }
    ev = events.get(item_id)
    if not ev:
        return redirect(url_for('events'))
    content = f"""
    <div style='max-width:900px;margin:0 auto;padding:40px 5%;'>
        <h2 style='color:#0f172a;margin-bottom:16px;'>{ev['title']}</h2>
        <div style='border-radius:12px; overflow:hidden; box-shadow:0 14px 40px rgba(11,29,58,0.06); margin-bottom:18px;'><img src="{ev['image']}" style='width:100%; display:block;'></div>
        <p style='color:#334155; line-height:1.8; font-size:15px;'>{ev['body']}</p>
        <p><a href="/events" style='color:#1A365D; font-weight:700;'>← Back to events</a></p>
    </div>
    """
    return render_public_page(ev['title'], content)

@app.route("/news")
def news():
    news_html = """
    <style>
        .news-hero-section { text-align: center; padding: 60px 5%; background: linear-gradient(135deg, rgba(26, 54, 93, 0.03), rgba(255, 193, 7, 0.02)); border-bottom: 2px solid rgba(26, 54, 93, 0.1); margin-bottom: 60px; width: 100%; max-width: 100%; box-sizing: border-box; }
        .news-hero-section h2 { font-size: 36px; color: #1A365D; margin: 0 0 20px 0; font-weight: 700; word-break: break-word; }
        .alternating-section { display: flex; align-items: center; gap: 50px; margin-bottom: 80px; max-width: 1200px; width: 100%; margin-left: auto; margin-right: auto; padding: 30px; background: linear-gradient(180deg, #081634 0%, #0f335f 100%); border-radius: 28px; border: 1px solid rgba(255,255,255,0.10); box-shadow: 0 30px 80px rgba(0, 0, 0, 0.30); color: #ffffff; box-sizing: border-box; }
        .alternating-section.reverse { flex-direction: row-reverse; }
        .section-content { flex: 1; min-width: 0; width: 100%; box-sizing: border-box; }
        .section-content h3 { font-size: 28px; color: #ffffff; margin: 0 0 15px 0; font-weight: 700; }
        .section-content p { font-size: 16px; color: rgba(255,255,255,0.82); line-height: 1.8; margin: 0 0 24px 0; }
        .section-content a, .section-content .read-more-btn { display: inline-flex; align-items: center; justify-content: center; background: rgba(255,255,255,0.10); color: #ffffff; padding: 12px 26px; text-decoration: none; font-weight: 700; border-radius: 999px; border: 1px solid rgba(255,255,255,0.18); transition: transform 0.25s ease, background 0.25s ease; cursor: pointer; }
        .section-content a:hover, .section-content .read-more-btn:hover { background: rgba(255,255,255,0.18); transform: translateY(-1px); }
        .section-image { flex: 1; min-width: 0; width: 100%; box-sizing: border-box; }
        .section-image img { width: 100%; height: auto; border-radius: 24px; border: 1px solid rgba(255,255,255,0.08); box-shadow: 0 30px 80px rgba(0, 0, 0, 0.32); display: block; }
        @media (max-width: 900px) {
            .news-hero-section { padding: 50px 5%; }
            .news-hero-section h2 { font-size: 30px; }
            .alternating-section { flex-direction: column; gap: 24px; margin-bottom: 45px; padding: 28px; }
            /* Ensure reversed sections also stack with text above image */
            .alternating-section.reverse { flex-direction: column; }
            /* Force ordering: content first, image second */
            .alternating-section .section-content { order: 1; }
            .alternating-section .section-image { order: 2; margin-top: 8px; }
            .section-content, .section-image { width: 100%; }
            .section-content h3 { font-size: 26px; }
            .section-content p { font-size: 15px; }
            .section-content a, .section-content .read-more-btn { padding: 12px 22px; width: auto; }
        }
        @media (max-width: 640px) {
            .news-hero-section { padding: 40px 4%; margin-bottom: 40px; }
            .news-hero-section h2 { font-size: 26px; }
            .alternating-section { flex-direction: column; gap: 20px; margin-bottom: 35px; padding: 22px; }
            /* Keep same stacking order on small phones */
            .alternating-section.reverse { flex-direction: column; }
            .alternating-section .section-content { order: 1; }
            .alternating-section .section-image { order: 2; margin-top: 8px; }
            .section-content { width: 100%; }
            .section-image { width: 100%; }
            .section-content h3 { font-size: 22px; }
            .section-content p { font-size: 14px; line-height: 1.65; }
            .section-content a, .section-content .read-more-btn { width: 100%; text-align: center; padding: 14px 0; }
            .section-image img { border-radius: 20px; }
        }
    </style>
    <div class="news-hero-section">
        <h2>With the right solutions, services, and support, anything is possible</h2>
        <p>Dynamic news posts powered directly from administrative CMS dashboard controls.</p>
    </div>
    """
    for idx, item in enumerate(NEWS_ITEMS):
        is_reverse = "reverse" if idx % 2 != 0 else ""
        news_html += f"""
        <div class="alternating-section {is_reverse}">
            <div class="section-content">
                <h3>{item['title']}</h3>
                <p>{item['content']}</p>
                <button type="button" class="read-more-btn" onclick="window.location.href='{item['link_url']}'">{item['link_text']}</button>
            </div>
            <div class="section-image">
                <img src="{item['image']}" alt="{item['title']}">
            </div>
        </div>
        """
    return render_public_page("Latest News", news_html)

@app.route("/about")
def about():
    about_html = """
    <style>
        .about-intro { background: linear-gradient(135deg, rgba(26, 54, 93, 0.05), rgba(255, 193, 7, 0.02)); padding: 60px 5%; margin-bottom: 60px; border-bottom: 2px solid rgba(26, 54, 93, 0.1); }
        .about-intro h2 { font-size: 36px; color: #1A365D; margin: 0 0 20px 0; font-weight: 700; }
        .about-section { display: flex; align-items: center; gap: 50px; margin-bottom: 80px; max-width: 1200px; margin-left: auto; margin-right: auto; padding: 0 5%; }
        .about-section.reverse { flex-direction: row-reverse; }
        .about-content { flex: 1; min-width: 0; }
        .about-content h3 { font-size: 28px; color: #1A365D; margin: 0 0 15px 0; font-weight: 700; }
        .about-content p { font-size: 16px; color: #555; line-height: 1.6; margin: 0 0 15px 0; }
        .about-content ul { list-style: none; padding: 0; margin: 0 0 20px 0; }
        .about-content li { font-size: 16px; color: #555; line-height: 1.6; margin-bottom: 12px; padding-left: 30px; position: relative; }
        .about-content li:before { content: "✓"; position: absolute; left: 0; color: #1A365D; font-weight: 700; font-size: 18px; }
        .about-image { flex: 1; min-width: 0; }
        .about-image img { width: 100%; height: auto; border-radius: 8px; box-shadow: 0 12px 40px rgba(0, 0, 0, 0.08); display: block; }
    </style>
    <div class="about-intro">
        <h2>Empowering Maritime Professionals</h2>
        <p>Erongo Sea Training is the premier maritime academy committed to safety, brotherhood, and excellence on the Namibian Coast.</p>
    </div>
    """
    for idx, sec in enumerate(ABOUT_SECTIONS):
        is_reverse = "reverse" if idx % 2 != 0 else ""
        bullet_list_items = ""
        if sec["bullets"]:
            bullets = sec["bullets"].split('\n')
            for b in bullets:
                if b.strip():
                    bullet_list_items += f"<li>{b.strip()}</li>"
                    
        about_html += f"""
        <div class="about-section {is_reverse}">
            <div class="about-content">
                <h3>{sec['title']}</h3>
                <p>{sec['content']}</p>
                <ul>{bullet_list_items}</ul>
            </div>
            <div class="about-image">
                <img src="{sec['image']}" alt="{sec['title']}">
            </div>
        </div>
        """
    return render_public_page("About Us", about_html)

@app.route("/admission")
def admission_page():
    content = f"""
    <div style="max-width: 820px; margin: 0 auto; padding: 36px; background: white; border: 1px solid rgba(15,23,42,0.08); border-radius: 24px; box-shadow: 0 20px 50px rgba(11,29,58,0.06);">
        <h3 style="margin-top: 0; color: #1A365D;">{ADMISSION_PAGE['title']}</h3>
        <p style="color: #4b5563; line-height: 1.8; margin-bottom: 24px;">{ADMISSION_PAGE['body']}</p>
        <a href="{ADMISSION_PAGE['cta_url']}" style="display: inline-flex; background: #fee2b3; color: #0f172a; padding: 12px 24px; border-radius: 999px; font-weight: 700; text-decoration: none;">{ADMISSION_PAGE['cta_text']}</a>
    </div>
    """
    return render_public_page(ADMISSION_PAGE['title'], content)

@app.route("/academics")
def academics_page():
    overview_html = "".join(
        f'<div style="background:white;border-radius:20px;padding:24px;box-shadow:0 16px 35px rgba(15, 23, 42, 0.06);"><h3 style="margin:0 0 10px;color:#10243d;">{card["title"]}</h3><p style="margin:0;color:#475569;line-height:1.7;">{card["body"]}</p></div>'
        for card in ACADEMICS_PAGE['overview_cards']
    )
    feature_html = "".join(
        f'<div style="background:#eef4ff;border-radius:18px;padding:20px;border:1px solid #dbeafe;"><h4 style="margin:0 0 10px;color:#10243d;">{feature["title"]}</h4><p style="margin:0;color:#475569;line-height:1.7;">{feature["body"]}</p></div>'
        for feature in ACADEMICS_PAGE['feature_items']
    )
    stat_html = "".join(
        f'<div style="background:#f8fafc;border-radius:16px;padding:18px;text-align:center;border:1px solid #e2e8f0;"><strong style="display:block;font-size:28px;color:#0f172a;">{stat["value"]}</strong><span style="color:#64748b;">{stat["label"]}</span></div>'
        for stat in ACADEMICS_PAGE['stats']
    )
    program_html = "".join(
        f'<div style="background:white;border-radius:18px;padding:22px;border:1px solid #e2e8f0;box-shadow:0 10px 25px rgba(15, 23, 42, 0.05);"><h4 style="margin:0 0 10px;color:#10243d;">{program["title"]}</h4><p style="margin:0 0 12px;color:#475569;line-height:1.7;">{program["body"]}</p><span style="display:inline-flex;background:#eff6ff;color:#1d4ed8;padding:8px 12px;border-radius:999px;font-size:13px;font-weight:700;">{program["tag"]}</span></div>'
        for program in ACADEMICS_PAGE['program_cards']
    )
    content = f"""
    <style>
        .academics-wrapper {{ display:flex; flex-direction:column; gap:24px; }}
        .academics-hero {{ background:linear-gradient(135deg, rgba(16, 45, 93, 0.95), rgba(7, 77, 150, 0.88)); color:white; padding:36px; border-radius:24px; box-shadow:0 20px 45px rgba(0,0,0,0.16); }}
        .academics-hero .eyebrow {{ display:inline-flex; padding:10px 16px; border-radius:999px; background:rgba(255,255,255,0.12); letter-spacing:0.12em; text-transform:uppercase; font-size:12px; font-weight:700; color:#dbeafe; margin-bottom:16px; }}
        .academics-hero h2 {{ font-size:clamp(28px, 4vw, 40px); margin:0 0 16px; }}
        .academics-hero p {{ margin:0; line-height:1.7; max-width:720px; }}
        .academics-hero .cta-row {{ display:flex; flex-wrap:wrap; gap:12px; margin-top:20px; }}
        .overview-grid {{ display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:20px; }}
        .feature-grid {{ display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:16px; }}
        .stat-grid {{ display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:14px; }}
        .program-grid {{ display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:16px; }}
        /* Card common */
        .academics-card {{ background:white; border-radius:18px; padding:20px; box-shadow:0 12px 30px rgba(15,23,42,0.06); border:1px solid rgba(15,23,42,0.04); }}
        .academics-card h3, .academics-card h4 {{ margin:0 0 10px; color:#10243d; }}
        .academics-card p {{ margin:0; color:#475569; line-height:1.7; }}
        .stat-card {{ background:#f8fafc; border-radius:16px; padding:18px; text-align:center; border:1px solid #e2e8f0; }}
        .stat-card strong {{ display:block; font-size:28px; color:#0f172a; }}
        .program-tag {{ display:inline-flex; background:#eff6ff; color:#1d4ed8; padding:8px 12px; border-radius:999px; font-size:13px; font-weight:700; }}
        @media (max-width: 900px) {{
            .overview-grid {{ grid-template-columns: 1fr; }}
            .feature-grid {{ grid-template-columns: 1fr; }}
            .stat-grid {{ grid-template-columns: repeat(2,1fr); }}
            .program-grid {{ grid-template-columns: 1fr; }}
            .academics-hero {{ padding:28px; }}
        }}
        @media (max-width: 480px) {{
            .stat-grid {{ grid-template-columns: 1fr; }}
            .academics-hero h2 {{ font-size: 22px; }}
            .academics-hero p {{ font-size: 14px; }}
        }}
    </style>
    <div class="academics-wrapper">
        <section class="academics-hero">
            <div class="eyebrow">STCW Academic Offerings</div>
            <h2>{ACADEMICS_PAGE['hero_title']}</h2>
            <p>{ACADEMICS_PAGE['hero_body']}</p>
            <div class="cta-row">
                <a style="display:inline-flex;padding:12px 18px;border-radius:999px;background:#fee2b3;color:#0f172a;font-weight:700;text-decoration:none;" href="{ACADEMICS_PAGE['hero_cta_primary']['url']}">{ACADEMICS_PAGE['hero_cta_primary']['text']}</a>
                <a style="display:inline-flex;padding:12px 18px;border-radius:999px;background:rgba(255,255,255,0.14);color:#ffffff;font-weight:700;text-decoration:none;border:1px solid rgba(255,255,255,0.32);" href="{ACADEMICS_PAGE['hero_cta_secondary']['url']}">{ACADEMICS_PAGE['hero_cta_secondary']['text']}</a>
            </div>
        </section>
        <section class="overview-grid">{overview_html}</section>
        <section class="feature-grid">{feature_html}</section>
        <section class="stat-grid">{stat_html}</section>
        <section class="program-grid">{program_html}</section>
    </div>
    """
    return render_public_page("STCW Academic Offerings", content)

@app.route("/examination")
def examination_page():
    content = f"""
    <div style="max-width: 820px; margin: 0 auto; padding: 36px; background: white; border-radius: 28px; box-shadow: 0 22px 55px rgba(15, 23, 42, 0.09); border: 1px solid rgba(15, 23, 42, 0.06);">
        <h3 style="margin-top: 0; color: #112949;">{EXAMINATION_PAGE['title']}</h3>
        <p style="color: #475569; line-height: 1.75; margin: 0;">{EXAMINATION_PAGE['body']}</p>
    </div>
    """
    return render_public_page(EXAMINATION_PAGE['title'], content)

@app.route("/campus")
def campus_page():
    action_html = "".join(
        f'<a style="padding:12px 18px;border-radius:999px;font-weight:700;text-decoration:none;{( "background:#f7b731;color:#10243d;" if action["type"] == "primary" else "border:1px solid rgba(255,255,255,0.28);color:white;" )}" href="{action["url"]}">{action["text"]}</a>'
        for action in CAMPUS_PAGE['hero_actions']
    )
    stat_html = "".join(
        f'<div style="background:#f8fafc;border-radius:16px;padding:18px;border:1px solid #e5eaf0;"><strong style="display:block;font-size:28px;color:#10243d;margin-bottom:6px;">{stat["value"]}</strong><span style="color:#64748b;">{stat["label"]}</span></div>'
        for stat in CAMPUS_PAGE['stats']
    )
    facility_html = "".join(
        f'<div style="background:linear-gradient(135deg, #f8fbff, #eef4fb);border-radius:18px;padding:20px;border:1px solid #e2ebf5;"><h4 style="margin:0 0 8px;color:#10243d;">{facility["title"]}</h4><p style="margin:0;color:#5f6b7a;line-height:1.6;">{facility["body"]}</p></div>'
        for facility in CAMPUS_PAGE['facilities']
    )
    checkpoint_html = "".join(
        f'<div style="display:flex;gap:10px;align-items:center;color:#334155;"><span style="background:#e8f4ff;color:#1d4ed8;width:24px;height:24px;border-radius:999px;display:inline-flex;align-items:center;justify-content:center;font-size:12px;font-weight:700;">✓</span>{checkpoint}</div>'
        for checkpoint in CAMPUS_PAGE['checkpoints']
    )
    content = f"""
    <style>
        .campus-container {{ display:flex; flex-direction:column; gap:24px; max-width:1120px; margin:0 auto; padding:18px; }}
        .campus-hero {{ border-radius:30px; color:white; padding:48px; box-shadow:0 20px 60px rgba(0,0,0,0.16); background-size:cover; background-position:center; }}
        .campus-intro {{ background:white;border-radius:24px;padding:28px;box-shadow:0 12px 35px rgba(15, 23, 42, 0.08);border:1px solid rgba(26,54,93,0.08); }}
        .campus-stats-grid {{ display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:16px; }}
        .campus-facilities-grid {{ display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:18px; }}
        .campus-why-grid {{ display:grid; grid-template-columns:0.95fr 1.05fr; gap:24px; align-items:center; }}
        .campus-why-grid img {{ width:100%;border-radius:20px;display:block;object-fit:cover;height:320px; }}
        @media (max-width: 900px) {{
            .campus-hero {{ padding:28px; }}
            .campus-stats-grid {{ grid-template-columns:repeat(2,1fr); }}
            .campus-facilities-grid {{ grid-template-columns:1fr; }}
            .campus-why-grid {{ grid-template-columns:1fr; }}
            .campus-why-grid img {{ height:auto; }}
        }}
        @media (max-width: 480px) {{
            .campus-stats-grid {{ grid-template-columns:1fr; }}
            .campus-hero {{ padding:20px; }}
            .campus-container {{ padding:12px; }}
            .campus-hero h2 {{ font-size:20px; }}
        }}
    </style>
    <div class="campus-container">
        <section class="campus-hero" style="background:linear-gradient(135deg, rgba(8, 29, 58, 0.96), rgba(13, 72, 120, 0.9)), url('{CAMPUS_PAGE['image']}') center/cover no-repeat;">
            <div style="display:inline-block;letter-spacing:0.18em;text-transform:uppercase;font-size:12px;font-weight:700;color:#f7b731;margin-bottom:12px;">Walvis Bay Campus</div>
            <h2 style="font-size:clamp(28px, 4vw, 42px); margin:0 0 16px; line-height:1.2;">{CAMPUS_PAGE['hero_title']}</h2>
            <p style="font-size:16px; line-height:1.7; max-width:720px; color:rgba(255,255,255,0.9); margin:0;">{CAMPUS_PAGE['hero_body']}</p>
            <div style="display:flex;gap:12px;flex-wrap:wrap;margin-top:22px;">{action_html}</div>
        </section>

        <section style="background:white;border-radius:24px;padding:28px;box-shadow:0 12px 35px rgba(15, 23, 42, 0.08);border:1px solid rgba(26,54,93,0.08);">
            <div style="display:grid;grid-template-columns:1.15fr 0.85fr;gap:24px;align-items:center;" class="campus-intro">
                <div>
                    <div style="display:inline-block;letter-spacing:0.18em;text-transform:uppercase;font-size:12px;font-weight:700;color:#f7b731;margin-bottom:12px;">{CAMPUS_PAGE['intro']['eyebrow']}</div>
                    <h3 style="font-size:24px;color:#10243d;margin:0 0 12px;">{CAMPUS_PAGE['intro']['title']}</h3>
                    <p style="color:#5f6b7a;line-height:1.7;margin:0;">{CAMPUS_PAGE['intro']['body']}</p>
                </div>
                <div style="background:linear-gradient(135deg, #112949, #1f5d91);color:white;border-radius:20px;padding:24px;">
                    <h4 style="margin:0 0 8px;font-size:18px;">{CAMPUS_PAGE['quote']['title']}</h4>
                    <p style="margin:0;color:rgba(255,255,255,0.86);line-height:1.7;">{CAMPUS_PAGE['quote']['body']}</p>
                </div>
            </div>
        </section>

        <section class="campus-stats-grid">{stat_html}</section>

        <section style="background:white;border-radius:24px;padding:28px;box-shadow:0 12px 35px rgba(15, 23, 42, 0.08);border:1px solid rgba(26,54,93,0.08);">
            <div class="campus-facilities-grid">{facility_html}</div>
        </section>

        <section style="background:white;border-radius:24px;padding:28px;box-shadow:0 12px 35px rgba(15, 23, 42, 0.08);border:1px solid rgba(26,54,93,0.08);">
            <div class="campus-why-grid">
                <img src="{CAMPUS_PAGE['image']}" alt="Walvis Bay maritime campus facilities">
                <div>
                    <div style="display:inline-block;letter-spacing:0.18em;text-transform:uppercase;font-size:12px;font-weight:700;color:#f7b731;margin-bottom:12px;">Why cadets thrive here</div>
                    <h3 style="font-size:24px;color:#10243d;margin:0 0 12px;">{CAMPUS_PAGE['why_title']}</h3>
                    <p style="color:#5f6b7a;line-height:1.7;margin:0;">{CAMPUS_PAGE['why_body']}</p>
                    <div style="display:grid;gap:10px;margin-top:16px;">{checkpoint_html}</div>
                </div>
            </div>
        </section>
    </div>
    """
    return render_public_page("Our Walvis Bay Campus", content)

@app.route("/research")
def research_page():
    # Render research cards from CMS-managed RESEARCH_ITEMS
    content = """
    <style>
        .research-body { display: grid; grid-template-columns: repeat(3, minmax(260px, 1fr)); gap: 28px; align-items: start; max-width: 1120px; margin: 0 auto; width: 100%; padding:18px; box-sizing:border-box; }
        .research-card { background: #ffffff; padding: 36px 24px 24px; border: 1px solid rgba(15,23,42,0.06); border-radius: 18px; box-shadow: 0 18px 50px rgba(11,29,58,0.06); width: 100%; box-sizing: border-box; display:flex; flex-direction:column; align-items:center; text-align:center; min-height: 100%; }
        .research-card .card-media { width: 140px; height: 140px; border-radius: 50%; background: #ffffff; display:flex; align-items:center; justify-content:center; box-shadow: 0 10px 30px rgba(15,23,42,0.08); margin-top: -80px; margin-bottom: 18px; overflow:hidden; }
        .research-card .card-media img { width: 100%; height: 100%; object-fit:cover; display:block; }
        .research-card h3 { margin: 6px 0 12px 0; font-size: 20px; color: #8b007b; }
        .research-card p { margin: 0 0 16px 0; color: #4b5563; line-height: 1.6; }
        .research-card .divider { width: 60%; height: 1px; background: rgba(15,23,42,0.06); margin: 12px auto 14px auto; }
        .research-card .read-more-btn { background:#e11d48; color:#ffffff; font-weight:700; border:none; padding:12px 20px; margin-top:18px; display:inline-flex; cursor:pointer; border-radius:10px; box-shadow: 0 6px 18px rgba(225,29,72,0.16); transition: transform 0.2s ease; }
        .research-card .read-more-btn:hover { transform: translateY(-2px); }
        @media (max-width: 1000px) {
            .research-body { grid-template-columns: repeat(2, minmax(260px, 1fr)); }
        }
        @media (max-width: 760px) {
            .research-body { grid-template-columns: 1fr; }
            .research-card { padding: 28px 20px 22px; }
            .research-card .card-media { width: 120px; height: 120px; margin-top: -60px; }
            .research-card h3 { font-size: 18px; }
            .research-card p { font-size: 15px; }
            .research-card .read-more-btn { width: 100%; justify-content: center; }
        }
        @media (max-width: 480px) {
            .research-card .card-media { width:100px; height:100px; margin-top:-50px; }
            .research-card h3 { font-size:17px; }
            .research-card p { font-size: 14px; }
            .research-card .read-more-btn { padding: 12px 16px; }
        }
    </style>
    <div class='research-body'>
    """
    for item in RESEARCH_ITEMS:
        content += f"""
        <div class='research-card'>
            <div class='card-media'><img src='{item.get('image','')}' alt='{item['title']}'></div>
            <h3>{item['title']}</h3>
            <p>{item.get('content','')}</p>
            <div class='divider'></div>
            <button type="button" class="read-more-btn" onclick="window.location.href='{item.get('link_url','/research')}'">Read more</button>
        </div>
        """
    content += "</div>"
    return render_public_page("Maritime Research Hub", content)


@app.route('/research/details/<int:item_id>')
def research_detail(item_id):
    # Lookup item from RESEARCH_ITEMS
    item = next((i for i in RESEARCH_ITEMS if i['id'] == item_id), None)
    if not item:
        return redirect(url_for('research_page'))
    
    researcher = item.get('author', 'Research Team')
    category = item.get('category', 'Maritime Research')
    
    # Retrieve content sections from database
    research_info = item.get('research_info', 'Research Overview\n\nThis research provides detailed insights into maritime operations, safety protocols, and innovation.')
    details_info = item.get('details_info', 'Research Details\n\nComprehensive analysis and findings from extensive fieldwork and data collection.')
    
    # Format text content (convert newlines and bullet points to HTML)
    def format_content(text):
        if not text:
            return ""
        lines = text.split('\n')
        html = ""
        for line in lines:
            line = line.strip()
            if not line:
                continue
            if line.startswith('•'):
                html += f"<li>{line.replace('•', '').strip()}</li>"
            else:
                html += f"<p>{line}</p>"
        return html
    
    content = f"""
    <style>
        .research-detail-container {{ max-width: 1200px; margin: 0 auto; padding: 0; box-sizing: border-box; }}
        .research-header {{ display: grid; grid-template-columns: 1fr 1fr; gap: 32px; padding: 0; margin-bottom: 32px; align-items: start; }}
        .research-header-image {{ position: relative; border-radius: 16px; overflow: hidden; box-shadow: 0 20px 50px rgba(11,29,58,0.1); min-height: 400px; }}
        .research-header-image img {{ width: 100%; height: 100%; object-fit: cover; display: block; }}
        .research-text-panel {{ display: flex; flex-direction: column; }}
        .research-text-panel h2 {{ font-size: 28px; font-weight: 700; color: #0f172a; margin: 0 0 12px 0; line-height: 1.3; }}
        .research-text-panel .meta {{ display: flex; gap: 12px; font-size: 13px; color: #64748b; margin-bottom: 20px; }}
        .research-text-panel .meta span {{ display: flex; align-items: center; }}
        .research-text-panel .meta span:not(:last-child)::after {{ content: "•"; margin-left: 12px; }}
        .research-text-content {{ font-size: 15px; color: #475569; line-height: 1.8; margin-bottom: 20px; }}
        .research-text-content p {{ margin: 0 0 12px 0; }}
        .research-text-content p:last-child {{ margin-bottom: 0; }}
        
        .research-tabs {{ display: flex; gap: 0; border-bottom: 2px solid #e2e8f0; margin-bottom: 32px; overflow-x: auto; }}
        .research-tab {{ padding: 16px 20px; font-weight: 600; color: #64748b; cursor: pointer; border-bottom: 3px solid transparent; white-space: nowrap; transition: all 0.2s; }}
        .research-tab.active {{ color: #4f46e5; border-bottom-color: #4f46e5; }}
        .research-tab:hover {{ color: #0f172a; }}
        
        .tab-content {{ display: none; }}
        .tab-content.active {{ display: block; }}
        
        .tab-section {{ background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 12px; padding: 24px; }}
        .tab-section h3 {{ font-size: 18px; font-weight: 700; color: #0f172a; margin: 0 0 16px 0; }}
        .tab-section p {{ font-size: 14px; color: #475569; line-height: 1.8; margin: 0 0 12px 0; }}
        .tab-section p:last-child {{ margin-bottom: 0; }}
        .tab-section ul {{ margin: 8px 0; padding-left: 20px; color: #475569; }}
        .tab-section li {{ margin: 6px 0; line-height: 1.6; }}
        
        @media (max-width: 1024px) {{
            .research-header {{ grid-template-columns: 1fr; }}
            .research-header-image {{ min-height: 300px; }}
        }}
        @media (max-width: 768px) {{
            .research-header {{ gap: 16px; }}
            .research-text-panel h2 {{ font-size: 24px; }}
            .research-text-content {{ font-size: 14px; }}
        }}
    </style>
    
    <div class='research-detail-container'>
        <!-- Header Section -->
        <div class='research-header'>
            <div class='research-header-image'>
                <img src="{item.get('image', '')}" alt="{item['title']}">
            </div>
            <div class='research-text-panel'>
                <h2>{item['title']}</h2>
                <div class='meta'>
                    <span>By {researcher}</span>
                    <span>{category}</span>
                </div>
                <div class='research-text-content'>
                    {item.get('content', 'A comprehensive research exploration in maritime studies and innovation.')}
                </div>
            </div>
        </div>
        
        <!-- Tabs -->
        <div class='research-tabs'>
            <div class='research-tab active' data-tab='research-info'>Research Info</div>
            <div class='research-tab' data-tab='details'>Details</div>
        </div>
        
        <!-- Tab Contents -->
        <div id='research-info' class='tab-content active'>
            <div class='tab-section'>
                {format_content(research_info)}
            </div>
        </div>
        
        <div id='details' class='tab-content'>
            <div class='tab-section'>
                {format_content(details_info)}
            </div>
        </div>
    </div>
    
    <script>
        document.querySelectorAll('.research-tab').forEach(tab => {{
            tab.addEventListener('click', function() {{
                // Hide all tab contents
                document.querySelectorAll('.tab-content').forEach(content => content.classList.remove('active'));
                document.querySelectorAll('.research-tab').forEach(t => t.classList.remove('active'));
                
                // Show selected tab content
                const tabName = this.getAttribute('data-tab');
                const tabContent = document.getElementById(tabName);
                if (tabContent) {{
                    tabContent.classList.add('active');
                }}
                
                // Mark tab as active
                this.classList.add('active');
            }});
        }});
    </script>
    """
    return render_public_page(item['title'], content)

@app.route("/contact")
def contact():
    content = f"""
    <style>
        .contact-grid {{ display:grid; grid-template-columns:1fr 1fr; gap:24px; max-width:920px; margin:0 auto; padding:18px; box-sizing:border-box; }}
        .contact-card {{ background:white;border-radius:24px;padding:30px;box-shadow:0 20px 40px rgba(15, 23, 42, 0.07);border:1px solid rgba(15, 23, 42, 0.08); }}
        .contact-card form input, .contact-card form textarea {{ width:100%; padding:14px 16px; border:1px solid #cbd5e1; border-radius:14px; box-sizing:border-box; }}
        @media (max-width:900px) {{ .contact-grid {{ grid-template-columns:1fr; }} .contact-card {{ padding:22px; }} }}
        @media (max-width:480px) {{ .contact-card {{ padding:16px; }} }}
    </style>
    <div class="contact-grid">
        <div class="contact-card">
            <h3 style="margin-top:0;color:#10243d;">{CONTACT_PAGE['intro_title']}</h3>
            <p style="color:#334155;line-height:1.75;">{CONTACT_PAGE['intro_body']}</p>
            <p style="color:#334155;line-height:1.75;"><strong>Email:</strong> <a href="mailto:{CONTACT_PAGE['email']}" style="color:#2563eb;text-decoration:none;">{CONTACT_PAGE['email']}</a></p>
            <p style="color:#334155;line-height:1.75;"><strong>Phone:</strong> <a href="tel:{CONTACT_PAGE['phone']}" style="color:#2563eb;text-decoration:none;">{CONTACT_PAGE['phone']}</a></p>
            <p style="color:#334155;line-height:1.75;"><strong>Address:</strong> {CONTACT_PAGE['address']}</p>
        </div>
        <div class="contact-card">
            <h3 style="margin-top:0;color:#10243d;">{CONTACT_PAGE['title']}</h3>
            <form action="/" method="post" style="display:grid;gap:14px;">
                <input type="text" name="name" placeholder="Name" />
                <input type="email" name="email" placeholder="Email" />
                <textarea name="message" rows="6" placeholder="{CONTACT_PAGE['message_prompt']}"></textarea>
                <button type="submit" style="border:none;border-radius:999px;padding:14px 20px;background:#1A365D;color:white;font-weight:700;cursor:pointer;">Send Message</button>
            </form>
            <div style="margin-top:12px;color:#64748b;font-size:14px;">{CONTACT_PAGE['message_note']}</div>
        </div>
    </div>
    """
    return render_public_page(CONTACT_PAGE['title'], content)

# ==========================================
# AUTHENTICATION ROUTING
# ==========================================
@app.route("/login")
def login_route():
    if "student_id" in session:
        return redirect(url_for("dashboard"))
    if "admin_id" in session:
        return redirect(url_for("admin_dashboard"))
    return render_template_string(LOGIN_HTML, error=None)

@app.route("/login_action", methods=["POST"])
def login_action_route():
    user_id = request.form.get("student_id")
    password = request.form.get("password")

    admin = ADMINS.get(user_id)
    if admin and verify_user_password(admin.get("password"), password):
        session.permanent = True
        session["admin_id"] = user_id
        return redirect(url_for("admin_dashboard"))

    student = STUDENTS.get(user_id)
    if student and verify_user_password(student.get("password"), password):
        session.permanent = True
        session["student_id"] = user_id
        return redirect(url_for("dashboard"))
            
    return render_template_string(LOGIN_HTML, error="Invalid authentication parameters.")

@app.route("/logout")
def logout_route():
    session.pop("student_id", None)
    session.pop("admin_id", None)
    return redirect(url_for("home"))

# ==========================================
# CADET WEB PORTAL CONTROLLERS
# ==========================================
@app.route("/dashboard")
def dashboard_route():
    if "student_id" not in session:
        return redirect(url_for("login_route"))
    student = STUDENTS[session["student_id"]]
    student_notices = list(student["announcements"])
    for notice in GLOBAL_NOTICES:
        student_notices.append({"date": notice["date"], "title": notice["title"], "msg": notice["msg"]})
    
    full_html = CADET_LAYOUT.replace("<!-- CONTENT_PLACEHOLDER -->", PAGE_DASHBOARD)
    return render_template_string(full_html, student=student, active_page="dashboard", page_title="Bridge Console", student_notices=student_notices)

@app.route("/materials")
def materials():
    if "student_id" not in session:
        return redirect(url_for("login_route"))
    student_data = STUDENTS.get(session["student_id"])
    full_html = CADET_LAYOUT.replace("<!-- CONTENT_PLACEHOLDER -->", PAGE_MATERIALS)
    return render_template_string(full_html, student=student_data, courses=COURSES, active_page="materials", page_title="STCW Training Materials", forum_posts=FORUM_POSTS)

@app.route("/assignments")
def assignments():
    return render_portal_page(PAGE_ASSIGNMENTS, active_page="assignments", page_title="Practical Logbooks")

@app.route("/transcripts")
def transcripts():
    return render_portal_page(PAGE_TRANSCRIPTS, active_page="transcripts", page_title="Qualifications Transcripts")

@app.route("/registration")
def registration():
    if "student_id" not in session:
        return redirect(url_for("login_route"))
    student = STUDENTS[session["student_id"]]
    registration_context = build_registration_context(student)
    full_html = CADET_LAYOUT.replace("<!-- CONTENT_PLACEHOLDER -->", PAGE_REGISTRATION)
    return render_template_string(full_html, student=student, active_page="registration", page_title="Course Registration", registration_context=registration_context, forum_posts=FORUM_POSTS)

@app.route("/collaboration")
def collaboration():
    return render_portal_page(PAGE_COLLABORATION, active_page="collaboration", page_title="Cadet Comms")

@app.route("/financials")
def financials():
    return render_portal_page(PAGE_FINANCIALS, active_page="financials", page_title="Bursary & Financial Ledger")

@app.route("/profile")
def profile():
    return render_portal_page(PAGE_PROFILE, active_page="profile", page_title="Personal Security Profile")

@app.route("/profile/update", methods=["POST"])
def profile_update():
    if "student_id" in session:
        student_id = session["student_id"]
        STUDENTS[student_id]["phone"] = request.form.get("phone")
        STUDENTS[student_id]["address"] = request.form.get("address")
        flash("Profile metadata successfully modified on central student record.")
    return redirect(url_for("profile"))

# ==========================================
# CADET ACTION ROUTERS
# ==========================================
@app.route("/submit_assignment/<int:task_id>", methods=["POST"])
def submit_assignment(task_id):
    if "student_id" in session:
        student_id = session["student_id"]
        for task in STUDENTS[student_id]["assignments"]:
            if task["id"] == task_id:
                task["status"] = "Submitted"
                flash(f"Logbook '{task['title']}' submitted for instructor safety review.")
    return redirect(url_for("assignments"))

@app.route("/book_course/<crs_id>", methods=["POST"])
def book_course(crs_id):
    if "student_id" in session:
        student_id = session["student_id"]
        student = STUDENTS[student_id]
        target = next((c for c in student["catalog"] if c["id"] == crs_id), None)
        if target:
            can_add, reason = get_cart_addition_status(student, target)
            if can_add:
                add_to_cart(student, target)
                if int(target.get("spots", 0)) <= 0:
                    flash(f"{target['name']} added to your cart for waitlist consideration.")
                else:
                    flash(f"{target['name']} added to your smart registration cart.")
            else:
                flash(f"Unable to add {target['name']}: {reason}")
    return redirect(url_for("registration"))

@app.route("/remove_from_cart/<crs_id>", methods=["POST"])
def remove_from_cart(crs_id):
    if "student_id" in session:
        student = STUDENTS[session["student_id"]]
        student["cart"] = [item for item in student.get("cart", []) if item.get("id") != crs_id]
        flash("Section removed from the registration cart.")
    return redirect(url_for("registration"))

@app.route("/checkout_cart", methods=["POST"])
def checkout_cart_route():
    if "student_id" in session:
        student = STUDENTS[session["student_id"]]
        result = checkout_cart(student)
        if result["enrolled"]:
            flash("Registration checkout completed successfully for: " + ", ".join(item["name"] for item in result["enrolled"]))
        if result["waitlisted"]:
            flash("Waitlist request submitted for: " + ", ".join(item["name"] for item in result["waitlisted"]))
        if result["errors"]:
            for err in result["errors"]:
                flash(f"{err['reason']}")
    return redirect(url_for("registration"))

@app.route("/post_forum", methods=["POST"])
def post_forum():
    if "student_id" in session:
        student_id = session["student_id"]
        text = request.form.get("forum_text")
        if text:
            FORUM_POSTS.append({"author": STUDENTS[student_id]["name"], "text": text})
            flash("Message posted to Mess Hall Board.")
    return redirect(url_for("collaboration"))

@app.route("/send_message", methods=["POST"])
def send_message():
    if "student_id" in session:
        student_id = session["student_id"]
        subject = request.form.get("subject")
        if subject:
            STUDENTS[student_id]["messages"].append({
                "from": "You",
                "date": datetime.today().strftime('%Y-%m-%d'),
                "subject": subject,
                "read": True
            })
            flash("Support ticket successfully generated inside dynamic instructor queue.")
    return redirect(url_for("collaboration"))

@app.route("/process_payment", methods=["POST"])
def process_payment():
    if "student_id" in session:
        student_id = session["student_id"]
        pay_val = float(request.form.get("payment_amount", 0))
        financials = STUDENTS[student_id]["financials"]
        if pay_val > 0 and pay_val <= financials["balance"]:
            financials["balance"] -= pay_val
            financials["history"].append({
                "date": datetime.today().strftime('%d %b %Y'),
                "desc": "Online Portal Credit Payment",
                "amount": f"N$ {pay_val:,.2f}",
                "status": "Paid"
            })
            flash("Tuition bill updated following dynamic credit verification.")
    return redirect(url_for("financials"))

# ==========================================
# ACADEMIC PROGRESSION & AUDITING ROUTERS
# ==========================================
@app.route("/student/academic-progression")
def academic_progression():
    if "student_id" not in session:
        return redirect(url_for("login_route"))
    
    student_id = session.get("student_id")
    student = STUDENTS.get(student_id)
    if not student:
        flash("Student record not found.")
        return redirect(url_for("dashboard_route"))
    
    audit = calculate_progress_audit(student)
    
    progress_html = """
    <style>
        .progression-container { max-width: 1200px; margin: 0 auto; }
        .progression-header { background: linear-gradient(135deg, #1a365d 0%, #2d5a8c 100%); color: white; padding: 40px; border-radius: 18px; margin-bottom: 30px; box-shadow: 0 12px 40px rgba(15,23,42,0.12); }
        .progression-header h1 { margin: 0 0 12px 0; font-size: 28px; }
        .progression-header p { margin: 0; opacity: 0.95; font-size: 16px; line-height: 1.6; }
        .disclaimer-box { background: #fef3c7; border: 2px solid #f59e0b; border-radius: 12px; padding: 16px; margin-bottom: 24px; color: #78350f; font-size: 13px; line-height: 1.6; }
        .progress-cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 16px; margin-bottom: 30px; }
        .progress-card { background: white; border: 2px solid #e2e8f0; border-radius: 14px; padding: 20px; text-align: center; }
        .progress-card .number { font-size: 28px; font-weight: 700; color: #1a365d; }
        .progress-card .label { font-size: 12px; color: #64748b; margin-top: 6px; text-transform: uppercase; letter-spacing: 0.05em; }
        .category-sections { display: grid; gap: 20px; }
        .category-card { background: white; border: 2px solid #e2e8f0; border-radius: 14px; overflow: hidden; }
        .category-header { background: #f8fafc; padding: 18px; border-bottom: 2px solid #e2e8f0; display: flex; justify-content: space-between; align-items: center; cursor: pointer; }
        .category-header h3 { margin: 0; font-size: 16px; color: #0f172a; font-weight: 600; }
        .progress-bar-container { width: 100%; height: 8px; background: #e2e8f0; border-radius: 4px; overflow: hidden; }
        .progress-bar { height: 100%; background: linear-gradient(90deg, #10b981, #06b6d4); border-radius: 4px; transition: width 0.3s ease; }
        .progress-text { font-size: 12px; color: #64748b; margin-top: 6px; }
        .course-list { display: none; padding: 20px; border-top: 2px solid #e2e8f0; }
        .course-item { display: flex; align-items: center; gap: 14px; padding: 12px; background: #f8fafc; border-radius: 8px; margin-bottom: 10px; border-left: 4px solid #e2e8f0; }
        .course-status { min-width: 32px; height: 32px; border-radius: 50%; display: flex; align-items: center; justify-content: center; font-weight: 700; color: white; font-size: 16px; }
        .status-completed { background: #10b981; }
        .status-in-progress { background: #3b82f6; animation: spin 2s linear infinite; }
        .status-outstanding { background: #ef4444; }
        .course-details { flex: 1; }
        .course-details .course-code { font-size: 11px; color: #94a3b8; text-transform: uppercase; letter-spacing: 0.05em; }
        .course-details .course-name { font-size: 14px; font-weight: 600; color: #0f172a; }
        .course-meta { font-size: 12px; color: #64748b; margin-top: 4px; }
        .course-credits { font-weight: 600; color: #1a365d; min-width: 50px; text-align: right; }
        @keyframes spin { from { transform: rotate(0deg); } to { transform: rotate(360deg); } }
        .recommendations { background: #dbeafe; border: 2px solid #3b82f6; border-radius: 14px; padding: 20px; margin-top: 30px; }
        .recommendations h3 { margin: 0 0 16px 0; color: #1e40af; font-size: 16px; }
        .recommendation-list { display: grid; gap: 10px; }
        .recommendation-item { background: white; padding: 12px; border-radius: 8px; border-left: 4px solid #3b82f6; display: flex; justify-content: space-between; align-items: center; }
        .recommendation-item .course-name { font-weight: 600; color: #0f172a; }
        .recommendation-item .prereq-status { font-size: 11px; padding: 4px 10px; border-radius: 20px; background: #ecfdf5; color: #047857; font-weight: 600; }
        .recommendation-item .prereq-status.blocked { background: #fee2e2; color: #dc2626; }
        .action-buttons { display: flex; gap: 12px; margin-top: 30px; flex-wrap: wrap; }
        .btn-primary { background: #2563eb; color: white; padding: 12px 24px; border-radius: 8px; border: none; cursor: pointer; font-weight: 600; text-decoration: none; display: inline-block; }
        .btn-primary:hover { background: #1d4ed8; }
    </style>
    <div class="progression-container">
        <div class="progression-header">
            <h1>Academic Progression & Degree Audit</h1>
            <p>Real-time tracking of your degree progress, GPA, and graduation timeline</p>
        </div>
        
        <div class="disclaimer-box">
            ⚠️ <strong>Provisional Data Disclaimer:</strong> {{ disclaimer }}
        </div>
        
        <div class="progress-cards">
            <div class="progress-card">
                <div class="number">{{ cumulative_gpa }}</div>
                <div class="label">Cumulative GPA</div>
            </div>
            <div class="progress-card">
                <div class="number">{{ total_completed_credits }}/{{ total_required_credits }}</div>
                <div class="label">Credits Completed</div>
            </div>
            <div class="progress-card">
                <div class="number">{{ overall_progress_percentage|round|int }}%</div>
                <div class="label">Overall Progress</div>
            </div>
            <div class="progress-card">
                <div class="number">{{ semesters_to_graduation }}</div>
                <div class="label">Semesters to Graduate</div>
            </div>
        </div>
        
        <div class="category-sections">
            {% for category_key, category in progress_by_category.items() %}
            <div class="category-card">
                <div class="category-header" onclick="this.nextElementSibling.style.display = this.nextElementSibling.style.display === 'none' ? 'block' : 'none';">
                    <div>
                        <h3>{{ category.title }}</h3>
                        <div class="progress-bar-container">
                            <div class="progress-bar" style="width: {{ category.progress_percentage }}%"></div>
                        </div>
                        <div class="progress-text">{{ category.completed_credits }}/{{ category.required_credits }} credits ({{ category.progress_percentage|round|int }}%)</div>
                    </div>
                    <div style="min-width: 40px; text-align: center; font-size: 20px;">
                        {% if category.status == 'completed' %}✅{% elif category.status == 'in_progress' %}🔄{% else %}❌{% endif %}
                    </div>
                </div>
                <div class="course-list">
                    {% for course in category.courses %}
                    <div class="course-item">
                        <div class="course-status {% if course.status == 'completed' %}status-completed{% elif course.status == 'in_progress' %}status-in-progress{% else %}status-outstanding{% endif %}">
                            {% if course.status == 'completed' %}✓{% elif course.status == 'in_progress' %}◆{% else %}◆{% endif %}
                        </div>
                        <div class="course-details">
                            <div class="course-code">{{ course.code }}</div>
                            <div class="course-name">{{ course.name }}</div>
                            <div class="course-meta">
                                {% if course.grade %}Grade: <strong>{{ course.grade }}</strong>{% endif %}
                                {% if course.semester %}• Semester: {{ course.semester }}{% endif %}
                                {% if course.prereq %}• Prereq: {{ course.prereq }}{% endif %}
                            </div>
                        </div>
                        <div class="course-credits">{{ course.credits }} cr</div>
                    </div>
                    {% endfor %}
                </div>
            </div>
            {% endfor %}
        </div>
        
        {% if next_recommended_courses %}
        <div class="recommendations">
            <h3>📋 Recommended Courses for Next Semester</h3>
            <div class="recommendation-list">
                {% for rec in next_recommended_courses %}
                <div class="recommendation-item">
                    <div>
                        <div class="course-name">{{ rec.course_name }}</div>
                        <div class="course-meta">{{ rec.course_code }} • {{ rec.credits }} credits</div>
                    </div>
                    <div class="prereq-status {% if rec.prereq_met %}{% else %}blocked{% endif %}">
                        {% if rec.prereq_met %}Ready to Enroll{% else %}Prerequisites Needed{% endif %}
                    </div>
                </div>
                {% endfor %}
            </div>
        </div>
        {% endif %}
        
        <div class="action-buttons">
            <a href="/student/what-if-simulator" class="btn-primary">Try What-If Simulator</a>
            <a href="/student/next-semester-plan" class="btn-primary">View Enrollment Plan</a>
            <a href="/dashboard" class="btn-primary" style="background: #6b7280;">Back to Dashboard</a>
        </div>
    </div>
    """
    
    return render_template_string(
        CADET_LAYOUT.replace("<!-- CONTENT_PLACEHOLDER -->", progress_html),
        cumulative_gpa=audit["cumulative_gpa"],
        total_completed_credits=audit["total_completed_credits"],
        total_required_credits=audit["total_required_credits"],
        overall_progress_percentage=audit["overall_progress_percentage"],
        semesters_to_graduation=audit["semesters_to_graduation"],
        progress_by_category=audit["progress_by_category"],
        next_recommended_courses=audit["next_recommended_courses"],
        disclaimer=audit["disclaimer"],
        student=student,
        active_page="progression",
        page_title="Academic Progression"
    )

@app.route("/student/what-if-simulator", methods=["GET", "POST"])
def what_if_simulator():
    if "student_id" not in session:
        return redirect(url_for("login_route"))
    
    student_id = session.get("student_id")
    student = STUDENTS.get(student_id)
    if not student:
        flash("Student record not found.")
        return redirect(url_for("dashboard_route"))
    
    simulation_result = None
    if request.method == "POST":
        new_major = request.form.get("new_major")
        new_minor = request.form.get("new_minor") or None
        if new_major:
            simulation_result = what_if_simulation(student, new_major, new_minor)
    
    simulator_html = """
    <style>
        .simulator-container { max-width: 1000px; margin: 0 auto; }
        .simulator-header { background: linear-gradient(135deg, #8b5cf6 0%, #d946ef 100%); color: white; padding: 40px; border-radius: 18px; margin-bottom: 30px; }
        .simulator-header h1 { margin: 0 0 12px 0; font-size: 28px; }
        .simulator-form { background: white; border: 2px solid #e2e8f0; border-radius: 14px; padding: 30px; margin-bottom: 30px; }
        .form-group { margin-bottom: 18px; }
        .form-group label { display: block; font-weight: 600; margin-bottom: 8px; color: #0f172a; }
        .form-group select { width: 100%; padding: 10px; border: 2px solid #e2e8f0; border-radius: 8px; font-size: 14px; }
        .form-group button { background: #8b5cf6; color: white; padding: 12px 24px; border: none; border-radius: 8px; cursor: pointer; font-weight: 600; }
        .form-group button:hover { background: #7c3aed; }
        .simulation-results { background: white; border: 2px solid #e2e8f0; border-radius: 14px; padding: 30px; display: none; }
        .simulation-results.show { display: block; }
        .comparison-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 20px; margin-bottom: 30px; }
        .comparison-item { background: #f8fafc; padding: 20px; border-radius: 8px; border-left: 4px solid #8b5cf6; }
        .comparison-item .label { font-size: 12px; color: #64748b; text-transform: uppercase; margin-bottom: 8px; }
        .comparison-item .value { font-size: 24px; font-weight: 700; color: #0f172a; }
        .impact-summary { background: #f0fdf4; border: 2px solid #86efac; border-radius: 12px; padding: 20px; margin-bottom: 30px; }
        .impact-summary h3 { margin: 0 0 12px 0; color: #166534; }
        .impact-list { list-style: none; padding: 0; margin: 0; }
        .impact-list li { padding: 8px 0; color: #166534; border-bottom: 1px solid rgba(134,239,172,0.3); }
        .impact-list li:last-child { border-bottom: none; }
    </style>
    <div class="simulator-container">
        <div class="simulator-header">
            <h1>What-If Scenario Simulator</h1>
            <p>Explore how changing your major or minor affects your graduation timeline</p>
        </div>
        
        <div class="simulator-form">
            <h2 style="margin-top: 0;">Simulate Major/Minor Change</h2>
            <form method="POST">
                <div class="form-group">
                    <label>New Major (Optional)</label>
                    <select name="new_major" required>
                        <option value="">Select a major...</option>
                        <option value="Port Operations & Logistics">Port Operations & Logistics</option>
                        <option value="Maritime Engineering">Maritime Engineering</option>
                        <option value="Nautical Science">Nautical Science</option>
                    </select>
                </div>
                <div class="form-group">
                    <label>Add Minor (Optional)</label>
                    <select name="new_minor">
                        <option value="">None</option>
                        <option value="International Trade">International Trade</option>
                        <option value="Environmental Management">Environmental Management</option>
                    </select>
                </div>
                <div class="form-group">
                    <button type="submit">Run Simulation</button>
                </div>
            </form>
        </div>
        
        {% if simulation_result %}
        <div class="simulation-results show">
            <h2 style="margin-top: 0;">Simulation Results</h2>
            
            <div class="comparison-grid">
                <div class="comparison-item">
                    <div class="label">📚 Original Major</div>
                    <div class="value">{{ simulation_result.original_major }}</div>
                </div>
                <div class="comparison-item">
                    <div class="label">📚 New Major</div>
                    <div class="value">{{ simulation_result.new_major }}</div>
                </div>
                <div class="comparison-item">
                    <div class="label">⏱️ Current Graduation</div>
                    <div class="value">{{ simulation_result.original_graduation_semesters }} semesters</div>
                </div>
                <div class="comparison-item">
                    <div class="label">⏱️ After Switch</div>
                    <div class="value">{{ simulation_result.simulated_graduation_semesters }} semesters</div>
                </div>
            </div>
            
            <div class="impact-summary">
                <h3>📊 Impact Summary</h3>
                <ul class="impact-list">
                    <li>Additional semesters needed: <strong>{{ simulation_result.additional_semesters_needed }}</strong></li>
                    <li>Additional credits required: <strong>{{ simulation_result.additional_credits_needed }}</strong></li>
                    <li>Credits transferring to new major: <strong>{{ simulation_result.credits_that_transfer }}</strong></li>
                </ul>
            </div>
        </div>
        {% endif %}
    </div>
    """
    
    return render_template_string(
        CADET_LAYOUT.replace("<!-- CONTENT_PLACEHOLDER -->", simulator_html),
        simulation_result=simulation_result,
        student=student,
        active_page="simulator",
        page_title="What-If Simulator"
    )

@app.route("/student/next-semester-plan")
def next_semester_plan():
    if "student_id" not in session:
        return redirect(url_for("login_route"))
    
    student_id = session.get("student_id")
    student = STUDENTS.get(student_id)
    if not student:
        flash("Student record not found.")
        return redirect(url_for("dashboard_route"))
    
    audit = calculate_progress_audit(student)
    recommendations = audit["next_recommended_courses"]
    
    plan_html = """
    <style>
        .plan-container { max-width: 1000px; margin: 0 auto; }
        .plan-header { background: linear-gradient(135deg, #10b981 0%, #059669 100%); color: white; padding: 40px; border-radius: 18px; margin-bottom: 30px; }
        .plan-header h1 { margin: 0 0 12px 0; font-size: 28px; }
        .plan-card { background: white; border: 2px solid #e2e8f0; border-radius: 14px; padding: 20px; margin-bottom: 20px; display: flex; justify-content: space-between; align-items: center; }
        .plan-card.enrolled { background: #f0fdf4; border-color: #86efac; }
        .plan-card .course-info { flex: 1; }
        .plan-card .course-name { font-weight: 600; color: #0f172a; font-size: 16px; margin-bottom: 4px; }
        .plan-card .course-meta { font-size: 13px; color: #64748b; }
        .plan-card .action { display: flex; gap: 8px; }
        .btn-enroll { background: #10b981; color: white; padding: 8px 16px; border: none; border-radius: 6px; cursor: pointer; font-weight: 600; font-size: 12px; }
        .btn-enroll:hover { background: #059669; }
        .btn-enroll:disabled { background: #cbd5e1; cursor: not-allowed; }
    </style>
    <div class="plan-container">
        <div class="plan-header">
            <h1>Recommended Courses for Next Semester</h1>
            <p>Based on your academic progress and outstanding requirements</p>
        </div>
        
        {% if recommendations %}
        <div>
            {% for rec in recommendations %}
            <div class="plan-card {% if rec.prereq_met %}enrolled{% endif %}">
                <div class="course-info">
                    <div class="course-name">{{ rec.course_name }}</div>
                    <div class="course-meta">{{ rec.course_code }} • {{ rec.credits }} credits • {% if rec.prereq_met %}<span style="color: #10b981;">✓ Ready to Enroll</span>{% else %}<span style="color: #ef4444;">Prerequisites Needed</span>{% endif %}</div>
                </div>
                <div class="action">
                    <button class="btn-enroll" {% if not rec.prereq_met %}disabled{% endif %}>Add to Cart</button>
                </div>
            </div>
            {% endfor %}
        </div>
        {% else %}
        <div style="background: white; padding: 30px; border-radius: 14px; text-align: center; color: #64748b;">
            <p>🎉 Congratulations! You've completed all degree requirements.</p>
        </div>
        {% endif %}
    </div>
    """
    
    return render_template_string(
        CADET_LAYOUT.replace("<!-- CONTENT_PLACEHOLDER -->", plan_html),
        recommendations=recommendations,
        student=student,
        active_page="semester_plan",
        page_title="Next Semester Plan"
    )

# ==========================================
# ADMINISTRATIVE CONTROL ROUTERS
# ==========================================
@app.route("/admin/dashboard", methods=["GET", "POST"])
def admin_dashboard():
    if request.method == "POST":
        action = request.form.get("action")
        if action == "create":
            uploaded = save_uploaded_image(request.files.get("image_file"), request.form.get("image"))
            EVENTS_ITEMS.append({
                "id": max([e["id"] for e in EVENTS_ITEMS]) + 1 if EVENTS_ITEMS else 1,
                "title": request.form.get("title"),
                "excerpt": request.form.get("excerpt"),
                "image": uploaded or request.form.get("image") or "",
                "category": request.form.get("category"),
                "date": request.form.get("date"),
                "link_url": request.form.get("link_url") or "#"
            })
            flash("Event published from dashboard.")
        elif action == "update":
            eid = int(request.form.get("item_id", 0))
            ev = next((x for x in EVENTS_ITEMS if x["id"] == eid), None)
            if ev:
                uploaded = save_uploaded_image(request.files.get("image_file"), request.form.get("image"))
                ev["title"] = request.form.get("title")
                ev["excerpt"] = request.form.get("excerpt")
                ev["image"] = uploaded or request.form.get("image") or ev.get("image", "")
                ev["category"] = request.form.get("category")
                ev["date"] = request.form.get("date")
                ev["link_url"] = request.form.get("link_url") or ev.get("link_url", "#")
                flash("Event updated from dashboard.")
        elif action == "delete" or request.form.get("remove") == "1":
            eid = int(request.form.get("item_id", 0))
            EVENTS_ITEMS[:] = [i for i in EVENTS_ITEMS if i["id"] != eid]
            flash("Event removed from dashboard.")
        return redirect(url_for("admin_dashboard"))

    available_students = list(STUDENTS.keys())
    available_courses = sorted({
        str(course.get("id"))
        for student_data in STUDENTS.values()
        for course in student_data.get("catalog", [])
        if course.get("id")
    })

    dashboard_html = """
    <div class="dashboard-stats">
        <div style="background: #1e293b; padding: 20px; border-radius: 12px; border: 1px solid #334155; text-align: center;">
            <h3 style="margin:0; color: #94a3b8; font-size: 14px;">Total News Posts</h3>
            <h1 style="margin: 10px 0 0 0; color: #3b82f6; font-size: 36px;">{{ news_count }}</h1>
        </div>
        <div style="background: #1e293b; padding: 20px; border-radius: 12px; border: 1px solid #334155; text-align: center;">
            <h3 style="margin:0; color: #94a3b8; font-size: 14px;">About Page Sub-Sections</h3>
            <h1 style="margin: 10px 0 0 0; color: #10b981; font-size: 36px;">{{ about_count }}</h1>
        </div>
        <div style="background: #1e293b; padding: 20px; border-radius: 12px; border: 1px solid #334155; text-align: center;">
            <h3 style="margin:0; color: #94a3b8; font-size: 14px;">Pending Logbooks</h3>
            <h1 style="margin: 10px 0 0 0; color: #ef4444; font-size: 36px;">{{ pending_tasks }}</h1>
        </div>
        <div style="background: #1e293b; padding: 20px; border-radius: 12px; border: 1px solid #334155; text-align: center;">
            <h3 style="margin:0; color: #94a3b8; font-size: 14px;">Live Calendar Events</h3>
            <h1 style="margin: 10px 0 0 0; color: #f59e0b; font-size: 36px;">{{ event_count }}</h1>
        </div>
    </div>
    <div class="card">
        <h3>Administrative System Notice</h3>
        <p style="color: #cbd5e1; font-size: 14px; margin-top: 0; line-height: 1.6;">
            All modification changes executed in this panel update the corresponding student view dynamically, aligning with centralized campus experience protocols.
        </p>
    </div>
    <div class="card">
        <h3>Assign Modules & Enroll Student</h3>
        <p style="color: #cbd5e1; font-size: 14px; margin-top: 0; line-height: 1.6;">
            Create module assignments for a course, then enroll a registered student and automatically assign those modules to their profile.
        </p>
        <form method="POST" enctype="multipart/form-data" style="display:grid; gap:10px; max-width:760px;">
            <input type="hidden" name="action" value="assign_and_enroll">
            <select name="student_id" class="form-control" required>
                <option value="">Select registered student</option>
                {% for student_id in student_ids %}
                <option value="{{ student_id }}">{{ student_id }}</option>
                {% endfor %}
            </select>
            <select name="course_id" class="form-control" required>
                <option value="">Select course</option>
                {% for course_id in course_ids %}
                <option value="{{ course_id }}">{{ course_id }}</option>
                {% endfor %}
            </select>
            <textarea name="modules" class="form-control" rows="5" placeholder="Enter one module per line. Example: Chartwork Basics | Navigation fundamentals"></textarea>
            <button class="btn" type="submit">Assign Modules & Enroll</button>
        </form>
    </div>
    <div class="card">
        <h3>Page Content Management</h3>
        <p style="color: #cbd5e1; font-size: 14px; margin-top: 0; line-height: 1.6;">
            Quickly open site sections for editing text and images from the central admin dashboard.
        </p>
        <div style="display:grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 10px; margin-top: 18px;">
            <a href="/admin/home" class="btn" style="width:100%; text-align:center;">Manage Home</a>
            <a href="/admin/news" class="btn" style="width:100%; text-align:center;">Manage News</a>
            <a href="/admin/events" class="btn" style="width:100%; text-align:center;">Manage Events</a>
            <a href="/admin/research" class="btn" style="width:100%; text-align:center;">Manage Research</a>
            <a href="/admin/about" class="btn" style="width:100%; text-align:center;">Manage About</a>
            <a href="/admin/gallery" class="btn" style="width:100%; text-align:center;">Manage Gallery</a>
            <a href="/admin/admission" class="btn" style="width:100%; text-align:center;">Manage Admission</a>
            <a href="/admin/academics" class="btn" style="width:100%; text-align:center;">Manage Academics</a>
            <a href="/admin/examination" class="btn" style="width:100%; text-align:center;">Manage Examination</a>
            <a href="/admin/campus" class="btn" style="width:100%; text-align:center;">Manage Campus</a>
            <a href="/admin/contact" class="btn" style="width:100%; text-align:center;">Manage Contact</a>
            <a href="/admin/courses" class="btn" style="width:100%; text-align:center;">Manage Courses</a>
        </div>
    </div>
    """
    event_panel_html = """
    <div class="card">
        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px; gap:12px; flex-wrap:wrap;">
            <h3 style="margin:0;">Manage Events from Dashboard</h3>
            <a href="/admin/events" class="btn" style="background:#10b981;">Open full event manager</a>
        </div>
        <form method="POST" enctype="multipart/form-data" style="display:grid; gap:8px; margin-bottom:16px;">
            <input type="hidden" name="action" value="create">
            <input type="text" name="title" class="form-control" placeholder="Event Title" required>
            <input type="text" name="category" class="form-control" placeholder="Category">
            <input type="date" name="date" class="form-control" placeholder="Event Date">
            <input type="file" name="image_file" class="form-control" accept="image/*">
            <input type="url" name="image" class="form-control" placeholder="Or paste image URL">
            <textarea name="excerpt" class="form-control" rows="3" placeholder="Short excerpt"></textarea>
            <input type="text" name="link_url" class="form-control" placeholder="Detail page URL">
            <button class="btn" type="submit">Publish Event</button>
        </form>
        {% for ev in events %}
        <div style="border:1px solid #e2e8f0; border-radius:10px; padding:12px; margin-bottom:10px; background:#0f172a;">
            <form method="POST" enctype="multipart/form-data" style="display:grid; gap:8px;">
                <input type="hidden" name="action" value="update">
                <input type="hidden" name="item_id" value="{{ ev.id }}">
                <input type="text" name="title" class="form-control" value="{{ ev.title }}">
                <input type="text" name="category" class="form-control" value="{{ ev.category }}">
                <input type="date" name="date" class="form-control" value="{{ ev.date }}">
                <input type="file" name="image_file" class="form-control" accept="image/*">
                <input type="url" name="image" class="form-control" value="{{ ev.image }}">
                <textarea name="excerpt" class="form-control" rows="3">{{ ev.excerpt }}</textarea>
                <input type="text" name="link_url" class="form-control" value="{{ ev.link_url }}">
                <div style="display:flex; gap:8px; flex-wrap:wrap;">
                    <button class="btn" type="submit">Save</button>
                    <button class="btn btn-danger" type="submit" name="remove" value="1">Delete</button>
                </div>
            </form>
        </div>
        {% endfor %}
    </div>
    """
    pending = 0
    for cadet_id, cadet_data in STUDENTS.items():
        for task in cadet_data["assignments"]:
            if task["status"] == "Submitted":
                pending += 1

    dashboard_content = render_template_string(
        dashboard_html,
        news_count=len(NEWS_ITEMS),
        about_count=len(ABOUT_SECTIONS),
        pending_tasks=pending,
        event_count=len(EVENTS_ITEMS),
        student_ids=available_students,
        course_ids=available_courses
    ) + render_template_string(event_panel_html, events=EVENTS_ITEMS)

    return render_admin_page(
        dashboard_content,
        active_page="admin_dashboard",
        page_title="Central Command Panel"
    )

# --- PUBLIC CMS CONTROLS (NEWS & ABOUT) ---
@app.route("/admin/news", methods=["GET", "POST"])
def admin_news():
    if request.method == "POST":
        action = request.form.get("action")
        if action == "create":
            NEWS_ITEMS.append({
                "id": max([item["id"] for item in NEWS_ITEMS]) + 1 if NEWS_ITEMS else 1,
                "title": request.form.get("title"),
                "content": request.form.get("content"),
                "image": save_uploaded_image(request.files.get("image_file"), request.form.get("image")) or "https://images.unsplash.com/photo-1541339907198-e08756dedf3f?auto=format&fit=crop&q=80&w=600",
                "link_text": request.form.get("link_text") or "Learn More",
                "link_url": request.form.get("link_url") or "#"
            })
            flash("News item successfully published.")
        elif action == "update":
            item_id = int(request.form.get("item_id", 0))
            target = next((item for item in NEWS_ITEMS if item["id"] == item_id), None)
            if target:
                uploaded_image = save_uploaded_image(request.files.get("image_file"), request.form.get("image"))
                target["title"] = request.form.get("title")
                target["content"] = request.form.get("content")
                target["image"] = uploaded_image or request.form.get("image") or target["image"]
                target["link_text"] = request.form.get("link_text") or "Learn More"
                target["link_url"] = request.form.get("link_url") or "#"
                flash("Article parameters stored successfully.")
        elif action == "delete" or request.form.get("remove") == "1":
            item_id = int(request.form.get("item_id", 0))
            NEWS_ITEMS[:] = [item for item in NEWS_ITEMS if item["id"] != item_id]
            flash("News article dropped successfully.")
        return redirect(url_for("admin_news"))

    news_panel_html = """
    <style>
        .news-entry-list { display: flex; flex-direction: column; gap: 16px; width: 100%; }
        .news-entry-card { width: 100%; box-sizing: border-box; border: 2px solid #e2e8f0; border-radius: 16px; padding: 18px; background: #ffffff; }
        .news-entry-card .preview-wrap { display: flex; gap: 16px; align-items: flex-start; margin-bottom: 12px; }
        .news-entry-card img { width: 120px; height: 80px; object-fit: cover; border-radius: 10px; border: 1px solid #e2e8f0; flex-shrink: 0; }
        .news-entry-card form { width: 100%; }
        @media (max-width: 768px) {
            .news-entry-card .preview-wrap { flex-direction: column; }
            .news-entry-card img { width: 100%; height: 160px; }
        }
    </style>
    <div class="card">
        <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 15px; gap: 12px; flex-wrap: wrap;">
            <h3 style="margin:0; border-bottom: none; padding-bottom: 0;">Dynamic News CMS</h3>
            <a href="/admin/news/add" class="btn" style="background: #10b981;">+ Add Live Article</a>
        </div>
        <form method="POST" enctype="multipart/form-data" style="display:grid; gap:12px; margin-bottom:20px;">
            <input type="hidden" name="action" value="create">
            <input type="text" name="title" class="form-control" placeholder="Article Header" required>
            <input type="file" name="image_file" class="form-control" accept="image/*">
            <input type="url" name="image" class="form-control" placeholder="Or paste image URL">
            <textarea name="content" class="form-control" rows="4" placeholder="Publication Body Text" required></textarea>
            <input type="text" name="link_text" class="form-control" placeholder="Action Button Text" required>
            <input type="text" name="link_url" class="form-control" placeholder="Action Button Redirection path" required>
            <button class="btn" type="submit">Publish Live</button>
        </form>
        <div class="news-entry-list">
            {% for item in news_items %}
            <div class="news-entry-card">
                <div class="preview-wrap">
                    <img src="{{ item.image }}" alt="{{ item.title }}">
                    <div style="width:100%;">
                        <h4 style="margin: 0 0 6px; color: #0f172a;">{{ item.title }}</h4>
                        <p style="margin: 0; color: #64748b; font-size: 13px;">{{ item.content[:140] }}{% if item.content|length > 140 %}...{% endif %}</p>
                    </div>
                </div>
                <form method="POST" enctype="multipart/form-data" style="display:grid; gap:8px;">
                    <input type="hidden" name="action" value="update">
                    <input type="hidden" name="item_id" value="{{ item.id }}">
                    <input type="text" name="title" class="form-control" value="{{ item.title }}" required>
                    <input type="file" name="image_file" class="form-control" accept="image/*">
                    <input type="url" name="image" class="form-control" value="{{ item.image }}" placeholder="Or paste image URL">
                    <textarea name="content" class="form-control" rows="4" required>{{ item.content }}</textarea>
                    <input type="text" name="link_text" class="form-control" value="{{ item.link_text }}" required>
                    <input type="text" name="link_url" class="form-control" value="{{ item.link_url }}" required>
                    <div style="display:flex; flex-wrap:wrap; gap:8px;">
                        <button class="btn" type="submit">Save</button>
                        <button class="btn btn-danger" type="submit" name="remove" value="1">Delete</button>
                        <input type="hidden" name="item_id" value="{{ item.id }}">
                    </div>
                </form>
            </div>
            {% endfor %}
        </div>
    </div>
    """
    return render_admin_page(render_template_string(news_panel_html, news_items=NEWS_ITEMS), active_page="admin_news", page_title="Manage News Portal")

@app.route("/admin/news/add", methods=["GET", "POST"])
def admin_news_add():
    if request.method == "POST":
        uploaded_image = save_uploaded_image(request.files.get("image_file"), request.form.get("image"))
        NEWS_ITEMS.append({
            "id": max([item["id"] for item in NEWS_ITEMS]) + 1 if NEWS_ITEMS else 1,
            "title": request.form.get("title"),
            "content": request.form.get("content"),
            "image": uploaded_image or "https://images.unsplash.com/photo-1541339907198-e08756dedf3f?auto=format&fit=crop&q=80&w=600",
            "link_text": request.form.get("link_text") or "Learn More",
            "link_url": request.form.get("link_url") or "#"
        })
        flash("News item successfully published.")
        return redirect(url_for("admin_news"))
    return render_admin_page("""
    <div class="card" style="max-width:650px; margin:0 auto; width:100%; box-sizing:border-box;">
        <h3>Publish News Post</h3>
        <form method="POST" enctype="multipart/form-data">
            <input type="text" name="title" class="form-control" placeholder="Article Header" required>
            <input type="file" name="image_file" class="form-control" accept="image/*">
            <input type="url" name="image" class="form-control" placeholder="Or paste image URL">
            <textarea name="content" class="form-control" rows="5" placeholder="Publication Body Text" required></textarea>
            <input type="text" name="link_text" class="form-control" placeholder="Action Button Text" required>
            <input type="text" name="link_url" class="form-control" placeholder="Action Button Redirection path" required>
            <button class="btn" type="submit">Publish Live</button>
        </form>
    </div>
    """, active_page="admin_news", page_title="Publish News Post")

@app.route("/admin/news/edit/<int:item_id>", methods=["GET", "POST"])
def admin_news_edit(item_id):
    target = next((i for i in NEWS_ITEMS if i["id"] == item_id), None)
    if request.method == "POST":
        uploaded_image = save_uploaded_image(request.files.get("image_file"), request.form.get("image"))
        target["title"] = request.form.get("title")
        target["content"] = request.form.get("content")
        target["image"] = uploaded_image or request.form.get("image") or target["image"]
        target["link_text"] = request.form.get("link_text")
        target["link_url"] = request.form.get("link_url")
        flash("Article parameters stored successfully.")
        return redirect(url_for("admin_news"))
    return render_admin_page(f"""
    <div class="card" style="max-width:650px; margin:0 auto; width:100%; box-sizing:border-box;">
        <h3>Modify News Entry</h3>
        <form method="POST" enctype="multipart/form-data">
            <input type="text" name="title" class="form-control" value="{target['title']}" required>
            <input type="file" name="image_file" class="form-control" accept="image/*">
            <input type="url" name="image" class="form-control" value="{target['image']}" placeholder="Or paste image URL">
            <textarea name="content" class="form-control" rows="5" required>{target['content']}</textarea>
            <input type="text" name="link_text" class="form-control" value="{target['link_text']}" required>
            <input type="text" name="link_url" class="form-control" value="{target['link_url']}" required>
            <button class="btn" type="submit">Save Changes</button>
        </form>
    </div>
    """, active_page="admin_news", page_title="Edit News Article")

@app.route("/admin/news/delete/<int:item_id>")
def admin_news_delete(item_id):
    global NEWS_ITEMS
    NEWS_ITEMS = [i for i in NEWS_ITEMS if i["id"] != item_id]
    flash("News article dropped successfully.")
    return redirect(url_for("admin_news"))


# --- ADMIN: Events Management ---
@app.route("/admin/events", methods=["GET", "POST"])
def admin_events():
    if request.method == "POST":
        action = request.form.get("action")
        if action == "create":
            uploaded = save_uploaded_image(request.files.get("image_file"), request.form.get("image"))
            EVENTS_ITEMS.append({
                "id": max([e["id"] for e in EVENTS_ITEMS]) + 1 if EVENTS_ITEMS else 1,
                "title": request.form.get("title"),
                "excerpt": request.form.get("excerpt"),
                "image": uploaded or request.form.get("image") or "",
                "category": request.form.get("category"),
                "date": request.form.get("date"),
                "link_url": request.form.get("link_url") or "#"
            })
            flash("Event published.")
        elif action == "update":
            eid = int(request.form.get("item_id", 0))
            ev = next((x for x in EVENTS_ITEMS if x["id"] == eid), None)
            if ev:
                uploaded = save_uploaded_image(request.files.get("image_file"), request.form.get("image"))
                ev["title"] = request.form.get("title")
                ev["excerpt"] = request.form.get("excerpt")
                ev["image"] = uploaded or request.form.get("image") or ev.get("image","")
                ev["category"] = request.form.get("category")
                ev["date"] = request.form.get("date")
                ev["link_url"] = request.form.get("link_url") or ev.get("link_url","#")
                flash("Event updated.")
        elif action == "delete" or request.form.get("remove") == "1":
            eid = int(request.form.get("item_id", 0))
            EVENTS_ITEMS[:] = [i for i in EVENTS_ITEMS if i["id"] != eid]
            flash("Event removed.")
        return redirect(url_for("admin_events"))

    events_panel = """
    <style>
        .event-entry-list { display: flex; flex-direction: column; gap: 16px; width: 100%; }
        .event-entry-card { width: 100%; box-sizing: border-box; border: 2px solid #e2e8f0; border-radius: 16px; padding: 18px; background: #ffffff; }
        .event-entry-card .preview-wrap { display: flex; gap: 16px; align-items: flex-start; margin-bottom: 12px; }
        .event-entry-card img { width: 120px; height: 80px; object-fit: cover; border-radius: 10px; border: 1px solid #e2e8f0; flex-shrink: 0; }
        .event-entry-card form { width: 100%; }
        @media (max-width: 768px) {
            .event-entry-card .preview-wrap { flex-direction: column; }
            .event-entry-card img { width: 100%; height: 160px; }
        }
    </style>
    <div class="card">
        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px;">
            <h3 style="margin:0;">Manage Upcoming Events</h3>
            <a href="/admin/events/add" class="btn" style="background:#10b981;">+ Add Event</a>
        </div>
        <form method="POST" enctype="multipart/form-data" style="display:grid; gap:8px; margin-bottom:16px;">
            <input type="hidden" name="action" value="create">
            <input type="text" name="title" class="form-control" placeholder="Event Title" required>
            <input type="text" name="category" class="form-control" placeholder="Category">
            <input type="date" name="date" class="form-control" placeholder="Event Date">
            <input type="file" name="image_file" class="form-control" accept="image/*">
            <input type="url" name="image" class="form-control" placeholder="Or paste image URL">
            <textarea name="excerpt" class="form-control" rows="3" placeholder="Short excerpt"></textarea>
            <input type="text" name="link_url" class="form-control" placeholder="Detail page URL">
            <button class="btn" type="submit">Publish Event</button>
        </form>
        <div class="event-entry-list">
            {% for ev in events %}
            <div class="event-entry-card">
                <div class="preview-wrap">
                    <img src="{{ ev.image }}" alt="{{ ev.title }}">
                    <div style="width:100%;">
                        <h4 style="margin: 0 0 6px; color: #0f172a;">{{ ev.title }}</h4>
                        <p style="margin: 0; color: #64748b; font-size: 13px;">{{ ev.excerpt[:120] }}{% if ev.excerpt|length > 120 %}...{% endif %}</p>
                    </div>
                </div>
                <form method="POST" enctype="multipart/form-data" style="display:grid; gap:8px;">
                    <input type="hidden" name="action" value="update">
                    <input type="hidden" name="item_id" value="{{ ev.id }}">
                    <input type="text" name="title" class="form-control" value="{{ ev.title }}">
                    <input type="text" name="category" class="form-control" value="{{ ev.category }}">
                    <input type="date" name="date" class="form-control" value="{{ ev.date }}">
                    <input type="file" name="image_file" class="form-control" accept="image/*">
                    <input type="url" name="image" class="form-control" value="{{ ev.image }}">
                    <textarea name="excerpt" class="form-control" rows="3">{{ ev.excerpt }}</textarea>
                    <input type="text" name="link_url" class="form-control" value="{{ ev.link_url }}">
                    <div style="display:flex; gap:8px; flex-wrap:wrap;">
                        <button class="btn" type="submit">Save</button>
                        <button class="btn btn-danger" type="submit" name="remove" value="1">Delete</button>
                    </div>
                </form>
            </div>
            {% endfor %}
        </div>
    </div>
    """
    return render_admin_page(render_template_string(events_panel, events=EVENTS_ITEMS), active_page="admin_events", page_title="Manage Events")

@app.route('/admin/events/add', methods=['GET','POST'])
def admin_events_add():
    if request.method == 'POST':
        uploaded = save_uploaded_image(request.files.get('image_file'), request.form.get('image'))
        EVENTS_ITEMS.append({
            'id': max([e['id'] for e in EVENTS_ITEMS])+1 if EVENTS_ITEMS else 1,
            'title': request.form.get('title'),
            'excerpt': request.form.get('excerpt'),
            'image': uploaded or request.form.get('image') or '',
            'category': request.form.get('category'),
            'date': request.form.get('date'),
            'link_url': request.form.get('link_url') or '#'
        })
        flash('Event added.')
        return redirect(url_for('admin_events'))
    return render_admin_page('''
    <div class="card" style="max-width:700px;margin:0 auto;">
        <h3>Add Event</h3>
        <form method="POST" enctype="multipart/form-data">
            <input type="text" name="title" class="form-control" placeholder="Title" required>
            <input type="text" name="category" class="form-control" placeholder="Category">
            <input type="date" name="date" class="form-control">
            <input type="file" name="image_file" class="form-control">
            <input type="url" name="image" class="form-control" placeholder="Or paste image URL">
            <textarea name="excerpt" class="form-control" rows="4" placeholder="Short excerpt"></textarea>
            <input type="text" name="link_url" class="form-control" placeholder="Detail URL">
            <button class="btn" type="submit">Add Event</button>
        </form>
    </div>
    ''', active_page='admin_events', page_title='Add Event')

@app.route('/admin/events/delete/<int:item_id>')
def admin_events_delete(item_id):
    global EVENTS_ITEMS
    EVENTS_ITEMS = [e for e in EVENTS_ITEMS if e['id'] != item_id]
    flash('Event removed.')
    return redirect(url_for('admin_events'))

# --- ADMIN: Research Management ---
@app.route('/admin/research', methods=['GET','POST'])
def admin_research():
    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'create':
            uploaded = save_uploaded_image(request.files.get('image_file'), request.form.get('image'))
            RESEARCH_ITEMS.append({
                'id': max([r['id'] for r in RESEARCH_ITEMS])+1 if RESEARCH_ITEMS else 1,
                'title': request.form.get('title'),
                'content': request.form.get('content'),
                'image': uploaded or request.form.get('image') or '',
                'link_url': request.form.get('link_url') or '#'
            })
            flash('Research item added.')
        elif action == 'update':
            rid = int(request.form.get('item_id',0))
            r = next((x for x in RESEARCH_ITEMS if x['id']==rid), None)
            if r:
                uploaded = save_uploaded_image(request.files.get('image_file'), request.form.get('image'))
                r['title'] = request.form.get('title')
                r['content'] = request.form.get('content')
                r['image'] = uploaded or request.form.get('image') or r.get('image','')
                r['link_url'] = request.form.get('link_url') or r.get('link_url','#')
                flash('Research item updated.')
        elif action == 'delete' or request.form.get('remove')=='1':
            rid = int(request.form.get('item_id',0))
            RESEARCH_ITEMS[:] = [i for i in RESEARCH_ITEMS if i['id'] != rid]
            flash('Research item removed.')
        return redirect(url_for('admin_research'))

    panel = """
    <div class="card">
        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px;">
            <h3 style="margin:0;">Manage Research Cards</h3>
            <a href="/admin/research/add" class="btn" style="background:#10b981;">+ Add Research</a>
        </div>
        <form method="POST" enctype="multipart/form-data" style="display:grid; gap:8px; margin-bottom:16px;">
            <input type="hidden" name="action" value="create">
            <input type="text" name="title" class="form-control" placeholder="Title" required>
            <input type="file" name="image_file" class="form-control" accept="image/*">
            <input type="url" name="image" class="form-control" placeholder="Or paste image URL">
            <textarea name="content" class="form-control" rows="4" placeholder="Content"></textarea>
            <input type="text" name="link_url" class="form-control" placeholder="Detail URL">
            <button class="btn" type="submit">Publish</button>
        </form>
        <table>
            <tr><th>Preview</th><th>Research Item</th></tr>
            {% for r in items %}
            <tr>
                <td><img src="{{ r.image }}" style="width:80px; height:50px; object-fit:cover; border-radius:4px;"></td>
                <td>
                    <form method="POST" enctype="multipart/form-data" style="display:grid; gap:8px;">
                        <input type="hidden" name="action" value="update">
                        <input type="hidden" name="item_id" value="{{ r.id }}">
                        <input type="text" name="title" class="form-control" value="{{ r.title }}">
                        <input type="file" name="image_file" class="form-control" accept="image/*">
                        <input type="url" name="image" class="form-control" value="{{ r.image }}">
                        <textarea name="content" class="form-control" rows="3">{{ r.content }}</textarea>
                        <input type="text" name="link_url" class="form-control" value="{{ r.link_url }}">
                        <div style="display:flex; gap:8px; flex-wrap:wrap;">
                            <button class="btn" type="submit">Save</button>
                            <button class="btn btn-danger" type="submit" name="remove" value="1">Delete</button>
                        </div>
                    </form>
                </td>
            </tr>
            {% endfor %}
        </table>
    </div>
    """
    return render_admin_page(render_template_string(panel, items=RESEARCH_ITEMS), active_page='admin_research', page_title='Manage Research')

@app.route('/admin/research/add', methods=['GET','POST'])
def admin_research_add():
    if request.method=='POST':
        uploaded = save_uploaded_image(request.files.get('image_file'), request.form.get('image'))
        RESEARCH_ITEMS.append({
            'id': max([r['id'] for r in RESEARCH_ITEMS])+1 if RESEARCH_ITEMS else 1,
            'title': request.form.get('title'),
            'content': request.form.get('content'),
            'image': uploaded or request.form.get('image') or '',
            'link_url': request.form.get('link_url') or '#'
        })
        flash('Research item added.')
        return redirect(url_for('admin_research'))
    return render_admin_page('''
    <div class="card" style="max-width:700px;margin:0 auto;">
        <h3>Add Research Card</h3>
        <form method="POST" enctype="multipart/form-data">
            <input type="text" name="title" class="form-control" placeholder="Title" required>
            <input type="file" name="image_file" class="form-control">
            <input type="url" name="image" class="form-control" placeholder="Or paste image URL">
            <textarea name="content" class="form-control" rows="4" placeholder="Content"></textarea>
            <input type="text" name="link_url" class="form-control" placeholder="Detail URL">
            <button class="btn" type="submit">Add</button>
        </form>
    </div>
    ''', active_page='admin_research', page_title='Add Research')

@app.route('/admin/research/delete/<int:item_id>')
def admin_research_delete(item_id):
    global RESEARCH_ITEMS
    RESEARCH_ITEMS = [r for r in RESEARCH_ITEMS if r['id'] != item_id]
    flash('Research item removed.')
    return redirect(url_for('admin_research'))

@app.route("/admin/about")
def admin_about():

    about_panel_html = """
    <div class="card">
        <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 15px; gap: 12px; flex-wrap: wrap;">
            <h3 style="margin:0; border-bottom: none; padding-bottom: 0;">Institutional Sections Listing</h3>
            <a href="/admin/about/add" class="btn" style="background: #10b981;">+ Add Live Section</a>
        </div>
        <div id="about-sections-scroll" style="overflow-x: auto; width: 100%;">
            <table style="min-width: 760px;">
                <tr>
                    <th>Preview</th>
                    <th>Title</th>
                    <th>Content Description</th>
                    <th style="width: 160px; text-align: right;">System Controls</th>
                </tr>
                {% for sec in sections %}
                <tr>
                    <td><img src="{{ sec.image }}" style="width: 80px; height: 50px; object-fit: cover; border-radius: 4px;"></td>
                    <td><strong>{{ sec.title }}</strong></td>
                    <td>{{ sec.content[:80] }}...</td>
                    <td style="text-align: right;">
                        <a href="/admin/about/edit/{{ sec.id }}" class="btn">Edit</a>
                        <a href="/admin/about/delete/{{ sec.id }}" class="btn btn-danger">Delete</a>
                    </td>
                </tr>
                {% endfor %}
            </table>
        </div>
    </div>
    <script>
        window.addEventListener('load', function() {
            if (window.innerWidth > 900) {
                var scroller = document.getElementById('about-sections-scroll');
                if (scroller) {
                    scroller.scrollLeft = scroller.scrollWidth;
                }
            }
        });
    </script>
    """
    return render_admin_page(render_template_string(about_panel_html, sections=ABOUT_SECTIONS), active_page="admin_about", page_title="Manage About Sections")

@app.route("/admin/about/add", methods=["GET", "POST"])
def admin_about_add():
    if request.method == "POST":
        uploaded_image = save_uploaded_image(request.files.get("image_file"), request.form.get("image"))
        ABOUT_SECTIONS.append({
            "id": max([sec["id"] for sec in ABOUT_SECTIONS]) + 1 if ABOUT_SECTIONS else 1,
            "title": request.form.get("title"),
            "content": request.form.get("content"),
            "image": uploaded_image or "https://images.unsplash.com/photo-1541339907198-e08756dedf3f?auto=format&fit=crop&q=80&w=600",
            "bullets": request.form.get("bullets") or ""
        })
        flash("About page sub-section successfully appended.")
        return redirect(url_for("admin_about"))
    return render_admin_page("""
    <div class="card" style="max-width:650px; margin:0 auto; width:100%; box-sizing:border-box;">
        <h3>Add About Section</h3>
        <form method="POST" enctype="multipart/form-data">
            <input type="text" name="title" class="form-control" placeholder="Section Header" required>
            <input type="file" name="image_file" class="form-control" accept="image/*">
            <input type="url" name="image" class="form-control" placeholder="Or paste image URL">
            <textarea name="content" class="form-control" rows="4" placeholder="Description content" required></textarea>
            <textarea name="bullets" class="form-control" rows="4" placeholder="Lists bullets (one item per row)"></textarea>
            <button class="btn" type="submit">Publish Section</button>
        </form>
    </div>
    """, active_page="admin_about", page_title="Publish About Section")

@app.route("/admin/about/edit/<int:sec_id>", methods=["GET", "POST"])
def admin_about_edit(sec_id):
    target = next((s for s in ABOUT_SECTIONS if s["id"] == sec_id), None)
    if request.method == "POST":
        uploaded_image = save_uploaded_image(request.files.get("image_file"), request.form.get("image"))
        target["title"] = request.form.get("title")
        target["content"] = request.form.get("content")
        target["image"] = uploaded_image or request.form.get("image") or target["image"]
        target["bullets"] = request.form.get("bullets")
        flash("Section configuration modified.")
        return redirect(url_for("admin_about"))
    return render_admin_page(f"""
    <div class="card" style="max-width:650px; margin:0 auto; width:100%; box-sizing:border-box;">
        <h3>Edit About Section Settings</h3>
        <form method="POST" enctype="multipart/form-data">
            <input type="text" name="title" class="form-control" value="{target['title']}" required>
            <input type="file" name="image_file" class="form-control" accept="image/*">
            <input type="url" name="image" class="form-control" value="{target['image']}" placeholder="Or paste image URL">
            <textarea name="content" class="form-control" rows="4" required>{target['content']}</textarea>
            <textarea name="bullets" class="form-control" rows="4">{target['bullets']}</textarea>
            <button class="btn" type="submit">Save Changes</button>
        </form>
    </div>
    """, active_page="admin_about", page_title="Edit About Section")

@app.route("/admin/about/delete/<int:sec_id>")
def admin_about_delete(sec_id):
    global ABOUT_SECTIONS
    ABOUT_SECTIONS = [s for s in ABOUT_SECTIONS if s["id"] != sec_id]
    flash("Section removed successfully.")
    return redirect(url_for("admin_about"))

@app.route("/admin/home", methods=["GET", "POST"])
def admin_home():
    if request.method == "POST":
        action = request.form.get("action")
        if action == "update_hero":
            HOME_PAGE["hero_title"] = request.form.get("hero_title")
            HOME_PAGE["hero_subtitle"] = request.form.get("hero_subtitle")
            HOME_PAGE["hero_cta_text"] = request.form.get("hero_cta_text")
            HOME_PAGE["hero_cta_url"] = request.form.get("hero_cta_url")
            HOME_PAGE["hero_secondary_text"] = request.form.get("hero_secondary_text")
            if request.form.get("hero_image_remove") == "on":
                HOME_PAGE["hero_image"] = ""
            else:
                uploaded_hero_image = save_uploaded_image(request.files.get("hero_image_file"), request.form.get("hero_image"))
                HOME_PAGE["hero_image"] = uploaded_hero_image or request.form.get("hero_image") or HOME_PAGE.get("hero_image", "")
            flash("Home hero content updated.")
        elif action == "add_section":
            HOME_PAGE["sections"].append({
                "id": max([item["id"] for item in HOME_PAGE["sections"]]) + 1 if HOME_PAGE["sections"] else 1,
                "title": request.form.get("title"),
                "content": request.form.get("content"),
                "image": save_uploaded_image(request.files.get("image_file"), request.form.get("image")),
                "link_text": request.form.get("link_text"),
                "link_url": request.form.get("link_url")
            })
            flash("New home section added.")
        elif action == "update_section":
            sec_id = int(request.form.get("section_id", 0))
            target = next((s for s in HOME_PAGE["sections"] if s["id"] == sec_id), None)
            if target:
                target["title"] = request.form.get("title")
                target["content"] = request.form.get("content")
                target["image"] = save_uploaded_image(request.files.get("image_file"), request.form.get("image"))
                target["link_text"] = request.form.get("link_text")
                target["link_url"] = request.form.get("link_url")
                flash("Home section updated.")
        elif action == "delete_section":
            sec_id = int(request.form.get("section_id", 0))
            HOME_PAGE["sections"] = [s for s in HOME_PAGE["sections"] if s["id"] != sec_id]
            flash("Home section deleted.")
        elif action == "add_stat":
            HOME_PAGE["stats"].append({
                "id": max([item["id"] for item in HOME_PAGE["stats"]]) + 1 if HOME_PAGE["stats"] else 1,
                "label": request.form.get("label"),
                "value": request.form.get("value")
            })
            flash("Home stat added.")
        elif action == "update_stat":
            stat_id = int(request.form.get("stat_id", 0))
            target = next((s for s in HOME_PAGE["stats"] if s["id"] == stat_id), None)
            if target:
                target["label"] = request.form.get("label")
                target["value"] = request.form.get("value")
                flash("Home stat updated.")
        elif action == "delete_stat":
            stat_id = int(request.form.get("stat_id", 0))
            HOME_PAGE["stats"] = [s for s in HOME_PAGE["stats"] if s["id"] != stat_id]
            flash("Home stat deleted.")
        return redirect(url_for("admin_home"))

    home_admin_html = """
    <div class="card">
        <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px; margin-bottom:15px;">
            <h3 style="margin:0;">Manage Home Page</h3>
        </div>
        <form method="POST" enctype="multipart/form-data" style="display:grid; gap:12px; margin-bottom:24px;">
            <input type="hidden" name="action" value="update_hero">
            <h4 style="margin:0 0 8px 0;">Hero Content</h4>
            <input type="text" name="hero_title" class="form-control" value="{{ home.hero_title }}" placeholder="Hero Title" required>
            <textarea name="hero_subtitle" class="form-control" rows="3" placeholder="Hero subtitle">{{ home.hero_subtitle }}</textarea>
            <input type="text" name="hero_cta_text" class="form-control" value="{{ home.hero_cta_text }}" placeholder="Primary CTA text">
            <input type="text" name="hero_cta_url" class="form-control" value="{{ home.hero_cta_url }}" placeholder="Primary CTA URL">
            <input type="text" name="hero_secondary_text" class="form-control" value="{{ home.hero_secondary_text }}" placeholder="Secondary CTA text">
            <div style="display:grid; gap:10px;">
                <label style="font-weight:700; margin:0;">Home Hero Background Image</label>
                <input type="file" name="hero_image_file" class="form-control" accept="image/*">
                <input type="url" name="hero_image" class="form-control" value="{{ home.hero_image }}" placeholder="Or paste image URL">
                <label style="display:flex; align-items:center; gap:10px; font-size:14px;"><input type="checkbox" name="hero_image_remove"> Remove current image</label>
                {% if home.hero_image %}
                <div style="border:1px solid rgba(15,23,42,0.12); border-radius:16px; overflow:hidden; max-width:360px;">
                    <div style="padding:10px; background:#f8fafc; color:#334155; font-size:13px;">Current hero image preview</div>
                    <img src="{{ home.hero_image }}" alt="Hero image preview" style="width:100%; display:block; object-fit:cover; height:180px;">
                </div>
                {% endif %}
            </div>
            <button class="btn" type="submit">Save Hero</button>
        </form>

        <div style="display:grid; gap:20px;">
            <div class="card" style="background:#0f172a;">
                <h4 style="color:#3b82f6;">Home Sections</h4>
                <form method="POST" enctype="multipart/form-data" style="display:grid; gap:12px; margin-bottom:18px;">
                    <input type="hidden" name="action" value="add_section">
                    <input type="text" name="title" class="form-control" placeholder="Section Title" required>
                    <textarea name="content" class="form-control" rows="3" placeholder="Section content"></textarea>
                    <input type="file" name="image_file" class="form-control" accept="image/*">
                    <input type="text" name="image" class="form-control" placeholder="Or paste image URL">
                    <input type="text" name="link_text" class="form-control" placeholder="Link text">
                    <input type="text" name="link_url" class="form-control" placeholder="Link URL">
                    <button class="btn" type="submit">Add Section</button>
                </form>
                <div class="home-section-list">
                    {% for section in home.sections %}
                    <div class="home-section-card">
                        <h5>{{ section.title }}</h5>
                        <p>{{ section.content[:80] }}{% if section.content|length > 80 %}...{% endif %}</p>
                        <form method="POST" enctype="multipart/form-data" style="display:grid; gap:8px;">
                            <input type="hidden" name="action" value="update_section">
                            <input type="hidden" name="section_id" value="{{ section.id }}">
                            <input type="text" name="title" class="form-control" value="{{ section.title }}">
                            <textarea name="content" class="form-control" rows="2">{{ section.content }}</textarea>
                            <input type="file" name="image_file" class="form-control" accept="image/*">
                            <div style="margin-top:8px; border:2px solid #334155; border-radius:14px; padding:16px; background:#ffffff; box-sizing:border-box;">
                                <div style="display:flex; gap:12px; align-items:flex-start; flex-wrap:wrap; margin-bottom:10px;">
                                    {% if section.image %}
                                    <img src="{{ section.image }}" alt="{{ section.title }} image preview" style="width: 120px; height: 72px; object-fit: cover; border-radius: 8px; border: 1px solid #e2e8f0;">
                                    {% else %}
                                    <div style="width: 120px; height: 72px; display:flex; align-items:center; justify-content:center; border-radius:8px; border:1px dashed #cbd5e1; color:#64748b; font-size:13px; text-align:center; background:#f8fafc;">No image</div>
                                    {% endif %}
                                    <div style="min-width: 180px; flex:1;">
                                        <strong style="display:block; margin-bottom:4px; color:#0f172a;">Section image preview</strong>
                                        <span style="color:#475569; font-size:13px;">{{ section.title or 'Home section image' }}</span>
                                    </div>
                                </div>
                            </div>
                            <input type="text" name="image" class="form-control" value="{{ section.image }}" placeholder="Or image URL">
                            <input type="text" name="link_text" class="form-control" value="{{ section.link_text }}">
                            <input type="text" name="link_url" class="form-control" value="{{ section.link_url }}">
                            <div style="display:flex; gap:8px; flex-wrap:wrap;"><button class="btn" type="submit">Save</button><button class="btn btn-danger" type="submit" name="action" value="delete_section">Delete</button></div>
                        </form>
                    </div>
                    {% endfor %}
                </div>
            </div>

            <div class="card" style="background:#0f172a;">
                <h4 style="color:#3b82f6;">Home Stats</h4>
                <form method="POST" style="display:grid; gap:12px; margin-bottom:18px;">
                    <input type="hidden" name="action" value="add_stat">
                    <input type="text" name="value" class="form-control" placeholder="Stat Value" required>
                    <input type="text" name="label" class="form-control" placeholder="Stat Label" required>
                    <button class="btn" type="submit">Add Stat</button>
                </form>
                <div class="home-stat-list">
                    {% for stat in home.stats %}
                    <div class="home-stat-card">
                        <div style="display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap;">
                            <div>
                                <strong style="display:block; font-size:16px; color:#0f172a;">{{ stat.value }}</strong>
                                <span style="color:#475569; font-size:13px;">{{ stat.label }}</span>
                            </div>
                            <form method="POST" style="display:flex; gap:8px; flex-wrap:wrap; align-items:center; margin:0;">
                                <input type="hidden" name="action" value="delete_stat">
                                <input type="hidden" name="stat_id" value="{{ stat.id }}">
                                <button class="btn btn-danger" type="submit">Delete</button>
                            </form>
                        </div>
                    </div>
                    {% endfor %}
                </div>
            </div>
        </div>
    </div>
    """
    return render_admin_page(render_template_string(home_admin_html, home=HOME_PAGE), active_page="admin_home", page_title="Manage Home Page")

@app.route("/admin/gallery", methods=["GET", "POST"])
def admin_gallery():
    if request.method == "POST":
        action = request.form.get("action")
        upload_file = request.files.get("image_file")
        if action == "create":
            image_url = request.form.get("image") or ""
            if upload_file and getattr(upload_file, "filename", None):
                image_url = save_uploaded_image(upload_file, fallback_url=image_url)
            if not image_url:
                flash("Please provide an image URL or upload a file.")
            else:
                GALLERY_IMAGES.append({
                    "id": max([item["id"] for item in GALLERY_IMAGES]) + 1 if GALLERY_IMAGES else 1,
                    "image": image_url,
                    "caption": request.form.get("caption")
                })
                flash("Gallery image added.")
        elif action == "update":
            item_id = int(request.form.get("item_id", 0))
            item = next((i for i in GALLERY_IMAGES if i["id"] == item_id), None)
            if item:
                new_image = request.form.get("image") or item["image"]
                if upload_file and getattr(upload_file, "filename", None):
                    new_image = save_uploaded_image(upload_file, fallback_url=new_image)
                item["image"] = new_image
                item["caption"] = request.form.get("caption") or item["caption"]
                flash("Gallery image updated.")
        elif action == "delete":
            item_id = int(request.form.get("item_id", 0))
            GALLERY_IMAGES[:] = [i for i in GALLERY_IMAGES if i["id"] != item_id]
            flash("Gallery image deleted.")
        return redirect(url_for("admin_gallery"))

    gallery_admin_html = """
    <div class="card">
        <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px; margin-bottom:15px;">
            <h3 style="margin:0;">Manage Gallery</h3>
        </div>
        <form method="POST" enctype="multipart/form-data" style="display:grid; gap:12px; margin-bottom:20px;">
            <input type="hidden" name="action" value="create">
            <input type="url" name="image" class="form-control" placeholder="Image URL">
            <input type="file" name="image_file" class="form-control" accept="image/*">
            <input type="text" name="caption" class="form-control" placeholder="Image caption" required>
            <button class="btn" type="submit">Add Gallery Image</button>
        </form>
        <div style="display:flex; flex-direction:column; gap:12px; width:100%;">
            {% for item in items %}
            <div style="border:2px solid #334155; border-radius:14px; padding:16px; background:#ffffff; box-sizing:border-box;">
                <div style="display:flex; gap:12px; align-items:flex-start; flex-wrap:wrap; margin-bottom:10px;">
                    <img src="{{ item.image }}" style="width: 120px; height: 72px; object-fit: cover; border-radius: 8px; border: 1px solid #e2e8f0;">
                    <div style="min-width: 180px; flex:1;">
                        <strong style="display:block; margin-bottom:4px; color:#0f172a;">{{ item.caption }}</strong>
                        <span style="color:#475569; font-size:13px;">Gallery item {{ item.id }}</span>
                    </div>
                </div>
                <div style="display:flex; gap:8px; flex-wrap:wrap; align-items:flex-start;">
                    <form method="POST" enctype="multipart/form-data" style="display:grid; gap:8px; width:100%;">
                        <input type="hidden" name="action" value="update">
                        <input type="hidden" name="item_id" value="{{ item.id }}">
                        <input type="url" name="image" class="form-control" value="{{ item.image }}" placeholder="Image URL">
                        <input type="file" name="image_file" class="form-control" accept="image/*">
                        <input type="text" name="caption" class="form-control" value="{{ item.caption }}" placeholder="Caption">
                        <div style="display:flex; gap:8px; flex-wrap:wrap;">
                            <button class="btn" type="submit" name="action" value="update">Save</button>
                            <button class="btn btn-danger" type="submit" name="action" value="delete">Delete</button>
                        </div>
                    </form>
                </div>
            </div>
            {% endfor %}
        </div>
    </div>
    """
    return render_admin_page(render_template_string(gallery_admin_html, items=GALLERY_IMAGES), active_page="admin_gallery", page_title="Manage Gallery")

@app.route("/admin/admission", methods=["GET", "POST"])
def admin_admission():
    if request.method == "POST":
        ADMISSION_PAGE["title"] = request.form.get("title")
        ADMISSION_PAGE["body"] = request.form.get("body")
        ADMISSION_PAGE["cta_text"] = request.form.get("cta_text")
        ADMISSION_PAGE["cta_url"] = request.form.get("cta_url")
        flash("Admission page updated.")
        return redirect(url_for("admin_admission"))

    admission_admin_html = """
    <div class="card">
        <h3>Manage Admission Page</h3>
        <form method="POST" style="display:grid; gap:12px;">
            <input type="text" name="title" class="form-control" value="{{ page.title }}" placeholder="Page title" required>
            <textarea name="body" class="form-control" rows="4" placeholder="Page body">{{ page.body }}</textarea>
            <input type="text" name="cta_text" class="form-control" value="{{ page.cta_text }}" placeholder="CTA text">
            <input type="text" name="cta_url" class="form-control" value="{{ page.cta_url }}" placeholder="CTA URL">
            <button class="btn" type="submit">Save Admission Page</button>
        </form>
    </div>
    """
    return render_admin_page(render_template_string(admission_admin_html, page=ADMISSION_PAGE), active_page="admin_admission", page_title="Manage Admission")

@app.route("/admin/academics", methods=["GET", "POST"])
def admin_academics():
    if request.method == "POST":
        action = request.form.get("action")
        if action == "update_hero":
            ACADEMICS_PAGE["hero_title"] = request.form.get("hero_title")
            ACADEMICS_PAGE["hero_body"] = request.form.get("hero_body")
            ACADEMICS_PAGE["hero_cta_primary"]["text"] = request.form.get("hero_cta_primary_text")
            ACADEMICS_PAGE["hero_cta_primary"]["url"] = request.form.get("hero_cta_primary_url")
            ACADEMICS_PAGE["hero_cta_secondary"]["text"] = request.form.get("hero_cta_secondary_text")
            ACADEMICS_PAGE["hero_cta_secondary"]["url"] = request.form.get("hero_cta_secondary_url")
            flash("Academics hero updated.")
        elif action == "add_overview":
            ACADEMICS_PAGE["overview_cards"].append({
                "id": max([item["id"] for item in ACADEMICS_PAGE["overview_cards"]]) + 1 if ACADEMICS_PAGE["overview_cards"] else 1,
                "title": request.form.get("title"),
                "body": request.form.get("body")
            })
            flash("Overview card added.")
        elif action == "delete_overview":
            card_id = int(request.form.get("card_id", 0))
            ACADEMICS_PAGE["overview_cards"] = [c for c in ACADEMICS_PAGE["overview_cards"] if c["id"] != card_id]
            flash("Overview card deleted.")
        elif action == "add_feature":
            ACADEMICS_PAGE["feature_items"].append({
                "id": max([item["id"] for item in ACADEMICS_PAGE["feature_items"]]) + 1 if ACADEMICS_PAGE["feature_items"] else 1,
                "title": request.form.get("title"),
                "body": request.form.get("body")
            })
            flash("Feature item added.")
        elif action == "delete_feature":
            feature_id = int(request.form.get("feature_id", 0))
            ACADEMICS_PAGE["feature_items"] = [f for f in ACADEMICS_PAGE["feature_items"] if f["id"] != feature_id]
            flash("Feature item deleted.")
        elif action == "add_stat":
            ACADEMICS_PAGE["stats"].append({
                "id": max([item["id"] for item in ACADEMICS_PAGE["stats"]]) + 1 if ACADEMICS_PAGE["stats"] else 1,
                "value": request.form.get("value"),
                "label": request.form.get("label")
            })
            flash("Academic stat added.")
        elif action == "delete_stat":
            stat_id = int(request.form.get("stat_id", 0))
            ACADEMICS_PAGE["stats"] = [s for s in ACADEMICS_PAGE["stats"] if s["id"] != stat_id]
            flash("Academic stat deleted.")
        elif action == "add_program":
            ACADEMICS_PAGE["program_cards"].append({
                "id": max([item["id"] for item in ACADEMICS_PAGE["program_cards"]]) + 1 if ACADEMICS_PAGE["program_cards"] else 1,
                "title": request.form.get("title"),
                "body": request.form.get("body"),
                "tag": request.form.get("tag")
            })
            flash("Program card added.")
        elif action == "delete_program":
            program_id = int(request.form.get("program_id", 0))
            ACADEMICS_PAGE["program_cards"] = [p for p in ACADEMICS_PAGE["program_cards"] if p["id"] != program_id]
            flash("Program card deleted.")
        return redirect(url_for("admin_academics"))

    academics_admin_html = """
    <div class="card">
        <h3>Manage Academics Page</h3>
        <form method="POST" style="display:grid; gap:12px; margin-bottom:24px;">
            <input type="hidden" name="action" value="update_hero">
            <h4 style="margin:0 0 8px 0;">Hero Section</h4>
            <input type="text" name="hero_title" class="form-control" value="{{ page.hero_title }}" placeholder="Hero title" required>
            <textarea name="hero_body" class="form-control" rows="3" placeholder="Hero body">{{ page.hero_body }}</textarea>
            <input type="text" name="hero_cta_primary_text" class="form-control" value="{{ page.hero_cta_primary.text }}" placeholder="Primary CTA text">
            <input type="text" name="hero_cta_primary_url" class="form-control" value="{{ page.hero_cta_primary.url }}" placeholder="Primary CTA URL">
            <input type="text" name="hero_cta_secondary_text" class="form-control" value="{{ page.hero_cta_secondary.text }}" placeholder="Secondary CTA text">
            <input type="text" name="hero_cta_secondary_url" class="form-control" value="{{ page.hero_cta_secondary.url }}" placeholder="Secondary CTA URL">
            <button class="btn" type="submit">Save Hero</button>
        </form>
        <div style="display:grid; gap:18px;">
            <div class="card" style="background:#0f172a;">
                <h4 style="color:#3b82f6;">Overview Cards</h4>
                <form method="POST" style="display:grid; gap:12px; margin-bottom:18px;">
                    <input type="hidden" name="action" value="add_overview">
                    <input type="text" name="title" class="form-control" placeholder="Card title" required>
                    <textarea name="body" class="form-control" rows="2" placeholder="Card body"></textarea>
                    <button class="btn" type="submit">Add Overview Card</button>
                </form>
                <table>
                    <tr><th>Title</th><th>Actions</th></tr>
                    {% for card in page.overview_cards %}
                    <tr>
                        <td>{{ card.title }}</td>
                        <td class="academics-actions-cell">
                            <form method="POST">
                                <input type="hidden" name="action" value="delete_overview">
                                <input type="hidden" name="card_id" value="{{ card.id }}">
                                <button class="btn btn-danger" type="submit">Delete</button>
                            </form>
                        </td>
                    </tr>
                    {% endfor %}
                </table>
            </div>
            <div class="card" style="background:#0f172a;">
                <h4 style="color:#3b82f6;">Feature Items</h4>
                <form method="POST" style="display:grid; gap:12px; margin-bottom:18px;">
                    <input type="hidden" name="action" value="add_feature">
                    <input type="text" name="title" class="form-control" placeholder="Feature title" required>
                    <textarea name="body" class="form-control" rows="2" placeholder="Feature body"></textarea>
                    <button class="btn" type="submit">Add Feature Item</button>
                </form>
                <table>
                    <tr><th>Title</th><th>Actions</th></tr>
                    {% for feature in page.feature_items %}
                    <tr>
                        <td>{{ feature.title }}</td>
                        <td class="academics-actions-cell"><form method="POST"><input type="hidden" name="action" value="delete_feature"><input type="hidden" name="feature_id" value="{{ feature.id }}"><button class="btn btn-danger" type="submit">Delete</button></form></td>
                    </tr>
                    {% endfor %}
                </table>
            </div>
            <div class="card" style="background:#0f172a;">
                <h4 style="color:#3b82f6;">Academic Stats</h4>
                <form method="POST" style="display:grid; gap:12px; margin-bottom:18px;">
                    <input type="hidden" name="action" value="add_stat">
                    <input type="text" name="value" class="form-control" placeholder="Stat value" required>
                    <input type="text" name="label" class="form-control" placeholder="Stat label" required>
                    <button class="btn" type="submit">Add Stat</button>
                </form>
                <table>
                    <tr><th>Value</th><th>Label</th><th>Actions</th></tr>
                    {% for stat in page.stats %}
                    <tr>
                        <td>{{ stat.value }}</td>
                        <td>{{ stat.label }}</td>
                        <td class="academics-actions-cell"><form method="POST"><input type="hidden" name="action" value="delete_stat"><input type="hidden" name="stat_id" value="{{ stat.id }}"><button class="btn btn-danger" type="submit">Delete</button></form></td>
                    </tr>
                    {% endfor %}
                </table>
            </div>
            <div class="card" style="background:#0f172a;">
                <h4 style="color:#3b82f6;">Program Cards</h4>
                <form method="POST" style="display:grid; gap:12px; margin-bottom:18px;">
                    <input type="hidden" name="action" value="add_program">
                    <input type="text" name="title" class="form-control" placeholder="Program title" required>
                    <textarea name="body" class="form-control" rows="2" placeholder="Program body"></textarea>
                    <input type="text" name="tag" class="form-control" placeholder="Program tag" required>
                    <button class="btn" type="submit">Add Program Card</button>
                </form>
                <table>
                    <tr><th>Title</th><th>Tag</th><th>Actions</th></tr>
                    {% for program in page.program_cards %}
                    <tr>
                        <td>{{ program.title }}</td>
                        <td>{{ program.tag }}</td>
                        <td class="academics-actions-cell"><form method="POST"><input type="hidden" name="action" value="delete_program"><input type="hidden" name="program_id" value="{{ program.id }}"><button class="btn btn-danger" type="submit">Delete</button></form></td>
                    </tr>
                    {% endfor %}
                </table>
            </div>
        </div>
    </div>
    """
    return render_admin_page(render_template_string(academics_admin_html, page=ACADEMICS_PAGE), active_page="admin_academics", page_title="Manage Academics")

@app.route("/admin/examination", methods=["GET", "POST"])
def admin_examination():
    if request.method == "POST":
        EXAMINATION_PAGE["title"] = request.form.get("title")
        EXAMINATION_PAGE["body"] = request.form.get("body")
        flash("Examination page updated.")
        return redirect(url_for("admin_examination"))

    examination_admin_html = """
    <div class="card">
        <h3>Manage Examination Page</h3>
        <form method="POST" style="display:grid; gap:12px;">
            <input type="text" name="title" class="form-control" value="{{ page.title }}" placeholder="Page title" required>
            <textarea name="body" class="form-control" rows="5" placeholder="Page body">{{ page.body }}</textarea>
            <button class="btn" type="submit">Save Examination Page</button>
        </form>
    </div>
    """
    return render_admin_page(render_template_string(examination_admin_html, page=EXAMINATION_PAGE), active_page="admin_examination", page_title="Manage Examination")

@app.route("/admin/campus", methods=["GET", "POST"])
def admin_campus():
    if request.method == "POST":
        action = request.form.get("action")
        if action == "update_hero":
            CAMPUS_PAGE["hero_title"] = request.form.get("hero_title")
            CAMPUS_PAGE["hero_body"] = request.form.get("hero_body")
            flash("Campus hero updated.")
        elif action == "update_intro":
            CAMPUS_PAGE["intro"]["eyebrow"] = request.form.get("intro_eyebrow")
            CAMPUS_PAGE["intro"]["title"] = request.form.get("intro_title")
            CAMPUS_PAGE["intro"]["body"] = request.form.get("intro_body")
            flash("Campus intro updated.")
        elif action == "update_quote":
            CAMPUS_PAGE["quote"]["title"] = request.form.get("quote_title")
            CAMPUS_PAGE["quote"]["body"] = request.form.get("quote_body")
            flash("Campus quote updated.")
        elif action == "add_facility":
            CAMPUS_PAGE["facilities"].append({
                "id": max([item["id"] for item in CAMPUS_PAGE["facilities"]]) + 1 if CAMPUS_PAGE["facilities"] else 1,
                "title": request.form.get("title"),
                "body": request.form.get("body")
            })
            flash("Campus facility added.")
        elif action == "delete_facility":
            facility_id = int(request.form.get("facility_id", 0))
            CAMPUS_PAGE["facilities"] = [f for f in CAMPUS_PAGE["facilities"] if f["id"] != facility_id]
            flash("Campus facility deleted.")
        elif action == "add_checkpoint":
            CAMPUS_PAGE["checkpoints"].append(request.form.get("checkpoint"))
            flash("Campus checkpoint added.")
        elif action == "delete_checkpoint":
            checkpoint_index = int(request.form.get("checkpoint_id", 0))
            CAMPUS_PAGE["checkpoints"] = [c for idx, c in enumerate(CAMPUS_PAGE["checkpoints"]) if idx != checkpoint_index]
            flash("Campus checkpoint deleted.")
        return redirect(url_for("admin_campus"))

    campus_admin_html = """
    <div class="card">
        <h3>Manage Campus Page</h3>
        <form method="POST" style="display:grid; gap:12px; margin-bottom:24px;">
            <input type="hidden" name="action" value="update_hero">
            <h4 style="margin:0 0 8px 0;">Hero Section</h4>
            <input type="text" name="hero_title" class="form-control" value="{{ page.hero_title }}" placeholder="Hero title" required>
            <textarea name="hero_body" class="form-control" rows="3" placeholder="Hero body">{{ page.hero_body }}</textarea>
            <button class="btn" type="submit">Save Campus Hero</button>
        </form>
        <form method="POST" style="display:grid; gap:12px; margin-bottom:24px;">
            <input type="hidden" name="action" value="update_intro">
            <h4 style="margin:0 0 8px 0;">Intro Section</h4>
            <input type="text" name="intro_eyebrow" class="form-control" value="{{ page.intro.eyebrow }}" placeholder="Eyebrow text">
            <input type="text" name="intro_title" class="form-control" value="{{ page.intro.title }}" placeholder="Intro title">
            <textarea name="intro_body" class="form-control" rows="3" placeholder="Intro body">{{ page.intro.body }}</textarea>
            <button class="btn" type="submit">Save Intro</button>
        </form>
        <form method="POST" style="display:grid; gap:12px; margin-bottom:24px;">
            <input type="hidden" name="action" value="update_quote">
            <h4 style="margin:0 0 8px 0;">Quote Section</h4>
            <input type="text" name="quote_title" class="form-control" value="{{ page.quote.title }}" placeholder="Quote title">
            <textarea name="quote_body" class="form-control" rows="3" placeholder="Quote body">{{ page.quote.body }}</textarea>
            <button class="btn" type="submit">Save Quote</button>
        </form>
        <div style="display:grid; gap:20px;">
            <div class="card" style="background:#0f172a;">
                <h4 style="color:#3b82f6;">Facilities</h4>
                <form method="POST" style="display:grid; gap:12px; margin-bottom:18px;">
                    <input type="hidden" name="action" value="add_facility">
                    <input type="text" name="title" class="form-control" placeholder="Facility title" required>
                    <textarea name="body" class="form-control" rows="2" placeholder="Facility description"></textarea>
                    <button class="btn" type="submit">Add Facility</button>
                </form>
                <table>
                    <tr><th>Title</th><th>Actions</th></tr>
                    {% for item in page.facilities %}
                    <tr>
                        <td>{{ item.title }}</td>
                        <td style="white-space: nowrap;"><form method="POST"><input type="hidden" name="action" value="delete_facility"><input type="hidden" name="facility_id" value="{{ item.id }}"><button class="btn btn-danger" type="submit">Delete</button></form></td>
                    </tr>
                    {% endfor %}
                </table>
            </div>
            <div class="card" style="background:#0f172a;">
                <h4 style="color:#3b82f6;">Checkpoints</h4>
                <form method="POST" style="display:grid; gap:12px; margin-bottom:18px;">
                    <input type="hidden" name="action" value="add_checkpoint">
                    <input type="text" name="checkpoint" class="form-control" placeholder="Checkpoint text" required>
                    <button class="btn" type="submit">Add Checkpoint</button>
                </form>
                <table>
                    <tr><th>Checkpoint</th><th>Actions</th></tr>
                    {% for checkpoint in page.checkpoints %}
                    <tr>
                        <td>{{ checkpoint }}</td>
                        <td style="white-space: nowrap;"><form method="POST"><input type="hidden" name="action" value="delete_checkpoint"><input type="hidden" name="checkpoint_id" value="{{ loop.index0 }}"><button class="btn btn-danger" type="submit">Delete</button></form></td>
                    </tr>
                    {% endfor %}
                </table>
            </div>
        </div>
    </div>
    """
    return render_admin_page(render_template_string(campus_admin_html, page=CAMPUS_PAGE), active_page="admin_campus", page_title="Manage Campus")

@app.route("/admin/contact", methods=["GET", "POST"])
def admin_contact():
    if request.method == "POST":
        CONTACT_PAGE["intro_title"] = request.form.get("intro_title")
        CONTACT_PAGE["intro_body"] = request.form.get("intro_body")
        CONTACT_PAGE["email"] = request.form.get("email")
        CONTACT_PAGE["phone"] = request.form.get("phone")
        CONTACT_PAGE["address"] = request.form.get("address")
        CONTACT_PAGE["message_prompt"] = request.form.get("message_prompt")
        CONTACT_PAGE["message_note"] = request.form.get("message_note")
        flash("Contact page updated.")
        return redirect(url_for("admin_contact"))

    contact_admin_html = """
    <div class="card">
        <h3>Manage Contact Page</h3>
        <form method="POST" style="display:grid; gap:12px;">
            <input type="text" name="intro_title" class="form-control" value="{{ page.intro_title }}" placeholder="Intro title" required>
            <textarea name="intro_body" class="form-control" rows="3" placeholder="Intro body">{{ page.intro_body }}</textarea>
            <input type="email" name="email" class="form-control" value="{{ page.email }}" placeholder="Email">
            <input type="text" name="phone" class="form-control" value="{{ page.phone }}" placeholder="Phone number">
            <input type="text" name="address" class="form-control" value="{{ page.address }}" placeholder="Address">
            <input type="text" name="message_prompt" class="form-control" value="{{ page.message_prompt }}" placeholder="Message form title">
            <textarea name="message_note" class="form-control" rows="3" placeholder="Message note">{{ page.message_note }}</textarea>
            <button class="btn" type="submit">Save Contact Page</button>
        </form>
    </div>
    """
    return render_admin_page(render_template_string(contact_admin_html, page=CONTACT_PAGE), active_page="admin_contact", page_title="Manage Contact")

# --- CURRICULA & MATERIALS (COURSEWARE MANAGEMENT) ---
@app.route("/admin/courses", methods=["GET", "POST"])
def admin_courses():
    global COURSES
    if request.method == "POST":
        action = request.form.get("action")
        course_id = request.form.get("course_id", "").strip()
        image_url = request.form.get("image_url", "").strip()
        upload_file = request.files.get("course_image")
        saved_image_url = save_uploaded_image(upload_file, fallback_url=image_url) if upload_file else image_url

        if action == "add_course":
            new_course = {
                "id": request.form.get("new_course_id", "").strip() or f"COURSE{len(COURSES) + 1}",
                "title": request.form.get("title", "Untitled Course").strip(),
                "image": saved_image_url or "",
                "badge": request.form.get("badge", "New"),
                "lessons": int(request.form.get("lessons", "0") or 0),
                "difficulty": request.form.get("difficulty", "Beginner"),
                "price": request.form.get("price", "$0"),
                "instructor": {
                    "name": request.form.get("instructor_name", "Instructor"),
                    "avatar": request.form.get("instructor_avatar", "👩‍🏫")
                },
                "rating": float(request.form.get("rating", "0") or 0)
            }
            COURSES.append(new_course)
            flash(f"Course '{new_course['title']}' has been added.")
        elif action == "update_course" and course_id:
            for item in COURSES:
                if str(item.get("id")) == course_id:
                    item["title"] = request.form.get("title", item.get("title", ""))
                    item["image"] = saved_image_url or item.get("image", "")
                    item["badge"] = request.form.get("badge", item.get("badge", ""))
                    item["lessons"] = int(request.form.get("lessons", item.get("lessons", 0)) or 0)
                    item["difficulty"] = request.form.get("difficulty", item.get("difficulty", "Beginner"))
                    item["price"] = request.form.get("price", item.get("price", "$0"))
                    item["instructor"] = {
                        "name": request.form.get("instructor_name", item.get("instructor", {}).get("name", "")),
                        "avatar": request.form.get("instructor_avatar", item.get("instructor", {}).get("avatar", "👩‍🏫"))
                    }
                    item["rating"] = float(request.form.get("rating", item.get("rating", 0)) or 0)
                    flash(f"Course '{item['title']}' updated successfully.")
                    break
        elif action == "delete_course" and course_id:
            COURSES = [item for item in COURSES if str(item.get("id")) != course_id]
            flash(f"Course '{course_id}' has been deleted.")
        return redirect(url_for("admin_courses"))

    courses_html = """
    <div style="display:grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap:24px;">
        <div class="card">
            <h3>Manage Course Catalog</h3>
            <p style="color:#94a3b8; font-size:14px; margin-top:0;">Add or update course cards with image uploads, badges, instructor details, and price data.</p>
            <form method="POST" enctype="multipart/form-data" style="display:grid; gap:12px;">
                <input type="hidden" name="action" value="add_course">
                <label>Course ID</label>
                <input type="text" name="new_course_id" class="form-control" placeholder="POL501">
                <label>Title</label>
                <input type="text" name="title" class="form-control" placeholder="Course title" required>
                <label>Badge</label>
                <input type="text" name="badge" class="form-control" placeholder="e.g. 15 Jan">
                <label>Lessons</label>
                <input type="number" name="lessons" class="form-control" placeholder="Number of lessons">
                <label>Difficulty</label>
                <select name="difficulty" class="form-control">
                    <option>Beginner</option>
                    <option>Intermediate</option>
                    <option>Advanced</option>
                </select>
                <label>Price</label>
                <input type="text" name="price" class="form-control" placeholder="$148">
                <label>Instructor Name</label>
                <input type="text" name="instructor_name" class="form-control" placeholder="Instructor name">
                <label>Instructor Avatar</label>
                <input type="text" name="instructor_avatar" class="form-control" placeholder="👩‍🏫">
                <label>Rating</label>
                <input type="number" step="0.1" min="0" max="5" name="rating" class="form-control" placeholder="4.7">
                <label>Image URL</label>
                <input type="text" name="image_url" class="form-control" placeholder="https://... or leave blank to upload">
                <label>Upload Course Image</label>
                <input type="file" name="course_image" class="form-control">
                <button class="btn" type="submit">Add Course</button>
            </form>
        </div>
        <div class="card">
            <h3>Existing Catalog</h3>
            <table>
                <tr><th>ID</th><th>Title</th><th>Badge</th><th>Actions</th></tr>
                {% for course in courses %}
                <tr>
                    <td>{{ course.id }}</td>
                    <td>{{ course.title }}</td>
                    <td>{{ course.badge }}</td>
                    <td style="white-space:nowrap;">
                        <form method="POST" enctype="multipart/form-data" style="display:inline-block; margin:0;">
                            <input type="hidden" name="action" value="delete_course">
                            <input type="hidden" name="course_id" value="{{ course.id }}">
                            <button class="btn btn-danger" type="submit">Delete</button>
                        </form>
                    </td>
                </tr>
                {% endfor %}
            </table>
        </div>
    </div>
    """
    return render_admin_page(render_template_string(courses_html, courses=COURSES), active_page="admin_courses", page_title="Manage Courses")

@app.route("/admin/curricula", methods=["GET", "POST"])
def admin_curricula():
    if request.method == "POST":
        course = request.form.get("course")
        m_type = request.form.get("type")
        title = request.form.get("title")
        size = request.form.get("size")
        
        for cadet in STUDENTS.values():
            cadet["materials"].append({"course": course, "type": m_type, "title": title, "size": size})
        flash(f"Material '{title}' published successfully inside Cadet Modules.")
        return redirect(url_for("admin_curricula"))

    materials_html = """
    <div style="display:grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap:25px;">
        <div class="card">
            <h3>Publish Material</h3>
            <form method="POST">
                <input type="text" name="course" class="form-control" placeholder="Target Course" required>
                <input type="text" name="type" class="form-control" placeholder="Type" required>
                <input type="text" name="title" class="form-control" placeholder="Material Title" required>
                <input type="text" name="size" class="form-control" placeholder="Size" required>
                <button class="btn" type="submit">Distribute Document</button>
            </form>
        </div>
        <div class="card">
            <h3>Active Courseware Registers</h3>
            <table>
                <tr><th>Course Block</th><th>Type</th><th>Document Title</th><th>Size</th></tr>
                {% for mat in student_example_materials %}
                <tr><td><strong>{{ mat.course }}</strong></td><td>{{ mat.type }}</td><td>{{ mat.title }}</td><td>{{ mat.size }}</td></tr>
                {% endfor %}
            </table>
        </div>
    </div>
    """
    ex_student = STUDENTS["EST2024"]
    return render_admin_page(render_template_string(materials_html, student_example_materials=ex_student["materials"]), active_page="admin_curricula", page_title="Manage Training Materials")

# --- GRADING & LOGBOOKS (TASK MANAGEMENT) ---
@app.route("/admin/logbooks")
def admin_logbooks():
    logbooks_html = """
    <div class="card">
        <h3>Pending Cadet Logbooks</h3>
        <table>
            <tr><th>Cadet</th><th>Module</th><th>Task Title</th><th>Due Date</th><th>Current Status</th><th>Actions</th></tr>
            {% for cadet_id, cadet_data in students.items() %}
                {% for task in cadet_data.assignments %}
                <tr>
                    <td>{{ cadet_data.name }}</td>
                    <td>{{ task.course }}</td>
                    <td>{{ task.title }}</td>
                    <td>{{ task.due }}</td>
                    <td><span style="color:#f59e0b; font-weight:600;">{{ task.status }}</span></td>
                    <td>
                        {% if task.status == 'Submitted' %}
                        <form action="/admin/logbooks/action/{{ cadet_id }}/{{ task.id }}/Approve" method="POST" style="display:flex; flex-wrap:wrap; gap:6px; align-items:center; margin:0;">
                            <input type="text" name="feedback" placeholder="Grade Feedback" style="padding:6px; border-radius:4px; border:1px solid #334155; background:#0f172a; color:white; font-size:12px; width:100%; min-width:140px; box-sizing:border-box;">
                            <button class="btn" type="submit" style="background:#10b981;">Approve</button>
                        </form>
                        <form action="/admin/logbooks/action/{{ cadet_id }}/{{ task.id }}/Return" method="POST" style="display:inline-block; margin:0;">
                            <button class="btn btn-danger" type="submit">Return</button>
                        </form>
                        {% else %}
                        <span style="color:#94a3b8; font-size:12px;">No actions required</span>
                        {% endif %}
                    </td>
                </tr>
                {% endfor %}
            {% endfor %}
        </table>
    </div>
    """
    return render_admin_page(render_template_string(logbooks_html, students=STUDENTS), active_page="admin_logbooks", page_title="Review Logbooks & Practical Work")

@app.route("/admin/logbooks/action/<cadet_id>/<int:task_id>/<status>", methods=["POST"])
def admin_logbooks_action(cadet_id, task_id, status):
    student = STUDENTS.get(cadet_id)
    feedback = request.form.get("feedback", "")
    if student:
        for task in student["assignments"]:
            if task["id"] == task_id:
                if status == "Approve":
                    task["status"] = "Approved"
                    task["feedback"] = feedback or "Satisfactory performance."
                    student["gpa"] = min(4.0, round(student["gpa"] + 0.1, 2))
                else:
                    task["status"] = "Pending"
                    task["feedback"] = "Returned for revision."
                flash(f"Logbook status successfully updated to: {task['status']}")
    return redirect(url_for("admin_logbooks"))

# --- TUITION, SCHOLARSHIPS & FINANCIAL INVOICING ---
@app.route("/admin/financials", methods=["GET", "POST"])
def admin_financials():
    if request.method == "POST":
        action_type = request.form.get("action_type")
        cadet_id = request.form.get("cadet_id")
        amount = float(request.form.get("amount", 0))
        description = request.form.get("description", "Administrative Billing Adjustment")
        
        student = STUDENTS.get(cadet_id)
        if student and amount > 0:
            financials = student["financials"]
            if action_type == "charge":
                financials["balance"] += amount
                financials["history"].append({
                    "date": datetime.today().strftime('%d %b %Y'),
                    "desc": description,
                    "amount": f"N$ {amount:,.2f}",
                    "status": "Unpaid"
                })
                flash(f"Charge of N$ {amount:,.2f} applied to {student['name']}.")
            else:
                financials["balance"] = max(0.0, financials["balance"] - amount)
                financials["history"].append({
                    "date": datetime.today().strftime('%d %b %Y'),
                    "desc": f"Bursary Credit: {description}",
                    "amount": f"N$ {amount:,.2f}",
                    "status": "Paid"
                })
                flash(f"Scholarship award of N$ {amount:,.2f} applied to {student['name']}.")
        return redirect(url_for("admin_financials"))

    financials_html = """
    <div style="display:grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap:25px;">
        <div class="card">
            <h3>Issue Billing Invoice</h3>
            <form method="POST">
                <input type="hidden" name="action_type" value="charge">
                <label style="display:block; margin-bottom:5px; font-weight:600;">Target Cadet</label>
                <select name="cadet_id" class="form-control">
                    {% for cid, cdata in students.items() %}
                    <option value="{{ cid }}">{{ cdata.name }}</option>
                    {% endfor %}
                </select>
                <input type="number" name="amount" class="form-control" placeholder="Invoice Amount" required>
                <input type="text" name="description" class="form-control" placeholder="Invoice Description" required>
                <button class="btn" type="submit">Post Fee Invoice</button>
            </form>
            
            <h3 style="margin-top:25px;">Grant Scholarship</h3>
            <form method="POST">
                <input type="hidden" name="action_type" value="bursary">
                <label style="display:block; margin-bottom:5px; font-weight:600;">Target Cadet</label>
                <select name="cadet_id" class="form-control">
                    {% for cid, cdata in students.items() %}
                    <option value="{{ cid }}">{{ cdata.name }}</option>
                    {% endfor %}
                </select>
                <input type="number" name="amount" class="form-control" placeholder="Credit Amount" required>
                <input type="text" name="description" class="form-control" placeholder="Bursary Grant Sponsor Name" required>
                <button class="btn" type="submit" style="background:#10b981;">Apply Bursary Credit</button>
            </form>
        </div>
        <div class="card">
            <h3>Active Billing Records</h3>
            <table>
                <tr><th>Cadet Name</th><th>Program Course</th><th>Outstanding Balance</th><th>Transaction Records</th></tr>
                {% for cid, cdata in students.items() %}
                <tr>
                    <td><strong>{{ cdata.name }}</strong></td>
                    <td>{{ cdata.program }}</td>
                    <td><strong style="color:#ef4444;">N$ {{ "{:,.2f}".format(cdata.financials.balance) }}</strong></td>
                    <td>
                        <div style="max-height:150px; overflow-y:auto; font-size:11px;">
                        {% for record in cdata.financials.history %}
                            <div>• {{ record.date }} - {{ record.desc }}: {{ record.amount }}</div>
                        {% endfor %}
                        </div>
                    </td>
                </tr>
                {% endfor %}
            </table>
        </div>
    </div>
    """
    return render_admin_page(render_template_string(financials_html, students=STUDENTS), active_page="admin_financials", page_title="Manage Tuition & Fees Invoicing")

# --- ACADEMIC REGISTRAR (STUDENT REGISTRY & PROFILE MANIPULATIONS) ---
@app.route("/admin/registrar", methods=["GET", "POST"])
def admin_registrar():
    if request.method == "POST":
        action = request.form.get("action")
        if action == "create_student":
            new_id = request.form.get("cadet_id")
            STUDENTS[new_id] = {
                "password": request.form.get("password"),
                "name": request.form.get("name"),
                "program": request.form.get("program"),
                "gpa": 4.0,
                "attendance": 100,
                "phone": "+264 81 000 0000",
                "address": "Unassigned campus barracks",
                "medical_clearance": "Pending",
                "announcements": [],
                "transcripts": [],
                "schedule": [],
                "financials": {"balance": 0.0, "due_date": "Unscheduled", "history": []},
                "materials": [],
                "assignments": [],
                "messages": [],
                "catalog": [
                    {"id": "STCW04", "name": "Elementary First Aid", "credits": 2, "spots": 12}
                ]
            }
            flash(f"Cadet profile successfully compiled inside registry. ID: {new_id}")
        elif action == "toggle_clearance":
            cadet_id = request.form.get("cadet_id")
            clearance_status = request.form.get("clearance")
            if cadet_id in STUDENTS:
                STUDENTS[cadet_id]["medical_clearance"] = clearance_status
                flash(f"Maritime medical clearance status for {STUDENTS[cadet_id]['name']} updated.")
        return redirect(url_for("admin_registrar"))

    registrar_html = """
    <style>
        .registrar-container { max-width: 1400px; margin: 0 auto; }
        .registrar-header { display: grid; grid-template-columns: 1fr auto; gap: 20px; margin-bottom: 30px; align-items: end; }
        .registrar-title { font-size: 28px; font-weight: 700; color: #0f172a; margin: 0; }
        .btn-add-student { background: #4f46e5; color: white; border: none; padding: 12px 24px; border-radius: 10px; font-weight: 600; cursor: pointer; font-size: 14px; }
        .btn-add-student:hover { background: #4338ca; }
        
        .registrar-form { background: white; border: 1px solid #e2e8f0; border-radius: 12px; padding: 24px; margin-bottom: 30px; box-shadow: 0 4px 6px rgba(0,0,0,0.05); }
        .form-row { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 16px; margin-bottom: 16px; }
        .form-group { display: flex; flex-direction: column; }
        .form-group label { font-size: 13px; font-weight: 600; color: #475569; margin-bottom: 6px; }
        .form-group input { padding: 10px 12px; border: 1px solid #cbd5e1; border-radius: 8px; font-size: 14px; }
        .form-group input:focus { outline: none; border-color: #4f46e5; box-shadow: 0 0 0 3px rgba(79, 70, 229, 0.1); }
        .btn-submit { background: #4f46e5; color: white; border: none; padding: 10px 20px; border-radius: 8px; font-weight: 600; cursor: pointer; font-size: 14px; }
        .btn-submit:hover { background: #4338ca; }
        
        .students-table-wrapper { background: white; border: 1px solid #e2e8f0; border-radius: 12px; overflow: hidden; box-shadow: 0 4px 6px rgba(0,0,0,0.05); }
        .students-table { width: 100%; border-collapse: collapse; }
        .students-table thead { background: #f8fafc; border-bottom: 2px solid #e2e8f0; }
        .students-table th { padding: 16px; text-align: left; font-size: 13px; font-weight: 700; color: #0f172a; text-transform: uppercase; letter-spacing: 0.5px; }
        .students-table td { padding: 16px; border-bottom: 1px solid #e2e8f0; font-size: 14px; color: #475569; }
        .students-table tbody tr:hover { background: #f8fafc; }
        .students-table tbody tr:last-child td { border-bottom: none; }
        
        .student-name { font-weight: 600; color: #0f172a; margin-bottom: 4px; }
        .student-id { font-size: 12px; color: #64748b; }
        .student-contact { font-size: 12px; color: #64748b; margin-top: 4px; }
        
        .badge-approved { background: #dcfce7; color: #166534; padding: 6px 12px; border-radius: 6px; font-size: 12px; font-weight: 600; display: inline-block; }
        .badge-pending { background: #fef3c7; color: #92400e; padding: 6px 12px; border-radius: 6px; font-size: 12px; font-weight: 600; display: inline-block; }
        
        .select-action { padding: 8px 12px; border: 1px solid #cbd5e1; border-radius: 6px; font-size: 13px; cursor: pointer; background: white; }
        .select-action:focus { outline: none; border-color: #4f46e5; }
        
        .no-students { text-align: center; padding: 40px; color: #64748b; font-size: 15px; }
        
        @media (max-width: 1024px) {
            .registrar-header { grid-template-columns: 1fr; }
            .form-row { grid-template-columns: 1fr; }
        }
    </style>
    
    <div class="registrar-container">
        <!-- Header -->
        <div class="registrar-header">
            <h1 class="registrar-title">Student Registry</h1>
            <button class="btn-add-student" onclick="document.getElementById('registerForm').scrollIntoView({behavior:'smooth'})">+ Add New Student</button>
        </div>
        
        <!-- Registration Form -->
        <div class="registrar-form" id="registerForm">
            <h3 style="margin: 0 0 20px 0; font-size: 18px; color: #0f172a;">Register New Cadet Profile</h3>
            <form method="POST">
                <input type="hidden" name="action" value="create_student">
                <div class="form-row">
                    <div class="form-group">
                        <label>Cadet ID</label>
                        <input type="text" name="cadet_id" placeholder="e.g., EST2024001" required>
                    </div>
                    <div class="form-group">
                        <label>Full Name</label>
                        <input type="text" name="name" placeholder="Full Name" required>
                    </div>
                    <div class="form-group">
                        <label>Core Program</label>
                        <input type="text" name="program" placeholder="e.g., Maritime Engineering" required>
                    </div>
                    <div class="form-group">
                        <label>Access Password</label>
                        <input type="password" name="password" placeholder="Access Password" required>
                    </div>
                </div>
                <button class="btn-submit" type="submit">Register Cadet</button>
            </form>
        </div>
        
        <!-- Students Table -->
        <div class="students-table-wrapper">
            {% if students %}
            <table class="students-table">
                <thead>
                    <tr>
                        <th style="width: 25%;">Student Name</th>
                        <th style="width: 15%;">Program</th>
                        <th style="width: 20%;">Contact</th>
                        <th style="width: 15%;">Medical Clearance</th>
                        <th style="width: 25%;">Update Status</th>
                    </tr>
                </thead>
                <tbody>
                    {% for cid, cdata in students.items() %}
                    <tr>
                        <td>
                            <div class="student-name">{{ cdata.name }}</div>
                            <div class="student-id">ID: {{ cid }}</div>
                        </td>
                        <td>
                            <div style="color: #475569;">{{ cdata.program }}</div>
                        </td>
                        <td>
                            <div class="student-contact">{{ cdata.phone }}</div>
                            <div class="student-contact">{{ cdata.address }}</div>
                        </td>
                        <td>
                            {% if cdata.medical_clearance == 'Approved' %}
                                <span class="badge-approved">✓ Approved</span>
                            {% else %}
                                <span class="badge-pending">⏳ Pending</span>
                            {% endif %}
                        </td>
                        <td>
                            <form action="/admin/registrar" method="POST" style="margin:0; display: flex; align-items: center; gap: 8px;">
                                <input type="hidden" name="action" value="toggle_clearance">
                                <input type="hidden" name="cadet_id" value="{{ cid }}">
                                <select name="clearance" class="select-action" onchange="this.form.submit()">
                                    <option value="">Select Action</option>
                                    <option value="Approved">Approve Clearance</option>
                                    <option value="Pending">Hold / Revoke</option>
                                </select>
                            </form>
                        </td>
                    </tr>
                    {% endfor %}
                </tbody>
            </table>
            {% else %}
            <div class="no-students">
                <p style="margin: 0; font-size: 16px; font-weight: 600; color: #0f172a;">No students registered yet</p>
                <p style="margin: 4px 0 0 0;">Add your first cadet profile using the form above</p>
            </div>
            {% endif %}
        </div>
    </div>
    """
    return render_admin_page(render_template_string(registrar_html, students=STUDENTS), active_page="admin_registrar", page_title="Manage Cadet Registrations")

# --- STUDENT REGISTRATION (DETAILED ENROLLMENT) ---
@app.route("/admin/register-student", methods=["GET", "POST"])
def admin_register_student():
    if request.method == "POST":
        action = request.form.get("action")
        
        if action == "register_new_student":
            student_id = request.form.get("student_id", "").strip()
            if not student_id:
                flash("❌ Student ID is required.")
                return redirect(url_for("admin_register_student"))
            
            if student_id in STUDENTS:
                flash(f"❌ Student ID '{student_id}' already exists in the system.")
                return redirect(url_for("admin_register_student"))
            
            # Create new student record with all fields
            new_student = {
                "name": request.form.get("name", "").strip(),
                "program": request.form.get("program", "").strip(),
                "phone": request.form.get("phone", "").strip() or "+264 81 000 0000",
                "address": request.form.get("address", "").strip() or "Unassigned campus barracks",
                "medical_clearance": request.form.get("medical_clearance", "Pending"),
                "gpa": float(request.form.get("gpa", "4.0")) if request.form.get("gpa") else 4.0,
                "attendance": int(request.form.get("attendance", "100")) if request.form.get("attendance") else 100,
                "priority_level": request.form.get("priority_level", "Regular"),
                "major": request.form.get("major", ""),
                "minor": request.form.get("minor", "") or None,
                "catalog_year": int(request.form.get("catalog_year", "2024")) if request.form.get("catalog_year") else 2024,
                "matriculation_year": int(request.form.get("matriculation_year", "2024")) if request.form.get("matriculation_year") else 2024,
                # Initialize collections
                "materials": [],
                "assignments": [],
                "announcements": [],
                "schedule": [],
                "cart": [],
                "waitlist": [],
                "completed_courses": [],
                "catalog": [],
                "financials": {"balance": 0.0, "due_date": "Unscheduled", "history": []},
                "messages": [],
                "academic_history": []
            }
            # store password securely
            set_student_password(new_student, request.form.get("password", "").strip())
            
            selected_course_id = request.form.get("course_id", "").strip()
            if selected_course_id:
                course = None
                for student_data in STUDENTS.values():
                    for candidate in student_data.get("catalog", []):
                        if str(candidate.get("id")) == selected_course_id:
                            course = deepcopy(candidate)
                            break
                    if course is not None:
                        break
                if course is not None:
                    new_student["catalog"] = [course]
                    STUDENTS[student_id] = new_student
                    enroll_student_in_course(student_id, selected_course_id)
                    persist_all_content_to_db()
                    flash(f"✅ Student '{new_student['name']}' (ID: {student_id}) was registered and enrolled in course {selected_course_id}.")
                else:
                    STUDENTS[student_id] = new_student
                    persist_all_content_to_db()
                    flash(f"⚠️ Student '{new_student['name']}' (ID: {student_id}) was registered, but the selected course {selected_course_id} could not be found.")
            else:
                STUDENTS[student_id] = new_student
                persist_all_content_to_db()
                flash(f"✅ Student '{new_student['name']}' (ID: {student_id}) successfully registered with no course enrollment.")
            return redirect(url_for("admin_register_student"))
    
    # Get list of programs from DEGREE_PROGRAMS
    available_programs = list(DEGREE_PROGRAMS.keys()) if DEGREE_PROGRAMS else ["Port Operations & Logistics"]
    available_courses = sorted({
        str(course.get("id"))
        for student_data in STUDENTS.values()
        for course in student_data.get("catalog", [])
        if course.get("id")
    })
    
    registration_html = """
    <div class="card">
        <h3>🎓 Enroll New Student</h3>
        <p style="color: #64748b; font-size: 14px; margin-top: 0;">Register a new student into the system with complete academic profile initialization. All fields are required unless marked optional.</p>
        
        <form method="POST" style="display: grid; gap: 12px; max-width: 800px;">
            <input type="hidden" name="action" value="register_new_student">
            
            <div style="background: #f0f9ff; border-left: 4px solid #3b82f6; padding: 12px; border-radius: 6px; margin-bottom: 12px;">
                <p style="margin: 0; color: #1e40af; font-size: 13px; font-weight: 500;">📋 Primary Identification</p>
            </div>
            
            <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(250px, 1fr)); gap: 12px;">
                <div>
                    <label style="display: block; font-weight: 600; margin-bottom: 6px; color: #0f172a; font-size: 13px;">Student ID <span style="color: #ef4444;">*</span></label>
                    <input type="text" name="student_id" class="form-control" placeholder="e.g., EST2024, EST2025" required style="margin-bottom: 0;">
                </div>
                <div>
                    <label style="display: block; font-weight: 600; margin-bottom: 6px; color: #0f172a; font-size: 13px;">Password <span style="color: #ef4444;">*</span></label>
                    <input type="password" name="password" class="form-control" placeholder="Secure enrollment password" required style="margin-bottom: 0;">
                </div>
            </div>
            
            <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(250px, 1fr)); gap: 12px;">
                <div>
                    <label style="display: block; font-weight: 600; margin-bottom: 6px; color: #0f172a; font-size: 13px;">Full Name <span style="color: #ef4444;">*</span></label>
                    <input type="text" name="name" class="form-control" placeholder="First and Last Name" required style="margin-bottom: 0;">
                </div>
                <div>
                    <label style="display: block; font-weight: 600; margin-bottom: 6px; color: #0f172a; font-size: 13px;">Phone <span style="color: #ef4444;">*</span></label>
                    <input type="tel" name="phone" class="form-control" placeholder="+264 81 234 5678" required style="margin-bottom: 0;">
                </div>
            </div>
            
            <div>
                <label style="display: block; font-weight: 600; margin-bottom: 6px; color: #0f172a; font-size: 13px;">Address <span style="color: #ef4444;">*</span></label>
                <input type="text" name="address" class="form-control" placeholder="Campus barracks or residential address" required style="margin-bottom: 0;">
            </div>
            
            <div style="background: #fef3c7; border-left: 4px solid #f59e0b; padding: 12px; border-radius: 6px; margin-bottom: 12px; margin-top: 12px;">
                <p style="margin: 0; color: #92400e; font-size: 13px; font-weight: 500;">🎓 Academic Profile</p>
            </div>
            
            <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(250px, 1fr)); gap: 12px;">
                <div>
                    <label style="display: block; font-weight: 600; margin-bottom: 6px; color: #0f172a; font-size: 13px;">Program <span style="color: #ef4444;">*</span></label>
                    <select name="program" class="form-control" required style="margin-bottom: 0;">
                        <option value="">-- Select Program --</option>
                        {% for prog in programs %}
                        <option value="{{ prog }}">{{ prog }}</option>
                        {% endfor %}
                    </select>
                </div>
                <div>
                    <label style="display: block; font-weight: 600; margin-bottom: 6px; color: #0f172a; font-size: 13px;">Optional Course Enrollment</label>
                    <select name="course_id" class="form-control" style="margin-bottom: 0;">
                        <option value="">No course enrollment right now</option>
                        {% for course_id in courses %}
                        <option value="{{ course_id }}">{{ course_id }}</option>
                        {% endfor %}
                    </select>
                </div>
            </div>
            
            <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(250px, 1fr)); gap: 12px;">
                <div>
                    <label style="display: block; font-weight: 600; margin-bottom: 6px; color: #0f172a; font-size: 13px;">Minor (Optional)</label>
                    <input type="text" name="minor" class="form-control" placeholder="e.g., Marine Safety" style="margin-bottom: 0;">
                </div>
                <div>
                    <label style="display: block; font-weight: 600; margin-bottom: 6px; color: #0f172a; font-size: 13px;">Catalog Year <span style="color: #ef4444;">*</span></label>
                    <select name="catalog_year" class="form-control" required style="margin-bottom: 0;">
                        <option value="2024">2024</option>
                        <option value="2023">2023</option>
                        <option value="2022">2022</option>
                    </select>
                </div>
            </div>
            
            <div>
                <label style="display: block; font-weight: 600; margin-bottom: 6px; color: #0f172a; font-size: 13px;">Matriculation Year <span style="color: #ef4444;">*</span></label>
                <input type="number" name="matriculation_year" class="form-control" placeholder="2024" value="2024" min="2020" max="2026" required style="margin-bottom: 0;">
            </div>
            
            <div style="background: #dbeafe; border-left: 4px solid #0284c7; padding: 12px; border-radius: 6px; margin-bottom: 12px; margin-top: 12px;">
                <p style="margin: 0; color: #0c4a6e; font-size: 13px; font-weight: 500;">📊 Student Standing & Performance</p>
            </div>
            
            <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(250px, 1fr)); gap: 12px;">
                <div>
                    <label style="display: block; font-weight: 600; margin-bottom: 6px; color: #0f172a; font-size: 13px;">Cumulative GPA (Optional)</label>
                    <input type="number" name="gpa" class="form-control" placeholder="4.0" value="4.0" step="0.01" min="0.0" max="4.0" style="margin-bottom: 0;">
                </div>
                <div>
                    <label style="display: block; font-weight: 600; margin-bottom: 6px; color: #0f172a; font-size: 13px;">Attendance % (Optional)</label>
                    <input type="number" name="attendance" class="form-control" placeholder="100" value="100" step="1" min="0" max="100" style="margin-bottom: 0;">
                </div>
            </div>
            
            <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(250px, 1fr)); gap: 12px;">
                <div>
                    <label style="display: block; font-weight: 600; margin-bottom: 6px; color: #0f172a; font-size: 13px;">Priority Level <span style="color: #ef4444;">*</span></label>
                    <select name="priority_level" class="form-control" required style="margin-bottom: 0;">
                        <option value="Freshman">Freshman</option>
                        <option value="Sophomore">Sophomore</option>
                        <option value="Junior">Junior</option>
                        <option value="Senior">Senior</option>
                        <option value="Regular">Regular</option>
                    </select>
                </div>
                <div>
                    <label style="display: block; font-weight: 600; margin-bottom: 6px; color: #0f172a; font-size: 13px;">Medical Clearance <span style="color: #ef4444;">*</span></label>
                    <select name="medical_clearance" class="form-control" required style="margin-bottom: 0;">
                        <option value="Pending">Pending Approval</option>
                        <option value="Approved">Approved</option>
                        <option value="Conditional">Conditional Approval</option>
                    </select>
                </div>
            </div>
            
            <div style="display: flex; gap: 12px; margin-top: 24px; flex-wrap: wrap;">
                <button class="btn" type="submit" style="background: #10b981; font-weight: 600;">✅ Register Student</button>
                <a href="/admin/registrar" class="btn" style="background: #64748b;">Back to Registry</a>
            </div>
        </form>
    </div>
    
    <div class="card" style="margin-top: 20px;">
        <h3>📝 Registration Guidelines</h3>
        <ul style="margin: 0; padding-left: 20px; color: #475569; line-height: 1.8;">
            <li><strong>Student ID:</strong> Unique identifier (e.g., EST2024). Must not already exist.</li>
            <li><strong>Password:</strong> Secure login credential for student portal access.</li>
            <li><strong>Academic Records:</strong> Major, Minor, and Catalog Year initialize the degree audit system.</li>
            <li><strong>Medical Clearance:</strong> Required for course enrollment eligibility.</li>
            <li><strong>Upon registration:</strong> Student account initialized with empty schedule, cart, and academic history. Ready for course registration.</li>
        </ul>
    </div>
    """
    
    return render_admin_page(
        render_template_string(registration_html, programs=available_programs, courses=available_courses),
        active_page="admin_register_student",
        page_title="Register New Student"
    )

# --- COMMUNICATIONS HUB (NOTICE CHANNELS & SUPPORT MESSENGER) ---
@app.route("/admin/comms", methods=["GET", "POST"])
def admin_comms():
    if request.method == "POST":
        action = request.form.get("action")
        if action == "global_broadcast":
            title = request.form.get("title")
            msg = request.form.get("msg")
            GLOBAL_NOTICES.append({
                "date": datetime.today().strftime('%Y-%m-%d'),
                "title": title,
                "msg": msg
            })
            flash("Notice broadcast published live.")
        elif action == "reply_ticket":
            cadet_id = request.form.get("cadet_id")
            reply_body = request.form.get("reply_body")
            
            student = STUDENTS.get(cadet_id)
            if student:
                student["messages"].append({
                    "from": "Registrar Office",
                    "date": datetime.today().strftime('%Y-%m-%d'),
                    "subject": reply_body,
                    "read": False
                })
                flash(f"Reply successfully posted to {student['name']}'s inbox.")
        return redirect(url_for("admin_comms"))

    comms_html = """
    <div style="display:grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap:25px;">
        <div class="card">
            <h3>Publish Notice Broadcast</h3>
            <form method="POST">
                <input type="hidden" name="action" value="global_broadcast">
                <input type="text" name="title" class="form-control" placeholder="Notice Heading" required>
                <textarea name="msg" class="form-control" rows="4" placeholder="Alert Body Text Details" required></textarea>
                <button class="btn" type="submit">Publish Alert</button>
            </form>
        </div>
        <div class="card">
            <h3>Support Inquiry Queue</h3>
            <table>
                <tr><th>Cadet Name</th><th>Inquiry Message Text</th><th>System Reply Controls</th></tr>
                {% for cid, cdata in students.items() %}
                    {% for msg in cdata.messages %}
                        {% if msg.from == 'You' %}
                        <tr>
                            <td><strong>{{ cdata.name }}</strong></td>
                            <td>{{ msg.subject }}</td>
                            <td>
                                <form action="/admin/comms" method="POST" style="margin:0;">
                                    <input type="hidden" name="action" value="reply_ticket">
                                    <input type="hidden" name="cadet_id" value="{{ cid }}">
                                    <input type="text" name="reply_body" placeholder="Formulate reply..." required style="padding:6px; width:100%; max-width:220px; background:#0f172a; color:white; border:1px solid #334155; border-radius:4px; font-size:12px;">
                                    <button class="btn" type="submit">Send</button>
                                </form>
                            </td>
                        </tr>
                        {% endif %}
                    {% endfor %}
                {% endfor %}
            </table>
        </div>
    </div>
    """
    return render_admin_page(render_template_string(comms_html, students=STUDENTS), active_page="admin_comms", page_title="Review System Communications")

# ==========================================
# REUSABLE PORTAL INJECTION METADATA
# ==========================================
def render_portal_page(inner_html, active_page, page_title):
    if "student_id" not in session:
        return redirect(url_for("login_route"))
    student_data = STUDENTS.get(session["student_id"])
    full_html = CADET_LAYOUT.replace("<!-- CONTENT_PLACEHOLDER -->", inner_html)
    return render_template_string(full_html, student=student_data, active_page=active_page, page_title=page_title, forum_posts=FORUM_POSTS)

def render_public_page(title, content, show_top_sections=True, show_mini_hero=True):
    return render_template_string(PUBLIC_PAGE_LAYOUT, title=title, content=content, show_top_sections=show_top_sections, show_mini_hero=show_mini_hero)

def render_admin_page(inner_html, active_page, page_title):
    if "admin_id" not in session:
        return redirect(url_for("login_route"))
    admin_data = ADMINS.get(session["admin_id"])
    full_html = ADMIN_LAYOUT.replace("<!-- CONTENT_PLACEHOLDER -->", inner_html)
    return render_template_string(full_html, admin_name=admin_data["name"], active_page=active_page, page_title=page_title)
# # # # ========================================== # # # #  
# # # # # # # # # FLASK INTERNALS ENGINE # # # # # # # # # 
# # # # ========================================== # # # # 
if __name__ == "__main__":
    print("=====================================================")
    print(" Erongo Sea Training Portal RUNNING!")
    print(" Open browser to: http://127.0.0.1:5000")
    print("=====================================================")
    app.run(debug=True, port=5000)
