#!/usr/bin/env python3
"""
TWP Gold Mind — Masterclass Attendance Baserow schema setup.

ONE-SHOT: Brandi runs this locally to create the two new tables and the
VIP attendance field. Idempotent — safe to re-run.

USAGE
─────
    python3 scripts/setup_masterclass_baserow.py

Prompts for your Baserow email + password (used only locally to grab a
short-lived JWT; password is never stored). Output:
  - Creates table 'Masterclass_Schedule' in DB 424454 with 5 fields
  - Pre-populates 5 Daily rows (Day 1=2026-05-18 → Day 5=2026-05-22)
  - Creates table 'Masterclass_Attendance' in DB 424454 with 16 fields
  - Adds 'VIP Day 1 Attended' boolean to Attendee_Journey (946067)
  - Writes the new table IDs into Config table (rows 'masterclass_schedule_table_id'
    and 'masterclass_attendance_table_id') so the Flask app picks them up

DOES NOT
────────
  - Touch the existing Masterclass Sign Ups table (953881)
  - Modify existing Day 1-5 Attended fields on Attendee_Journey
  - Use any production tokens — only your interactive login
"""

import getpass
import json
import sys
import urllib.parse
import urllib.request

DB_ID = 424454
JOURNEY_TABLE_ID = 946067
CONFIG_TABLE_ID = 944654

# Pre-seed for the 5-day masterclass — Brandi confirmed 2026-05-18 → 2026-05-22.
DAILY_SCHEDULE = [
    {"day_number": 1, "meeting_date": "2026-05-18", "notes": "Mon — Day 1"},
    {"day_number": 2, "meeting_date": "2026-05-19", "notes": "Tue — Day 2"},
    {"day_number": 3, "meeting_date": "2026-05-20", "notes": "Wed — Day 3"},
    {"day_number": 4, "meeting_date": "2026-05-21", "notes": "Thu — Day 4"},
    {"day_number": 5, "meeting_date": "2026-05-22", "notes": "Fri — Day 5"},
]

BASE = "https://api.baserow.io"


def http(method, url, headers=None, body=None):
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers = {**(headers or {}), "Content-Type": "application/json"}
    req = urllib.request.Request(url, method=method, headers=headers or {}, data=data)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read()
            return r.status, (json.loads(body) if body else None)
    except urllib.error.HTTPError as e:
        body = e.read().decode()
        try:
            return e.code, json.loads(body)
        except json.JSONDecodeError:
            return e.code, body


def get_jwt():
    email = input("Baserow email: ").strip()
    password = getpass.getpass("Baserow password: ")
    status, body = http("POST", f"{BASE}/api/user/token-auth/", body={"email": email, "password": password})
    if status != 200:
        print(f"Login failed ({status}): {body}", file=sys.stderr)
        sys.exit(1)
    # Baserow returns 'access_token' (JWT) and 'refresh_token'.
    return body["access_token"]


def jwt_headers(jwt):
    return {"Authorization": f"JWT {jwt}"}


# ─────────── Schema helpers ───────────

def list_tables(jwt, db_id):
    status, body = http("GET", f"{BASE}/api/database/tables/database/{db_id}/", headers=jwt_headers(jwt))
    if status != 200:
        raise RuntimeError(f"list_tables failed: {status} {body}")
    return body


def find_table(jwt, db_id, name):
    for t in list_tables(jwt, db_id):
        if t["name"] == name:
            return t
    return None


def create_table(jwt, db_id, name):
    status, body = http(
        "POST", f"{BASE}/api/database/tables/database/{db_id}/",
        headers=jwt_headers(jwt),
        body={"name": name, "data": [["Name"]], "first_row_header": True},
    )
    if status not in (200, 201):
        raise RuntimeError(f"create_table {name}: {status} {body}")
    print(f"  ✓ Created table '{name}' (id={body['id']})")
    return body


def list_fields(jwt, table_id):
    status, body = http("GET", f"{BASE}/api/database/fields/table/{table_id}/", headers=jwt_headers(jwt))
    if status != 200:
        raise RuntimeError(f"list_fields: {status} {body}")
    return body


def find_field(jwt, table_id, name):
    for f in list_fields(jwt, table_id):
        if f["name"] == name:
            return f
    return None


def create_field(jwt, table_id, name, type_, **extra):
    payload = {"name": name, "type": type_, **extra}
    status, body = http(
        "POST", f"{BASE}/api/database/fields/table/{table_id}/",
        headers=jwt_headers(jwt), body=payload,
    )
    if status not in (200, 201):
        raise RuntimeError(f"create_field {name}: {status} {body}")
    print(f"  ✓ Field '{name}' ({type_}) → field_{body['id']}")
    return body


