"""
Responder portal (read-only analytics).

A responder is an approved account from CDRRMO, BFP, an ambulance crew, the
police, etc. They are NOT assigned to a barangay (they go wherever the
emergency is), so this page defaults to ALL of Cebu City and lets them pick
any barangay.

Privacy: everything here is a count. No resident name, address, phone or
device serial ever leaves this file.

user_account/{id}        role 'responder', approval_status 'pending' | 'approved' | 'rejected'
responder_profile/{id}   user_id, agency, position, agency_id_number,
                         valid_id_filename, valid_id_stored_as
"""
import csv
import io
import time
from collections import Counter
from datetime import datetime, timedelta
from functools import wraps

from flask import (Blueprint, render_template, session, redirect, url_for,
                   flash, request, jsonify, g, Response)

import account_profile
import alerts_common as ac
import barangays as bg
import bhw_export
from bhw_routes import _address_parts, _fmt_date
from database import db

responder_bp = Blueprint('responder', __name__, url_prefix='/responder')

DAY_NAMES = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday',
             'Saturday', 'Sunday']
# 8 blocks of 3 hours: fits a phone screen (24 columns would not).
BLOCK_LABELS = ['12-3 AM', '3-6 AM', '6-9 AM', '9-12 NN',
                '12-3 PM', '3-6 PM', '6-9 PM', '9-12 MN']


# ---------- ACCESS GUARD ----------

def responder_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if 'user_id' not in session:
            flash('Please log in first.', 'error')
            return redirect(url_for('login'))
        if session.get('role') != 'responder':
            flash('That page is only for responders.', 'error')
            return redirect(url_for('login'))

        doc = db.collection('user_account').document(session['user_id']).get()
        user = doc.to_dict() if doc.exists else None
        if (not user or user.get('deleted_at') or user.get('is_archived')
                or user.get('approval_status') != 'approved'):
            session.clear()
            flash('Your responder account is not active. '
                  'Please contact the system administrator.', 'error')
            return redirect(url_for('login'))

        g.responder_user = user
        g.responder_profile = _profile_of(session['user_id'])
        return view(*args, **kwargs)
    return wrapped


def _profile_of(user_id):
    matches = list(db.collection('responder_profile').where(
        'user_id', '==', user_id).limit(1).stream())
    return (matches[0].to_dict() or {}) if matches else {}


@responder_bp.context_processor
def _responder_layout_context():
    """What responder/base.html needs for the top bar."""
    user = getattr(g, 'responder_user', None)
    if not user:
        return {}
    me = account_profile.view(user)
    return {
        'rsp_name': me['full_name'] or 'Responder',
        'rsp_initials': me['initials'],
        'rsp_photo': me['photo_base64'],
        'now_year': datetime.now().year,
    }


# ---------- DATA (read once a minute, not once per tap) ----------

_CACHE = {'at': 0.0, 'alerts': [], 'barangay_of': {}, 'birth_of': {}}
_CACHE_SECONDS = 60

# Age groups for the age chart (a resident's age on the day of the alert).
AGE_GROUPS = [(0, 59, 'Under 60'), (60, 64, '60-64'), (65, 69, '65-69'),
              (70, 74, '70-74'), (75, 79, '75-79'), (80, 84, '80-84'),
              (85, 89, '85-89'), (90, 200, '90+')]


def _birth_date(value):
    """date from 'YYYY-MM-DD' (or a datetime); None when missing/invalid."""
    if hasattr(value, 'date') and callable(value.date):
        return value.date()
    try:
        return datetime.strptime(str(value or '')[:10], '%Y-%m-%d').date()
    except ValueError:
        return None


def _age_on(birth, day):
    age = day.year - birth.year - ((day.month, day.day) < (birth.month, birth.day))
    return age if 0 <= age <= 120 else None


