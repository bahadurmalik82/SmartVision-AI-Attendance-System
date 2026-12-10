"""Public face-enrolment links (v11, Option 1 — direct invite).

A student opens the one-time link from the email their teacher
sent (/enrol-face/<token>) and uploads 3 photos of themself
(front / left / right). No login — the token IS the credential, the
same way the OTP code is the credential for teacher registration:
256-bit random, stored only as an HMAC-SHA256 keyed with the app
SECRET_KEY, compared with hmac.compare_digest, single-use, 7-day
expiry. A forged, expired or already-used token gets the same
generic error page, which never reveals whether the student exists.

Photo rules are the bulk-enrolment rules: Pillow-validated
JPEG/PNG/WebP, 5 MB each, the same blur/brightness gates. All 3
angles are required — a missing or blurry photo gets a clear
per-photo error and the good angles are kept (their embeddings are
stored on the invite until the set is complete), so the student
retries only the bad one. On success the photos are saved exactly
like bulk enrolment does (front photo as <roll>.jpg), the embedding
is computed with the same 3-angle averaging, the invite is marked
used, and the enrolment is audit-logged.
"""
import hashlib
import hmac
import json
import os
import secrets
from datetime import datetime

import numpy as np
from flask import (Blueprint, current_app, flash, redirect, render_template,
                   request, url_for)

from app import db
from app.models import ClassGroup, FaceEnrolmentInvite, Student
from app.ml_engine.feature_extractor import FaceFeatureExtractor
from app.routes.students import _open_valid_image
from app.services.audit import log_action

enrolment_bp = Blueprint('enrolment', __name__)

ANGLES = ('front', 'left', 'right')
ANGLE_LABELS = {'front': 'Front', 'left': 'Left', 'right': 'Right'}
TOKEN_TTL_DAYS = 7
_GENERIC_ERROR = ('This enrolment link is not valid any more. Please ask '
                  'your teacher to send you a new one.')


def _token_secret():
    """The HMAC key — the app SECRET_KEY, same as the OTP codes."""
    return current_app.config['SECRET_KEY'].encode('utf-8')


def make_enrolment_token(invite_id):
    """Create a token for an invite row that already exists.

    Returns (token, token_hash): the token is "<id>.<random>" and is
    what goes into the email link; only the HMAC of
    "<id>:<random>" is stored. The raw token is never stored or
    logged.
    """
    secret = secrets.token_urlsafe(24)  # 192 bits of randomness
    token = f'{invite_id}.{secret}'
    token_hash = hmac.new(_token_secret(),
                          f'{invite_id}:{secret}'.encode('utf-8'),
                          hashlib.sha256).hexdigest()
    return token, token_hash


def _find_invite(token):
    """The invite a token belongs to — or None, for ANY bad token
    (malformed, forged, expired, already used). The caller must not
    distinguish between those cases in what it shows."""
    try:
        invite_id, secret = (token or '').split('.', 1)
        invite_id = int(invite_id)
    except (ValueError, AttributeError):
        return None
    invite = FaceEnrolmentInvite.query.get(invite_id)
    if invite is None or invite.method != 'direct':
        return None
    if not invite.token_hash:
        return None
    expected = hmac.new(_token_secret(),
                        f'{invite_id}:{secret}'.encode('utf-8'),
                        hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, invite.token_hash):
        return None
    if invite.used_at is not None:
        return None
    if invite.expires_at and invite.expires_at < datetime.utcnow():
        return None
    return invite


def _pending_embeddings(invite):
    try:
        data = json.loads(invite.pending_embeddings or '{}')
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}


def _pending_photo_path(student, angle):
    return os.path.join(current_app.config['UPLOAD_FOLDER'],
                        f'{student.roll_number}_{angle}.jpg')


