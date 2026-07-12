"""Sync engine: Gmail IMAP → PDF parse → DB, plus live prices and the
portfolio / realized-P&L computation used by the API."""
import datetime
import email as email_lib
import imaplib
import io
import threading
import time
from email.header import decode_header
from email.utils import parsedate_to_datetime

import requests
from pypdf import PdfReader
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .config import PRICE_CACHE_TTL
from .crypto import decrypt
from .db import CashEvent, RawEvent, SessionLocal, Snapshot, Transaction, User
from .parser import (is_withdrawal_accepted, parse_bank_transfer,
                     parse_next_capital, parse_withdrawal_requested)

# ── live prices (PSX official data portal), small in-process cache ──────────
_price_cache: dict[str, tuple[float, float]] = {}
_price_lock = threading.Lock()


def get_live_price(ticker: str):
    """Latest tick from dps.psx.com.pk. Returns None on failure (caller keeps
    last known value instead of zeroing the portfolio)."""
    t = ticker.strip().upper()
    now = time.time()
    with _price_lock:
        hit = _price_cache.get(t)
        if hit and now - hit[1] < PRICE_CACHE_TTL:
            return hit[0]
    for attempt in range(3):
        try:
            r = requests.get(f"https://dps.psx.com.pk/timeseries/int/{t}", timeout=10)
            if r.status_code == 200:
                d = r.json()
                rows = d.get("data") or []
                if d.get("status") == 1 and rows:
                    price = float(rows[0][1])  # newest first: [ts, price, vol]
                    with _price_lock:
                        _price_cache[t] = (price, now)
                    return price
            break
        except requests.exceptions.ConnectionError:
            if attempt < 2:
                time.sleep(1.0 * (attempt + 1))
                continue
        except Exception:
            break
    with _price_lock:
        hit = _price_cache.get(t)
    return hit[0] if hit else None


# ── IMAP connectivity check (used at signup/settings save) ──────────────────
def test_imap_login(gmail_user: str, app_password: str):
    """Returns (ok, message)."""
    try:
        m = imaplib.IMAP4_SSL("imap.gmail.com", timeout=15)
        m.login(gmail_user, app_password)
        m.select("inbox")
        m.close()
        m.logout()
        return True, "Gmail connection OK"
    except Exception as e:
        return False, f"Gmail login failed: {e}"


def _extract_body_text(msg) -> str:
    """Best-effort plain text of an email: prefer text/plain, fall back to a
    crude HTML-tag strip of text/html (bank alerts are often HTML-only)."""
    plain, html = "", ""
    for part in msg.walk():
        if part.get_content_maintype() == "multipart" or part.get_filename():
            continue
        if part.get_content_type() == "text/plain" and not plain:
            plain = (part.get_payload(decode=True) or b"").decode("utf-8", "ignore")
        elif part.get_content_type() == "text/html" and not html:
            html = (part.get_payload(decode=True) or b"").decode("utf-8", "ignore")
    if plain.strip():
        return plain
    import re
    text = re.sub(r"<[^>]+>", " ", html)
    return re.sub(r"&nbsp;", " ", text)