def _load():
    if time.time() - _CACHE['at'] < _CACHE_SECONDS and _CACHE['alerts']:
        return _CACHE['alerts'], _CACHE['barangay_of'], _CACHE['birth_of']

    barangay_of, birth_of = {}, {}
    for doc in db.collection('elder_profile').stream():
        elder = doc.to_dict() or {}
        barangay_of[doc.id] = bg.find_in_parts(
            _address_parts(elder.get('address')))
        # Only the birth date is kept (to work out an age); never the name.
        birth = _birth_date(elder.get('date_of_birth'))
        if birth:
            birth_of[doc.id] = birth

    alerts = []
    for doc in db.collection(ac.ALERT_COLLECTION).stream():
        alert = doc.to_dict() or {}
        if alert.get('deleted_at'):
            continue
        # Keep only what the counts need.
        alerts.append({
            'when': alert.get('date_triggered'),
            'elder_id': alert.get('elder_id'),
            'trigger': (alert.get('trigger_type') or '').upper(),
            'false_alarm': (alert.get('alert_status') or '').upper() == 'CANCELLED',
            'reason': ac.REASONS.get(alert.get('reason') or '', ''),
            'condition': (alert.get('medical_condition') or '')
            if alert.get('reason') == 'MEDICAL' else '',
        })

    _CACHE.update(at=time.time(), alerts=alerts, barangay_of=barangay_of,
                  birth_of=birth_of)
    return alerts, barangay_of, birth_of


PERIODS = {'today': 'Today', 'week': 'This week', 'month': 'This month',
           'year': 'This year', 'all': 'All time', 'custom': 'Custom range'}


def period_range(period, start_text='', end_text=''):
    """(start_date, end_date, label) in PH time; None = no limit.
    Returns None for an invalid custom range."""
    today = datetime.now(ac.PH_TIME).date()
    if period == 'today':
        return today, today, 'Today'
    if period == 'week':                          # Monday to today
        return today - timedelta(days=today.weekday()), today, 'This week'
    if period == 'month':
        return today.replace(day=1), today, today.strftime('%B %Y')
    if period == 'year':
        return today.replace(month=1, day=1), today, str(today.year)
    if period == 'custom':
        try:
            start = datetime.strptime(start_text, '%Y-%m-%d').date()
            end = datetime.strptime(end_text, '%Y-%m-%d').date()
        except ValueError:
            return None
        if start > end:
            return None
        return start, end, f"{start.strftime('%b %d, %Y')} - {end.strftime('%b %d, %Y')}"
    return None, None, 'All time'


def aggregate(alerts, barangay_of, barangay='', start=None, end=None,
              birth_of=None):
    """Counts only. [alerts] items: {when, elder_id, trigger, false_alarm,
    reason, condition}. start/end: dates (inclusive), None = no limit.
    birth_of: {elder_id: date of birth}, used only to count by age group."""
    birth_of = birth_of or {}
    heat = [[0] * 8 for _ in range(7)]          # weekday x 3-hour block
    by_day, by_block = [0] * 7, [0] * 8
    monthly, ranking = Counter(), Counter()
    reasons, conditions = Counter(), Counter()
    age_groups, age_sum, age_n = Counter(), 0, 0
    total = false_alarms = voice = button = 0

    for a in alerts:
        moment = ac.local(a['when'])
        if not moment:
            continue
        if (start and moment.date() < start) or (end and moment.date() > end):
            continue
        place = barangay_of.get(a['elder_id']) or ''
        if place:
            ranking[place] += 1                 # ranking always uses everyone
        if barangay and place != barangay:
            continue

        total += 1
        false_alarms += 1 if a['false_alarm'] else 0
        voice += 1 if a['trigger'] == 'VOICE' else 0
        button += 1 if a['trigger'] == 'BUTTON' else 0
        day, block = moment.weekday(), moment.hour // 3
        heat[day][block] += 1
        by_day[day] += 1
        by_block[block] += 1
        monthly[moment.strftime('%Y-%m')] += 1
        birth = birth_of.get(a['elder_id'])
        age = _age_on(birth, moment.date()) if birth else None
        if age is None:
            age_groups['Unknown'] += 1
        else:
            age_sum += age
            age_n += 1
            age_groups[next(label for low, high, label in AGE_GROUPS
                            if low <= age <= high)] += 1
        if not a['false_alarm']:
            reasons[a.get('reason') or 'Not confirmed yet'] += 1
            if a.get('condition'):
                conditions[a['condition']] += 1

    months = sorted(monthly)[-12:]              # last 12 months that have data
    busiest_day = DAY_NAMES[by_day.index(max(by_day))] if total else None
    busiest_block = BLOCK_LABELS[by_block.index(
        max(by_block))] if total else None
    confirmed = [(r, n) for r, n in reasons.most_common() if r != 'Not confirmed yet']
    return {
        'barangay': barangay or 'All Cebu City',
        'top_reason': confirmed[0][0] if confirmed else None,
        'reasons': [{'label': r, 'count': n} for r, n in confirmed]
        + ([{'label': 'Not confirmed yet', 'count': reasons['Not confirmed yet']}]
           if reasons['Not confirmed yet'] else []),
        'conditions': [{'label': c, 'count': n} for c, n in conditions.most_common()],
        'total': total,
        'false_alarms': false_alarms,
        'false_alarm_rate': round(100 * false_alarms / total) if total else 0,
        'voice': voice,
        'button': button,
        'busiest_day': busiest_day,
        'busiest_block': busiest_block,
        'heat': heat,
        'heat_max': max((max(r) for r in heat), default=0),
        'day_names': DAY_NAMES,
        'block_labels': BLOCK_LABELS,
        'by_day': by_day,
        'by_block': by_block,
        # Every group is listed (even 0) so the chart keeps the same shape.
        'ages': [{'label': label, 'count': age_groups[label]}
                 for _, _, label in AGE_GROUPS]
        + ([{'label': 'Unknown', 'count': age_groups['Unknown']}]
           if age_groups['Unknown'] else []),
        'avg_age': round(age_sum / age_n) if age_n else None,
        'monthly': [{'month': datetime.strptime(m, '%Y-%m').strftime('%b %Y'),
                     'count': monthly[m]} for m in months],
        'ranking': [{'barangay': b, 'count': n}
                    for b, n in ranking.most_common(10)],
    }