def update_field(jwt, field_id, **patch):
    status, body = http(
        "PATCH", f"{BASE}/api/database/fields/{field_id}/",
        headers=jwt_headers(jwt), body=patch,
    )
    if status != 200:
        raise RuntimeError(f"update_field {field_id}: {status} {body}")
    return body


def ensure_field(jwt, table_id, name, type_, **extra):
    f = find_field(jwt, table_id, name)
    if f:
        print(f"  • Field '{name}' already exists (id={f['id']})")
        return f
    return create_field(jwt, table_id, name, type_, **extra)


def ensure_primary_text_field(jwt, table_id, name):
    """Baserow creates a default 'Name' text primary field on new tables.
    Rename it to our chosen primary name."""
    fields = list_fields(jwt, table_id)
    primary = next((f for f in fields if f.get("primary")), None)
    if not primary:
        raise RuntimeError("No primary field found on new table?")
    if primary["name"] == name:
        return primary
    return update_field(jwt, primary["id"], name=name)


# ─────────── Row helpers (use JWT-based create rows endpoint) ───────────

def list_rows(jwt, table_id):
    out = []
    page = 1
    while True:
        url = f"{BASE}/api/database/rows/table/{table_id}/?user_field_names=true&size=200&page={page}"
        status, body = http("GET", url, headers=jwt_headers(jwt))
        if status != 200:
            raise RuntimeError(f"list_rows: {status} {body}")
        out.extend(body.get("results", []))
        if not body.get("next"):
            break
        page += 1
    return out


def create_row(jwt, table_id, payload):
    url = f"{BASE}/api/database/rows/table/{table_id}/?user_field_names=true"
    status, body = http("POST", url, headers=jwt_headers(jwt), body=payload)
    if status not in (200, 201):
        raise RuntimeError(f"create_row in {table_id}: {status} {body}")
    return body


def update_row(jwt, table_id, row_id, payload):
    url = f"{BASE}/api/database/rows/table/{table_id}/{row_id}/?user_field_names=true"
    status, body = http("PATCH", url, headers=jwt_headers(jwt), body=payload)
    if status != 200:
        raise RuntimeError(f"update_row {row_id}: {status} {body}")
    return body


# ─────────── Main ───────────


