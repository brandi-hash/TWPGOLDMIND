# TWP Gold Mind Launch Dashboard (Replit)

Flask app deployed at https://goldmindtwp.replit.app/

## Data flow
- n8n workflow Gold Mind - Meta Ads Daily Sync pulls Meta Ads insights into Baserow every 4 hrs
- This Flask app reads from Baserow (DB 424454 - TWP Goldmind) and renders the dashboard

## Env
- BASEROW_TOKEN (Replit Secret) - Baserow database token

## Filtering
- Ads dashboard shows only Gold Mind campaigns
- goldmind_ad_filter in Config table controls the filter (default: "gold mind")
- Filters Daily_Ad_Stats rows by Campaign Name containing that string
- CPA/ROAS use Meta-tracked Purchases + Revenue from those rows (not total customer counts)
