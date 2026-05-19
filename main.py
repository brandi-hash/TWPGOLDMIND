"""
TWP Launch Dashboard — Replit backend
Serves the dashboard HTML + a /api/dashboard JSON endpoint that pulls live from Baserow.

Setup in Replit:
1. Create a new Python Repl
2. Drop main.py and templates/index.html into it
3. Replit Secrets: add BASEROW_TOKEN = ny0vFL2L3j2ySeEW5aqYrGLS9IXfkjb6
4. Click Run — Replit gives you a public URL
"""

import os
import traceback
from collections import defaultdict
from datetime import datetime
from flask import Flask, render_template, jsonify, request, abort
import requests

import masterclass_attendance as ma

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16 MB cap for CSV uploads

BASEROW_TOKEN = os.environ.get('BASEROW_TOKEN')
UPLOAD_KEY = os.environ.get('UPLOAD_KEY')  # shared secret for /admin/zoom-upload
BASE = 'https://api.baserow.io'
DB_ID = 424454
TABLES = {
    'leads': 944659,
    'journey': 946067,
    'surveys': 946125,
    'campaigns': 944656,
    'creatives': 944657,
    'stats': 944658,
    'config': 944654,
    'sync_log': 944660,
}


def _resolve_masterclass_table_ids(config_rows):
    """Pull masterclass_schedule_table_id and masterclass_attendance_table_id
    from the Config table (set by setup_masterclass_baserow.py).
    Returns (schedule_id, attendance_id) or (None, None) if not yet provisioned.
    """
    kv = {(c.get('Name') or c.get('Key')): c.get('Value') for c in config_rows}
    sid = kv.get('masterclass_schedule_table_id')
    aid = kv.get('masterclass_attendance_table_id')
    try:
        return (int(sid) if sid else None, int(aid) if aid else None)
    except (TypeError, ValueError):
        return (None, None)


def _resolve_gold_mind_live_ids(config_rows):
    """Pull Gold_Mind_Live_Schedule + Gold_Mind_Live_Attendance table IDs from Config."""
    kv = {(c.get('Name') or c.get('Key')): c.get('Value') for c in config_rows}
    sid = kv.get('gold_mind_live_schedule_table_id')
    aid = kv.get('gold_mind_live_attendance_table_id')
    try:
        return (int(sid) if sid else None, int(aid) if aid else None)
    except (TypeError, ValueError):
        return (None, None)


def _require_upload_key():
    """Gate admin routes on a shared-secret key in query string or form."""
    if not UPLOAD_KEY:
        abort(503, description='UPLOAD_KEY not configured on server.')
    supplied = request.args.get('key') or request.form.get('key')
    if supplied != UPLOAD_KEY:
        abort(403, description='Invalid or missing key.')


def fetch(table_id, size=200):
    """Fetch all rows from a Baserow table, paginating to get past the 200/page cap."""
    rows = []
    page = 1
    while True:
        r = requests.get(
            f'{BASE}/api/database/rows/table/{table_id}/?user_field_names=true&size=200&page={page}',
            headers={'Authorization': f'Token {BASEROW_TOKEN}'},
            timeout=30,
        )
        r.raise_for_status()
        data = r.json()
        batch = data.get('results', [])
        rows.extend(batch)
        if not data.get('next') or len(batch) < 200:
            break
        page += 1
        if page > 50:  # safety cap
            break
    return rows


def tier(l):
    t = l.get('Ticket Type')
    return t.get('value', '') if isinstance(t, dict) else (t or '')


def conv_to(j):
    c = j.get('Converted To')
    return c.get('value', '') if isinstance(c, dict) else (c or '')


