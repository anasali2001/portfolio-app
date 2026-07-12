"""Next Capital 'Memo of Confirmation' PDF parser.

Direct port of the proven rule-based parser from main_gemini.py v5.5
(zero LLM calls), including the hyphen-joined clearing-type fix for
single-lot pages. Returns (trades, warnings) instead of printing.
"""
import datetime
import os
import re

# ── PSX ticker whitelist (bundled as plain text; regex fallback if missing) ──
_TICKER_FILE = os.path.join(os.path.dirname(__file__), "psx_tickers.txt")
try:
    with open(_TICKER_FILE, encoding="utf-8") as fh:
        PSX_TICKERS = {ln.strip().upper() for ln in fh if ln.strip()}
except OSError:
    PSX_TICKERS = set()


def _is_psx_ticker(raw: str) -> bool:
    t = raw.upper().strip()
    if not PSX_TICKERS:
        return bool(re.match(r"^[A-Z]{2,8}$", t))
    return t in PSX_TICKERS


def clean_number(v) -> float:
    if v is None:
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v.replace(",", "").replace("$", "").strip())
        except ValueError:
            return 0.0
    return 0.0


_FEE_RE    = re.compile(r"0\.00\s+0\.00\s+([\d,]+\.\d+)\s+([\d,]+\.\d+)")
_QTY_RE    = re.compile(r"(?m)^\s*([\d,]+)\s*$")
_RATE4_RE  = re.compile(r"(?m)^\s*(\d+\.\d{4})\s*$")
_NET2_RE   = re.compile(r"(?m)^\s*([\d,]+\.\d{2})\s*$")
_TICKER_RE = re.compile(r"(?m)^\s*([A-Z]{2,8})\s*$")

_INLINE_RE = re.compile(
    r"([\d,]+)\s+"                   # qty
    r"([A-Z]{2,8})\s+"               # ticker
    r"T\+\d[^\d\n]*?"                # clearing type
    r"(?=\d{2}/\d{2}/\d{4})"
    r"\d{2}/\d{2}/\d{4}\s+"          # settlement date
    r"([\d,]+\.\d+)\s+"              # gross rate/share
    r"[\d,]+\.\d+\s+"                # brokerage/share (skip)
    r"[\d,]+\.\d+\s+"                # net rate/share (skip)
    r"([\d,]+\.\d+)"                 # net amount
)

# Single-line rows where the ticker is absent (printed after the signature
# block). Clearing type may be hyphen-joined ("T+1-NCSS-") — lenient match.
_SINGLE_LINE_RE = re.compile(
    r"([\d,]+)\s+"
    r"T\+\d[^\d\n]*?"
    r"(?=\d{2}/\d{2}/\d{4})"
    r"\d{2}/\d{2}/\d{4}\s+"
    r"([\d,]+\.\d+)\s+"
    r"[\d,]+\.\d+\s+"
    r"[\d,]+\.\d+\s+"
    r"([\d,]+\.\d+)"
)


