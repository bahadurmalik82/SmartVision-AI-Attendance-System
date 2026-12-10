"""Phase 19 tests (v9.4): Settings-only changes.

Personal Details is Name / Qualification / Email in one row (no
Department field, no read-only email note) and the email is
editable; Change password opens a popup (fetch JSON) instead of a
new page; the Keyboard shortcuts card is gone (shortcuts still
work); the FAQ is an accordion; Help & Feedback are one merged
card with a 1–5 star rating; About Attenova's broken gradient is
fixed and the card is premium (shine sweep).
"""
import os
import sqlite3
import tempfile
import unittest

from sqlalchemy import text

from app import create_app, db
from app.models import Feedback, Teacher
from app.routes.auth import reset_login_attempts
from app.routes.student import reset_student_login_attempts
from app.services.scheduler_service import AutomatedSchedulerService


class Phase19TestCase(unittest.TestCase):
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

    def _login_teacher(self):
        return self.client.post('/auth/login', data={
            'email': 'demo@iba-suk.edu.pk', 'password': 'Demo1234',
        }, follow_redirects=True)

    def _fetch(self, url, data):
        """POST the way the page JS does: X-Requested-With + JSON accept."""
        return self.client.post(url, data=data, headers={
            'X-Requested-With': 'XMLHttpRequest',
            'Accept': 'application/json'})

    def _settings_html(self):
        self._login_teacher()
        return self.client.get('/settings/').get_data(as_text=True)

    # -- (1) Personal Details: 3 fields in one row, email editable -------
    def test_personal_details_three_fields_one_row(self):
        html = self._settings_html()
        self.assertIn('name="name"', html)
        self.assertIn('name="qualification"', html)
        self.assertIn('name="email"', html)
        # One 3-column row, stacking on narrow screens.
        self.assertIn('grid grid-cols-1 md:grid-cols-3', html)
        # Department field gone, read-only email note gone.
        self.assertNotIn('name="department"', html)
        self.assertNotIn('cannot be changed here', html)
        self.assertNotIn('readonly', html)

    def test_personal_details_email_change(self):
        self._login_teacher()
        resp = self.client.post('/settings/personal-details', data={
            'name': 'Demo Teacher',
            'qualification': 'M.Phil Computer Science',
            'email': 'newmail@iba-suk.edu.pk'}, follow_redirects=True)
        html = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(Teacher.query.get(self.teacher.id).email,
                         'newmail@iba-suk.edu.pk')
        # The success message says plainly that the login email
        # changed — the teacher signs in with the new address.
        self.assertIn('sign in with', html)
        self.assertIn('newmail@iba-suk.edu.pk', html)

    def test_personal_details_rejects_bad_and_duplicate_email(self):
        self._login_teacher()
        resp = self.client.post('/settings/personal-details', data={
            'name': 'Demo Teacher', 'email': 'not-an-email'},
            follow_redirects=True)
        self.assertIn('valid email address',
                      resp.get_data(as_text=True))
        self.assertEqual(Teacher.query.get(self.teacher.id).email,
                         'demo@iba-suk.edu.pk')
        other = Teacher(name='Other Teacher',
                        email='other@iba-suk.edu.pk',
                        department='Computer Science', is_active=True)
        other.set_password('OtherPass1')
        db.session.add(other)
        db.session.commit()
        resp = self.client.post('/settings/personal-details', data={
            'name': 'Demo Teacher', 'email': 'other@iba-suk.edu.pk'},
            follow_redirects=True)
        self.assertIn('already uses that email',
                      resp.get_data(as_text=True))
        self.assertEqual(Teacher.query.get(self.teacher.id).email,
                         'demo@iba-suk.edu.pk')

    # -- (2) Change password popup ----------------------------------------
    def test_change_password_popup_on_settings(self):
        html = self._settings_html()
        # The popup markup is on the Settings page.
        self.assertIn('id="ibaChangePwDialog"', html)
        self.assertIn('id="ibaChangePwForm"', html)
        self.assertIn('name="current_password"', html)
        self.assertIn('name="new_password"', html)
        self.assertIn('name="confirm_password"', html)
        self.assertIn('id="ibaChangePwBtn"', html)
        # No link to the standalone page from Settings any more.
        self.assertNotIn('<a href="/auth/change-password"', html)
        # The dialog sits at body level, after the page content and
        # the toast stack — not inside the transformed .iba-page.
        self.assertGreater(html.index('<dialog'),
                           html.index('iba-toast-stack'))
        self.assertGreater(html.index('<dialog'),
                           html.index('About Attenova'))

    def test_change_password_fetch_wrong_current(self):
        self._login_teacher()
        resp = self._fetch('/auth/change-password', data={
            'current_password': 'WrongPass1',
            'new_password': 'NewPass123', 'confirm_password': 'NewPass123'})
        data = resp.get_json()
        self.assertFalse(data['ok'])
        self.assertIn('incorrect', data['error'])
        # The old password still works.
        self.assertTrue(Teacher.query.get(self.teacher.id)
                        .check_password('Demo1234'))

    def test_change_password_fetch_success(self):
        self._login_teacher()
        resp = self._fetch('/auth/change-password', data={
            'current_password': 'Demo1234',
            'new_password': 'NewPass123', 'confirm_password': 'NewPass123'})
        self.assertTrue(resp.get_json()['ok'])
        self.assertTrue(Teacher.query.get(self.teacher.id)
                        .check_password('NewPass123'))
        # And the new password signs in.
        self.client.get('/auth/logout', follow_redirects=True)
        resp = self.client.post('/auth/login', data={
            'email': 'demo@iba-suk.edu.pk', 'password': 'NewPass123'},
            follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        # The dashboard heading carries the teacher's name; the login
        # page also says "Faculty Portal", so assert the full heading.
        self.assertIn('Faculty Portal — Demo Teacher',
                      resp.get_data(as_text=True))

    def test_change_password_fetch_rejects_mismatch_and_short(self):
        self._login_teacher()
        resp = self._fetch('/auth/change-password', data={
            'current_password': 'Demo1234',
            'new_password': 'NewPass123', 'confirm_password': 'Other123'})
        self.assertIn('do not match', resp.get_json()['error'])
        resp = self._fetch('/auth/change-password', data={
            'current_password': 'Demo1234',
            'new_password': 'short1', 'confirm_password': 'short1'})
        self.assertIn('8 characters', resp.get_json()['error'])

    def test_change_password_normal_post_redirects_to_settings(self):
        self._login_teacher()
        resp = self.client.post('/auth/change-password', data={
            'current_password': 'Demo1234',
            'new_password': 'NewPass123', 'confirm_password': 'NewPass123'},
            follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn('Password changed successfully',
                      resp.get_data(as_text=True))
        self.assertIn('Settings', resp.get_data(as_text=True))

    def test_change_password_standalone_page_still_works(self):
        self._login_teacher()
        html = self.client.get('/auth/change-password') \
            .get_data(as_text=True)
        self.assertIn('Change password', html)
        self.assertIn('name="current_password"', html)

    # -- (3) Keyboard shortcuts card gone, shortcuts still work ----------
    def test_keyboard_shortcuts_card_gone_but_shortcuts_work(self):
        html = self._settings_html()
        # The card (its <h2> heading and its Alt+1 list) is gone.
        # (base.html's shortcut JS still has a "Keyboard shortcuts"
        # comment in its own code — that is the implementation, not
        # the card, so the assertion is scoped to the heading.)
        self.assertNotIn('>Keyboard shortcuts</h2>', html)
        self.assertNotIn('Alt + 1', html)
        # The Alt+1..5 handler itself (base.html) is untouched.
        # (The dashboard route is /dashboard, no trailing slash —
        # /dashboard/ is a 404 in this app.)
        dash = self.client.get('/dashboard').get_data(as_text=True)
        self.assertIn('altKey', dash)
        self.assertIn("'/dashboard'", dash)

    # -- (4) FAQ accordion --------------------------------------------------
    def test_faq_accordion(self):
        html = self._settings_html()
        # Seven questions, each a button that opens/closes its answer.
        self.assertEqual(html.count('class="iba-faq-item'), 7)
        self.assertEqual(html.count('class="iba-faq-q"'), 7)
        self.assertEqual(html.count('class="iba-faq-item iba-open'), 1)
        self.assertIn('aria-expanded="true"', html)
        self.assertEqual(html.count('aria-expanded="false"'), 6)
        self.assertIn('iba-faq-chevron', html)
        for q in ['How do I add a class?',
                  'How do courses work inside a class?',
                  'How does the camera switch on the Dashboard work?',
                  'What is the 75% rule?',
                  'How do transcript emails work?',
                  'What do I do if email is not configured?',
                  'How does face enrolment work?']:
            self.assertIn(q, html)

    # -- (5) Help & Feedback merged, with stars ----------------------------
    def test_help_feedback_merged_card(self):
        html = self._settings_html()
        # Exactly one merged card — no separate Helpline or Feedback
        # card headings any more.
        self.assertIn('Help &amp; Feedback', html)
        self.assertNotIn('>Helpline</h2>', html)
        self.assertNotIn('>Feedback</h2>', html)
        # Helpline contact is inside the merged card.
        self.assertIn('bahadurali.bscsaif24@iba-suk.edu.pk', html)
        self.assertIn('Email the developer', html)
        # The feedback form has five clickable stars + hidden rating.
        self.assertEqual(html.count('class="iba-star"'), 5)
        self.assertIn('name="rating"', html)
        # And it comes before About, after the FAQ.
        self.assertGreater(html.index('Help &amp; Feedback'),
                           html.index('Frequently asked questions'))
        self.assertGreater(html.index('About Attenova'),
                           html.index('Help &amp; Feedback'))

    def test_feedback_rating_validation(self):
        self._login_teacher()
        base = {'name': 'Demo Teacher', 'email': 'demo@iba-suk.edu.pk',
                'message': 'Great app.'}
        for bad in ['', '0', '6', 'abc']:
            resp = self.client.post('/settings/feedback',
                                    data={**base, 'rating': bad},
                                    follow_redirects=True)
            self.assertIn('star rating', resp.get_data(as_text=True))
        self.assertEqual(Feedback.query.count(), 0)
        resp = self.client.post('/settings/feedback',
                                data={**base, 'rating': '4'},
                                follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn('Thank you', resp.get_data(as_text=True))
        entry = Feedback.query.first()
        self.assertEqual(entry.rating, 4)
        # The list shows the stars for the entry.
        html = resp.get_data(as_text=True)
        self.assertIn('4 out of 5 stars', html)
        self.assertIn('Great app.', html)

    def test_feedback_without_rating_shows_no_rating(self):
        # Feedback saved before v9.4 has no rating column value.
        entry = Feedback(teacher_id=self.teacher.id, name='Old',
                         email='old@iba-suk.edu.pk',
                         message='From before the stars.', rating=None)
        db.session.add(entry)
        db.session.commit()
        html = self._settings_html()
        self.assertIn('From before the stars.', html)
        self.assertIn('No rating', html)

    def test_rating_migration_adds_column_to_legacy_db(self):
        # A database built before v9.4 has no feedback.rating.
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
                    old = Feedback(teacher_id=None, name='Old',
                                   email='old@iba-suk.edu.pk',
                                   message='Pre-v9.4 feedback.',
                                   rating=5)
                    db.session.add(old)
                    db.session.commit()
                finally:
                    db.session.remove()
                    build_ctx.pop()
                conn = sqlite3.connect(path)
                conn.execute('ALTER TABLE feedback DROP COLUMN rating')
                cols = {r[1] for r in conn.execute(
                    'PRAGMA table_info(feedback)')}
                self.assertNotIn('rating', cols)
                conn.close()
                # Starting the app again runs the v9.4 migration.
                app2 = create_app('testing')
                ctx2 = app2.app_context()
                ctx2.push()
                try:
                    cols = {r[1] for r in db.session.execute(
                        text('PRAGMA table_info(feedback)'))}
                    self.assertIn('rating', cols)
                    kept = Feedback.query.filter_by(
                        email='old@iba-suk.edu.pk').first()
                    self.assertIsNotNone(kept)
                    self.assertEqual(kept.message, 'Pre-v9.4 feedback.')
                finally:
                    db.session.remove()
                    ctx2.pop()
            finally:
                testing_cfg.SQLALCHEMY_DATABASE_URI = old_uri
        finally:
            if os.path.exists(path):
                os.unlink(path)

    # -- (6) About Attenova: broken gradient fixed, premium ----------------
    def test_about_premium_and_fixed(self):
        html = self._settings_html()
        # The broken classes are gone — the gradient uses colours
        # that actually exist in the Tailwind config.
        self.assertNotIn('from-iba-navy', html)
        self.assertNotIn('border-iba-navy', html)
        self.assertIn('bg-gradient-to-r from-iba-blue to-iba-dark', html)
        self.assertIn('border-iba-blue/20', html)
        # Shine sweep + gold icon chips.
        self.assertIn('iba-about-shine', html)
        self.assertEqual(html.count('iba-feature-icon'), 6)
        # Same content, About still last.
        self.assertIn('Multi-camera switching', html)
        self.assertIn('Developed by Bahadur Ali', html)
        self.assertGreater(html.index('About Attenova'),
                           html.index('Help &amp; Feedback'))
        # The shine CSS itself: keyframes + reduced-motion off switch.
        with open(os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                'app', 'static', 'css', 'animations.css')) as f:
            css = f.read()
        self.assertIn('@keyframes iba-shine', css)
        self.assertIn('prefers-reduced-motion', css)
        self.assertIn('body.iba-reduce-motion .iba-about-shine', css)


if __name__ == '__main__':
    unittest.main()
