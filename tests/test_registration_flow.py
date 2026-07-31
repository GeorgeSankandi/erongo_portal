import importlib.util
import io
import os
import sys

ROOT = os.path.dirname(os.path.dirname(__file__))
MODULE_PATH = os.path.join(ROOT, "erongo_portal.py")
spec = importlib.util.spec_from_file_location("erongo_portal", MODULE_PATH)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)


def test_registration_cart_and_waitlist_logic():
    student_id = "EST2024"
    student = module.STUDENTS[student_id]
    student["catalog"] = [
        {"id": "NAV101", "name": "Advanced Navigation", "credits": 3, "prereq": "Basic Navigation", "spots": 1, "waitlist": [], "status": "Open", "schedule": "Mon 09:00", "exam": "Wed 09:00"},
        {"id": "SAF101", "name": "Safety Drill", "credits": 2, "prereq": "None", "spots": 0, "waitlist": [], "status": "Waitlist Available", "schedule": "Tue 10:00", "exam": "Thu 10:00"},
    ]
    student["completed_courses"] = ["Basic Navigation"]
    student["cart"] = []

    course = student["catalog"][0]
    assert module.can_add_to_cart(student, course) is True

    module.add_to_cart(student, course)
    assert student["cart"][0]["id"] == "NAV101"

    waitlist_course = student["catalog"][1]
    assert module.can_add_to_cart(student, waitlist_course) is True
    module.add_to_cart(student, waitlist_course)
    assert student["cart"][1]["id"] == "SAF101"

    result = module.checkout_cart(student)
    assert result["enrolled"][0]["id"] == "NAV101"
    assert result["waitlisted"][0]["id"] == "SAF101"
    assert len(student["schedule"]) >= 2


def test_registration_flow_enforces_prerequisites_and_waitlist(monkeypatch):
    client = module.app.test_client()

    with client.session_transaction() as sess:
        sess['student_id'] = 'EST2024'

    student = module.STUDENTS['EST2024']
    student['catalog'] = [
        {
            'id': 'NAV101',
            'name': 'Advanced Navigation',
            'credits': 3,
            'prereq': 'Intro to Navigation',
            'spots': 0,
            'waitlist': 1,
            'status': 'Waitlist Available',
            'days': 'Mon/Wed',
            'time': '09:00-10:30',
            'location': 'Bridge Lab',
            'exam': 'Thu 14:00',
            'prereq_met': False,
            'priority': 'Senior'
        }
    ]
    student['completed_courses'] = []

    response = client.post('/book_course/NAV101', follow_redirects=True)
    assert response.status_code == 200
    assert b'Prerequisite' in response.data

    student['completed_courses'] = ['Intro to Navigation']
    response = client.post('/book_course/NAV101', follow_redirects=True)
    assert response.status_code == 200
    assert b'waitlist' in response.data.lower() or b'waitlist available' in response.data.lower()


def test_admin_course_modules_and_enrollment_flow():
    module.COURSE_MODULES = {}
    student = module.STUDENTS['EST2024']
    student['schedule'] = []
    student['modules'] = []

    assigned_modules = module.assign_modules_to_course('NAV101', [
        {'name': 'Chartwork Basics', 'description': 'Navigation fundamentals'}
    ])

    assert assigned_modules[0]['name'] == 'Chartwork Basics'
    assert module.COURSE_MODULES['NAV101'][0]['name'] == 'Chartwork Basics'

    result = module.enroll_student_in_course('EST2024', 'NAV101')

    assert result['course']['id'] == 'NAV101'
    assert any(item['course_id'] == 'NAV101' for item in result['modules'])
    assert any(item.get('id') == 'NAV101' for item in student['schedule'])


def test_admin_registration_supports_optional_course_enrollment():
    client = module.app.test_client()

    no_course_payload = {
        "action": "register_new_student",
        "student_id": "NEWSTUDENT1",
        "password": "secret",
        "name": "Ava Student",
        "program": "Port Operations & Logistics",
        "phone": "+264 811000111",
        "address": "Dorm 1",
        "medical_clearance": "Pending",
        "gpa": "4.0",
        "attendance": "100",
        "priority_level": "Regular",
        "major": "Port Operations & Logistics",
        "minor": "",
        "catalog_year": "2024",
        "matriculation_year": "2024",
    }
    response = client.post('/admin/register-student', data=no_course_payload, follow_redirects=True)
    assert response.status_code == 200
    student = module.STUDENTS['NEWSTUDENT1']
    assert student['schedule'] == []
    assert student['cart'] == []
    assert student['catalog'] == []

    course_payload = {
        **no_course_payload,
        "student_id": "NEWSTUDENT2",
        "name": "Ben Student",
        "course_id": "NAV101",
    }
    response = client.post('/admin/register-student', data=course_payload, follow_redirects=True)
    assert response.status_code == 200
    student_with_course = module.STUDENTS['NEWSTUDENT2']
    assert student_with_course['schedule']
    assert any(item.get('id') == 'NAV101' for item in student_with_course['schedule'])


def test_database_persists_content_and_uploads(tmp_path):
    db_path = tmp_path / 'portal.db'
    upload_dir = tmp_path / 'uploads'
    upload_dir.mkdir(parents=True, exist_ok=True)
    module.app.config['DATABASE_URL'] = f'sqlite:///{db_path}'
    module.app.config['UPLOAD_FOLDER'] = str(upload_dir)

    module.initialize_database()
    module.NEWS_ITEMS = [{"id": 1, "title": "Database-backed article", "content": "Persisted text", "image": "", "link_text": "Read more", "link_url": "/news"}]
    module.persist_all_content_to_db()

    stored_news = module.load_content_store('news', [])
    assert stored_news[0]['title'] == 'Database-backed article'

    upload = io.BytesIO(b'fake-image-bytes')
    upload.filename = 'sample.png'
    saved_url = module.save_uploaded_image(upload)

    assert saved_url.startswith('/static/uploads/')
    assert (upload_dir / os.path.basename(saved_url.split('/')[-1])).exists()
