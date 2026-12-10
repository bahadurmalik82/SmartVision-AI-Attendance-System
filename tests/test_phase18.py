"""Phase 18 tests (v9.3): no-reload fetch updates, timetable button
left-aligned, sidebar order, Analytics restructure (class cards +
global search + K-Means last + per-class pages), Defaulters per-class
+ global treatment + "Ineligible" badge, Settings rework (full width,
exact card order, Personal Details + qualification migration,
FAQ/Helpline/Feedback, redesigned About, activity card gone).
"""
import contextlib
import io
import os
import re
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, time
from unittest import mock

from openpyxl import load_workbook
from sqlalchemy import text

from app import create_app, db
from app.models import (AttendanceRecord, AttendanceSession, CameraSource,
                        ClassGroup, Feedback, Schedule, Student, Teacher,
                        get_or_create_class_group)
from app.routes.auth import reset_login_attempts
from app.routes.student import reset_student_login_attempts
from app.services.email_service import send_defaulter_alert
from app.services.scheduler_service import AutomatedSchedulerService

TOKEN_RE = re.compile(r'name="csrf_token" value="([^"]+)"')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _xlsx_values(data):
    wb = load_workbook(filename=io.BytesIO(data))
    ws = wb.active
    return [[c.value for c in row] for row in ws.iter_rows()]


def _flat(rows):
    return [v for row in rows for v in row]


@contextlib.contextmanager
def _smtp_env(**overrides):
    keys = ["SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD",
            "SMTP_FROM", "SMTP_USE_TLS"]
    saved = {k: os.environ.get(k) for k in keys}
    for k in keys:
        os.environ.pop(k, None)
    os.environ.update(overrides)
    try:
        yield
    finally:
        for k in keys:
            os.environ.pop(k, None)
        for k, value in saved.items():
            if value is not None:
                os.environ[k] = value


