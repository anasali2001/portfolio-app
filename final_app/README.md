# PSX Wealth Terminal — Always-On Portfolio Tracker

A multi-user web app that turns your broker's **"Daily Confirmations" emails into a
live portfolio dashboard** — automatically, from anywhere in the world, on a 100% free stack.

- **Sign up → paste your Gmail app password → done.** No Google Sheets, no service
  accounts, no scripts to run. The app checks your mailbox every hour, parses the
  confirmation PDFs (rule-based, zero LLM calls), and keeps your ledger, cash,
  realized/unrealized P&L and daily net-liquidity history up to date.
- Web terminal UI: current portfolio + since-inception analytics, drill-down trade
  history per stock, live PSX prices from the official Data Portal.
- Credentials are encrypted at rest (Fernet); logins use bcrypt + signed cookies.

```
Browser ──> FastAPI (HF Space, free) ──> Supabase Postgres (free)
                 │  hourly APScheduler job
                 ├──> Gmail IMAP  (reads unread confirmation emails)
                 └──> dps.psx.com.pk  (live prices)
UptimeRobot (free) pings /health every 5 min so the Space never sleeps.
```

---

## Deploy for free (~15 minutes, no credit card)

### 1. Database — Supabase (free tier)
1. Create a project at **supabase.com** (free plan). Save the **database password**
   you choose here — you need it below (letters+digits only avoids URL-encoding pain).
2. Click **Connect** (top bar) → **Transaction pooler**, copy the URI and append
   `?sslmode=require`. That's your `DATABASE_URL`:
   `postgresql://postgres.PROJECTREF:YOUR_DB_PASSWORD@aws-1-xx.pooler.supabase.com:6543/postgres?sslmode=require`
   (Neon.tech works identically if you prefer it.)

   **Gotchas (cause of almost every `password authentication failed` at startup):**
   - The pooler username is `postgres.PROJECTREF` — keep the dot and the project
     ref. Plain `postgres` only works on the direct connection, which is
     IPv6-only on the free plan and unreachable from most hosts.
   - Replace the `[YOUR-PASSWORD]` placeholder **including the brackets** with
     your database password (not your Supabase account password). Forgot it?
     Project Settings → Database → Reset database password.
   - If the password contains `@ : / ? # %`, percent-encode it — or just reset
     to an alphanumeric one.

> **⚠ Host reality check (read first):** Hugging Face Spaces **blocks outbound
> IMAP (port 993)** — signup fails with `[Errno 101] Network is unreachable`
> even with a correct app password. Spaces still works great as a demo host,
> but for actual Gmail syncing deploy on **Render** (§2-B below), which allows
> IMAP. After deploying anywhere, open `/netcheck` on your app to see exactly
> which outbound ports the host permits.

### 2-B. App — Render (free tier, IMAP works) ← recommended
1. Push this `final_app/` folder to a GitHub repo.
2. At **render.com**: New + → **Web Service** → connect the repo →
   Language: **Docker** (Root Directory = `final_app` if it's a subfolder).
3. Instance type: **Free**. Add environment variables:
   `DATABASE_URL` (from step 1) and `SECRET_KEY`.
4. Deploy → your app is live at `https://YOURAPP.onrender.com`.
   Free instances sleep after 15 min idle — the UptimeRobot ping in step 3
   keeps it awake (and syncing) 24/7.

### 2. App — Hugging Face Spaces (free tier — demo only, IMAP blocked)
1. Create an account at **huggingface.co**, then **New Space** →
   SDK: **Docker** → Blank template → CPU basic (free).
2. Upload the contents of this folder (`Dockerfile`, `requirements.txt`, `app/`)
   to the Space repo (web upload or `git push`).
3. Space **Settings → Variables and secrets** → add **secrets**:
   - `DATABASE_URL` — from step 1
   - `SECRET_KEY` — generate locally:
     `python -c "import secrets; print(secrets.token_urlsafe(48))"`
4. The Space builds and starts. Your app is live at
   `https://YOURNAME-SPACENAME.hf.space` — reachable worldwide over HTTPS.

   **Always use that direct `*.hf.space` URL (bookmark it).** The
   huggingface.co/spaces page embeds the app in an iframe where browsers
   block login cookies — sign-in/sign-up will silently go nowhere there.
   Find the direct URL via the Space's ⋮ menu → "Embed this Space".

### 3. Keep-alive — UptimeRobot (free tier)
Free Spaces sleep after ~48h without traffic; the sync scheduler only runs while
the app is awake. Fix: **uptimerobot.com** → New Monitor → HTTP(s) →
URL `https://YOURNAME-SPACENAME.hf.space/health`, interval 5 minutes.
This both keeps the Space awake **and** alerts you if the app ever goes down.
(It also keeps the free Supabase project from pausing for inactivity.)

### 4. Sign up in the app
1. Open your Space URL → **Create an account**.
2. Enter the Gmail address that receives your broker's confirmations and a
   **Gmail app password**: Google Account → Security → 2-Step Verification →
   **App passwords** → create one for "Mail". (The app verifies it immediately.)
3. Optionally set your current uninvested cash as the seed.
4. Hit **⟳ Sync now**. Only **unread** confirmation emails are ingested — mark
   old ones unread first if you want history imported.

That's it. From now on it syncs hourly by itself.

---

## Run locally

```bash
cd final_app
python -m venv .venv && .venv\Scripts\activate     # or source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env                              # then edit SECRET_KEY
uvicorn app.main:app --reload
# open http://127.0.0.1:8000  (uses local SQLite tracker.db by default)
```

## How it works / design notes

| Concern | Approach |
|---|---|
| Email safety | Emails are fetched with `BODY.PEEK` and marked read **only after** their trades are stored. A PDF that fails to parse stays unread and is flagged in the sync log. |
| Dedupe | Unique constraint on (user, date, ticker, side, qty, price) — re-running a sync can't double-import. |
| Cash | Buys subtract (gross + fees), sells add (gross − fees). CGT debits, deposits, withdrawals and dividends are outside the emails — true-up the balance in Settings when it drifts. |
| P&L | Chronological replay, average-cost basis. Realized P&L per sell lot; unrealized from live prices; oversells are surfaced as warnings, never silently absorbed. |
| Prices | `dps.psx.com.pk/timeseries/int/<TICKER>` with retries + 5-min cache; on failure the last known price is kept and the position is marked *stale* instead of zeroing your net worth. |
| History | A daily net-liquidity snapshot per user powers the wealth curve. |
| Secrets | App passwords encrypted with Fernet keyed off `SECRET_KEY`; never logged, never rendered back. Use a dedicated Gmail if you want extra isolation. |

**Free-tier honesty:** if UptimeRobot is not set up and nobody visits for ~2 days,
the Space sleeps and hourly syncs pause until the next visit wakes it (emails stay
unread, so nothing is lost — the next sync catches up). With the ping, it's 24/7.

## Roadmap ideas
Dividend logging, FBR fiscal-year CGT reports, WhatsApp/email digests, the AI
advisor chat from the original dashboard, multi-broker parser plugins.
