"""Password hashing (bcrypt) + signed-cookie sessions (itsdangerous)."""
from typing import Optional

import bcrypt
from fastapi import Cookie, Depends, HTTPException
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy.orm import Session

from .config import SECRET_KEY, SESSION_MAX_AGE
from .db import User, db_session

_signer = URLSafeTimedSerializer(SECRET_KEY, salt="session")

COOKIE_NAME = "session"


def hash_password(plain: str) -> str:
    return bcrypt.hashpw(plain.encode()[:72], bcrypt.gensalt()).decode()


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(plain.encode()[:72], hashed.encode())
    except ValueError:
        return False


def make_session_token(user_id: int) -> str:
    return _signer.dumps(user_id)


def read_session_token(token: str) -> Optional[int]:
    try:
        return _signer.loads(token, max_age=SESSION_MAX_AGE)
    except (BadSignature, SignatureExpired):
        return None


def current_user_or_none(session: Optional[str] = Cookie(default=None, alias=COOKIE_NAME),
                         db: Session = Depends(db_session)) -> Optional[User]:
    if not session:
        return None
    uid = read_session_token(session)
    if uid is None:
        return None
    return db.get(User, uid)


def current_user(user: Optional[User] = Depends(current_user_or_none)) -> User:
    if user is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return user