def parse_next_capital(text: str):
    """Parse one PDF page. Returns (trades: list[dict], warnings: list[str])."""
    warnings: list[str] = []

    has_buy  = "PURCHASED" in text
    has_sell = "SOLD" in text
    if not has_buy and not has_sell:
        return [], warnings

    date_m = re.search(r"(\d{2}-[A-Z]{3}-\d{4})", text)
    if not date_m:
        return [], ["trade date not found on a PURCHASED/SOLD page"]
    try:
        trade_date = datetime.datetime.strptime(date_m.group(1), "%d-%b-%Y").strftime("%Y-%m-%d")
    except ValueError:
        return [], [f"invalid trade date '{date_m.group(1)}'"]

    fee_matches = list(_FEE_RE.finditer(text))
    total_fees = 0.0
    if fee_matches:
        total_fees = round(clean_number(fee_matches[-1].group(1)) +
                           clean_number(fee_matches[-1].group(2)), 2)

    after_sig = (text.rsplit("ACCOUNT HOLDER SIGNATURE", 1)[-1]
                 if "ACCOUNT HOLDER SIGNATURE" in text else text)
    global_tickers = [m.group(1) for m in _TICKER_RE.finditer(after_sig)
                      if _is_psx_ticker(m.group(1))]
    if not global_tickers:
        global_tickers = [m.group(1) for m in _TICKER_RE.finditer(text)
                          if _is_psx_ticker(m.group(1))]

    def side_for(diff):
        if has_buy and not has_sell:
            return "Buy"
        if has_sell and not has_buy:
            return "Sell"
        return "Buy" if diff > 0.05 else "Sell"

    # ── Strategy 1: inline rows (qty + ticker on the same line) ──────────────
    inline = list(_INLINE_RE.finditer(text))
    if inline:
        trades = []
        per_fee = round(total_fees / max(len(inline), 1), 2)
        for m in inline:
            qty, ticker = clean_number(m.group(1)), m.group(2).upper()
            gross_rate, net_amount = clean_number(m.group(3)), clean_number(m.group(4))
            expected = qty * gross_rate
            if expected > 0 and abs(expected - net_amount) / expected > 0.20:
                continue
            trades.append({"date": trade_date, "ticker": ticker,
                           "side": side_for(round(net_amount - expected, 2)),
                           "qty": qty, "price": gross_rate, "fees": per_fee,
                           "parser": "rule-inline"})
        if trades:
            return trades, warnings

    # ── Strategy 2: split-column format ──────────────────────────────────────
    data_m = re.search(r"(?s)Client Code\s*:(.*?)CVT", text)
    if not data_m:
        return [], ["split-column data section not found"]
    section = data_m.group(1)

    n_lots = len(re.findall(r"T\+\d", section))
    if n_lots == 0:
        return [], ["no T+N clearing entries found"]

    qtys = [int(m.group(1).replace(",", "")) for m in _QTY_RE.finditer(section)
            if 0 < int(m.group(1).replace(",", "")) < 50_000]
    gross_rates = [float(m.group(1)) for m in _RATE4_RE.finditer(section)
                   if float(m.group(1)) > 1.0][:n_lots]
    raw_nets = [float(m.group(1).replace(",", "")) for m in _NET2_RE.finditer(section)
                if float(m.group(1).replace(",", "")) > 100.0]

    # single-line fallback (single-lot pages)
    if not qtys or not gross_rates:
        singles = list(_SINGLE_LINE_RE.finditer(section))
        if singles:
            trades = []
            per_fee = round(total_fees / max(len(singles), 1), 2)
            pool = list(global_tickers)
            for i, m in enumerate(singles):
                qty        = clean_number(m.group(1))
                gross_rate = clean_number(m.group(2))
                net_amount = clean_number(m.group(3))
                ticker = pool[i].upper() if i < len(pool) else "UNKNOWN"
                if ticker == "UNKNOWN":
                    warnings.append(f"single-line lot with no ticker match on {trade_date}")
                trades.append({"date": trade_date, "ticker": ticker,
                               "side": side_for(round(net_amount - qty * gross_rate, 2)),
                               "qty": qty, "price": gross_rate, "fees": per_fee,
                               "parser": "rule-single-line"})
            if trades:
                return trades, warnings

    # subtotal filter
    valid_nets, avail = [], raw_nets.copy()
    for j in range(n_lots):
        q = float(qtys[j]) if j < len(qtys) else 0
        p = gross_rates[j] if j < len(gross_rates) else 0
        gross = q * p
        cands = [n for n in avail if abs(n - gross) / max(gross, 1) < 0.05] if gross > 0 else []
        if cands:
            valid_nets.append(cands[0])
            avail.remove(cands[0])
        else:
            valid_nets.append(gross)

    n = min(len(global_tickers), n_lots)
    if n == 0:
        return [], ["no PSX tickers matched on page"]

    per_fee = round(total_fees / max(n, 1), 2)
    trades = []
    for j in range(n):
        ticker = global_tickers[j].upper()
        if j < len(qtys):
            qty = float(qtys[j])
        else:
            total_re = re.compile(r"(?m)^\s*([\d,]{1,6})\s+([\d,]{1,9}\.\d{2})\s*$")
            totals = [(clean_number(a), clean_number(b)) for a, b in total_re.findall(text)
                      if clean_number(b) > clean_number(a) > 0]
            total_qty = totals[-1][0] if totals else 0
            qty = round(total_qty / n, 4) if total_qty > 0 else 0
            if qty == 0:
                warnings.append(f"could not resolve qty for {ticker} on {trade_date}")
        price = gross_rates[j] if j < len(gross_rates) else 0.0
        if price == 0.0:
            warnings.append(f"could not resolve price for {ticker} on {trade_date}")
        net   = valid_nets[j] if j < len(valid_nets) else (qty * price)
        trades.append({"date": trade_date, "ticker": ticker,
                       "side": side_for(round(net - round(qty * price, 2), 2)),
                       "qty": qty, "price": price, "fees": per_fee,
                       "parser": "rule-split-math"})
    return trades, warnings