# ── sync one user's mailbox into the DB ──────────────────────────────────────
def sync_user(db: Session, user: User) -> str:
    """Fetch unread mail matching either the trade-confirmation or the
    cash-deposit subject filter, parse, commit trades/cash events, adjust
    cash balance. Emails are marked read ONLY after something is actually
    stored from them (a parse failure leaves the email unread for the next
    run). Every email's extracted text is archived to RawEvent regardless of
    outcome, so a later parser fix can be replayed without needing the
    original email to still exist. Returns a log line."""
    app_pass = decrypt(user.gmail_app_pass_enc)
    if not user.gmail_user or not app_pass:
        return "no Gmail credentials configured"

    try:
        mail = imaplib.IMAP4_SSL("imap.gmail.com", timeout=30)
        mail.login(user.gmail_user, app_pass)
        mail.select("inbox")
    except Exception as e:
        return f"Gmail login failed: {e}"

    log: list[str] = []
    new_rows = 0
    cash_delta = 0.0
    try:
        _, msgs = mail.search(
            None, f'(UNSEEN OR SUBJECT "{user.subject_filter}" '
                 f'OR SUBJECT "{user.cash_subject_filter}" SUBJECT "{user.withdrawal_subject_filter}")')
        email_ids = msgs[0].split()
        if not email_ids:
            log.append("no new mail")

        for eid in email_ids:
            _, raw = mail.fetch(eid, "(BODY.PEEK[])")
            trades, warnings, parsed_any_pdf = [], [], False
            subj, msg, pdf_texts = "", None, []
            for part_data in raw:
                if not isinstance(part_data, tuple):
                    continue
                msg = email_lib.message_from_bytes(part_data[1])
                s, enc = decode_header(msg.get("Subject", ""))[0]
                subj = s.decode(enc or "utf-8") if isinstance(s, bytes) else s

                for part in msg.walk():
                    if part.get_content_maintype() == "multipart":
                        continue
                    if part.get("Content-Disposition") is None:
                        continue
                    fname = part.get_filename() or ""
                    if not fname.lower().endswith(".pdf"):
                        continue
                    try:
                        reader = PdfReader(io.BytesIO(part.get_payload(decode=True)))
                        pages = [p.extract_text() or "" for p in reader.pages]
                        parsed_any_pdf = True
                    except Exception as e:
                        warnings.append(f"unreadable PDF '{fname}': {e}")
                        continue
                    for page in pages:
                        pdf_texts.append(page)
                        t, w = parse_next_capital(page)
                        trades.extend(t)
                        warnings.extend(w)

            log.extend(warnings)
            today = datetime.date.today().isoformat()

            for page_text in pdf_texts:
                db.add(RawEvent(user_id=user.id, kind="trade_pdf", subject=subj[:250],
                                date=today, raw_text=page_text, parsed_ok=bool(trades)))
            if pdf_texts:
                db.commit()

            if trades:
                added_here = 0
                for t in trades:
                    gross = round(t["qty"] * t["price"], 2)
                    net = round(-(gross + t["fees"]) if t["side"].lower() == "buy"
                                else (gross - t["fees"]), 2)
                    row = Transaction(user_id=user.id, date=t["date"], ticker=t["ticker"],
                                      side=t["side"], qty=t["qty"], price=t["price"],
                                      fees=t["fees"], gross=gross, net=net,
                                      parser=t["parser"], subject=subj[:250])
                    db.add(row)
                    try:
                        db.commit()
                        added_here += 1
                        cash_delta += net
                    except IntegrityError:
                        db.rollback()  # duplicate — same semantics as original tracker
                new_rows += added_here
                mail.store(eid, "+FLAGS", "\\Seen")
                log.append(f"'{subj[:40]}': {added_here}/{len(trades)} trade(s) stored")
            elif parsed_any_pdf:
                # PDF read fine but nothing extracted — leave unread, flag it
                log.append(f"'{subj[:40]}': parsed 0 trades — left unread for review")
            elif msg is not None:
                # no PDF at all — try it as a cash deposit or withdrawal email.
                # Some formats (Finqalab withdrawals) have no date/txn-id in
                # the body, so compute envelope fallbacks once, up front.
                try:
                    email_date = parsedate_to_datetime(msg.get("Date", "")).strftime("%Y-%m-%d")
                except (TypeError, ValueError):
                    email_date = today
                msg_id = (msg.get("Message-ID") or "").strip("<>") or f"{subj}-{email_date}"

                body = _extract_body_text(msg)
                deposit = parse_bank_transfer(body, user.broker_recipient_hint)
                withdrawal_req = None if deposit else parse_withdrawal_requested(body)
                accepted = (is_withdrawal_accepted(body)
                           if not (deposit or withdrawal_req) else False)
                recognized = bool(deposit or withdrawal_req or accepted)

                db.add(RawEvent(user_id=user.id, kind="cash_email", subject=subj[:250],
                                date=email_date, raw_text=body[:5000], parsed_ok=recognized))
                db.commit()

                if deposit:
                    ev = CashEvent(user_id=user.id, date=deposit["date"], kind="deposit",
                                   amount=deposit["amount"], recipient=deposit["recipient"][:250],
                                   bank_txn_id=deposit["bank_txn_id"], subject=subj[:250])
                    db.add(ev)
                    try:
                        db.commit()
                        cash_delta += ev.amount
                        mail.store(eid, "+FLAGS", "\\Seen")
                        log.append(f"'{subj[:40]}': deposit +{ev.amount:,.2f} detected")
                    except IntegrityError:
                        db.rollback()  # duplicate bank_txn_id — already recorded
                        mail.store(eid, "+FLAGS", "\\Seen")

                elif withdrawal_req:
                    # stage 1 only — a request, possibly rejected by Finqalab's
                    # review. Recorded as "pending", cash is NOT touched yet;
                    # only a later "Accepted" email (below) confirms it.
                    ev = CashEvent(user_id=user.id, date=email_date, kind="withdrawal_pending",
                                   amount=withdrawal_req["amount"], recipient="",
                                   bank_txn_id=msg_id, subject=subj[:250])
                    db.add(ev)
                    try:
                        db.commit()
                        mail.store(eid, "+FLAGS", "\\Seen")
                        log.append(f"'{subj[:40]}': withdrawal REQUESTED {withdrawal_req['amount']:,.2f} "
                                  f"(pending confirmation)")
                    except IntegrityError:
                        db.rollback()
                        mail.store(eid, "+FLAGS", "\\Seen")

                elif accepted:
                    # stage 2 — confirms a request went through, but carries
                    # no amount of its own. Correlate FIFO to the oldest
                    # still-pending request for this user (across all past
                    # syncs, not just this batch) and apply cash now.
                    pending = db.execute(
                        select(CashEvent)
                        .where(CashEvent.user_id == user.id, CashEvent.kind == "withdrawal_pending")
                        .order_by(CashEvent.date, CashEvent.id)
                    ).scalars().first()
                    if pending:
                        pending.kind = "withdrawal"
                        db.commit()
                        cash_delta -= pending.amount
                        log.append(f"'{subj[:40]}': withdrawal CONFIRMED -{pending.amount:,.2f} "
                                  f"(matched to {pending.date} request)")
                    else:
                        log.append(f"'{subj[:40]}': withdrawal accepted but no matching "
                                  f"pending request found — skipped")
                    mail.store(eid, "+FLAGS", "\\Seen")

                else:
                    mail.store(eid, "+FLAGS", "\\Seen")  # not a recognized format
    finally:
        try:
            mail.close()
            mail.logout()
        except Exception:
            pass

    if cash_delta:
        user.cash_balance = round((user.cash_balance or 0.0) + cash_delta, 2)
        log.append(f"cash {cash_delta:+,.2f} → {user.cash_balance:,.2f}")
    if new_rows:
        log.insert(0, f"{new_rows} new transaction(s)")

    take_snapshot(db, user)

    user.last_sync_at = datetime.datetime.utcnow()
    user.last_sync_status = "; ".join(log) if log else "ok"
    db.commit()
    return user.last_sync_status


