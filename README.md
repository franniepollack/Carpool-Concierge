# CarpoolSync — Deployment & Setup Guide

CarpoolSync is a parental carpool coordinator with multi-driver households, per-member permissions (`set_availability` vs. `view_only`, `can_message`), SMS/Email reminder preferences, a `0–3` constraint solver, and back-calculated route ETAs.

## Project Files

* `carpoolsync.html` — Single-file frontend (rename to `index.html` when hosting)

* `carpoolsync_api.py` — FastAPI backend (PostgreSQL, Google Maps Routes API, Twilio SMS, Resend Email)

* `schema.sql` — PostgreSQL / Supabase database schema

* `seed.sql` — Sample U10 Eagles Soccer group, households, drivers, categories, and events

* `requirements.txt` — Python dependencies

* `Dockerfile` — Container build for Fly.io, Railway, Cloud Run, or Docker hosts

* `render.yaml` — Render Blueprint for one-click backend deployment

## 1. Set Up PostgreSQL (Supabase or Neon)

1. Create a new project in **Supabase** or **Neon**.

2. Open the SQL Editor and run `schema.sql`.

3. Run `seed.sql` to populate the sample group (`11111111-1111-1111-1111-111111111111`) and members.

4. Copy your Postgres connection string (`DATABASE_URL`).

## 2. Deploy the Backend API

### Option A: Render (using `render.yaml`)

1. Push all files to a GitHub repository.

2. In the Render Dashboard, click **New +** → **Blueprint** and select your repository.

3. Render reads `render.yaml` and prompts you for your environment variables:

   * `DATABASE_URL` (required)

   * `SUPABASE_JWT_SECRET` (optional; leave blank to use `x-member-id` dev header)

   * `GOOGLE_MAPS_API_KEY` (optional; falls back to 6-min stop heuristic if unset)

   * `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM_NUMBER` (optional for SMS)

   * `RESEND_API_KEY`, `RESEND_FROM_EMAIL` (optional for Email)

4. Click **Apply** and copy your live API URL (e.g. `https://carpoolsync-api.onrender.com`).

### Option B: Docker (Local, Fly.io, or Cloud Run)

```
docker build -t carpoolsync-api .
docker run -p 8000:8000 \
  -e DATABASE_URL="postgresql://user:pass@host:5432/postgres" \
  -e GOOGLE_MAPS_API_KEY="your_key" \
  carpoolsync-api

```

## 3. Run Locally (Without Docker)

```
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

export DATABASE_URL="postgresql://postgres:postgres@localhost:5432/carpoolsync"
uvicorn carpoolsync_api:app --reload --port 8000

```

Serve `carpoolsync.html` locally in another terminal:

```
python3 -m http.server 3000

```

## 4. Host the Frontend & Connect

1. Copy `carpoolsync.html` to `index.html` and deploy to **Vercel** or **Netlify**:

   ```
   npx vercel --prod
   
   ```

2. Open the hosted page, click **Demo Mode** in the top bar, and enter:

   * **API Base URL**: `https://your-api-url.onrender.com`

   * **Group UUID**: `11111111-1111-1111-1111-111111111111`

   * **Dev Member UUID (`x-member-id`)**: `33333333-3333-3333-3333-333333333301` (Sarah Chen — `set_availability` & `can_message`)

3. Click **Connect & Sync** to load live data from Postgres.