# =============================================================================
# BANK TRANSFER-ALERT PARSER (cash deposits to the broker)
# =============================================================================

_UBL_AMOUNT_RE = re.compile(
    r"[Yy]ou paid\s+(?:PKR|Rs)\.?\s*([\d,]+\.\d{2})\s+to\s+(.+?)\s+via\s+\S+")
_UBL_DATE_RE = re.compile(r"Date:\s*(\d{2}-[A-Za-z]{3}-\d{4})")
_UBL_TXNID_RE = re.compile(r"Transaction ID:\s*(\S+)")


def parse_bank_transfer(text: str, broker_hint: str):
    """Parse a bank transfer-alert email body for a deposit into the broker
    account. Returns a dict {date, amount, recipient, bank_txn_id} or None if
    this email isn't a transfer to the configured broker (e.g. a different
    payee, or an alert format this doesn't recognize — never guesses)."""
    amt_m = _UBL_AMOUNT_RE.search(text)
    if not amt_m:
        return None

    amount = clean_number(amt_m.group(1))
    recipient = amt_m.group(2).strip()
    if broker_hint and broker_hint.upper() not in recipient.upper():
        return None  # a real transfer, but not to the broker — ignore

    date_m = _UBL_DATE_RE.search(text)
    if not date_m:
        return None
    try:
        date = datetime.datetime.strptime(date_m.group(1), "%d-%b-%Y").strftime("%Y-%m-%d")
    except ValueError:
        return None

    txn_m = _UBL_TXNID_RE.search(text)
    bank_txn_id = txn_m.group(1) if txn_m else f"{date}-{amount}"  # best-effort dedupe fallback

    return {"date": date, "amount": amount, "recipient": recipient, "bank_txn_id": bank_txn_id}


_WITHDRAWAL_AMOUNT_RE = re.compile(r"Withdrawal Amount:\s*PKR\.?\s*([\d,]+(?:\.\d+)?)")
_WITHDRAWAL_ACCEPTED_RE = re.compile(r"Withdrawal Request Accepted", re.IGNORECASE)


def parse_withdrawal_requested(text: str):
    """Parse the FIRST-stage broker email ('IBFT Withdrawal Request
    Received') — has the amount, but is only a request. Finqalab's review
    can still reject it, so this alone must never reduce cash_balance; the
    caller only applies it once a matching parse_withdrawal_accepted email
    is seen for the same user. No date/txn-id in the body — the caller
    fills those in from the email's own headers."""
    m = _WITHDRAWAL_AMOUNT_RE.search(text)
    if not m:
        return None
    amount = clean_number(m.group(1))
    if amount <= 0:
        return None
    return {"amount": amount}


def is_withdrawal_accepted(text: str) -> bool:
    """SECOND-stage broker email ('Withdrawal Request Accepted') — confirms
    an earlier request actually went through. Carries no amount at all, so
    the caller must correlate it (oldest still-pending request, FIFO) to
    know how much cash actually left."""
    return bool(_WITHDRAWAL_ACCEPTED_RE.search(text))
