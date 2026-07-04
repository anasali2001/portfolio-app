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
    with engine.connect() as conn:
        try:
            conn.execute(text("ALTER TABLE users ADD COLUMN ingest_token VARCHAR(64) DEFAULT ''"))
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
