"""PSX Wealth Terminal — multi-user, always-on portfolio tracker.
FastAPI app: auth pages, JSON API, and the in-process sync scheduler."""
import os
import socket
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session

from .auth import (COOKIE_NAME, current_user, current_user_or_none,
                   hash_password, make_session_token, verify_password)
from .crypto import decrypt, encrypt
from .db import Snapshot, User, db_session, init_db
from .scheduler import start_scheduler
from .tracker import compute_portfolio, sync_user, test_imap_login


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    start_scheduler()
    yield


app = FastAPI(title="PSX Wealth Terminal", lifespan=lifespan)
templates = Jinja2Templates(directory=os.path.join(os.path.dirname(__file__), "templates"))
_executor = ThreadPoolExecutor(max_workers=4)

# self-hosted assets (Chart.js) — no CDN dependency at runtime
from fastapi.staticfiles import StaticFiles  # noqa: E402
app.mount("/static", StaticFiles(directory=os.path.join(os.path.dirname(__file__), "static")),
          name="static")


@app.middleware("http")
async def no_cache_html(request: Request, call_next):
    """Pages must never be served stale from browser cache — a cached old
    dashboard.html after a deploy looks like a frozen app."""
    resp = await call_next(request)
    if resp.headers.get("content-type", "").startswith("text/html"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/netcheck")
def netcheck():
    """Diagnose outbound connectivity of the host — some free platforms
    null-route email ports (IMAP 993), which breaks Gmail sync."""
    results = {}
    for host, port in [("imap.gmail.com", 993), ("google.com", 443),
                       ("dps.psx.com.pk", 443), ("smtp.gmail.com", 587)]:
        try:
            with socket.create_connection((host, port), timeout=6):
                results[f"{host}:{port}"] = "ok"
        except Exception as e:
            results[f"{host}:{port}"] = f"FAIL: {e}"
    return results


# ── pages ─────────────────────────────────────────────────────────────────────
@app.get("/", response_class=HTMLResponse)
def home(request: Request, user: User | None = Depends(current_user_or_none)):
    if user is None:
        return RedirectResponse("/login", status_code=302)
    return templates.TemplateResponse(request, "dashboard.html",
                                      {"email": user.email})


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return templates.TemplateResponse(request, "login.html", {"error": ""})


@app.post("/login", response_class=HTMLResponse)
def login(request: Request, email: str = Form(...), password: str = Form(...),
          db: Session = Depends(db_session)):
    u = db.execute(select(User).where(User.email == email.strip().lower())).scalar_one_or_none()
    if not u or not verify_password(password, u.password_hash):
        return templates.TemplateResponse(request, "login.html",
                                          {"error": "Invalid email or password."},
                                          status_code=401)
    resp = RedirectResponse("/", status_code=302)
    resp.set_cookie(COOKIE_NAME, make_session_token(u.id), httponly=True,
                    samesite="lax", max_age=30 * 24 * 3600)
    return resp


@app.get("/signup", response_class=HTMLResponse)
def signup_page(request: Request):
    return templates.TemplateResponse(request, "signup.html", {"error": ""})


@app.post("/signup", response_class=HTMLResponse)
def signup(request: Request,
           email: str = Form(...), password: str = Form(...),
           gmail_user: str = Form(""), gmail_app_password: str = Form(""),
           cash_balance: str = Form("0"),
           db: Session = Depends(db_session)):
    email = email.strip().lower()

    def err(msg, code=400):
        # re-render with the user's input preserved (passwords excluded)
        return templates.TemplateResponse(request, "signup.html",
                                          {"error": msg, "email": email,
                                           "gmail_user": gmail_user,
                                           "cash_balance": cash_balance},
                                          status_code=code)

    if len(password) < 8:
        return err("Password must be at least 8 characters.")
    if db.execute(select(User).where(User.email == email)).scalar_one_or_none():
        return err("An account with this email already exists.")

    gmail_user = gmail_user.strip()
    gmail_app_password = gmail_app_password.replace(" ", "").strip()
    if gmail_user and gmail_app_password:
        ok, msg = test_imap_login(gmail_user, gmail_app_password)
        if not ok:
            return err(msg + " — check the address and app password.")

    try:
        cash = float(str(cash_balance).replace(",", "") or 0)
    except ValueError:
        cash = 0.0

    u = User(email=email, password_hash=hash_password(password),
             gmail_user=gmail_user,
             gmail_app_pass_enc=encrypt(gmail_app_password),
             cash_balance=cash)
    db.add(u)
    db.commit()

    resp = RedirectResponse("/", status_code=302)
    resp.set_cookie(COOKIE_NAME, make_session_token(u.id), httponly=True,
                    samesite="lax", max_age=30 * 24 * 3600)
    return resp


@app.get("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=302)
    resp.delete_cookie(COOKIE_NAME)
    return resp


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, user: User = Depends(current_user)):
    return templates.TemplateResponse(request, "settings.html", {
        "email": user.email, "gmail_user": user.gmail_user or "",
        "has_pass": bool(decrypt(user.gmail_app_pass_enc)),
        "subject_filter": user.subject_filter,
        "cash_subject_filter": user.cash_subject_filter,
        "broker_recipient_hint": user.broker_recipient_hint,
        "withdrawal_subject_filter": user.withdrawal_subject_filter,
        "cash_balance": user.cash_balance or 0.0,
        "auto_sync": user.auto_sync, "msg": "", "error": "",
    })


@app.post("/settings", response_class=HTMLResponse)
def settings_save(request: Request,
                  gmail_user: str = Form(""), gmail_app_password: str = Form(""),
                  subject_filter: str = Form("Daily Confirmations"),
                  cash_subject_filter: str = Form("UBL netbanking"),
                  broker_recipient_hint: str = Form("NEXT CAPITAL"),
                  withdrawal_subject_filter: str = Form("Finqalab"),
                  cash_balance: str = Form("0"), auto_sync: str = Form(""),
                  user: User = Depends(current_user),
                  db: Session = Depends(db_session)):
    ctx = {"email": user.email, "msg": "", "error": ""}
    gmail_user = gmail_user.strip()
    new_pass = gmail_app_password.replace(" ", "").strip()

    if new_pass:  # blank = keep existing
        ok, msg = test_imap_login(gmail_user, new_pass)
        if not ok:
            ctx.update({"gmail_user": gmail_user, "has_pass": bool(decrypt(user.gmail_app_pass_enc)),
                        "subject_filter": subject_filter,
                        "cash_subject_filter": cash_subject_filter,
                        "broker_recipient_hint": broker_recipient_hint,
                        "withdrawal_subject_filter": withdrawal_subject_filter,
                        "cash_balance": cash_balance,
                        "auto_sync": bool(auto_sync), "error": msg})
            return templates.TemplateResponse(request, "settings.html", ctx, status_code=400)
        user.gmail_app_pass_enc = encrypt(new_pass)

    user.gmail_user = gmail_user
    user.subject_filter = subject_filter.strip() or "Daily Confirmations"
    user.cash_subject_filter = cash_subject_filter.strip() or "UBL netbanking"
    user.broker_recipient_hint = broker_recipient_hint.strip() or "NEXT CAPITAL"
    user.withdrawal_subject_filter = withdrawal_subject_filter.strip() or "Finqalab"
    try:
        user.cash_balance = float(str(cash_balance).replace(",", "") or 0)
    except ValueError:
        pass
    user.auto_sync = bool(auto_sync)
    db.commit()

    ctx.update({"gmail_user": user.gmail_user, "has_pass": bool(decrypt(user.gmail_app_pass_enc)),
                "subject_filter": user.subject_filter,
                "cash_subject_filter": user.cash_subject_filter,
                "broker_recipient_hint": user.broker_recipient_hint,
                "withdrawal_subject_filter": user.withdrawal_subject_filter,
                "cash_balance": user.cash_balance,
                "auto_sync": user.auto_sync, "msg": "Saved."})
    return templates.TemplateResponse(request, "settings.html", ctx)


# ── JSON API ──────────────────────────────────────────────────────────────────
@app.get("/api/portfolio")
def api_portfolio(user: User = Depends(current_user), db: Session = Depends(db_session)):
    pf = compute_portfolio(db, user)
    snaps = db.execute(select(Snapshot).where(Snapshot.user_id == user.id)
                       .order_by(Snapshot.date)).scalars().all()
    pf["snapshots"] = [{"date": s.date, "net_liq": s.net_liq,
                        "equity": s.equity, "cash": s.cash} for s in snaps]
    pf["last_sync_at"] = user.last_sync_at.isoformat() + "Z" if user.last_sync_at else None
    pf["last_sync_status"] = user.last_sync_status
    pf["has_creds"] = bool(user.gmail_user and decrypt(user.gmail_app_pass_enc))
    return JSONResponse(pf)


@app.post("/api/sync")
def api_sync(user: User = Depends(current_user), db: Session = Depends(db_session)):
    # run in a worker thread so slow IMAP doesn't stall the event loop
    fut = _executor.submit(sync_user, db, user)
    status = fut.result(timeout=180)
    return {"status": status}