# ── portfolio math (chronological replay, avg cost, realized per sell) ──────
def compute_portfolio(db: Session, user: User, with_prices: bool = True) -> dict:
    txs = db.execute(
        select(Transaction).where(Transaction.user_id == user.id)
    ).scalars().all()
    txs.sort(key=lambda r: (r.date, r.id))

    holdings: dict[str, dict] = {}
    realized_rows, warnings = [], []
    total_realized = 0.0

    for r in txs:
        tkr, side = r.ticker.upper(), r.side.lower()
        if not tkr or r.qty == 0:
            continue
        holdings.setdefault(tkr, {"qty": 0.0, "cost": 0.0})
        h = holdings[tkr]
        if side == "buy":
            h["qty"] += r.qty
            h["cost"] += r.qty * r.price + r.fees
        elif side == "sell":
            if h["qty"] > 0:
                avg = h["cost"] / h["qty"]
                sold = min(r.qty, h["qty"])
                if r.qty > h["qty"] + 0.01:
                    warnings.append(f"{tkr}: sell {r.qty} exceeds held {h['qty']:.2f}")
                realized = round(sold * (r.price - avg) - r.fees, 2)
                basis = round(sold * avg, 2)
                total_realized += realized
                realized_rows.append({
                    "date": r.date, "ticker": tkr, "qty": sold,
                    "avg": round(avg, 4), "sell": r.price, "fees": r.fees,
                    "pl": realized,
                    "ret": f"{round(realized / basis * 100, 2)}%" if basis > 0 else "—",
                })
                h["qty"] = max(0.0, h["qty"] - sold)
                h["cost"] = max(0.0, h["cost"] - avg * sold)
            else:
                warnings.append(f"{tkr}: sell with nothing held (missing buys?)")

    # fetch prices for all open tickers in parallel — a slow or blocked price
    # source must not stall the dashboard by the sum of per-ticker timeouts
    open_tickers = [t for t, h in holdings.items() if h["qty"] > 0.01]
    prices: dict[str, float | None] = {}
    if with_prices and open_tickers:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(8, len(open_tickers))) as ex:
            for tkr, price in zip(open_tickers, ex.map(get_live_price, open_tickers)):
                prices[tkr] = price

    positions = []
    tot_inv = tot_mkt = 0.0
    for tkr in open_tickers:
        h = holdings[tkr]
        avg = h["cost"] / h["qty"]
        live = prices.get(tkr) if with_prices else None
        stale = live is None
        live = live if live is not None else 0.0
        inv, mkt = round(avg * h["qty"], 2), round(live * h["qty"], 2)
        tot_inv += inv
        tot_mkt += mkt
        positions.append({"ticker": tkr, "qty": round(h["qty"], 4),
                          "avg": round(avg, 4), "live": live, "stale": stale,
                          "invested": inv, "market": mkt,
                          "upnl": round(mkt - inv, 2),
                          "upnl_pct": round((mkt - inv) / inv * 100, 2) if inv > 0 else 0.0})
    positions.sort(key=lambda p: -p["market"])

    cash_events = db.execute(
        select(CashEvent).where(CashEvent.user_id == user.id).order_by(CashEvent.date)
    ).scalars().all()

    unrealized = round(tot_mkt - tot_inv, 2)
    return {
        "positions": positions,
        "invested": round(tot_inv, 2),
        "market": round(tot_mkt, 2),
        "unrealized": unrealized,
        "realized": round(total_realized, 2),
        "total_pl": round(total_realized + unrealized, 2),
        "realized_rows": realized_rows,
        "transactions": [{"date": r.date, "ticker": r.ticker, "side": r.side,
                          "qty": r.qty, "price": r.price, "fees": r.fees,
                          "net": r.net} for r in txs],
        "cash": round(user.cash_balance or 0.0, 2),
        "net_liq": round(tot_mkt + (user.cash_balance or 0.0), 2),
        "warnings": warnings,
        "cash_events": [{"date": e.date, "kind": e.kind, "amount": e.amount,
                         "recipient": e.recipient, "bank_txn_id": e.bank_txn_id}
                        for e in cash_events],
    }


def take_snapshot(db: Session, user: User):
    """Upsert today's NAV row (equity valued at last known prices)."""
    today = datetime.date.today().isoformat()
    pf = compute_portfolio(db, user, with_prices=True)
    snap = db.execute(select(Snapshot).where(Snapshot.user_id == user.id,
                                             Snapshot.date == today)).scalar_one_or_none()
    if snap is None:
        snap = Snapshot(user_id=user.id, date=today)
        db.add(snap)
    snap.equity, snap.cash, snap.net_liq = pf["market"], pf["cash"], pf["net_liq"]
    db.commit()


def sync_all_users():
    """Scheduler entry point: sync every auto-sync user in its own session."""
    db = SessionLocal()
    try:
        users = db.execute(select(User).where(User.auto_sync == True)).scalars().all()  # noqa: E712
        for u in users:
            try:
                sync_user(db, u)
            except Exception as e:
                db.rollback()
                u.last_sync_status = f"sync error: {e}"
                db.commit()
    finally:
        db.close()
