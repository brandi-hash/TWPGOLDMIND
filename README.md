# TWP Gold Mind Launch Dashboard (Replit)

Flask app deployed at https://goldmindtwp.replit.app/

## Data flow
- n8n workflow `Gold Mind - Meta Ads Daily Sync` pulls Meta Ads insights into Baserow every 4 hrs.
- This Flask app reads from Baserow (DB 424454 — TWP Goldmind) and renders the dashboard.
- Zoom attendance is uploaded manually at `/admin/zoom-upload` (CSV → Masterclass_Attendance → Attendee_Journey).

## Env / Replit Secrets
- `BASEROW_TOKEN` — Baserow database token (row R/W in DB 424454)
- `UPLOAD_KEY` — shared secret for `/admin/zoom-upload` (set to any opaque string; required in `?key=` and form `key`)

## First-time setup for Masterclass Attendance

Run once on Brandi's Mac (needs Baserow login for schema ops; JWT is never stored or shared):

```bash
cd /path/to/TWPGOLDMIND
python3 scripts/setup_masterclass_baserow.py
```

Creates:
- `Masterclass_Schedule` table (5 fields, pre-populated with Day 1–5 = 2026-05-18 → 2026-05-22)
- `Masterclass_Attendance` table (16 fields, composite-key idempotent)
- `VIP Day 1 Attended` boolean on Attendee_Journey
- 'Zoom' option added to Sync_Log's Source single_select
- Writes new table IDs into Config so the Flask app auto-picks them up

For a VIP session, add a Masterclass_Schedule row in the Baserow UI: Day Type=VIP, Day Number=1, Meeting Date=<date>.
If VIP needs Day 2+, also add a `VIP Day 2 Attended` boolean to Attendee_Journey via the Baserow UI.

## Uploading a Zoom CSV

1. Export Zoom participants CSV (standard "Reports → Usage → Participants" export)
2. Go to `https://goldmindtwp.replit.app/admin/zoom-upload?key=<UPLOAD_KEY>`
3. Drop the CSV, pick Daily or VIP, click Process
4. Results page shows: matched count, leak list (attended but not in signups), no-shows, duration histogram, team filtered

The pipeline is idempotent — re-uploading the same CSV updates rows in place via composite key `<DayType>_<N>_<email>`.

## Filtering rules
- Ads dashboard shows only Gold Mind campaigns (`goldmind_ad_filter` in Config controls the substring match; default: "gold mind")
- CPA/ROAS use Meta-tracked Purchases + Revenue from those rows (not total customer counts)
- Attendance dedupes by email (Zoom names are messy); team members (TWP TEAM in name OR @stephaniewigner.com) are filtered out of show-up rates
- VIP attendance only flips the flag for attendees whose Ticket Type is "VIP Gold" — gatecrashers are reported but not flagged
