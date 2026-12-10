"""Phase 21 tests (v11.0): one student ID (Roll Number only) + face
enrolment by email (direct invite + Google Form link + vectors-only
bulk mode).

Part A — Roll Number is the only student ID:
  * The students table is rebuilt on startup (SQLite) so a roll
    number is unique PER TEACHER, not globally: two teachers may
    each have 023-24-0001, one teacher may not have it twice. The
    rebuild is tested on a copy of a v9.4 database first (rows
    survive, CMS IDs stay, passwords stay).
  * No CMS ID is generated any more (new students get cms_id NULL);
    the column stays until the next version. Login takes the Roll
    Number; a legacy CMS ID still logs in; a roll number shared by
    two teachers shows a teacher picker (names only). The generic
    failure message and the 5-failures lockout still work.
  * Enrolment, CSV import/export, bulk photos and the class list are
    all teacher-scoped and CMS-ID-free.

Part B — face enrolment by email:
  * Direct invite: a per-student email with a one-time
    /enrol-face/<token> link. The token is 256-bit random, stored
    only as an HMAC-SHA256 (keyed with SECRET_KEY), single-use,
    7-day expiry; forged/expired/used tokens all get the same
    generic error page. All 3 angles are required; a bad angle is
    retried while the good ones are kept.
  * Google Form link: per-class URL (validated to Google Forms
    only); the email carries the form link + photo naming rule.
  * Vectors-only bulk mode: the photos are converted to vectors and
    never written to disk.
"""
import contextlib
import csv
import hashlib
import hmac
import io
import os
import re
import sqlite3
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta
from unittest import mock

import numpy as np
from flask_bcrypt import Bcrypt
from PIL import Image

from app import create_app, db
from app.models import (ClassGroup, FaceEnrolmentInvite, Student, Teacher,
                        get_or_create_class_group)
from app.routes.auth import reset_login_attempts
from app.routes.student import reset_student_login_attempts
from app.services.scheduler_service import AutomatedSchedulerService

TOKEN_RE = re.compile(r'name="csrf_token" value="([^\"]+)"')
LINK_RE = re.compile(r'/enrol-face/([0-9]+\.[A-Za-z0-9_\-]+)')
GENERIC_ERROR = ('This enrolment link is not valid any more. Please ask '
                 'your teacher to send you a new one.')

SMTP_KEYS = ["SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD",
             "SMTP_FROM", "SMTP_USE_TLS"]
GOOD_ENV = {
    "SMTP_HOST": "smtp.gmail.com",
    "SMTP_PORT": "587",
    "SMTP_USER": "teacher@gmail.com",
    "SMTP_PASSWORD": "abcdefghijklmnop",
}


@contextlib.contextmanager
def _smtp_env(**overrides):
    """Set SMTP_* env vars for one test, restoring them after."""
    saved = {k: os.environ.get(k) for k in SMTP_KEYS}
    for k in SMTP_KEYS:
        os.environ.pop(k, None)
    os.environ.update(overrides)
    try:
        yield
    finally:
        for k in SMTP_KEYS:
            os.environ.pop(k, None)
        for k, value in saved.items():
            if value is not None:
                os.environ[k] = value


def _test_image_bytes():
    """A sharp, well-lit random-noise JPEG (passes the blur check)."""
    arr = np.random.randint(0, 256, (128, 128, 3), dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, 'JPEG', quality=90)
    return buf.getvalue()


