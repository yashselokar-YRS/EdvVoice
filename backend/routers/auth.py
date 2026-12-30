"""Registration, sign in, and the password reset flow.

Students register themselves. Admin accounts are created by create_admin.py,
since staff access should not be self-service.
"""

import secrets
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from config import settings
from database import get_db
from deps import get_current_user
from models import Admin, PasswordResetToken, Student
from schemas import ForgotPasswordIn, LoginIn, RegisterIn, ResetPasswordIn, TokenOut, UserOut
from security import create_access_token, hash_password, verify_password
from services import email as email_service

router = APIRouter(prefix="/api/auth", tags=["auth"])

RESET_TTL = timedelta(minutes=30)


def _as_user(account) -> UserOut:
    return UserOut(id=account.id, name=account.name, email=account.email, role=account.role)


def _issue(account) -> TokenOut:
    return TokenOut(
        access_token=create_access_token(account.id, account.role),
        user=_as_user(account),
    )


def _find_account(db: Session, email: str):
    """Look in both tables — which one holds the row is the role."""
    student = db.scalar(select(Student).where(Student.email == email))
    if student:
        return student
    return db.scalar(select(Admin).where(Admin.email == email))


@router.post("/register", response_model=TokenOut, status_code=status.HTTP_201_CREATED)
def register(payload: RegisterIn, db: Session = Depends(get_db)):
    email = payload.email.lower()

    if _find_account(db, email):
        raise HTTPException(409, "An account with that email already exists. Sign in instead.")

    student = Student(
        student_name=payload.name.strip(),
        email=email,
        password_hash=hash_password(payload.password),
    )
    db.add(student)
    db.commit()
    db.refresh(student)
    return _issue(student)


@router.post("/login", response_model=TokenOut)
def login(payload: LoginIn, db: Session = Depends(get_db)):
    account = _find_account(db, payload.email.lower())

    # The same message either way, so this endpoint cannot be used to work out
    # which email addresses are registered.
    if account is None or not verify_password(payload.password, account.password_hash):
        raise HTTPException(401, "That email and password don't match.")

    return _issue(account)


@router.get("/me", response_model=UserOut)
def me(account=Depends(get_current_user)):
    return _as_user(account)


@router.post("/forgot-password")
async def forgot_password(payload: ForgotPasswordIn, db: Session = Depends(get_db)):
    """Email a reset link. Always answers the same way, account or not."""
    email = payload.email.lower()
    account = _find_account(db, email)
    generic = {"message": "If that account exists, a reset link is on its way."}

    if account is None:
        return generic

    token = secrets.token_urlsafe(32)
    db.add(
        PasswordResetToken(
            token=token,
            user_type=account.role,
            user_id=account.id,
            expires_at=datetime.now(timezone.utc) + RESET_TTL,
        )
    )
    db.commit()

    await email_service.send_password_reset(
        account.email, f"{settings.app_url}/reset-password?token={token}"
    )
    return generic


def _valid_token(db: Session, token: str) -> PasswordResetToken:
    row = db.scalar(select(PasswordResetToken).where(PasswordResetToken.token == token))
    expired = (
        row is None
        or row.used_at is not None
        or row.expires_at.replace(tzinfo=timezone.utc) < datetime.now(timezone.utc)
    )
    if expired:
        raise HTTPException(400, "This reset link has expired or was already used.")
    return row


@router.get("/reset-password/verify")
def verify_reset_token(token: str, db: Session = Depends(get_db)):
    _valid_token(db, token)
    return {"valid": True}


@router.post("/reset-password")
def reset_password(payload: ResetPasswordIn, db: Session = Depends(get_db)):
    row = _valid_token(db, payload.token)

    table = Admin if row.user_type == "admin" else Student
    account = db.get(table, row.user_id)
    if account is None:
        raise HTTPException(400, "This reset link is no longer valid.")

    account.password_hash = hash_password(payload.password)
    row.used_at = datetime.now(timezone.utc)
    db.commit()

    return {"message": "Password updated."}