@app.route('/api/dashboard')
def api_dashboard():
    leads = fetch(TABLES['leads'])
    journey = fetch(TABLES['journey'])
    surveys = fetch(TABLES['surveys'])
    campaigns = fetch(TABLES['campaigns'])
    creatives = fetch(TABLES['creatives'])
    stats = fetch(TABLES['stats'])
    config = fetch(TABLES['config'])

    vip_leads = [l for l in leads if tier(l) == 'VIP Gold']
    gold_leads = [l for l in leads if tier(l) == 'Gold']
    pb = [j for j in journey if conv_to(j) == '90-Day Playbook']
    mm = [j for j in journey if conv_to(j) == 'Mastermind']
    tour = [j for j in journey if conv_to(j) in ('TWP Tour', 'Event Ticket', 'TWP Tour Ticket')]

    vip_rev = sum(float(l.get('Purchase Amount') or 0) for l in vip_leads)
    gold_rev = sum(float(l.get('Purchase Amount') or 0) for l in gold_leads)
    pb_rev = sum(float(j.get('Conversion Amount') or 0) for j in pb)
    mm_rev = sum(float(j.get('Conversion Amount') or 0) for j in mm)
    tour_rev = sum(float(j.get('Conversion Amount') or 0) for j in tour)

    front_end = vip_rev + gold_rev
    back_end = pb_rev + mm_rev + tour_rev
    total = front_end + back_end

    surveys_done = len([s for s in surveys if s.get('Email')])
    circle_active = len([j for j in journey if j.get('Circle Account Created')])
    total_regs = len([l for l in leads if l.get('Email')])

    day_attended = {d: len([j for j in journey if j.get(f'Day {d} Attended')]) for d in range(1, 6)}
    vip_day1_attended = len([j for j in journey if j.get('VIP Day 1 Attended')])

    # Filter ads: launch window + Gold Mind name filter (configurable in Baserow Config)
    config_kv = {c.get('Name'): c.get('Value') for c in config}
    launch_start = config_kv.get('launch_start_date', '') or ''
    launch_end = config_kv.get('launch_end_date', '') or ''
    gm_filter = (config_kv.get('goldmind_ad_filter', '') or '').lower().strip()

    def in_window(date_str):
        if not launch_start: return True
        d = date_str or ''
        return d >= launch_start and (not launch_end or d <= launch_end)
    def matches_gm(name):
        if not gm_filter: return True
        return gm_filter in (name or '').lower()

    # Filter campaigns by Gold Mind name (used for the campaigns/creatives panels below).
    if gm_filter:
        campaigns = [c for c in campaigns if matches_gm(c.get('Campaign Name'))]
        creatives = [c for c in creatives if matches_gm(c.get('Creative Name'))]
    gm_ad_ids = set(c.get('Meta Ad ID') for c in creatives if c.get('Meta Ad ID'))

    # Filter stats: in launch window AND (if gm_filter set) Campaign Name contains the filter.
    # Daily_Ad_Stats now stores Campaign Name directly per row, so no creative-link join needed.
    stats_in_window = [s for s in stats if in_window(s.get('Date', ''))]
    if gm_filter:
        stats_in_window = [s for s in stats_in_window if matches_gm(s.get('Campaign Name'))]

    total_spend = sum(float(s.get('Spend') or 0) for s in stats_in_window)
    total_imp = sum(int(s.get('Impressions') or 0) for s in stats_in_window)
    total_clicks = sum(int(s.get('Link Clicks') or 0) for s in stats_in_window)
    total_ad_leads = sum(int(s.get('Leads') or 0) for s in stats_in_window)

    # Ads metrics use ad-attributed numbers only (Meta-tracked Purchases + Revenue per stats row),
    # NOT all-customer totals. Spend ÷ ad-purchases gives the real CPA for the ad campaign.
    total_ad_purchases = sum(int(s.get('Purchases') or 0) for s in stats_in_window)
    total_ad_revenue = sum(float(s.get('Revenue') or 0) for s in stats_in_window)
    cpl = round(total_spend / total_ad_leads, 2) if total_ad_leads else 0          # Cost per Meta-tracked lead
    cpa = round(total_spend / total_ad_purchases, 2) if total_ad_purchases else 0  # Cost per Meta-tracked purchase
    ctr = round(total_clicks / total_imp * 100, 2) if total_imp else 0
    roas = round(total_ad_revenue / total_spend, 2) if total_spend else 0           # Ad revenue ÷ ad spend (not all revenue)

    spend_by_creative = defaultdict(float)
    for s in stats_in_window:
        parts = (s.get('Date+Ad') or '').split('_')
        if len(parts) >= 3:
            spend_by_creative[parts[-1]] += float(s.get('Spend') or 0)
    creative_by_id = {c.get('Meta Ad ID'): c.get('Creative Name') for c in creatives if c.get('Meta Ad ID')}
    top_creatives = [
        {'name': creative_by_id.get(ad_id, ad_id), 'spend': round(spend, 2)}
        for ad_id, spend in sorted(spend_by_creative.items(), key=lambda x: -x[1])[:8]
    ]

    products = defaultdict(lambda: {'count': 0, 'revenue': 0.0})
    for l in leads:
        p = l.get('Product Purchased') or '(no product)'
        products[p]['count'] += 1
        products[p]['revenue'] += float(l.get('Purchase Amount') or 0)
    products_list = [
        {'name': p, 'count': m['count'], 'revenue': round(m['revenue'], 2),
         'aov': round(m['revenue'] / m['count'], 2) if m['count'] else 0}
        for p, m in sorted(products.items(), key=lambda x: -x[1]['revenue'])
    ]

    return jsonify({
        'snapshot_at': datetime.utcnow().isoformat() + 'Z',
        'revenue': {
            'total': round(total, 2),
            'front_end': round(front_end, 2),
            'back_end': round(back_end, 2),
            'vip_gold': {'count': len(vip_leads), 'revenue': round(vip_rev, 2),
                         'aov': round(vip_rev / len(vip_leads), 2) if vip_leads else 0},
            'gold': {'count': len(gold_leads), 'revenue': round(gold_rev, 2),
                     'aov': round(gold_rev / len(gold_leads), 2) if gold_leads else 0},
            'playbook': {'count': len(pb), 'revenue': round(pb_rev, 2),
                         'aov': round(pb_rev / len(pb), 2) if pb else 0},
            'mastermind': {'count': len(mm), 'revenue': round(mm_rev, 2),
                           'aov': round(mm_rev / len(mm), 2) if mm else 0},
            'twp_tour': {'count': len(tour), 'revenue': round(tour_rev, 2),
                         'aov': round(tour_rev / len(tour), 2) if tour else 0},
        },
        'registrations': {
            'total': total_regs,
            'vip_count': len(vip_leads),
            'gold_count': len(gold_leads),
            'survey_done': surveys_done,
            'survey_pct': round(surveys_done / total_regs * 100, 1) if total_regs else 0,
            'circle_active': circle_active,
            'circle_pct': round(circle_active / total_regs * 100, 1) if total_regs else 0,
        },
        'attendance': {f'day_{d}': day_attended[d] for d in range(1, 6)},
        'vip_attendance': {'day_1': vip_day1_attended, 'signups': len(vip_leads)},
        'masterclass_attendance': _build_masterclass_block(config),
        'gold_mind_live': _build_gold_mind_live_block(config),
        'ads': {
            'spend': round(total_spend, 2), 'impressions': total_imp, 'clicks': total_clicks,
            'leads': total_ad_leads,
            'ad_purchases': total_ad_purchases,         # Meta-tracked purchases attributed to ads
            'ad_revenue': round(total_ad_revenue, 2),   # Meta-tracked revenue attributed to ads
            'cpl': cpl, 'cpa': cpa, 'ctr': ctr, 'roas': roas,
            'cpr_target': float(config_kv.get('cpr_target', 0) or 0),
            'ctr_target': float(config_kv.get('ctr_target', 0) or 0),
            'launch_start': launch_start,
            'launch_end': launch_end,
        },
        'recent_purchases': [
            {
                'name': f"{l.get('First Name','')} {l.get('Last Name','')}".strip(),
                'email': l.get('Email', ''),
                'tier': tier(l),
                'product': l.get('Product Purchased', ''),
                'amount': float(l.get('Purchase Amount') or 0),
                'created_at': l.get('Created At', ''),
                'contact_id': l.get('Contact ID', ''),
                'phone': l.get('Phone', ''),
                'instagram': l.get('Instagram Handle', ''),
                'utm_source': l.get('UTM Source', ''),
                'utm_campaign': l.get('UTM Campaign', ''),
            }
            for l in sorted(leads, key=lambda x: x.get('Created At') or '', reverse=True)[:30]
        ],
        'conversions': [
            {
                'name': f"{j.get('First Name','')} {j.get('Last Name','')}".strip(),
                'email': j.get('Email', ''),
                'converted_to': conv_to(j),
                'amount': float(j.get('Conversion Amount') or 0),
            }
            for j in journey if conv_to(j) and conv_to(j) != 'None'
        ],
        'campaigns': [
            {
                'name': c.get('Campaign Name', ''),
                'status': c.get('Status', {}).get('value', '') if isinstance(c.get('Status'), dict) else '',
                'objective': c.get('Objective', ''),
            }
            for c in campaigns
        ],
        'top_creatives': top_creatives,
        'products': products_list,
    })