class Phase21TestCase(unittest.TestCase):
    def setUp(self):
        reset_login_attempts()
        reset_student_login_attempts()
        AutomatedSchedulerService.shutdown()
        self.app = create_app('testing')
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.client = self.app.test_client()
        self.upload_folder = self.app.config['UPLOAD_FOLDER']
        self._photo_files = []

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
        for name in self._photo_files:
            path = os.path.join(self.upload_folder, name)
            if os.path.exists(path):
                os.remove(path)

    # -- helpers ---------------------------------------------------------
    def _csrf_token(self, url='/auth/login'):
        resp = self.client.get(url)
        match = TOKEN_RE.search(resp.get_data(as_text=True))
        self.assertIsNotNone(match, f'No CSRF token found on {url}')
        return match.group(1)

    def _login_teacher(self, email='demo@iba-suk.edu.pk',
                       password='Demo' + '1234'):
        # Idempotent: a second call in the same test finds the login
        # page already redirecting (logged in) and just returns.
        resp = self.client.get('/auth/login')
        match = TOKEN_RE.search(resp.get_data(as_text=True))
        if match is None:
            return resp
        return self.client.post('/auth/login', data={
            'email': email, 'password': password,
            'csrf_token': match.group(1),
        }, follow_redirects=True)

    def _make_teacher(self, name, email, password='Teach' + 'er2'):
        teacher = Teacher(name=name, email=email,
                          department="Computer Science", is_active=True)
        teacher.set_password(password)
        db.session.add(teacher)
        db.session.commit()
        return teacher

    def _make_class(self, teacher=None, department='BS Computer Science - AI',
                    semester='5th', section='Section B',
                    course='Mathematics'):
        teacher = teacher or self.teacher
        group = get_or_create_class_group(
            teacher.id, department, semester, section, course_name=course)
        db.session.commit()
        return group

    def _add_student(self, roll, name, group, teacher=None,
                     email='ali@example.com', password='Student1',
                     cms_id=None):
        student = Student(roll_number=roll, name=name,
                          department=group.department,
                          semester=group.semester,
                          section=group.section, email=email,
                          teacher_id=(teacher or self.teacher).id,
                          class_group_id=group.id, cms_id=cms_id)
        student.set_portal_password(password)
        db.session.add(student)
        db.session.commit()
        return student

    def _mock_smtp(self):
        patcher = mock.patch("app.services.email_service.smtplib.SMTP")
        mock_smtp_cls = patcher.start()
        self.addCleanup(patcher.stop)
        server = mock_smtp_cls.return_value.__enter__.return_value
        return mock_smtp_cls, server

    def _last_email_text(self, server):
        msg = server.send_message.call_args[0][0]
        return msg.get_body(preferencelist=('plain')).get_content()

    def _send_invite(self, student, method='direct', token=None):
        """POST the invite send route for one student; return response."""
        # The token comes from the Students page (any logged-in
        # teacher can reach it — the class page 404s for a teacher
        # who does not own that class).
        token = token or self._csrf_token('/students/')
        return self.client.post(
            '/students/enrolment-invites/send'
            f'?student_id={student.id}',
            data={'method': method, 'csrf_token': token},
            follow_redirects=True)

    # -- Part A: login ----------------------------------------------------
    def test_student_login_with_roll_number(self):
        group = self._make_class()
        self._add_student('023-24-0001', 'Ali Raza', group, cms_id=None)
        token = self._csrf_token('/student/login')
        resp = self.client.post('/student/login', data={
            'login_id': '023-24-0001', 'password': 'Student1',
            'csrf_token': token}, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn('Ali Raza', resp.get_data(as_text=True))

    def test_student_login_with_legacy_cms_id_still_works(self):
        group = self._make_class()
        self._add_student('023-24-0001', 'Ali Raza', group,
                          cms_id='CMS-0001')
        token = self._csrf_token('/student/login')
        resp = self.client.post('/student/login', data={
            'cms_id': 'CMS-0001', 'password': 'Student1',
            'csrf_token': token}, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn('Ali Raza', resp.get_data(as_text=True))

    def test_student_login_page_says_roll_number_not_cms_id(self):
        html = self.client.get('/student/login').get_data(as_text=True)
        self.assertIn('Roll Number', html)
        self.assertNotIn('CMS ID', html)
        self.assertNotIn('CMS-0001', html)

    def test_ambiguous_roll_shows_teacher_picker(self):
        group1 = self._make_class()
        teacher2 = self._make_teacher('Second Teacher',
                                      'second@iba-suk.edu.pk')
        group2 = self._make_class(teacher=teacher2)
        self._add_student('023-24-0001', 'Ali Raza', group1)
        self._add_student('023-24-0001', 'Sara Khan', group2,
                          teacher=teacher2, password='Student2')
        token = self._csrf_token('/student/login')
        resp = self.client.post('/student/login', data={
            'login_id': '023-24-0001', 'password': 'Student1',
            'csrf_token': token}, follow_redirects=True)
        html = resp.get_data(as_text=True)
        # The picker names both teachers and logs nobody in yet.
        self.assertIn('choose your teacher', html)
        self.assertIn('Demo Teacher', html)
        self.assertIn('Second Teacher', html)
        self.assertNotIn('Ali Raza', html)
        self.assertNotIn('Sara Khan', html)

    def test_teacher_picker_logs_in_with_picked_teacher(self):
        group1 = self._make_class()
        teacher2 = self._make_teacher('Second Teacher',
                                      'second@iba-suk.edu.pk')
        group2 = self._make_class(teacher=teacher2)
        self._add_student('023-24-0001', 'Ali Raza', group1)
        sara = self._add_student('023-24-0001', 'Sara Khan', group2,
                                 teacher=teacher2, password='Student2')
        token = self._csrf_token('/student/login')
        resp = self.client.post('/student/login', data={
            'login_id': '023-24-0001', 'password': 'Student2',
            'teacher_id': str(teacher2.id), 'csrf_token': token},
            follow_redirects=True)
        html = resp.get_data(as_text=True)
        self.assertIn('Sara Khan', html)
        self.assertNotIn('Ali Raza', html)

    def test_unknown_roll_is_generic_error(self):
        token = self._csrf_token('/student/login')
        resp = self.client.post('/student/login', data={
            'login_id': '023-24-9999', 'password': 'Whatever1',
            'csrf_token': token}, follow_redirects=True)
        html = resp.get_data(as_text=True)
        self.assertIn('Invalid Roll Number or password', html)
        self.assertNotIn('023-24-9999', html)

    def test_student_login_lockout_still_works_by_roll_number(self):
        group = self._make_class()
        self._add_student('023-24-0001', 'Ali Raza', group)
        for _ in range(5):
            token = self._csrf_token('/student/login')
            self.client.post('/student/login', data={
                'login_id': '023-24-0001', 'password': 'WrongPass1',
                'csrf_token': token})
        token = self._csrf_token('/student/login')
        resp = self.client.post('/student/login', data={
            'login_id': '023-24-0001', 'password': 'Student1',
            'csrf_token': token}, follow_redirects=True)
        self.assertIn('Too many failed login attempts',
                      resp.get_data(as_text=True))

    # -- Part A: enrol / import / export / class list ---------------------
    def test_enrol_same_roll_under_another_teacher_works(self):
        group1 = self._make_class()
        teacher2 = self._make_teacher('Second Teacher',
                                      'second@iba-suk.edu.pk')
        group2 = self._make_class(teacher=teacher2)
        self._add_student('023-24-0001', 'Ali Raza', group1)
        self._login_teacher(email='second@iba-suk.edu.pk',
                            password='Teacher2')
        token = self._csrf_token('/students/')
        resp = self.client.post('/students/enroll', data={
            'roll_number': '023-24-0001', 'name': 'Sara Khan',
            'email': 's@x.pk', 'class_group_id': str(group2.id),
            'csrf_token': token}, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        both = Student.query.filter_by(
            roll_number='023-24-0001').all()
        self.assertEqual(len(both), 2)
        self.assertEqual({s.teacher_id for s in both},
                         {self.teacher.id, teacher2.id})

    def test_enrol_duplicate_roll_under_same_teacher_rejected(self):
        group = self._make_class()
        self._add_student('023-24-0001', 'Ali Raza', group)
        self._login_teacher()
        token = self._csrf_token('/students/')
        resp = self.client.post('/students/enroll', data={
            'roll_number': '023-24-0001', 'name': 'Copy Cat',
            'class_group_id': str(group.id), 'csrf_token': token},
            follow_redirects=True)
        self.assertIn('already registered', resp.get_data(as_text=True))
        self.assertEqual(Student.query.filter_by(
            roll_number='023-24-0001').count(), 1)

    def test_csv_import_same_roll_under_another_teacher_works(self):
        group1 = self._make_class()
        teacher2 = self._make_teacher('Second Teacher',
                                      'second@iba-suk.edu.pk')
        group2 = self._make_class(teacher=teacher2)
        self._add_student('023-24-0001', 'Ali Raza', group1)
        self._login_teacher(email='second@iba-suk.edu.pk',
                            password='Teacher2')
        token = self._csrf_token('/students/')
        csv_text = ('roll_number,name,department,semester,section,email\n'
                    '023-24-0001,Sara Khan,BS Computer Science - AI,5th,'
                    'Section B,s@x.pk\n')
        resp = self.client.post('/students/import', data={
            'csv_file': (io.BytesIO(csv_text.encode()), 'students.csv'),
            'class_group_id': str(group2.id), 'csrf_token': token},
            follow_redirects=True, content_type='multipart/form-data')
        html = resp.get_data(as_text=True)
        self.assertIn('1 student(s) imported, 0 skipped', html)
        sara = Student.query.filter_by(teacher_id=teacher2.id).first()
        self.assertIsNotNone(sara)
        self.assertEqual(sara.name, 'Sara Khan')

    def test_csv_import_duplicate_under_same_teacher_skipped(self):
        group = self._make_class()
        self._add_student('023-24-0001', 'Ali Raza', group)
        self._login_teacher()
        token = self._csrf_token('/students/')
        csv_text = ('roll_number,name,department,semester,section,email\n'
                    '023-24-0001,Copy Cat,BS Computer Science - AI,5th,'
                    'Section B,c@x.pk\n')
        resp = self.client.post('/students/import', data={
            'csv_file': (io.BytesIO(csv_text.encode()), 'students.csv'),
            'class_group_id': str(group.id), 'csrf_token': token},
            follow_redirects=True, content_type='multipart/form-data')
        self.assertIn('0 student(s) imported, 1 skipped',
                      resp.get_data(as_text=True))
        self.assertEqual(Student.query.count(), 1)

    def test_export_csv_has_no_cms_id_column(self):
        group = self._make_class()
        self._add_student('023-24-0001', 'Ali Raza', group)
        self._login_teacher()
        resp = self.client.get('/students/export')
        self.assertEqual(resp.status_code, 200)
        text = resp.get_data(as_text=True)
        rows = list(csv.reader(io.StringIO(text)))
        self.assertEqual(rows[0], ['roll_number', 'name', 'department',
                                   'semester', 'section', 'email',
                                   'password'])
        self.assertNotIn('cms_id', text)
        self.assertNotIn('CMS-', text)

    def test_class_detail_shows_no_cms_id(self):
        group = self._make_class()
        self._add_student('023-24-0001', 'Ali Raza', group)
        self._login_teacher()
        html = self.client.get(
            f'/students/class/{group.id}').get_data(as_text=True)
        self.assertIn('023-24-0001', html)
        self.assertIn('Ali Raza', html)
        self.assertIn('Not enrolled', html)
        self.assertNotIn('CMS ID', html)
        self.assertNotIn('CMS-', html)

    # -- Part B: direct invite ---------------------------------------------
    def _send_direct_invite(self, student):
        """Send a direct invite (mock SMTP); return (resp, token, server)."""
        self._login_teacher()
        _cls, server = self._mock_smtp()
        with _smtp_env(**GOOD_ENV):
            resp = self._send_invite(student, method='direct')
        text = self._last_email_text(server)
        match = LINK_RE.search(text)
        self.assertIsNotNone(match, 'No enrol link in the email')
        return resp, match.group(1), server

    def test_send_direct_invite_creates_invite_and_sends_email(self):
        group = self._make_class()
        student = self._add_student('023-24-0001', 'Ali Raza', group)
        resp, token, server = self._send_direct_invite(student)
        html = resp.get_data(as_text=True)
        self.assertIn('Sent enrolment email to 1 student(s)', html)
        invite = FaceEnrolmentInvite.query.filter_by(
            student_id=student.id).first()
        self.assertIsNotNone(invite)
        self.assertEqual(invite.method, 'direct')
        self.assertIsNotNone(invite.token_hash)
        self.assertIsNotNone(invite.expires_at)
        self.assertIsNotNone(invite.sent_at)
        self.assertIsNone(invite.used_at)
        # The email carries the link + photo instructions, no password.
        text = self._last_email_text(server)
        self.assertIn('/enrol-face/', text)
        self.assertIn('Front', text)
        self.assertIn('7 days', text)
        self.assertNotIn('Student1', text)

    def test_invite_token_is_hmac_not_raw(self):
        group = self._make_class()
        student = self._add_student('023-24-0001', 'Ali Raza', group)
        _resp, token, _server = self._send_direct_invite(student)
        invite_id, secret = token.split('.', 1)
        invite = FaceEnrolmentInvite.query.get(int(invite_id))
        # The raw secret is nowhere in the database row.
        self.assertNotIn(secret, invite.token_hash)
        self.assertNotEqual(token, invite.token_hash)
        expected = hmac.new(
            self.app.config['SECRET_KEY'].encode('utf-8'),
            f'{invite_id}:{secret}'.encode('utf-8'),
            hashlib.sha256).hexdigest()
        self.assertEqual(invite.token_hash, expected)

    def test_enrol_face_page_shows_student_and_class(self):
        group = self._make_class()
        student = self._add_student('023-24-0001', 'Ali Raza', group)
        _resp, token, _server = self._send_direct_invite(student)
        resp = self.client.get(f'/enrol-face/{token}')
        html = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn('Ali Raza', html)
        self.assertIn('023-24-0001', html)
        self.assertIn('BS Computer Science - AI', html)
        self.assertIn('Section B', html)
        self.assertIn('photo_front', html)
        self.assertIn('photo_left', html)
        self.assertIn('photo_right', html)

    def test_enrol_face_upload_enrols_student(self):
        group = self._make_class()
        student = self._add_student('023-24-0001', 'Ali Raza', group)
        self._photo_files.append('023-24-0001.jpg')
        _resp, token, _server = self._send_direct_invite(student)
        page = self.client.get(f'/enrol-face/{token}')
        csrf = TOKEN_RE.search(page.get_data(as_text=True)).group(1)
        img = _test_image_bytes()
        resp = self.client.post(
            f'/enrol-face/{token}',
            data={'photo_front': (io.BytesIO(img), 'front.jpg'),
                  'photo_left': (io.BytesIO(img), 'left.jpg'),
                  'photo_right': (io.BytesIO(img), 'right.jpg'),
                  'csrf_token': csrf},
            follow_redirects=True, content_type='multipart/form-data')
        html = resp.get_data(as_text=True)
        self.assertIn('Done — your face is enrolled!', html)
        fresh = Student.query.get(student.id)
        self.assertIsNotNone(fresh.face_embedding_json)
        invite = FaceEnrolmentInvite.query.filter_by(
            student_id=student.id).first()
        self.assertIsNotNone(invite.used_at)
        self.assertTrue(os.path.exists(os.path.join(
            self.upload_folder, '023-24-0001.jpg')))
        for angle in ('front', 'left', 'right'):
            self.assertFalse(os.path.exists(os.path.join(
                self.upload_folder, f'023-24-0001_{angle}.jpg')))

    def test_enrol_face_missing_angle_keeps_good_ones(self):
        group = self._make_class()
        student = self._add_student('023-24-0001', 'Ali Raza', group)
        self._photo_files.append('023-24-0001.jpg')
        _resp, token, _server = self._send_direct_invite(student)
        img = _test_image_bytes()
        page = self.client.get(f'/enrol-face/{token}')
        csrf = TOKEN_RE.search(page.get_data(as_text=True)).group(1)
        resp = self.client.post(
            f'/enrol-face/{token}',
            data={'photo_front': (io.BytesIO(img), 'front.jpg'),
                  'photo_left': (io.BytesIO(img), 'left.jpg'),
                  'csrf_token': csrf},
            follow_redirects=True, content_type='multipart/form-data')
        html = resp.get_data(as_text=True)
        self.assertIn('Some photos need attention', html)
        self.assertIn('Right photo', html)
        self.assertIn('Already received: front, left', html)
        # Retry with only the missing angle — the good ones are kept.
        page = self.client.get(f'/enrol-face/{token}')
        csrf = TOKEN_RE.search(page.get_data(as_text=True)).group(1)
        resp = self.client.post(
            f'/enrol-face/{token}',
            data={'photo_right': (io.BytesIO(img), 'right.jpg'),
                  'csrf_token': csrf},
            follow_redirects=True, content_type='multipart/form-data')
        self.assertIn('Done — your face is enrolled!',
                      resp.get_data(as_text=True))
        self.assertIsNotNone(
            Student.query.get(student.id).face_embedding_json)

    def test_enrol_face_forged_token_gets_generic_error(self):
        resp = self.client.get('/enrol-face/9999.not-a-real-secret')
        html = resp.get_data(as_text=True)
        self.assertIn(GENERIC_ERROR, html)
        self.assertNotIn('Ali Raza', html)

    def test_enrol_face_expired_token_gets_generic_error(self):
        group = self._make_class()
        student = self._add_student('023-24-0001', 'Ali Raza', group)
        _resp, token, _server = self._send_direct_invite(student)
        invite = FaceEnrolmentInvite.query.filter_by(
            student_id=student.id).first()
        invite.expires_at = datetime.utcnow() - timedelta(days=1)
        db.session.commit()
        html = self.client.get(f'/enrol-face/{token}').get_data(as_text=True)
        self.assertIn(GENERIC_ERROR, html)

    def test_enrol_face_used_token_gets_generic_error(self):
        group = self._make_class()
        student = self._add_student('023-24-0001', 'Ali Raza', group)
        self._photo_files.append('023-24-0001.jpg')
        _resp, token, _server = self._send_direct_invite(student)
        page = self.client.get(f'/enrol-face/{token}')
        csrf = TOKEN_RE.search(page.get_data(as_text=True)).group(1)
        img = _test_image_bytes()
        self.client.post(
            f'/enrol-face/{token}',
            data={'photo_front': (io.BytesIO(img), 'front.jpg'),
                  'photo_left': (io.BytesIO(img), 'left.jpg'),
                  'photo_right': (io.BytesIO(img), 'right.jpg'),
                  'csrf_token': csrf},
            follow_redirects=True, content_type='multipart/form-data')
        html = self.client.get(f'/enrol-face/{token}').get_data(as_text=True)
        self.assertIn(GENERIC_ERROR, html)

    def test_resend_revokes_old_invite(self):
        group = self._make_class()
        student = self._add_student('023-24-0001', 'Ali Raza', group)
        _resp, token1, _server = self._send_direct_invite(student)
        _resp, token2, _server = self._send_direct_invite(student)
        self.assertNotEqual(token1, token2)
        self.assertEqual(FaceEnrolmentInvite.query.filter_by(
            student_id=student.id).count(), 1)
        self.assertIn(GENERIC_ERROR,
                      self.client.get(f'/enrol-face/{token1}')
                      .get_data(as_text=True))
        self.assertEqual(self.client.get(f'/enrol-face/{token2}')
                         .status_code, 200)

    def test_send_invite_skips_student_without_email(self):
        group = self._make_class()
        student = self._add_student('023-24-0001', 'Ali Raza', group,
                                    email=None)
        self._login_teacher()
        _cls, _server = self._mock_smtp()
        with _smtp_env(**GOOD_ENV):
            resp = self._send_invite(student, method='direct')
        html = resp.get_data(as_text=True)
        self.assertIn('No email on file, skipped: Ali Raza', html)
        self.assertEqual(FaceEnrolmentInvite.query.filter_by(
            student_id=student.id).count(), 0)

    def test_send_invite_requires_email_configured(self):
        group = self._make_class()
        student = self._add_student('023-24-0001', 'Ali Raza', group)
        self._login_teacher()
        _cls, _server = self._mock_smtp()
        with _smtp_env():  # no SMTP vars at all
            resp = self._send_invite(student, method='direct')
        self.assertIn('Email is not set up yet',
                      resp.get_data(as_text=True))
        self.assertEqual(FaceEnrolmentInvite.query.count(), 0)

    def test_teacher_cannot_invite_another_teachers_student(self):
        group = self._make_class()
        student = self._add_student('023-24-0001', 'Ali Raza', group)
        teacher2 = self._make_teacher('Second Teacher',
                                      'second@iba-suk.edu.pk')
        self._login_teacher(email='second@iba-suk.edu.pk',
                            password='Teacher2')
        _cls, _server = self._mock_smtp()
        with _smtp_env(**GOOD_ENV):
            resp = self._send_invite(student, method='direct')
        self.assertIn('not found', resp.get_data(as_text=True))
        self.assertEqual(FaceEnrolmentInvite.query.count(), 0)

    def test_invite_sent_status_shows_on_class_page(self):
        group = self._make_class()
        student = self._add_student('023-24-0001', 'Ali Raza', group)
        self._send_direct_invite(student)
        self._login_teacher()
        html = self.client.get(
            f'/students/class/{group.id}').get_data(as_text=True)
        self.assertIn('Invite sent', html)

    def test_student_delete_removes_open_invites(self):
        group = self._make_class()
        student = self._add_student('023-24-0001', 'Ali Raza', group)
        self._send_direct_invite(student)
        self.assertEqual(FaceEnrolmentInvite.query.count(), 1)
        self._login_teacher()
        token = self._csrf_token(f'/students/class/{group.id}')
        resp = self.client.post(f'/students/delete/{student.id}', data={
            'csrf_token': token}, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(FaceEnrolmentInvite.query.count(), 0)

    # -- Part B: Google Form link -------------------------------------------
    def _save_form_link(self, group, url):
        self._login_teacher()
        token = self._csrf_token('/students/')
        return self.client.post(
            f'/students/classes/{group.id}/form-link',
            data={'enrolment_form_url': url, 'csrf_token': token},
            follow_redirects=True)

    def test_save_valid_google_forms_url(self):
        group = self._make_class()
        resp = self._save_form_link(
            group, 'https://docs.google.com/forms/d/e/abc/viewform')
        self.assertIn('Google Form link saved',
                      resp.get_data(as_text=True))
        self.assertEqual(ClassGroup.query.get(group.id).enrolment_form_url,
                         'https://docs.google.com/forms/d/e/abc/viewform')
        resp = self._save_form_link(group, 'https://forms.gle/xyz123')
        self.assertIn('Google Form link saved',
                      resp.get_data(as_text=True))
        self.assertEqual(ClassGroup.query.get(group.id).enrolment_form_url,
                         'https://forms.gle/xyz123')

    def test_save_non_google_url_rejected(self):
        group = self._make_class()
        resp = self._save_form_link(group, 'https://example.com/form')
        html = resp.get_data(as_text=True)
        self.assertIn('not a Google Forms link', html)
        self.assertIsNone(
            ClassGroup.query.get(group.id).enrolment_form_url)
        resp = self._save_form_link(group, 'http://docs.google.com/forms/x')
        self.assertIn('not a Google Forms link',
                      resp.get_data(as_text=True))

    def test_send_form_link_without_saved_link_sends_nothing(self):
        group = self._make_class()
        student = self._add_student('023-24-0001', 'Ali Raza', group)
        self._login_teacher()
        _cls, server = self._mock_smtp()
        with _smtp_env(**GOOD_ENV):
            resp = self._send_invite(student, method='form')
        html = resp.get_data(as_text=True)
        self.assertIn('Save the Google Form link first', html)
        self.assertEqual(FaceEnrolmentInvite.query.count(), 0)
        server.send_message.assert_not_called()

    def test_send_form_link_sends_email_with_form_url(self):
        group = self._make_class()
        student = self._add_student('023-24-0001', 'Ali Raza', group)
        self._save_form_link(
            group, 'https://docs.google.com/forms/d/e/abc/viewform')
        self._login_teacher()
        _cls, server = self._mock_smtp()
        with _smtp_env(**GOOD_ENV):
            resp = self._send_invite(student, method='form')
        html = resp.get_data(as_text=True)
        self.assertIn('Sent form link email to 1 student(s)', html)
        invite = FaceEnrolmentInvite.query.filter_by(
            student_id=student.id).first()
        self.assertIsNotNone(invite)
        self.assertEqual(invite.method, 'form')
        self.assertIsNone(invite.token_hash)
        self.assertIsNone(invite.expires_at)
        text = self._last_email_text(server)
        self.assertIn('https://docs.google.com/forms/d/e/abc/viewform',
                      text)
        self.assertIn('023-24-0001_front.jpg', text)
        self.assertNotIn('Student1', text)

    def test_form_link_sent_status_shows_on_class_page(self):
        group = self._make_class()
        student = self._add_student('023-24-0001', 'Ali Raza', group)
        self._save_form_link(
            group, 'https://docs.google.com/forms/d/e/abc/viewform')
        self._login_teacher()
        _cls, server = self._mock_smtp()
        with _smtp_env(**GOOD_ENV):
            self._send_invite(student, method='form')
        html = self.client.get(
            f'/students/class/{group.id}').get_data(as_text=True)
        self.assertIn('Form link sent', html)

    def test_form_link_guide_is_on_students_page(self):
        self._login_teacher()
        html = self.client.get('/students/').get_data(as_text=True)
        self.assertIn('Google Form link for face enrolment', html)
        self.assertIn('Roll Number', html)
        self.assertIn('Front photo', html)
        self.assertIn('ROLLNUMBER_front.jpg', html)

    # -- Part B: vectors-only bulk mode --------------------------------------
    def _bulk_zip(self, roll='023-24-0001'):
        img = _test_image_bytes()
        csv_text = ('roll_number,front,left,right\n'
                    f'{roll},{roll}_front.jpg,{roll}_left.jpg,'
                    f'{roll}_right.jpg\n')
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as zf:
            zf.writestr('photos.csv', csv_text)
            for suffix in ('front', 'left', 'right'):
                zf.writestr(f'{roll}_{suffix}.jpg', img)
        buf.seek(0)
        return buf

    def test_bulk_photos_vectors_only_keeps_no_photo_file(self):
        group = self._make_class()
        student = self._add_student('023-24-0001', 'Ali Raza', group)
        self._login_teacher()
        token = self._csrf_token('/students/')
        resp = self.client.post(
            '/students/bulk-photos',
            data={'class_group_id': str(group.id),
                  'zip_file': (self._bulk_zip(), 'photos.zip'),
                  'vectors_only': 'on', 'csrf_token': token},
            follow_redirects=True, content_type='multipart/form-data')
        html = resp.get_data(as_text=True)
        self.assertIn('1 student(s) enrolled', html)
        self.assertIn('Vectors only', html)
        self.assertIsNotNone(
            Student.query.get(student.id).face_embedding_json)
        self.assertFalse(os.path.exists(os.path.join(
            self.upload_folder, '023-24-0001.jpg')))

    def test_bulk_photos_default_still_saves_photo(self):
        group = self._make_class()
        student = self._add_student('023-24-0001', 'Ali Raza', group)
        self._photo_files.append('023-24-0001.jpg')
        self._login_teacher()
        token = self._csrf_token('/students/')
        resp = self.client.post(
            '/students/bulk-photos',
            data={'class_group_id': str(group.id),
                  'zip_file': (self._bulk_zip(), 'photos.zip'),
                  'csrf_token': token},
            follow_redirects=True, content_type='multipart/form-data')
        self.assertIn('1 student(s) enrolled',
                      resp.get_data(as_text=True))
        self.assertIsNotNone(
            Student.query.get(student.id).face_embedding_json)
        self.assertTrue(os.path.exists(os.path.join(
            self.upload_folder, '023-24-0001.jpg')))

    def test_bulk_photos_lookup_is_teacher_scoped(self):
        # A roll that exists only under ANOTHER teacher is "not
        # enrolled yet" here — one teacher cannot probe another's.
        group1 = self._make_class()
        teacher2 = self._make_teacher('Second Teacher',
                                      'second@iba-suk.edu.pk')
        group2 = self._make_class(teacher=teacher2)
        self._add_student('023-24-0001', 'Ali Raza', group1)
        self._login_teacher(email='second@iba-suk.edu.pk',
                            password='Teacher2')
        token = self._csrf_token('/students/')
        resp = self.client.post(
            '/students/bulk-photos',
            data={'class_group_id': str(group2.id),
                  'zip_file': (self._bulk_zip(), 'photos.zip'),
                  'csrf_token': token},
            follow_redirects=True, content_type='multipart/form-data')
        html = resp.get_data(as_text=True)
        self.assertIn('not enrolled yet', html)
        self.assertIsNone(
            Student.query.filter_by(teacher_id=self.teacher.id)
            .first().face_embedding_json)

    # -- Part A: fresh DB has the composite unique ---------------------------
    def test_fresh_db_has_composite_unique_not_global(self):
        rows = db.session.execute(
            db.text("PRAGMA index_list(students)")).fetchall()
        uniques = []
        for _seq, name, unique, _origin, _partial in rows:
            if not unique:
                continue
            cols = [r[2] for r in db.session.execute(
                db.text(f"PRAGMA index_info({name})")).fetchall()]
            uniques.append(tuple(cols))
        self.assertNotIn(('roll_number',), uniques)
        self.assertIn(('teacher_id', 'roll_number'), uniques)


class MigrationV11TestCase(unittest.TestCase):
    """Run the v11 migration on a COPY of a v9.4 database.

    The copy simulates the user's real database: students with the
    OLD global UNIQUE on roll_number, one with a CMS ID and one
    without, under two teachers. The migration rebuilds the table
    with the composite (teacher_id, roll_number) unique — every row
    must survive exactly, and the new rule must hold afterwards.
    """

    def setUp(self):
        reset_student_login_attempts()
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmpdir, 'attendance-v94-copy.db')
        bcrypt = Bcrypt()
        pw_hash = bcrypt.generate_password_hash(
            'Demo1234').decode('utf-8')
        con = sqlite3.connect(self.db_path)
        con.execute(
            "CREATE TABLE teachers (id INTEGER PRIMARY KEY, "
            "name VARCHAR(120) NOT NULL, email VARCHAR(150) NOT NULL UNIQUE, "
            "password_hash VARCHAR(256) NOT NULL, department VARCHAR(100), "
            "created_at DATETIME, is_admin BOOLEAN, is_active BOOLEAN)")
        con.execute(
            "INSERT INTO teachers (name, email, password_hash, department, "
            "is_admin, is_active) VALUES (?,?,?,?,?,?)",
            ('Demo Teacher', 'demo@iba-suk.edu.pk', pw_hash,
             'Computer Science', None, 1))
        con.execute(
            "INSERT INTO teachers (name, email, password_hash, department, "
            "is_admin, is_active) VALUES (?,?,?,?,?,?)",
            ('Second Teacher', 'second@iba-suk.edu.pk', pw_hash,
             'Computer Science', None, 1))
        # v9.4 students table: roll_number UNIQUE globally.
        con.execute(
            "CREATE TABLE students (id INTEGER PRIMARY KEY, "
            "roll_number VARCHAR(50) NOT NULL UNIQUE, "
            "name VARCHAR(120) NOT NULL, department VARCHAR(100), "
            "semester VARCHAR(50), section VARCHAR(20), "
            "email VARCHAR(150), teacher_id INTEGER, "
            "class_group_id INTEGER, pin_hash VARCHAR(256), "
            "cms_id VARCHAR(50) UNIQUE, "
            "portal_password_hash VARCHAR(256), "
            "portal_password_plain VARCHAR(50), "
            "face_embedding_json TEXT, created_at DATETIME)")
        con.execute("CREATE INDEX ix_students_roll_number "
                    "ON students (roll_number)")
        pw = bcrypt.generate_password_hash('Student1').decode('utf-8')
        con.execute(
            "INSERT INTO students (roll_number, name, department, "
            "semester, section, email, teacher_id, cms_id, "
            "portal_password_hash, portal_password_plain) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            ('023-24-0001', 'Ali Raza', 'BS Computer Science - AI',
             '5th', 'Section B', 'ali@example.com', 1, 'CMS-0001',
             pw, 'Student1'))
        con.execute(
            "INSERT INTO students (roll_number, name, department, "
            "semester, section, email, teacher_id, cms_id, "
            "portal_password_hash, portal_password_plain) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            ('023-24-0002', 'Sara Khan', 'BS Computer Science - AI',
             '5th', 'Section B', 'sara@example.com', 1, None,
             pw, 'Student1'))
        con.execute(
            "INSERT INTO students (roll_number, name, department, "
            "semester, section, email, teacher_id, cms_id, "
            "portal_password_hash, portal_password_plain) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            ('023-24-0003', 'Bilal Ahmed', 'BS Computer Science - AI',
             '5th', 'Section B', 'bilal@example.com', 2, None,
             pw, 'Student1'))
        con.commit()
        con.close()

        from app.config import config_by_name, DevelopmentConfig
        uri = 'sqlite:///' + self.db_path

        class MigrationConfig(DevelopmentConfig):
            TESTING = True
            DEBUG = False
            SQLALCHEMY_DATABASE_URI = uri

        config_by_name['migration_test_v11'] = MigrationConfig
        self.app = create_app('migration_test_v11')
        self.app.config['WTF_CSRF_ENABLED'] = False
        self.client = self.app.test_client()
        self.app_context = self.app.app_context()
        self.app_context.push()

    def tearDown(self):
        reset_student_login_attempts()
        db.session.remove()
        self.app_context.pop()
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_legacy_rows_survive_rebuild_intact(self):
        students = Student.query.order_by(Student.id).all()
        self.assertEqual(len(students), 3)
        ali = Student.query.filter_by(roll_number='023-24-0001').first()
        self.assertEqual(ali.name, 'Ali Raza')
        self.assertEqual(ali.cms_id, 'CMS-0001')  # legacy CMS ID kept
        self.assertTrue(ali.check_portal_password('Student1'))
        sara = Student.query.filter_by(roll_number='023-24-0002').first()
        self.assertIsNone(sara.cms_id)  # v11: no CMS ID assigned
        self.assertTrue(sara.check_portal_password('Student1'))
        # The old global unique is gone; the composite one is there.
        rows = db.session.execute(
            db.text("PRAGMA index_list(students)")).fetchall()
        uniques = []
        for _seq, name, unique, _origin, _partial in rows:
            if not unique:
                continue
            cols = [r[2] for r in db.session.execute(
                db.text(f"PRAGMA index_info({name})")).fetchall()]
            uniques.append(tuple(cols))
        self.assertNotIn(('roll_number',), uniques)
        self.assertIn(('teacher_id', 'roll_number'), uniques)

    def test_same_roll_under_another_teacher_now_allowed(self):
        # Teacher 2 takes Ali's roll number — impossible under v9.4.
        bilal = Student(roll_number='023-24-0001', name='New Student',
                        teacher_id=2)
        bilal.set_portal_password('Student1')
        db.session.add(bilal)
        db.session.commit()  # must not raise
        self.assertEqual(Student.query.filter_by(
            roll_number='023-24-0001').count(), 2)

    def test_same_roll_under_same_teacher_still_rejected(self):
        dup = Student(roll_number='023-24-0001', name='Copy Cat',
                      teacher_id=1)
        dup.set_portal_password('Student1')
        db.session.add(dup)
        with self.assertRaises(Exception):
            db.session.commit()
        db.session.rollback()

    def test_migration_is_idempotent(self):
        # A second create_app on the same copy must not rebuild again
        # or lose rows.
        from app import create_app as _create_app
        app2 = _create_app('migration_test_v11')
        with app2.app_context():
            self.assertEqual(Student.query.count(), 3)


if __name__ == '__main__':
    unittest.main()