def _finalize_enrolment(invite, student, pending):
    """All 3 angles are in: average them (same as bulk enrolment),
    save the front photo as <roll>.jpg, drop the other pending
    files, mark the invite used. Returns True on success."""
    embeddings = [pending[a] for a in ANGLES]
    master = FaceFeatureExtractor.average_embeddings(embeddings)
    if master is None:
        return False
    student.set_face_embedding(master)
    front_pending = _pending_photo_path(student, 'front')
    final_path = os.path.join(current_app.config['UPLOAD_FOLDER'],
                              f'{student.roll_number}.jpg')
    try:
        if os.path.exists(front_pending):
            os.replace(front_pending, final_path)
    except OSError:
        pass
    for angle in ('left', 'right'):
        path = _pending_photo_path(student, angle)
        if os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass
    invite.used_at = datetime.utcnow()
    invite.pending_embeddings = None
    db.session.commit()
    log_action('face_enrolment_completed',
               f'{student.name} ({student.roll_number}) enrolled their '
               f'face via an email invite.',
               teacher_id=student.teacher_id)
    return True


@enrolment_bp.route('/enrol-face/<token>', methods=['GET', 'POST'])
def enrol_face(token):
    invite = _find_invite(token)
    if invite is None:
        return render_template('enrol_face.html', error=_GENERIC_ERROR)
    student = Student.query.get(invite.student_id)
    group = (ClassGroup.query.get(student.class_group_id)
             if student and student.class_group_id else None)
    if student is None:
        return render_template('enrol_face.html', error=_GENERIC_ERROR)
    if student.face_embedding_json:
        # Already enrolled (e.g. the teacher enrolled them by bulk
        # after sending the link) — nothing left to do.
        return render_template('enrol_face.html', student=student,
                               group=group, already_enrolled=True)

    pending = _pending_embeddings(invite)
    if request.method == 'POST':
        errors = {}
        for angle in ANGLES:
            file = request.files.get(f'photo_{angle}')
            if file is None or not file.filename:
                # Keep a good angle the student already uploaded.
                if angle in pending:
                    continue
                errors[angle] = (f'Please upload your {ANGLE_LABELS[angle]} '
                                 'photo.')
                continue
            try:
                img_bytes = file.read()
            except Exception:
                errors[angle] = (f'Could not read your '
                                 f'{ANGLE_LABELS[angle]} photo. Try again.')
                continue
            pil_img, err = _open_valid_image(
                img_bytes, f'{ANGLE_LABELS[angle]} photo')
            if err:
                errors[angle] = err
                continue
            is_valid, _score, msg = (
                FaceFeatureExtractor.check_image_quality(pil_img))
            if not is_valid:
                errors[angle] = f'{ANGLE_LABELS[angle]} photo: {msg}'
                continue
            embedding = FaceFeatureExtractor.extract_face_embedding(pil_img)
            pending[angle] = np.asarray(embedding, dtype=float).tolist()
            try:
                pil_img.save(_pending_photo_path(student, angle),
                             'JPEG', quality=90)
            except Exception:
                pass
        invite.pending_embeddings = json.dumps(pending) or None
        db.session.commit()

        if errors:
            flash('Some photos need attention — the good ones are kept, '
                  'upload only the ones listed below.', 'warning')
            return render_template('enrol_face.html', student=student,
                                   group=group, invite=invite,
                                   received=sorted(pending.keys()),
                                   errors=errors)
        if all(a in pending for a in ANGLES):
            if _finalize_enrolment(invite, student, pending):
                return render_template('enrol_face.html', student=student,
                                       group=group, success=True)
            return render_template('enrol_face.html', student=student,
                                   group=group, invite=invite,
                                   received=sorted(pending.keys()),
                                   errors={'__all__': 'Something went wrong '
                                           'while saving your photos. '
                                           'Please try again.'})
        return render_template('enrol_face.html', student=student,
                               group=group, invite=invite,
                               received=sorted(pending.keys()),
                               errors={'__all__': 'Please upload all 3 '
                                       'photos (front, left and right).'})

    return render_template('enrol_face.html', student=student,
                           group=group, invite=invite,
                           received=sorted(pending.keys()))
