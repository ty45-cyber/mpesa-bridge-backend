# routers/auth.py
import logging
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, EmailStr, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from middleware.auth import (
    create_access_token,
    get_current_user,
    hash_password,
    verify_password,
)
from models.client import Client
from models.subscription import Subscription
from models.user import User, UserRole, UserStatus
from services.billing import BillingService

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/auth", tags=["Authentication"])


# --- Schemas ---

class RegisterRequest(BaseModel):
    full_name: str
    email: EmailStr
    password: str
    phone: str
    business_name: str
    business_email: EmailStr
    business_phone: str
    industry: str | None = None
    website: str | None = None

    @field_validator("password")
    @classmethod
    def password_strength(cls, v: str) -> str:
        if len(v) < 8:
            raise ValueError("Password must be at least 8 characters")
        if not any(c.isupper() for c in v):
            raise ValueError("Password must contain at least one uppercase letter")
        if not any(c.isdigit() for c in v):
            raise ValueError("Password must contain at least one digit")
        return v

    @field_validator("phone", "business_phone")
    @classmethod
    def phone_format(cls, v: str) -> str:
        cleaned = v.strip().replace(" ", "").replace("-", "")
        if not cleaned.startswith("+") and not cleaned.startswith("0") and not cleaned.startswith("254"):
            raise ValueError("Phone must be a valid Kenyan number")
        return cleaned


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user_id: str
    email: str
    full_name: str
    role: str


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str

    @field_validator("new_password")
    @classmethod
    def password_strength(cls, v: str) -> str:
        if len(v) < 8:
            raise ValueError("Password must be at least 8 characters")
        if not any(c.isupper() for c in v):
            raise ValueError("Password must contain at least one uppercase letter")
        if not any(c.isdigit() for c in v):
            raise ValueError("Password must contain at least one digit")
        return v


class ProfileResponse(BaseModel):
    user_id: str
    email: str
    full_name: str
    phone: str | None
    role: str
    status: str
    is_verified: bool
    created_at: datetime


# --- Routes ---

@router.post("/register", status_code=status.HTTP_201_CREATED)
async def register(
    payload: RegisterRequest,
    db: AsyncSession = Depends(get_db),
) -> dict:
    stmt = select(User).where(User.email == payload.email)
    result = await db.execute(stmt)
    existing = result.scalar_one_or_none()

    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists",
        )

    verification_token = str(uuid.uuid4())

    user = User(
        full_name=payload.full_name,
        email=payload.email,
        hashed_password=hash_password(payload.password),
        phone=payload.phone,
        role=UserRole.CLIENT,
        status=UserStatus.ACTIVE,
        is_verified=False,
        verification_token=verification_token,
    )
    db.add(user)
    await db.flush()

    api_secret = str(uuid.uuid4()).replace("-", "") + str(uuid.uuid4()).replace("-", "")

    client = Client(
        user_id=user.id,
        business_name=payload.business_name,
        business_email=payload.business_email,
        business_phone=payload.business_phone,
        industry=payload.industry,
        website=payload.website,
        api_secret=hash_password(api_secret),
    )
    db.add(client)
    await db.flush()

    billing = BillingService(db)
    await billing.create_trial_subscription(client)

    await db.commit()

    logger.info(
        f"New client registered | user_id={user.id} "
        f"business={payload.business_name} email={payload.email}"
    )

    return {
        "message": "Account created successfully. Your 14-day trial has started.",
        "user_id": user.id,
        "api_key": client.api_key,
        "api_secret": api_secret,
        "trial_ends_in_days": 14,
    }


@router.post("/login", response_model=TokenResponse)
async def login(
    payload: LoginRequest,
    db: AsyncSession = Depends(get_db),
) -> TokenResponse:
    stmt = select(User).where(User.email == payload.email)
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()

    if not user or not verify_password(payload.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
        )

    if user.status == UserStatus.SUSPENDED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account suspended. Contact support@mpesabridge.io",
        )

    user.last_login = datetime.utcnow()
    await db.commit()

    token = create_access_token({"sub": user.id, "role": user.role})

    logger.info(f"User logged in | user_id={user.id} email={user.email}")

    return TokenResponse(
        access_token=token,
        user_id=user.id,
        email=user.email,
        full_name=user.full_name,
        role=user.role,
    )


@router.get("/me", response_model=ProfileResponse)
async def get_profile(
    current_user: User = Depends(get_current_user),
) -> ProfileResponse:
    return ProfileResponse(
        user_id=current_user.id,
        email=current_user.email,
        full_name=current_user.full_name,
        phone=current_user.phone,
        role=current_user.role,
        status=current_user.status,
        is_verified=current_user.is_verified,
        created_at=current_user.created_at,
    )


@router.put("/change-password", status_code=status.HTTP_200_OK)
async def change_password(
    payload: ChangePasswordRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    if not verify_password(payload.current_password, current_user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current password is incorrect",
        )

    if payload.current_password == payload.new_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="New password must differ from current password",
        )

    current_user.hashed_password = hash_password(payload.new_password)
    await db.commit()

    logger.info(f"Password changed | user_id={current_user.id}")

    return {"message": "Password updated successfully"}


@router.post("/logout", status_code=status.HTTP_200_OK)
async def logout(
    current_user: User = Depends(get_current_user),
) -> dict:
    logger.info(f"User logged out | user_id={current_user.id}")
    return {"message": "Logged out successfully"}