def _build_masterclass_block(config_rows):
    """Build the masterclass_attendance JSON payload for the dashboard.
    Returns {'available': False} until setup_masterclass_baserow.py has run
    and the new tables have data.
    """
    schedule_id, attendance_id = _resolve_masterclass_table_ids(config_rows)
    if not (schedule_id and attendance_id):
        return {'available': False, 'reason': 'Tables not provisioned yet — run setup_masterclass_baserow.py.'}
    try:
        return ma.aggregate_for_dashboard(BASEROW_TOKEN, schedule_id, attendance_id, TABLES['journey'])
    except Exception as e:
        return {'available': False, 'reason': str(e)[:300]}


def _build_gold_mind_live_block(config_rows):
    """Gold_Mind_Live aggregation — total attendance + segment breakdown for the
    Gold Mind Live launch (5/18-5/22 + VIP).
    """
    schedule_id, attendance_id = _resolve_gold_mind_live_ids(config_rows)
    if not (schedule_id and attendance_id):
        return {'available': False, 'reason': 'Gold_Mind_Live tables not provisioned yet.'}
    try:
        return ma.aggregate_gold_mind_live(BASEROW_TOKEN, schedule_id, attendance_id, TABLES['journey'])
    except Exception as e:
        return {'available': False, 'reason': str(e)[:300]}