# ---------- ROUTES ----------

@responder_bp.route('/')
@responder_required
def home():
    return redirect(url_for('responder.analytics'))


@responder_bp.route('/analytics')
@responder_required
def analytics():
    return render_template(
        'responder/analytics.html', active_page='analytics',
        barangays=bg.CEBU_CITY_BARANGAYS,
    )


def _filters():
    """(barangay, start, end, period_label, error) from the query string.
    Shared by the page data and the downloads so both use the same filters."""
    raw = request.args.get('barangay', '').strip()
    barangay = bg.canonical(raw) or ''
    if raw and not barangay:
        return '', None, None, '', 'Pick a barangay from the list.'
    period = request.args.get('period', 'year')
    if period not in PERIODS:
        period = 'year'
    picked = period_range(period, request.args.get('start', ''),
                          request.args.get('end', ''))
    if picked is None:
        return '', None, None, '', 'Pick a valid start and end date.'
    start, end, period_label = picked
    return barangay, start, end, period_label, None


@responder_bp.route('/analytics/data')
@responder_required
def analytics_data():
    barangay, start, end, period_label, error = _filters()
    if error:
        return jsonify(success=False, message=error), 400
    alerts, barangay_of, birth_of = _load()
    return jsonify(success=True, period_label=period_label,
                   **aggregate(alerts, barangay_of, barangay, start, end,
                               birth_of))


def _export_table(d):
    """(summary, header, rows) for the downloads. Counts only, same numbers as
    the page."""
    summary = [
        ('Total emergencies', d['total']),
        ('False alarms', f"{d['false_alarms']} ({d['false_alarm_rate']}% of alerts)"),
        ('Busiest day', d['busiest_day'] or '-'),
        ('Busiest time', d['busiest_block'] or '-'),
        ('Most common reason', d['top_reason'] or '-'),
        ('Average age of residents', d['avg_age'] if d['avg_age'] is not None else '-'),
    ]
    sections = []

    def section(name, first_col, items):
        """One small table: label | emergencies | share of that table (%)."""
        items = list(items)
        whole = sum(n for _, n in items)
        sections.append((name, [first_col, 'Emergencies', 'Share (%)'],
                         [[label, n, round(100 * n / whole) if whole else 0]
                          for label, n in items]))

    section('Reasons for the emergencies', 'Reason',
            [(r['label'], r['count']) for r in d['reasons']])
    section('Medical emergencies by condition', 'Condition',
            [(r['label'], r['count']) for r in d['conditions']])
    section('Age of the residents', 'Age group',
            [(r['label'], r['count']) for r in d['ages']])
    section('How the alert was triggered', 'Trigger',
            [('Voice', d['voice']), ('Button', d['button'])])
    section('Emergencies by day of the week', 'Day', zip(d['day_names'], d['by_day']))
    section('Emergencies by time of day', 'Time', zip(d['block_labels'], d['by_block']))
    section('Emergencies per month', 'Month',
            [(r['month'], r['count']) for r in d['monthly']])
    section('Barangays with the most emergencies (top 10)', 'Barangay',
            [(r['barangay'], r['count']) for r in d['ranking']])
    return summary, sections


