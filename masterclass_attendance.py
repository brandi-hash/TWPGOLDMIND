"""
TWP Gold Mind — Masterclass Attendance ingestion module.

Pure Python (stdlib only). Imported by main.py for the /admin/zoom-upload route.

Parses Zoom participant CSVs, dedupes attendees by email, writes to
Masterclass_Attendance, and flips the matching Day-N Attended boolean on
Attendee_Journey.

Design rules baked in:
- Match attendees by EMAIL only (Zoom names are messy).
- Idempotent: re-uploading same CSV updates rows in place via composite key.
- Team members (TWP TEAM in name / @stephaniewigner.com email) are flagged
  but still recorded; they do NOT count toward show-up rates.
- VIP ingest only flips VIP Day N for attendees whose Ticket Type is 'VIP Gold'.
  Non-VIPs who showed up to a VIP session land in the "VIP gatecrashers" report
  but never get a journey flag flipped.
"""

import csv
import io
import os
import re
import time
import uuid
from collections import defaultdict
from datetime import datetime, timezone

import requests

BASE = "https://api.baserow.io"

# Resolved at runtime from env or Config table by main.py and passed in.
# Module functions never assume table IDs; they're always arguments.


# ──────────────────────────────────────────────────────────────────────────
# CSV parsing
# ──────────────────────────────────────────────────────────────────────────

TEAM_NAME_PATTERN = re.compile(r"\bTWP\s*TEAM\b", re.IGNORECASE)
TEAM_EMAIL_DOMAINS = {"stephaniewigner.com"}
FILENAME_DATE_RE = re.compile(r"(\d{4})[_\-](\d{2})[_\-](\d{2})")


def _parse_zoom_datetime(s):
    """Zoom exports timestamps in formats like 'May 18 2026 01:59:23 PM'
    or '05/18/2026 13:59:23'. Try several until one sticks.
    Returns ISO string in UTC, or '' if unparseable.
    """
    if not s:
        return ""
    s = s.strip()
    formats = [
        "%b %d %Y %I:%M:%S %p",
        "%b %d, %Y %I:%M:%S %p",
        "%B %d %Y %I:%M:%S %p",
        "%B %d, %Y %I:%M:%S %p",
        "%m/%d/%Y %I:%M:%S %p",
        "%m/%d/%Y %H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
    ]
    for fmt in formats:
        try:
            dt = datetime.strptime(s, fmt)
            return dt.replace(tzinfo=timezone.utc).isoformat()
        except ValueError:
            continue
    return ""


