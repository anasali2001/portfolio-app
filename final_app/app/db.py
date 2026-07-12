"""SQLAlchemy models + session. Works against Supabase/Neon Postgres
(DATABASE_URL) or local SQLite with zero code changes."""
import datetime

from sqlalchemy import (Boolean, Column, DateTime, Float, ForeignKey, Integer,
                        String, Text, UniqueConstraint, create_engine)
from sqlalchemy.orm import declarative_base, sessionmaker

from .config import DATABASE_URL

connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
engine = create_engine(DATABASE_URL, pool_pre_ping=True, connect_args=connect_args)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
Base = declarative_base()


def utcnow():
    return datetime.datetime.utcnow()


class User(Base):
    __tablename__ = "users"
    id            = Column(Integer, primary_key=True)
    email         = Column(String(255), unique=True, nullable=False, index=True)
    password_hash = Column(String(255), nullable=False)
    created_at    = Column(DateTime, default=utcnow)

    # broker mailbox credentials (app password encrypted with Fernet)
    gmail_user         = Column(String(255), default="")
    gmail_app_pass_enc = Column(Text, default="")
    subject_filter     = Column(String(255), default="Daily Confirmations")

    # bank transfer-alert emails used to auto-track cash deposits to the broker
    cash_subject_filter  = Column(String(255), default="UBL netbanking")
    broker_recipient_hint = Column(String(255), default="NEXT CAPITAL")
    # broker's own withdrawal-confirmation emails (money leaving the broker)
    withdrawal_subject_filter = Column(String(255), default="Finqalab")

    cash_balance     = Column(Float, default=0.0)
    auto_sync        = Column(Boolean, default=True)
    last_sync_at     = Column(DateTime, nullable=True)
    last_sync_status = Column(Text, default="never synced")

    # bearer token for the Gmail Apps-Script relay (hosts that block IMAP)
    ingest_token     = Column(String(64), default="", index=True)


class Transaction(Base):
    __tablename__ = "transactions"
    id      = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    date    = Column(String(10), nullable=False)   # YYYY-MM-DD
    ticker  = Column(String(12), nullable=False)
    side    = Column(String(4), nullable=False)    # Buy / Sell
    qty     = Column(Float, nullable=False)
    price   = Column(Float, nullable=False)
    fees    = Column(Float, default=0.0)
    gross   = Column(Float, default=0.0)
    net     = Column(Float, default=0.0)           # signed cash impact
    parser  = Column(String(32), default="")
    subject = Column(String(255), default="")
    created_at = Column(DateTime, default=utcnow)

    __table_args__ = (
        # same dedupe semantics as the original tracker
        UniqueConstraint("user_id", "date", "ticker", "side", "qty", "price",
                         name="uq_trade"),
    )


class CashEvent(Base):
    """One row per detected cash movement email (deposit to or withdrawal
    from the broker). Auditable log — every automatic cash_balance
    adjustment is a row here, never a silent number change. `amount` is
    always a positive magnitude; `kind` carries the sign."""
    __tablename__ = "cash_events"
    id            = Column(Integer, primary_key=True)
    user_id       = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    date          = Column(String(10), nullable=False)
    kind          = Column(String(12), default="deposit")   # "deposit" | "withdrawal"
    amount        = Column(Float, nullable=False)
    recipient     = Column(String(255), default="")
    bank_txn_id   = Column(String(64), default="")   # bank/broker reference, or Message-ID fallback
    subject       = Column(String(255), default="")
    created_at    = Column(DateTime, default=utcnow)
    __table_args__ = (UniqueConstraint("user_id", "bank_txn_id", name="uq_cash_txn"),)


class RawEvent(Base):
    """Permanent archive of every ingested email's extracted text (PDF text
    or plain body). Source of truth survives even if the email is later
    deleted from Gmail — a parser fix can be replayed against this without
    needing the mailbox to still hold the original message."""
    __tablename__ = "raw_events"
    id         = Column(Integer, primary_key=True)
    user_id    = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    kind       = Column(String(20), default="")   # "trade_pdf" / "cash_email"
    subject    = Column(String(255), default="")
    date       = Column(String(10), default="")
    raw_text   = Column(Text, default="")
    parsed_ok  = Column(Boolean, default=False)
    created_at = Column(DateTime, default=utcnow)


class Snapshot(Base):
    """One row per user per day: net-asset-value history for the wealth curve."""
    __tablename__ = "snapshots"
    id      = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    date    = Column(String(10), nullable=False)
    equity  = Column(Float, default=0.0)
    cash    = Column(Float, default=0.0)
    net_liq = Column(Float, default=0.0)
    __table_args__ = (UniqueConstraint("user_id", "date", name="uq_snap"),)


def init_db():
    Base.metadata.create_all(engine)
    # create_all never ALTERs existing tables — add columns introduced after
    # the first release to already-provisioned databases.
    from sqlalchemy import text
    migrations = [
        "ALTER TABLE users ADD COLUMN ingest_token VARCHAR(64) DEFAULT ''",
        "ALTER TABLE users ADD COLUMN cash_subject_filter VARCHAR(255) DEFAULT 'UBL netbanking'",
        "ALTER TABLE users ADD COLUMN broker_recipient_hint VARCHAR(255) DEFAULT 'NEXT CAPITAL'",
        "ALTER TABLE users ADD COLUMN withdrawal_subject_filter VARCHAR(255) DEFAULT 'Finqalab'",
        "ALTER TABLE cash_events ADD COLUMN kind VARCHAR(12) DEFAULT 'deposit'",
    ]
    with engine.connect() as conn:
        for stmt in migrations:
            try:
                conn.execute(text(stmt))
                conn.commit()
            except Exception:
                conn.rollback()  # column already exists


def db_session():
    """FastAPI dependency."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