def main():
    print("TWP Gold Mind — Masterclass attendance schema setup")
    print(f"DB: {DB_ID}  ·  Journey: {JOURNEY_TABLE_ID}  ·  Config: {CONFIG_TABLE_ID}\n")
    jwt = get_jwt()
    print()

    # ── 1. Masterclass_Schedule ─────────────────────────────────────────
    print("Masterclass_Schedule:")
    sched = find_table(jwt, DB_ID, "Masterclass_Schedule")
    if not sched:
        sched = create_table(jwt, DB_ID, "Masterclass_Schedule")
    else:
        print(f"  • Already exists (id={sched['id']})")
    schedule_table_id = sched["id"]

    ensure_primary_text_field(jwt, schedule_table_id, "Schedule Key")
    ensure_field(jwt, schedule_table_id, "Day Type", "single_select", select_options=[
        {"value": "Daily", "color": "blue"},
        {"value": "VIP", "color": "orange"},
    ])
    ensure_field(jwt, schedule_table_id, "Day Number", "number", number_decimal_places=0, number_negative=False)
    ensure_field(jwt, schedule_table_id, "Meeting Date", "date", date_include_time=False)
    ensure_field(jwt, schedule_table_id, "Notes", "text")

    # Seed 5 Daily rows
    existing = {r.get("Schedule Key"): r for r in list_rows(jwt, schedule_table_id)}
    print("  Seeding Daily Day 1-5:")
    for d in DAILY_SCHEDULE:
        key = f"Daily_{d['day_number']}"
        payload = {
            "Schedule Key": key,
            "Day Type": "Daily",
            "Day Number": d["day_number"],
            "Meeting Date": d["meeting_date"],
            "Notes": d["notes"],
        }
        if key in existing:
            update_row(jwt, schedule_table_id, existing[key]["id"], payload)
            print(f"    • Updated {key} ({d['meeting_date']})")
        else:
            create_row(jwt, schedule_table_id, payload)
            print(f"    ✓ Created {key} ({d['meeting_date']})")

    # ── 2. Masterclass_Attendance ───────────────────────────────────────
    print("\nMasterclass_Attendance:")
    att = find_table(jwt, DB_ID, "Masterclass_Attendance")
    if not att:
        att = create_table(jwt, DB_ID, "Masterclass_Attendance")
    else:
        print(f"  • Already exists (id={att['id']})")
    attendance_table_id = att["id"]

    ensure_primary_text_field(jwt, attendance_table_id, "Attendance Key")
    ensure_field(jwt, attendance_table_id, "Email", "email")
    ensure_field(jwt, attendance_table_id, "Name (Zoom Raw)", "text")
    ensure_field(jwt, attendance_table_id, "Meeting Date", "date", date_include_time=False)
    ensure_field(jwt, attendance_table_id, "Day Type", "single_select", select_options=[
        {"value": "Daily", "color": "blue"},
        {"value": "VIP", "color": "orange"},
    ])
    ensure_field(jwt, attendance_table_id, "Day Number", "number", number_decimal_places=0)
    ensure_field(jwt, attendance_table_id, "Meeting ID", "text")
    ensure_field(jwt, attendance_table_id, "Duration Minutes", "number", number_decimal_places=2)
    ensure_field(jwt, attendance_table_id, "Join Time", "date", date_include_time=True)
    ensure_field(jwt, attendance_table_id, "Leave Time", "date", date_include_time=True)
    ensure_field(jwt, attendance_table_id, "Join Count", "number", number_decimal_places=0)
    ensure_field(jwt, attendance_table_id, "Is Team Member", "boolean")
    ensure_field(jwt, attendance_table_id, "Matched to Journey", "boolean")
    ensure_field(jwt, attendance_table_id, "Attendee_Journey", "link_row", link_row_table_id=JOURNEY_TABLE_ID)
    ensure_field(jwt, attendance_table_id, "Source File", "text")
    ensure_field(jwt, attendance_table_id, "Ingested At", "date", date_include_time=True)

    # ── 3. Attendee_Journey: VIP Day 1 Attended ─────────────────────────
    print("\nAttendee_Journey:")
    ensure_field(jwt, JOURNEY_TABLE_ID, "VIP Day 1 Attended", "boolean")

    # ── 4. Sync_Log: ensure 'Zoom' option on Source single_select ───────
    # Best-effort, non-fatal if it fails.
    print("\nSync_Log: adding 'Zoom' option to Source field …")
    try:
        sync_log = next((t for t in list_tables(jwt, DB_ID) if t["name"] == "Sync_Log"), None)
        if sync_log:
            source_field = find_field(jwt, sync_log["id"], "Source")
            if source_field and source_field.get("type") == "single_select":
                opts = source_field.get("select_options") or []
                if not any((o.get("value") == "Zoom") for o in opts):
                    new_opts = opts + [{"value": "Zoom", "color": "purple"}]
                    update_field(jwt, source_field["id"], select_options=new_opts)
                    print("  ✓ Added Zoom option")
                else:
                    print("  • Zoom option already present")
    except Exception as e:
        print(f"  (skipped: {e})")

    # ── 5. Write new table IDs into Config so Flask app picks them up ───
    print("\nConfig: registering new table IDs …")
    config_rows = list_rows(jwt, CONFIG_TABLE_ID)
    config_by_name = {r.get("Name"): r for r in config_rows}
    for name, value, notes in [
        ("masterclass_schedule_table_id", str(schedule_table_id),
            "Baserow table ID for Masterclass_Schedule (Day Type, Day Number, Meeting Date)"),
        ("masterclass_attendance_table_id", str(attendance_table_id),
            "Baserow table ID for Masterclass_Attendance (raw Zoom attendance audit trail)"),
    ]:
        existing = config_by_name.get(name)
        payload = {"Name": name, "Value": value, "Notes": notes}
        if existing:
            update_row(jwt, CONFIG_TABLE_ID, existing["id"], payload)
            print(f"  • Updated config '{name}' = {value}")
        else:
            create_row(jwt, CONFIG_TABLE_ID, payload)
            print(f"  ✓ Created config '{name}' = {value}")

    print("\n✓ Schema setup complete.")
    print(f"\nNew table IDs:")
    print(f"  Masterclass_Schedule   = {schedule_table_id}")
    print(f"  Masterclass_Attendance = {attendance_table_id}")
    print("\nReplit will auto-pick these up via the Config table on next dashboard refresh.")
    print("VIP date: add a row to Masterclass_Schedule with Day Type=VIP, Day Number=1, Meeting Date=<date>.")


if __name__ == "__main__":
    main()