def _parse_zoom_date(s):
    """Returns YYYY-MM-DD string from a Zoom meeting start string, or ''."""
    iso = _parse_zoom_datetime(s)
    if iso:
        return iso[:10]
    # Try just-date formats
    for fmt in ["%b %d %Y", "%B %d %Y", "%m/%d/%Y", "%Y-%m-%d"]:
        try:
            return datetime.strptime((s or "").strip(), fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return ""


def parse_zoom_csv(file_bytes, filename=""):
    """
    Parse a Zoom participants CSV. Returns dict with:
      meta: {Topic, Meeting ID, Start time, End time, Duration, Participants}
      meeting_date: YYYY-MM-DD (from CSV meta, falls back to filename)
      rows: list of raw participant dicts (one per Zoom join event, NOT deduped)
    Raises ValueError on malformed input.
    """
    try:
        text = file_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = file_bytes.decode("latin-1")
    lines = text.splitlines()
    if len(lines) < 4:
        raise ValueError("CSV has fewer than 4 lines; expected Zoom export with header rows")

    # Lines 1-2 are meeting metadata (headers then values).
    try:
        meta_headers = next(csv.reader([lines[0]]))
        meta_values = next(csv.reader([lines[1]]))
    except StopIteration:
        raise ValueError("Could not parse meeting metadata rows (lines 1-2)")
    meta = dict(zip(meta_headers, meta_values))

    # Line 3 onward = participant headers + data. Some Zoom exports include
    # one or more blank lines between meta and the participant header — skip them.
    participant_lines = lines[2:]
    while participant_lines and not participant_lines[0].strip():
        participant_lines = participant_lines[1:]
    participant_text = "\n".join(participant_lines)
    reader = csv.DictReader(io.StringIO(participant_text))
    rows = [r for r in reader if (r.get("Email") or r.get("User Email") or "").strip()]

    # Determine meeting date
    meeting_date = ""
    for k in ("Start Time", "Start time", "Meeting Start Time"):
        if meta.get(k):
            meeting_date = _parse_zoom_date(meta[k])
            if meeting_date:
                break
    if not meeting_date:
        m = FILENAME_DATE_RE.search(filename or "")
        if m:
            meeting_date = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    if not meeting_date:
        raise ValueError(
            "Could not determine meeting date from CSV metadata or filename. "
            "Expected filename like participants_<id>_YYYY_MM_DD.csv"
        )

    return {"meta": meta, "meeting_date": meeting_date, "rows": rows}


def _is_team_member(name, email):
    if name and TEAM_NAME_PATTERN.search(name):
        return True
    if email:
        domain = email.split("@")[-1].lower().strip()
        if domain in TEAM_EMAIL_DOMAINS:
            return True
    return False


def dedupe_attendees(parsed):
    """
    Collapse multiple Zoom join rows per email into one attendee record.
    - duration: sum across re-joins
    - join_time: earliest
    - leave_time: latest
    - join_count: number of join events
    Returns list of dicts sorted by duration desc.
    """
    by_email = {}
    for r in parsed["rows"]:
        email = (r.get("Email") or r.get("User Email") or "").strip().lower()
        if not email:
            continue
        name = (r.get("Name (Original Name)") or r.get("Name (original name)") or r.get("Name") or "").strip()
        join_raw = (r.get("Join Time") or r.get("Join time") or "").strip()
        leave_raw = (r.get("Leave Time") or r.get("Leave time") or "").strip()
        try:
            duration = float((r.get("Duration (Minutes)") or r.get("Duration (minutes)") or "0").strip() or 0)
        except ValueError:
            duration = 0.0
        join_iso = _parse_zoom_datetime(join_raw)
        leave_iso = _parse_zoom_datetime(leave_raw)

        existing = by_email.get(email)
        if not existing:
            by_email[email] = {
                "email": email,
                "name": name,
                "duration": duration,
                "join_time": join_iso,
                "leave_time": leave_iso,
                "join_count": 1,
                "is_team_member": _is_team_member(name, email),
            }
        else:
            existing["duration"] += duration
            existing["join_count"] += 1
            if join_iso and (not existing["join_time"] or join_iso < existing["join_time"]):
                existing["join_time"] = join_iso
            if leave_iso and (not existing["leave_time"] or leave_iso > existing["leave_time"]):
                existing["leave_time"] = leave_iso
            # Prefer non-empty name; keep first
            if not existing["name"] and name:
                existing["name"] = name
            if not existing["is_team_member"]:
                existing["is_team_member"] = _is_team_member(name, email)
    return sorted(by_email.values(), key=lambda a: -a["duration"])


# ──────────────────────────────────────────────────────────────────────────
# Baserow IO (uses database token — row read/write only)
# ──────────────────────────────────────────────────────────────────────────


def _headers(token):
    return {"Authorization": f"Token {token}", "Content-Type": "application/json"}


def baserow_list_all(token, table_id, timeout=30):
    out = []
    page = 1
    while True:
        url = f"{BASE}/api/database/rows/table/{table_id}/?user_field_names=true&size=200&page={page}"
        r = requests.get(url, headers=_headers(token), timeout=timeout)
        r.raise_for_status()
        data = r.json()
        out.extend(data.get("results", []))
        if not data.get("next"):
            break
        page += 1
        if page > 100:
            break
    return out


def baserow_batch(token, table_id, items, method="POST", timeout=60):
    """method=POST=create, PATCH=update. Chunks at 200/page per Baserow's cap."""
    if not items:
        return []
    results = []
    for i in range(0, len(items), 200):
        chunk = items[i:i + 200]
        url = f"{BASE}/api/database/rows/table/{table_id}/batch/?user_field_names=true"
        r = requests.request(
            method, url, headers=_headers(token), json={"items": chunk}, timeout=timeout,
        )
        if r.status_code not in (200, 201):
            raise RuntimeError(f"Baserow {method} {table_id} failed: {r.status_code} {r.text[:500]}")
        results.extend(r.json().get("items", []))
    return results


def baserow_write_sync_log(token, sync_log_table_id, status, rows_synced, error_text=""):
    payload = {
        "Run ID": f"zoom-upload-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}",
        "Source": "Zoom",  # NOTE: requires 'Zoom' option to exist; falls back gracefully if not
        "Started At": datetime.now(timezone.utc).isoformat(),
        "Status": status,
        "Rows Synced": rows_synced,
        "Error": error_text[:2000],
    }
    url = f"{BASE}/api/database/rows/table/{sync_log_table_id}/?user_field_names=true"
    try:
        r = requests.post(url, headers=_headers(token), json=payload, timeout=15)
        if r.status_code in (200, 201):
            return True
        # Source single_select may not have 'Zoom' option — retry without it
        payload.pop("Source", None)
        r = requests.post(url, headers=_headers(token), json=payload, timeout=15)
        return r.status_code in (200, 201)
    except requests.RequestException:
        return False


# ──────────────────────────────────────────────────────────────────────────
# Main ingest pipeline
# ──────────────────────────────────────────────────────────────────────────


def lookup_schedule_entry(schedule_rows, meeting_date, day_type):
    """Find the (Day Type, Meeting Date) row in Masterclass_Schedule.
    Returns dict with day_number, schedule_key OR None.
    """
    for r in schedule_rows:
        rdate = r.get("Meeting Date")
        rtype_raw = r.get("Day Type")
        rtype = rtype_raw.get("value") if isinstance(rtype_raw, dict) else rtype_raw
        if rdate == meeting_date and (rtype or "").lower() == day_type.lower():
            return {
                "day_number": int(r.get("Day Number") or 0),
                "schedule_key": r.get("Schedule Key") or f"{day_type}_{r.get('Day Number')}",
                "day_type": rtype,
            }
    return None


def ingest_zoom_csv(
    file_bytes,
    filename,
    day_type,                 # 'Daily' or 'VIP'
    *,
    baserow_token,
    schedule_table_id,
    attendance_table_id,
    journey_table_id,
    sync_log_table_id,
):
    """End-to-end ingest. Returns a report dict for the result page.

    Raises ValueError on bad input that should be surfaced to the user.
    """
    started = time.time()
    parsed = parse_zoom_csv(file_bytes, filename=filename)
    meeting_date = parsed["meeting_date"]

    # Lookup schedule entry → Day Number
    schedule_rows = baserow_list_all(baserow_token, schedule_table_id)
    entry = lookup_schedule_entry(schedule_rows, meeting_date, day_type)
    if not entry:
        raise ValueError(
            f"No {day_type} session scheduled for {meeting_date}. "
            f"Add a row to Masterclass_Schedule with Meeting Date={meeting_date}, Day Type={day_type} first."
        )
    day_number = entry["day_number"]

    # Dedupe attendees
    attendees = dedupe_attendees(parsed)
    if not attendees:
        raise ValueError("No attendee rows with emails found in CSV.")

    # Load existing data
    existing_attendance = baserow_list_all(baserow_token, attendance_table_id)
    existing_by_key = {r.get("Attendance Key"): r for r in existing_attendance if r.get("Attendance Key")}

    journey = baserow_list_all(baserow_token, journey_table_id)
    journey_by_email = {(j.get("Email") or "").strip().lower(): j for j in journey if j.get("Email")}

    # Build attendance upsert payloads
    meeting_id = parsed["meta"].get("Meeting ID") or parsed["meta"].get("Meeting Id") or ""
    creates, updates = [], []
    matched_emails, unmatched_emails, team_emails = [], [], []
    vip_gatecrashers = []  # for VIP-only: people who attended VIP but aren't VIP Gold

    journey_day_field = (
        f"Day {day_number} Attended" if day_type.lower() == "daily" else f"VIP Day {day_number} Attended"
    )

    journey_updates = []  # (id, field → True)

    for a in attendees:
        email = a["email"]
        key = f"{day_type}_{day_number}_{email}"
        journey_row = journey_by_email.get(email)
        matched = bool(journey_row)
        if a["is_team_member"]:
            team_emails.append(email)
        if matched:
            matched_emails.append(email)
        else:
            unmatched_emails.append({"email": email, "name": a["name"], "duration": a["duration"]})

        # VIP gating: VIP day only counts for VIP Gold ticket holders
        is_vip_gold = False
        if journey_row:
            tt = journey_row.get("Ticket Type")
            tt_val = tt.get("value") if isinstance(tt, dict) else tt
            is_vip_gold = (tt_val or "").strip().lower() == "vip gold"
        if day_type.lower() == "vip" and matched and not is_vip_gold and not a["is_team_member"]:
            vip_gatecrashers.append({"email": email, "name": a["name"], "ticket_type": tt_val if journey_row else None})

        payload = {
            "Attendance Key": key,
            "Email": email,
            "Name (Zoom Raw)": a["name"],
            "Meeting Date": meeting_date,
            "Day Type": day_type,
            "Day Number": day_number,
            "Meeting ID": meeting_id,
            "Duration Minutes": round(a["duration"], 2),
            "Join Time": a["join_time"] or None,
            "Leave Time": a["leave_time"] or None,
            "Join Count": a["join_count"],
            "Is Team Member": a["is_team_member"],
            "Matched to Journey": matched,
            "Source File": filename,
            "Ingested At": datetime.now(timezone.utc).isoformat(),
        }

        existing_row = existing_by_key.get(key)
        if existing_row:
            payload["id"] = existing_row["id"]
            updates.append(payload)
        else:
            creates.append(payload)

        # Journey update — only for matched, non-team, and (for VIP) VIP Gold ticket
        if matched and not a["is_team_member"]:
            if day_type.lower() == "vip" and not is_vip_gold:
                pass  # gatecrasher, don't flip flag
            else:
                journey_updates.append({"id": journey_row["id"], journey_day_field: True})

    # Write to Baserow
    errors = []
    try:
        baserow_batch(baserow_token, attendance_table_id, creates, method="POST")
    except Exception as e:
        errors.append(f"Attendance create: {e}")
    try:
        baserow_batch(baserow_token, attendance_table_id, updates, method="PATCH")
    except Exception as e:
        errors.append(f"Attendance update: {e}")
    if journey_updates:
        try:
            baserow_batch(baserow_token, journey_table_id, journey_updates, method="PATCH")
        except Exception as e:
            errors.append(f"Journey update: {e}")

    rows_synced = len(creates) + len(updates)
    duration = round(time.time() - started, 1)

    # Compute no-shows: people signed up but not in attendees (only meaningful when matched data is complete)
    attendee_emails = {a["email"] for a in attendees}
    if day_type.lower() == "vip":
        eligible = [j for j in journey if (j.get("Ticket Type", {}).get("value") if isinstance(j.get("Ticket Type"), dict) else j.get("Ticket Type")) == "VIP Gold"]
    else:
        eligible = journey
    no_shows = [
        {"email": j.get("Email"), "name": f"{j.get('First Name','')} {j.get('Last Name','')}".strip()}
        for j in eligible
        if (j.get("Email") or "").strip().lower() not in attendee_emails
    ]

    # Build duration histogram (15/30/45/60+ min buckets) for matched, non-team
    bucket_counts = {"0-14": 0, "15-29": 0, "30-44": 0, "45-59": 0, "60+": 0}
    for a in attendees:
        if a["is_team_member"]:
            continue
        d = a["duration"]
        if d < 15:
            bucket_counts["0-14"] += 1
        elif d < 30:
            bucket_counts["15-29"] += 1
        elif d < 45:
            bucket_counts["30-44"] += 1
        elif d < 60:
            bucket_counts["45-59"] += 1
        else:
            bucket_counts["60+"] += 1

    summary = {
        "ok": not errors,
        "filename": filename,
        "meeting_date": meeting_date,
        "meeting_id": meeting_id,
        "day_type": day_type,
        "day_number": day_number,
        "total_attendees_in_csv": len(parsed["rows"]),
        "unique_attendees": len(attendees),
        "team_members_filtered": len(team_emails),
        "matched_count": len([e for e in matched_emails if e not in team_emails]),
        "unmatched_count": len(unmatched_emails),
        "vip_gatecrasher_count": len(vip_gatecrashers),
        "no_show_count": len(no_shows),
        "rows_created": len(creates),
        "rows_updated": len(updates),
        "journey_updates": len(journey_updates),
        "duration_seconds": duration,
        "errors": errors,
        "unmatched_emails": unmatched_emails[:200],
        "vip_gatecrashers": vip_gatecrashers[:100],
        "no_shows_preview": no_shows[:50],
        "no_shows_total": len(no_shows),
        "bucket_counts": bucket_counts,
        "avg_duration_minutes": (
            round(sum(a["duration"] for a in attendees if not a["is_team_member"])
                  / max(1, len(attendees) - len(team_emails)), 1)
        ),
    }

    # Sync_Log
    err_str = " | ".join(errors)[:1500] if errors else (
        f"day={day_type}{day_number} unique={len(attendees)} matched={summary['matched_count']} "
        f"unmatched={len(unmatched_emails)} team={len(team_emails)} no_shows={len(no_shows)}"
    )
    baserow_write_sync_log(
        baserow_token, sync_log_table_id,
        status="Success" if not errors else "Partial",
        rows_synced=rows_synced,
        error_text=err_str,
    )

    return summary


# ──────────────────────────────────────────────────────────────────────────
# Dashboard aggregation (read-only, used by /api/dashboard)
# ──────────────────────────────────────────────────────────────────────────


def aggregate_for_dashboard(baserow_token, schedule_table_id, attendance_table_id, journey_table_id):
    """Returns dict structure for the dashboard tiles.
    Read-only; safe to call on every request. Used for the new Masterclass section.
    """
    try:
        schedule = baserow_list_all(baserow_token, schedule_table_id)
        attendance = baserow_list_all(baserow_token, attendance_table_id)
        journey = baserow_list_all(baserow_token, journey_table_id)
    except requests.HTTPError as e:
        # Tables not provisioned yet — return empty struct so dashboard still renders
        return {"available": False, "error": str(e)[:300]}

    def _tt(j):
        v = j.get("Ticket Type")
        return v.get("value") if isinstance(v, dict) else (v or "")

    total_signups = len([j for j in journey if j.get("Email")])
    vip_signups = len([j for j in journey if _tt(j) == "VIP Gold"])

    # Group attendance by (Day Type, Day Number)
    sessions = []
    for s in sorted(schedule, key=lambda r: (
        (r.get("Day Type", {}).get("value") if isinstance(r.get("Day Type"), dict) else r.get("Day Type") or "z"),
        int(r.get("Day Number") or 0),
    )):
        s_type_raw = s.get("Day Type")
        s_type = s_type_raw.get("value") if isinstance(s_type_raw, dict) else (s_type_raw or "Daily")
        s_num = int(s.get("Day Number") or 0)
        s_date = s.get("Meeting Date") or ""

        session_attendance = [
            a for a in attendance
            if (a.get("Day Type", {}).get("value") if isinstance(a.get("Day Type"), dict) else a.get("Day Type")) == s_type
            and int(a.get("Day Number") or 0) == s_num
        ]
        matched = [a for a in session_attendance if a.get("Matched to Journey") and not a.get("Is Team Member")]
        team = [a for a in session_attendance if a.get("Is Team Member")]
        unmatched = [a for a in session_attendance if not a.get("Matched to Journey") and not a.get("Is Team Member")]

        denom = vip_signups if s_type == "VIP" else total_signups
        durations = [float(a.get("Duration Minutes") or 0) for a in matched]

        sessions.append({
            "day_type": s_type,
            "day_number": s_num,
            "meeting_date": s_date,
            "signups": denom,
            "attended": len(matched),
            "show_up_pct": round(len(matched) / denom * 100, 1) if denom else 0,
            "avg_duration": round(sum(durations) / len(durations), 1) if durations else 0,
            "leak_count": len(unmatched),
            "team_filtered": len(team),
            "uploaded": bool(session_attendance),
        })

    # Cross-session leak list (uninvited attendees across all sessions)
    leaks = [
        {
            "email": a.get("Email"),
            "name": a.get("Name (Zoom Raw)"),
            "day_type": (a.get("Day Type", {}).get("value") if isinstance(a.get("Day Type"), dict) else a.get("Day Type")),
            "day_number": int(a.get("Day Number") or 0),
            "duration": float(a.get("Duration Minutes") or 0),
        }
        for a in attendance
        if not a.get("Matched to Journey") and not a.get("Is Team Member")
    ]

    return {
        "available": True,
        "sessions": sessions,
        "leaks_total": len(leaks),
        "leaks_preview": sorted(leaks, key=lambda x: -x["duration"])[:50],
    }


def aggregate_gold_mind_live(baserow_token, schedule_table_id, attendance_table_id, journey_table_id):
    """Aggregation for the Gold_Mind_Live_Attendance table (Segment-based).
    Returns total + per-segment counts + per-session breakdown + per-segment sample rows.
    """
    try:
        schedule = baserow_list_all(baserow_token, schedule_table_id)
        attendance = baserow_list_all(baserow_token, attendance_table_id)
        journey = baserow_list_all(baserow_token, journey_table_id)
    except requests.HTTPError as e:
        return {"available": False, "error": str(e)[:300]}

    def _v(field):
        return field.get("value") if isinstance(field, dict) else (field or "")

    SEGMENTS = ("client", "signup", "ghl_lead", "walkin", "bot", "team")

    overall_counts = {s: 0 for s in SEGMENTS}
    overall_duration = {s: [] for s in SEGMENTS}
    for a in attendance:
        seg = _v(a.get("Segment"))
        if seg in overall_counts:
            overall_counts[seg] += 1
            overall_duration[seg].append(float(a.get("Duration Minutes") or 0))

    total_attendees = sum(overall_counts.values())
    real_attendees = total_attendees - overall_counts["team"] - overall_counts["bot"]

    # Per-session breakdown
    sessions = []
    for s in sorted(schedule, key=lambda r: (_v(r.get("Day Type")) or "z", int(r.get("Day Number") or 0))):
        s_type = _v(s.get("Day Type")) or "Daily"
        s_num = int(s.get("Day Number") or 0)
        s_date = s.get("Meeting Date") or ""
        rows = [a for a in attendance
                if _v(a.get("Day Type")) == s_type and int(a.get("Day Number") or 0) == s_num]
        if not rows:
            sessions.append({
                "day_type": s_type, "day_number": s_num, "meeting_date": s_date,
                "uploaded": False, "total": 0, "real": 0, "by_segment": {s:0 for s in SEGMENTS},
                "show_up_pct": 0, "avg_duration": 0,
            })
            continue
        by_seg = {seg: 0 for seg in SEGMENTS}
        durations_real = []
        for a in rows:
            seg = _v(a.get("Segment"))
            if seg in by_seg:
                by_seg[seg] += 1
            if seg not in ("team", "bot"):
                durations_real.append(float(a.get("Duration Minutes") or 0))
        total = len(rows)
        real = total - by_seg["team"] - by_seg["bot"]
        signups_total = len([j for j in journey if j.get("Email")])
        attended_signup_side = by_seg["client"] + by_seg["signup"]
        sessions.append({
            "day_type": s_type, "day_number": s_num, "meeting_date": s_date,
            "uploaded": True,
            "total": total, "real": real,
            "by_segment": by_seg,
            "signups_total": signups_total,
            "show_up_pct": round(attended_signup_side / signups_total * 100, 1) if signups_total else 0,
            "avg_duration": round(sum(durations_real) / len(durations_real), 1) if durations_real else 0,
        })

    # Sample rows per segment for tile previews (top by duration)
    samples = {}
    for seg in SEGMENTS:
        rows = [a for a in attendance if _v(a.get("Segment")) == seg]
        rows.sort(key=lambda a: -float(a.get("Duration Minutes") or 0))
        samples[seg] = [
            {
                "email": a.get("Email") or "",
                "name": a.get("Name (Zoom Raw)") or "",
                "duration": int(a.get("Duration Minutes") or 0),
                "programs": a.get("Programs") or "",
                "ticket_type": a.get("Ticket Type") or "",
                "day_number": int(a.get("Day Number") or 0),
                "day_type": _v(a.get("Day Type")) or "",
                "match_via": _v(a.get("Match Via")) or "",
            }
            for a in rows[:10]
        ]

    return {
        "available": True,
        "total_attendees": total_attendees,
        "real_attendees": real_attendees,
        "by_segment": overall_counts,
        "avg_duration_by_segment": {
            s: round(sum(overall_duration[s]) / len(overall_duration[s]), 1) if overall_duration[s] else 0
            for s in SEGMENTS
        },
        "sessions": sessions,
        "samples": samples,
        "baserow_url": "https://baserow.io/database/424454/table/" + str(attendance_table_id),
    }


def list_segment_rows(baserow_token, attendance_table_id, segment, day_type=None, day_number=None):
    """Return all rows for a given segment, optionally filtered by day. Used by the
    Replit drill-down page.
    """
    rows = baserow_list_all(baserow_token, attendance_table_id)
    def _v(f): return f.get("value") if isinstance(f, dict) else (f or "")
    out = []
    for a in rows:
        if _v(a.get("Segment")) != segment:
            continue
        if day_type and _v(a.get("Day Type")) != day_type:
            continue
        if day_number is not None and int(a.get("Day Number") or 0) != day_number:
            continue
        out.append({
            "email": a.get("Email") or "",
            "name": a.get("Name (Zoom Raw)") or "",
            "duration": int(a.get("Duration Minutes") or 0),
            "day_type": _v(a.get("Day Type")) or "",
            "day_number": int(a.get("Day Number") or 0),
            "join_time": a.get("Join Time") or "",
            "leave_time": a.get("Leave Time") or "",
            "join_count": int(a.get("Join Count") or 0),
            "programs": a.get("Programs") or "",
            "ticket_type": a.get("Ticket Type") or "",
            "match_via": _v(a.get("Match Via")) or "",
        })
    out.sort(key=lambda r: -r["duration"])
    return out