@app.route('/')
def dashboard():
    return render_template('index.html')


# ─────────────────────────────────────────────────────────────────────────
# Admin: Zoom attendance CSV upload
# ─────────────────────────────────────────────────────────────────────────


@app.route('/admin/zoom-upload', methods=['GET'])
def zoom_upload_form():
    _require_upload_key()
    return render_template('zoom_upload.html', key=UPLOAD_KEY)


@app.route('/admin/zoom-upload', methods=['POST'])
def zoom_upload_process():
    _require_upload_key()
    if 'file' not in request.files:
        return render_template('zoom_result.html', error='No file uploaded.'), 400
    file = request.files['file']
    if not file.filename:
        return render_template('zoom_result.html', error='No file selected.'), 400
    day_type = request.form.get('day_type', 'Daily').strip()
    if day_type not in ('Daily', 'VIP'):
        return render_template('zoom_result.html', error=f"Invalid day_type '{day_type}'."), 400

    # Resolve table IDs from Config
    config = fetch(TABLES['config'])
    schedule_id, attendance_id = _resolve_masterclass_table_ids(config)
    if not (schedule_id and attendance_id):
        return render_template(
            'zoom_result.html',
            error='Masterclass tables not yet provisioned. Run scripts/setup_masterclass_baserow.py locally first.',
        ), 503

    file_bytes = file.read()
    try:
        summary = ma.ingest_zoom_csv(
            file_bytes,
            filename=file.filename,
            day_type=day_type,
            baserow_token=BASEROW_TOKEN,
            schedule_table_id=schedule_id,
            attendance_table_id=attendance_id,
            journey_table_id=TABLES['journey'],
            sync_log_table_id=TABLES['sync_log'],
        )
    except ValueError as e:
        # User-fixable error (bad CSV, missing schedule entry, etc.)
        return render_template('zoom_result.html', error=str(e)), 400
    except Exception as e:
        tb = traceback.format_exc()
        return render_template('zoom_result.html', error=f"{e}\n\n{tb}"), 500
    return render_template('zoom_result.html', summary=summary, key=UPLOAD_KEY)


# ─────────────────────────────────────────────────────────────────────────
# Gold Mind Live — segment drill-down (click-into list from dashboard tile)
# ─────────────────────────────────────────────────────────────────────────


VALID_SEGMENTS = ('client', 'signup', 'ghl_lead', 'walkin', 'bot', 'team')


@app.route('/segment/<segment>')
def segment_drilldown(segment):
    """Show every attendee in a given Segment. Public (read-only). Used by
    the dashboard tile click-through.
    """
    if segment not in VALID_SEGMENTS:
        abort(404)
    config = fetch(TABLES['config'])
    schedule_id, attendance_id = _resolve_gold_mind_live_ids(config)
    if not attendance_id:
        return render_template('segment_list.html',
                               segment=segment, rows=[],
                               error='Gold_Mind_Live tables not provisioned yet.'), 503
    day_type = request.args.get('day_type') or None
    day_number_raw = request.args.get('day_number')
    day_number = int(day_number_raw) if day_number_raw and day_number_raw.isdigit() else None
    rows = ma.list_segment_rows(BASEROW_TOKEN, attendance_id, segment,
                                day_type=day_type, day_number=day_number)
    return render_template('segment_list.html',
                           segment=segment, rows=rows,
                           day_type=day_type, day_number=day_number,
                           baserow_url=f'https://baserow.io/database/{DB_ID}/table/{attendance_id}')


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.environ.get('PORT', 5000)))