class Phase18TestCase(unittest.TestCase):
    def setUp(self):
        reset_login_attempts()
        reset_student_login_attempts()
        AutomatedSchedulerService.shutdown()
        self.app = create_app('testing')
        self.app.config['WTF_CSRF_ENABLED'] = False
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.client = self.app.test_client()

        self.teacher = Teacher(name="Demo Teacher",
                               email="demo@iba-suk.edu.pk",
                               department="Computer Science",
                               is_active=True)
        self.teacher.set_password("Demo1234")
        db.session.add(self.teacher)
        db.session.commit()

    def tearDown(self):
        reset_login_attempts()
        reset_student_login_attempts()
        AutomatedSchedulerService.shutdown()
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    # -- helpers ---------------------------------------------------------
    def _login_teacher(self):
        return self.client.post('/auth/login', data={
            'email': 'demo@iba-suk.edu.pk', 'password': 'Demo1234',
        }, follow_redirects=True)

    def _fetch(self, url, data):
        """POST the way the page JS does: X-Requested-With + JSON accept."""
        return self.client.post(url, data=data, headers={
            'X-Requested-With': 'XMLHttpRequest',
            'Accept': 'application/json'})

    def _make_class(self, department='BS Computer Science - AI',
                    semester='5th', section='Section B',
                    course='Mathematics', course_code='CS-101'):
        group = get_or_create_class_group(
            self.teacher.id, department, semester, section,
            course_name=course, course_code=course_code)
        db.session.commit()
        return group

    def _add_student(self, roll, name, group, email=None, pct=None):
        student = Student(roll_number=roll, name=name,
                          department=group.department,
                          semester=group.semester,
                          section=group.section,
                          email=email or f'{roll}@example.com',
                          teacher_id=self.teacher.id,
                          class_group_id=group.id,
                          cms_id=f'CMS-{Student.query.count() + 1:04d}')
        student.set_portal_password('Student1')
        db.session.add(student)
        db.session.commit()
        if pct is not None:
            self._record_for(student, pct)
        return student

    def _session(self, course, day=20):
        session = AttendanceSession(
            course_name=course, section='Section B',
            session_date=date(2026, 11, day),
            start_time=datetime(2026, 11, day, 9, 0),
            end_time=datetime(2026, 11, day, 10, 40),
            is_active=False, total_duration_minutes=100,
            teacher_id=self.teacher.id)
        db.session.add(session)
        db.session.commit()
        return session

    def _record_for(self, student, pct, session=None):
        session = session or self._session('Mathematics')
        record = AttendanceRecord(session_id=session.id,
                                  student_id=student.id,
                                  minutes_present=pct)
        record.calculate_status(100)
        record.attendance_percentage = pct
        db.session.add(record)
        db.session.commit()
        return record

    def _add_camera(self, name, camera_type='browser', url=None,
                    is_active=False):
        cam = CameraSource(teacher_id=self.teacher.id, name=name,
                           camera_type=camera_type, stream_url=url,
                           is_active=is_active)
        db.session.add(cam)
        db.session.commit()
        return cam

    def _add_schedule(self, group, course='Mathematics', day='Monday'):
        sched = Schedule(teacher_id=self.teacher.id,
                         course_name=course, course_code='CS-101',
                         department=group.department,
                         semester=group.semester, section=group.section,
                         day_of_week=day, start_time=time(9, 0),
                         end_time=time(10, 40), class_group_id=group.id)
        db.session.add(sched)
        db.session.commit()
        return sched

    # -- (1a) Dashboard camera switch: fetch vs normal POST --------------
    def test_camera_switch_fetch_returns_json_video_area(self):
        self._login_teacher()
        cam1 = self._add_camera('Laptop Cam', is_active=True)
        cam2 = self._add_camera('Phone IP Cam', camera_type='ip',
                                url='http://192.168.1.5:8080/video')
        resp = self._fetch('/dashboard/camera/select',
                           {'camera_id': str(cam2.id)})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data['ok'])
        self.assertIn('Phone IP Cam', data['html'])
        # Only the video area is returned — not a whole page.
        self.assertNotIn('<html', data['html'])
        # The primary camera is untouched by a viewing switch.
        self.assertTrue(CameraSource.query.get(cam1.id).is_active)

    def test_camera_switch_normal_post_still_redirects(self):
        self._login_teacher()
        cam = self._add_camera('Laptop Cam', is_active=True)
        resp = self.client.post('/dashboard/camera/select',
                                data={'camera_id': str(cam.id)})
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/dashboard', resp.headers['Location'])

    # -- (1b) Timetable pause/resume via fetch ---------------------------
    def test_timetable_pause_fetch_toggles_without_redirect(self):
        self._login_teacher()
        group = self._make_class()
        sched = self._add_schedule(group)
        resp = self._fetch(f'/timetable/toggle-pause/{sched.id}', {})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data['ok'])
        self.assertTrue(data['is_paused'])
        self.assertTrue(Schedule.query.get(sched.id).is_paused)
        resp = self._fetch(f'/timetable/toggle-pause/{sched.id}', {})
        self.assertFalse(resp.get_json()['is_paused'])
        # Normal POST keeps the old behaviour: flash + redirect.
        resp = self.client.post(f'/timetable/toggle-pause/{sched.id}')
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/timetable', resp.headers['Location'])

    # -- (1c) Timetable add via fetch ------------------------------------
    def test_timetable_add_fetch_returns_row_html(self):
        self._login_teacher()
        group = self._make_class()
        resp = self._fetch('/timetable/add', {
            'course_name': 'Physics', 'course_code': 'CS-102',
            'class_group_id': str(group.id), 'day_of_week': 'Tuesday',
            'start_time': '11:00', 'end_time': '12:40'})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data['ok'])
        self.assertIn('Physics', data['html'])
        self.assertIn('data-iba-schedule-row', data['html'])
        sched = Schedule.query.filter_by(course_name='Physics').first()
        self.assertIsNotNone(sched)
        resp = self.client.post('/timetable/add', data={
            'course_name': 'Chemistry', 'course_code': 'CS-103',
            'class_group_id': str(group.id), 'day_of_week': 'Wednesday',
            'start_time': '11:00', 'end_time': '12:40'})
        self.assertEqual(resp.status_code, 302)

    # -- (2) Timetable save button is left-aligned ------------------------
    def test_timetable_save_button_left_aligned(self):
        self._login_teacher()
        html = self.client.get('/timetable/').get_data(as_text=True)
        self.assertIn('md:col-span-2 flex items-end justify-start', html)
        self.assertIn('Save Class to Weekly Schedule', html)

    # -- (1d) Create a class via fetch ------------------------------------
    def test_create_class_fetch_returns_card_html(self):
        self._login_teacher()
        resp = self._fetch('/students/classes/create', {
            'name': 'BS CS-AI Section C — Semester 5',
            'department': 'BS Computer Science - AI',
            'semester': '5th', 'section': 'Section C',
            'course_name': 'Physics', 'course_code': 'CS-102'})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data['ok'])
        self.assertIn('Section C', data['html'])
        self.assertEqual(data['classes_total'], 1)
        self.assertIsNotNone(ClassGroup.query.filter_by(
            section='Section C').first())
        resp = self.client.post('/students/classes/create', data={
            'department': 'BS Computer Science - AI',
            'semester': '5th', 'section': 'Section D'})
        self.assertEqual(resp.status_code, 302)

    # -- (1e) Register a student via fetch --------------------------------
    def test_register_student_fetch_returns_new_count(self):
        self._login_teacher()
        group = self._make_class()
        resp = self._fetch('/students/enroll', {
            'class_group_id': str(group.id),
            'roll_number': '023-24-0001', 'name': 'Ali Raza',
            'email': 'ali@example.com'})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data['ok'])
        self.assertEqual(data['students_total'], 1)
        self.assertEqual(data['class_group_id'], group.id)
        # v11: the message carries the Roll Number + password —
        # no CMS ID is generated any more.
        self.assertIn('Roll Number:', data['message'])
        self.assertIn('023-24-0001', data['message'])
        self.assertNotIn('CMS-', data['message'])
        self.assertIn('Password:', data['message'])
        resp = self.client.post('/students/enroll', data={
            'class_group_id': str(group.id),
            'roll_number': '023-24-0002', 'name': 'Sara Khan'})
        self.assertEqual(resp.status_code, 302)

    # -- (1f) Correct a record via fetch ----------------------------------
    def test_correct_record_fetch_returns_row_html(self):
        self._login_teacher()
        group = self._make_class()
        student = self._add_student('023-24-0001', 'Ali Raza', group,
                                    pct=0.0)
        record = AttendanceRecord.query.filter_by(
            student_id=student.id).first()
        resp = self._fetch(f'/analytics/correct/{record.id}', {
            'status': 'Present', 'minutes_present': '90', 'reason': ''})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data['ok'])
        self.assertIn('Present', data['html'])
        self.assertIn('90.0 min', data['html'])
        fixed = AttendanceRecord.query.get(record.id)
        self.assertEqual(fixed.status, 'Present')
        # Normal POST redirects back to the per-class correct page.
        resp = self.client.post(f'/analytics/correct/{record.id}', data={
            'status': 'Late', 'minutes_present': '80', 'reason': ''})
        self.assertEqual(resp.status_code, 302)
        self.assertIn(f'/analytics/class/{group.id}/correct',
                      resp.headers['Location'])

    # -- (4) Sidebar order --------------------------------------------------
    def test_sidebar_order_is_exact(self):
        self._login_teacher()
        html = self.client.get('/dashboard').get_data(as_text=True)
        labels = ['Dashboard', 'Timetable', 'Cameras', 'Students',
                  'Analytics', 'Defaulters', 'ML Models']
        positions = [html.index(f'>{label}<') for label in labels]
        self.assertEqual(positions, sorted(positions),
                         'Sidebar is not in the v9.3 order: '
                         'Dashboard, Timetable, Cameras, Students, '
                         'Analytics, Defaulters, ML Models')

    # -- (3) Analytics main page --------------------------------------------
    def test_analytics_main_page_has_cards_search_and_kmeans_last(self):
        self._login_teacher()
        group_a = self._make_class()
        self._add_student('023-24-0001', 'Ali Raza', group_a, pct=100.0)
        group_b = self._make_class(section='Section C', course='Physics')
        self._add_student('023-24-0002', 'Sara Khan', group_b, pct=100.0)
        html = self.client.get('/analytics/').get_data(as_text=True)
        # Class cards, same style as the Students page, 2 buttons each.
        self.assertIn('Classes (2)', html)
        self.assertIn('Student attendance records', html)
        self.assertIn('Correct a record', html)
        # Global search bar (server-side, name="q").
        self.assertIn('name="q"', html)
        self.assertIn('Search any student', html)
        # The old all-students records table is gone from this page.
        self.assertNotIn('id="ibaAnalyticsTable"', html)
        # K-Means is at the very bottom, after the class cards.
        self.assertGreater(html.index('K-Means student clustering'),
                           html.index('Classes (2)'))
        self.assertGreater(html.index('K-Means student clustering'),
                           html.index('Search any student'))
        # Filters are still on top.
        self.assertIn('Multi-parameter search filters', html)
        self.assertLess(html.index('Multi-parameter search filters'),
                        html.index('Search any student'))

    def test_analytics_global_search_finds_student_any_class(self):
        self._login_teacher()
        group_a = self._make_class()
        self._add_student('023-24-0001', 'Ali Raza', group_a, pct=100.0)
        group_b = self._make_class(section='Section C', course='Physics')
        self._add_student('023-24-0002', 'Sara Khan', group_b, pct=100.0)
        html = self.client.get(
            '/analytics/?q=Sara').get_data(as_text=True)
        self.assertIn('Search results for "Sara"', html)
        self.assertIn('Sara Khan', html)
        self.assertIn('Class</th>', html)
        self.assertIn(f'/analytics/class/{group_b.id}/records', html)
        # The other class's student is not in the results table.
        # (The filter's Student dropdown still lists every student,
        # so the check is scoped to the results section.)
        results = html.split('Search results for "Sara"')[1].split(
            'Classes (')[0]
        self.assertNotIn('Ali Raza', results)

    def test_analytics_global_search_respects_course_filter(self):
        self._login_teacher()
        group_a = self._make_class()
        maths = self._session('Mathematics')
        physics = self._session('Physics')
        ali = self._add_student('023-24-0001', 'Ali Raza', group_a)
        self._record_for(ali, 100.0, session=maths)
        self._record_for(ali, 0.0, session=physics)
        # With a Physics filter, Ali's search hit is his Physics row.
        html = self.client.get(
            '/analytics/?q=Ali&course=Physics').get_data(as_text=True)
        self.assertIn('Ali Raza', html)
        # The class-card records link carries the filter along.
        self.assertIn('course=Physics', html)

    # -- (3) Per-class records / correct pages ------------------------------
    def test_per_class_records_page_only_that_class(self):
        self._login_teacher()
        group_a = self._make_class()
        self._add_student('023-24-0001', 'Ali Raza', group_a, pct=100.0)
        group_b = self._make_class(section='Section C', course='Physics')
        self._add_student('023-24-0002', 'Sara Khan', group_b, pct=50.0)
        html = self.client.get(
            f'/analytics/class/{group_a.id}/records').get_data(as_text=True)
        self.assertIn('Ali Raza', html)
        self.assertNotIn('Sara Khan', html)
        self.assertIn('Back to Analytics', html)
        self.assertIn('Select Course', html)  # scoped filter bar
        self.assertIn('Roll No', html)
        self.assertIn('Aggregate Attendance', html)
        # The other class's page shows only its own student.
        html_b = self.client.get(
            f'/analytics/class/{group_b.id}/records').get_data(as_text=True)
        self.assertIn('Sara Khan', html_b)
        self.assertNotIn('Ali Raza', html_b)

    def test_per_class_correct_page_only_that_class(self):
        self._login_teacher()
        group_a = self._make_class()
        ali = self._add_student('023-24-0001', 'Ali Raza', group_a,
                                pct=0.0)
        group_b = self._make_class(section='Section C', course='Physics')
        self._add_student('023-24-0002', 'Sara Khan', group_b, pct=100.0)
        html = self.client.get(
            f'/analytics/class/{group_a.id}/correct').get_data(as_text=True)
        self.assertIn('Ali Raza', html)
        self.assertNotIn('Sara Khan', html)
        self.assertIn('Minutes present', html)
        self.assertIn('Reason (optional)', html)
        self.assertIn('Back to Analytics', html)

    # -- (5) Defaulters: cards, global + per-class lists --------------------
    def _seed_defaulters(self):
        group_a = self._make_class()
        low = self._add_student('023-24-0001', 'Ali Raza', group_a,
                                pct=45.0)
        high = self._add_student('023-24-0002', 'Sara Khan', group_a,
                                 pct=96.0)
        group_b = self._make_class(section='Section C', course='Physics')
        low_b = self._add_student('023-24-0003', 'Bilal Ahmed', group_b,
                                  pct=60.0)
        return group_a, group_b, low, high, low_b

    def test_defaulters_cards_page_and_lists(self):
        self._login_teacher()
        group_a, group_b, low, high, low_b = self._seed_defaulters()
        html = self.client.get('/analytics/defaulters').get_data(as_text=True)
        self.assertIn('All defaulters (all classes)', html)
        self.assertIn(group_a.display_name(), html)
        self.assertIn(group_b.display_name(), html)
        # Global list: both defaulters, with their class mentioned.
        html = self.client.get(
            '/analytics/defaulters/all').get_data(as_text=True)
        self.assertIn('Ali Raza', html)
        self.assertIn('Bilal Ahmed', html)
        self.assertIn('Class</th>', html)
        self.assertIn(group_a.display_name(), html)
        self.assertIn(group_b.display_name(), html)
        # Eligible students are in the Non-defaulters section.
        self.assertIn('Non-defaulters', html)
        self.assertIn('Sara Khan', html)
        # Per-class list: only that class's students.
        html = self.client.get(
            f'/analytics/defaulters/class/{group_a.id}').get_data(as_text=True)
        self.assertIn('Ali Raza', html)
        self.assertIn('Sara Khan', html)
        self.assertNotIn('Bilal Ahmed', html)

    def test_defaulters_search_bar_finds_student_across_classes(self):
        self._login_teacher()
        group_a, group_b, low, high, low_b = self._seed_defaulters()
        html = self.client.get(
            '/analytics/defaulters?q=Bilal').get_data(as_text=True)
        self.assertIn('Search results for "Bilal"', html)
        self.assertIn('Bilal Ahmed', html)
        self.assertIn(group_b.display_name(), html)

    def test_ineligible_badge_text_only(self):
        self._login_teacher()
        self._seed_defaulters()
        html = self.client.get(
            '/analytics/defaulters/all').get_data(as_text=True)
        self.assertIn('Ineligible', html)
        self.assertNotIn('Ineligible / Barred', html)
        self.assertNotIn('❌', html)
        # "Barred from Final Exam" stays everywhere else it belongs.
        self.assertIn('Barred from Final Exam', html)

    def test_defaulters_export_both_scopes(self):
        self._login_teacher()
        group_a, group_b, low, high, low_b = self._seed_defaulters()
        resp = self.client.get('/analytics/defaulters/export-excel')
        self.assertEqual(resp.status_code, 200)
        values = _flat(_xlsx_values(resp.data))
        self.assertIn('Ali Raza', values)
        self.assertIn('Bilal Ahmed', values)
        self.assertNotIn('Sara Khan', values)
        resp = self.client.get(
            '/analytics/defaulters/export-excel'
            f'?class_group_id={group_a.id}')
        self.assertEqual(resp.status_code, 200)
        values = _flat(_xlsx_values(resp.data))
        self.assertIn('Ali Raza', values)
        self.assertNotIn('Bilal Ahmed', values)

    # -- (6) Settings ---------------------------------------------------------
    def test_settings_full_width_and_exact_card_order(self):
        self._login_teacher()
        html = self.client.get('/settings/').get_data(as_text=True)
        self.assertNotIn('max-w-2xl', html)
        self.assertNotIn('My recent activity', html)
        # v9.4: the Keyboard shortcuts CARD is gone (its <h2>). The
        # Alt+1..5 handler in base.html still has a "Keyboard
        # shortcuts" comment in its own code — that is the
        # implementation, not the card.
        self.assertNotIn('>Keyboard shortcuts</h2>', html)
        # v11.0: footers + About card bumped v9.4 -> v11.0. (The page
        # still mentions v9.4 in its own HTML comments, so only the
        # live version string is asserted here.)
        self.assertIn('v11.0', html)
        # v9.4: Keyboard shortcuts card removed; Helpline + Feedback
        # merged into one "Help & Feedback" card.
        headings = ['Personal Details', 'Your account',
                    'Attendance policy', 'Appearance',
                    'Data management', 'Email alerts',
                    'Frequently asked questions', 'Help &amp; Feedback',
                    'About Attenova']
        # Match the <h2> headings, not stray mentions in card text
        # (the Personal Details card itself mentions "Helpline").
        positions = [html.index(f'>{h}</h2>') for h in headings]
        self.assertEqual(positions, sorted(positions),
                         'Settings cards are not in the v9.4 order')

    def test_personal_details_save_updates_name_everywhere(self):
        self._login_teacher()
        # v9.4: the form is Name / Qualification / Email — no
        # Department input any more (the stored value is untouched),
        # and the email is editable now.
        resp = self.client.post('/settings/personal-details', data={
            'name': 'Prof. New Name',
            'qualification': 'M.Phil Computer Science',
            'email': 'newname@iba-suk.edu.pk'}, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        teacher = Teacher.query.get(self.teacher.id)
        self.assertEqual(teacher.name, 'Prof. New Name')
        self.assertEqual(teacher.qualification, 'M.Phil Computer Science')
        self.assertEqual(teacher.email, 'newname@iba-suk.edu.pk')
        self.assertEqual(teacher.department, 'Computer Science')
        # Topbar + dashboard welcome + Your account card read it live.
        dash = self.client.get('/dashboard').get_data(as_text=True)
        self.assertIn('Prof. New Name', dash)
        settings = self.client.get('/settings/').get_data(as_text=True)
        self.assertIn('Prof. New Name', settings)
        self.assertIn('M.Phil Computer Science', settings)
        # No Department input and no read-only email any more.
        self.assertNotIn('name="department"', settings)
        self.assertNotIn('readonly', settings)
        self.assertIn('name="email"', settings)

    def test_personal_details_requires_name(self):
        self._login_teacher()
        resp = self.client.post('/settings/personal-details', data={
            'name': '', 'qualification': 'M.Phil Computer Science',
            'email': 'demo@iba-suk.edu.pk'},
            follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn('Name is required', resp.get_data(as_text=True))
        self.assertEqual(Teacher.query.get(self.teacher.id).name,
                         'Demo Teacher')

    def test_defaulter_email_signed_with_teacher_name(self):
        patcher = mock.patch("app.services.email_service.smtplib.SMTP")
        mock_cls = patcher.start()
        self.addCleanup(patcher.stop)
        server = mock_cls.return_value.__enter__.return_value
        with _smtp_env(SMTP_HOST="smtp.gmail.com", SMTP_PORT="587",
                       SMTP_USER="teacher@gmail.com",
                       SMTP_PASSWORD="abcdefghijklmnop"):
            sent, _message = send_defaulter_alert(
                "student@example.com", "Ali", 60.0,
                teacher_name="Prof. New Name")
        self.assertTrue(sent)
        body = server.send_message.call_args[0][0].get_content()
        self.assertIn('— Prof. New Name (via Attenova)', body)

    def test_qualification_migration_on_fresh_db(self):
        # A teacher created through the ORM keeps the qualification.
        self.teacher.qualification = 'M.Phil Computer Science'
        db.session.commit()
        again = Teacher.query.get(self.teacher.id)
        self.assertEqual(again.qualification, 'M.Phil Computer Science')

    def test_qualification_migration_adds_column_to_legacy_db(self):
        # A database built before v9.3 has no teachers.qualification.
        # Build one from the current schema, drop the column, then
        # start the app against it — startup must add it back.
        from app.config import config_by_name
        fd, path = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        try:
            testing_cfg = config_by_name['testing']
            old_uri = testing_cfg.SQLALCHEMY_DATABASE_URI
            testing_cfg.SQLALCHEMY_DATABASE_URI = 'sqlite:///' + path
            try:
                build_app = create_app('testing')
                build_ctx = build_app.app_context()
                build_ctx.push()
                try:
                    db.create_all()
                    old = Teacher(name='Old Teacher',
                                  email='old@iba-suk.edu.pk',
                                  department='Computer Science')
                    old.set_password('OldPass1')
                    db.session.add(old)
                    db.session.commit()
                finally:
                    db.session.remove()
                    build_ctx.pop()
                conn = sqlite3.connect(path)
                conn.execute('ALTER TABLE teachers '
                             'DROP COLUMN qualification')
                cols = {r[1] for r in conn.execute(
                    'PRAGMA table_info(teachers)')}
                self.assertNotIn('qualification', cols)
                conn.close()
                # Starting the app again runs the v9.3 migration.
                app2 = create_app('testing')
                ctx2 = app2.app_context()
                ctx2.push()
                try:
                    cols = {r[1] for r in db.session.execute(
                        text('PRAGMA table_info(teachers)'))}
                    self.assertIn('qualification', cols)
                    kept = Teacher.query.filter_by(
                        email='old@iba-suk.edu.pk').first()
                    self.assertIsNotNone(kept)
                    self.assertEqual(kept.name, 'Old Teacher')
                finally:
                    db.session.remove()
                    ctx2.pop()
            finally:
                testing_cfg.SQLALCHEMY_DATABASE_URI = old_uri
        finally:
            if os.path.exists(path):
                os.unlink(path)

    def test_faq_helpline_and_feedback(self):
        self._login_teacher()
        html = self.client.get('/settings/').get_data(as_text=True)
        self.assertIn('How do I add a class?', html)
        self.assertIn('What is the 75% rule?', html)
        self.assertIn('How does the camera switch on the Dashboard work?',
                      html)
        self.assertIn('bahadurali.bscsaif24@iba-suk.edu.pk', html)
        self.assertIn('Email the developer', html)
        # Feedback: submit, then it is listed below the form.
        # v9.4: a star rating is required now.
        resp = self.client.post('/settings/feedback', data={
            'name': 'Demo Teacher', 'email': 'demo@iba-suk.edu.pk',
            'message': 'Please add a dark mode.', 'rating': '5'},
            follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn('Thank you', html)
        self.assertIn('Please add a dark mode.', html)
        self.assertIn('Submitted feedback', html)
        self.assertEqual(Feedback.query.count(), 1)
        # An empty message is refused.
        resp = self.client.post('/settings/feedback', data={
            'message': '   ', 'rating': '4'}, follow_redirects=True)
        self.assertIn('Please write your feedback', resp.get_data(as_text=True))
        self.assertEqual(Feedback.query.count(), 1)

    def test_about_attenova_redesigned(self):
        self._login_teacher()
        html = self.client.get('/settings/').get_data(as_text=True)
        about = html.index('About Attenova')
        # About is the LAST card on the page.
        # v9.4: Feedback lives inside the merged "Help & Feedback"
        # card now; the broken `from-iba-navy` gradient is fixed.
        self.assertGreater(about, html.index('Help &amp; Feedback'))
        self.assertIn('bg-gradient-to-r from-iba-blue', html)
        self.assertNotIn('from-iba-navy', html)
        self.assertNotIn('border-iba-navy', html)
        self.assertIn('iba-about-shine', html)
        self.assertIn('Multi-camera switching', html)
        self.assertIn('Face recognition', html)
        self.assertIn('Timetable auto-attendance', html)
        self.assertIn('Per-course analytics', html)
        self.assertIn('Defaulters, transcripts', html)
        self.assertIn('Student portal', html)
        self.assertIn('Developed by Bahadur Ali', html)
        self.assertIn('Aspiring Machine Learning Engineer', html)

    # -- footers --------------------------------------------------------------
    def test_footers_show_v11(self):
        # v11.0: footers bumped v9.4 -> v11.0 (was test_footers_show_v94).
        # /dashboard (no trailing slash) needs a login; the old
        # '/dashboard/' only worked because it 404'd into the footer.
        # Check the landing page first — once logged in, '/' redirects
        # to the dashboard.
        landing = self.client.get('/').get_data(as_text=True)
        self.assertIn('v11.0', landing)
        # The footer line itself carries the version (the landing page
        # has no other version string to confuse it with).
        self.assertIn('Crafted by Bahadur Ali &middot; v11.0</p>', landing)
        self._login_teacher()
        html = self.client.get('/dashboard').get_data(as_text=True)
        self.assertIn('v11.0', html)


if __name__ == '__main__':
    unittest.main()