@responder_bp.route('/analytics/export/<fmt>')
@responder_required
def analytics_export(fmt):
    """PDF / Excel / Word / CSV of what the page is showing (same filters)."""
    if fmt not in bhw_export.FORMATS and fmt != 'csv':
        flash('Unknown download format.', 'error')
        return redirect(url_for('responder.analytics'))
    barangay, start, end, period_label, error = _filters()
    if error:
        flash(error, 'error')
        return redirect(url_for('responder.analytics'))

    alerts, barangay_of, birth_of = _load()
    data = aggregate(alerts, barangay_of, barangay, start, end, birth_of)
    summary, sections = _export_table(data)
    scope = f'Barangay {barangay}' if barangay else 'All Cebu City'

    if fmt == 'csv':
        # Same layout as the other files: each table has a title and a blank
        # line after it.
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(['Emergency Analytics', scope, period_label])
        writer.writerow([])
        writer.writerow(['Summary'])
        writer.writerow(['Metric', 'Value'])
        writer.writerows(summary)
        for name, head, data_rows in sections:
            writer.writerow([])
            writer.writerow([name])
            writer.writerow(head)
            writer.writerows(data_rows)
        filename = f"alisto-responder-analytics-{datetime.now(ac.PH_TIME).strftime('%Y-%m-%d')}.csv"
        return Response(
            '﻿' + buffer.getvalue(),       # BOM so Excel reads it as UTF-8
            mimetype='text/csv; charset=utf-8',
            headers={'Content-Disposition': f'attachment; filename={filename}'})

    return bhw_export.build(fmt, 'responder-analytics', 'Emergency Analytics',
                            barangay, period_label, summary, [], [],
                            scope=scope, sections=sections)


# ---------- MY PROFILE (same behaviour as the BHW/family page) ----------
# The shared logic lives in account_profile.py. Agency, position and agency ID
# stay read-only: the admin approved them.

@responder_bp.route('/profile')
@responder_required
def profile():
    p = g.responder_profile
    return render_template(
        'responder/profile.html', active_page='profile',
        me=account_profile.view(g.responder_user),
        role_label='Emergency Responder',
        member_since=_fmt_date(g.responder_user.get('created_at')),
        details=[
            ('Role', 'Emergency Responder'),
            ('Agency', p.get('agency') or '—'),
            ('Position', p.get('position') or '—'),
            ('Agency ID Number', p.get('agency_id_number') or '—'),
            ('Account Status', 'Active'),
            ('Last Login', session.get('previous_login') or 'First sign-in'),
        ],
        urls={
            'update': url_for('responder.edit_profile'),
            'password': url_for('responder.change_password'),
            'photo': url_for('responder.upload_photo'),
            'photo_remove': url_for('responder.remove_photo'),
        },
    )


@responder_bp.route('/profile/edit', methods=['POST'])
@responder_required
def edit_profile():
    ok, message, name = account_profile.update_details(
        session['user_id'], request.form)
    if ok:
        session['full_name'] = name
    flash(message, 'success' if ok else 'error')
    return redirect(url_for('responder.profile'))


@responder_bp.route('/profile/password', methods=['POST'])
@responder_required
def change_password():
    ok, message = account_profile.change_password(
        session['user_id'], request.form)
    flash(message, 'success' if ok else 'error')
    return redirect(url_for('responder.profile'))


@responder_bp.route('/profile/photo', methods=['POST'])
@responder_required
def upload_photo():
    ok, message = account_profile.save_photo(
        session['user_id'], request.form.get('photo_base64'))
    flash(message, 'success' if ok else 'error')
    return redirect(url_for('responder.profile'))


@responder_bp.route('/profile/photo/remove', methods=['POST'])
@responder_required
def remove_photo():
    ok, message = account_profile.remove_photo(session['user_id'])
    flash(message, 'success' if ok else 'error')
    return redirect(url_for('responder.profile'))
