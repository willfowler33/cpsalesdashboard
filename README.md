# TCP Sales Dashboard

`salesdashboard.theconcreteprotector.com`, which shows how leads are worked by reps, where they sit in DEAL 1 / DEAL 2, and what Meta spend each lead source costs.

Runs on skald-box next to the Marketing HUD (`/opt/ads-visibility`).

## How it works

| Piece | What it does |
|---|---|
| `app.py` | Flask app on `127.0.0.1:8092`. `/api/data?preset=30` or `?start=YYYY-MM-DD&end=YYYY-MM-DD` returns the aggregated JSON. Serves `index.html` at `/`. |
| `warm.py` | Rebuilds the preset ranges (yesterday, 7, 14, 30, this month, last month, 90) into `cache/`. Run by the timer every 15 minutes. Prunes cache files older than 3 days. |
| `index.html` | The whole front end. Reps first, then DEAL 1 / DEAL 2 stages, then marketing cost, then a collapsed watch list. |
| `deploy/` | systemd units: the app service plus the 15-minute warm timer. |

**Data sources**
- **Meta spend** comes from the Marketing HUD SQLite archive (`/opt/ads-visibility/ads_visibility.db`, table `metrics`, account `meta:act_144305066`). It updates once a day.
- **HubSpot** data comes from the CRM search API using a private app token (read scopes: `crm.objects.contacts.read`, `crm.objects.deals.read`, `crm.objects.owners.read`).
  - DEAL 1 (`865558597`): deals created in the range.
  - Signups: DEAL 2 (`869553580`) deals counted by the day they **first entered DEAL 2**, not their create date. Reps move DEAL 1 deals into DEAL 2, and those deals keep their original create date.
  - Days are cut off on America/New_York time, matching the HubSpot portal.

## Install / update on skald-box

```bash
sudo mkdir -p /opt/salesdashboard/cache
sudo cp app.py warm.py index.html /opt/salesdashboard/
sudo chown -R huddesktop:huddesktop /opt/salesdashboard
sudo cp deploy/*.service deploy/*.timer /etc/systemd/system/
sudo cp -n salesdashboard.env.example /etc/salesdashboard.env && sudo chmod 600 /etc/salesdashboard.env   # then add the token
sudo systemctl daemon-reload
sudo systemctl enable --now salesdashboard salesdashboard-warm.timer
sudo systemctl restart salesdashboard
```

Uses the Marketing HUD's Python venv (`/opt/ads-visibility/venv`), which already has Flask and requests.

**Tunnel:** the ingress rule in `/etc/cloudflared/config.yml` routes `salesdashboard.theconcreteprotector.com` to `http://localhost:8092`.

**Access:** Cloudflare Access limits sign-in to @theconcreteprotector.com emails.

## Checks

```bash
systemctl list-timers salesdashboard-warm.timer
journalctl -u salesdashboard-warm -n 5        # "warmed 7/7 ranges"
curl -s localhost:8092/healthz
```
