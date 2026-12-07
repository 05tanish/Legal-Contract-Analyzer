import logging
from typing import Optional
import httpx
from fastapi import APIRouter, HTTPException, Depends, status, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, and_

from app.core.config import settings
from app.db.session import get_db
from app.db.models import User, Contract
from app.schemas.auth import UserRegisterRequest, UserLoginRequest, GoogleAuthRequest, AuthResponse, UserResponse
from app.core.security import (
    hash_password,
    verify_password,
    create_access_token,
    get_current_user_required,
    get_client_guest_session_id
)

logger = logging.getLogger("auth")
router = APIRouter()

async def claim_guest_contracts(user_id: str, guest_session_id: Optional[str], db: AsyncSession) -> int:
    """
    Converts any temporary contracts uploaded in this guest session
    into permanent authenticated contracts owned by the newly signed-in user.
    Removes temporary expiration and prevents background cleanup.
    """
    if not guest_session_id:
        return 0

    res = await db.execute(
        select(Contract).where(
            and_(
                Contract.guest_session_id == guest_session_id,
                Contract.is_guest == True
            )
        )
    )
    guest_contracts = res.scalars().all()
    count = 0
    for c in guest_contracts:
        c.is_guest = False
        c.user_id = user_id
        c.expires_at = None
        c.cleanup_status = "NONE"
        count += 1

    if count > 0:
        await db.commit()
        logger.info(f"Automatically converted {count} temporary guest contracts to permanent ownership for user {user_id}")
    return count

@router.post("/register", response_model=AuthResponse)
async def register(
    payload: UserRegisterRequest,
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    email = payload.email.lower().strip()
    
    # Check if user already exists
    res = await db.execute(select(User).where(User.email == email))
    if res.scalars().first():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="An account with this email address already exists. Please sign in instead."
        )

    if len(payload.password) < 6:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Password must be at least 6 characters long."
        )

    hashed_pw = hash_password(payload.password)
    user = User(
        email=email,
        hashed_password=hashed_pw,
        full_name=payload.full_name or email.split("@")[0].capitalize(),
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)

    # Automatically convert any temporary contracts from current guest session to permanent
    guest_session_id = get_client_guest_session_id(request)
    await claim_guest_contracts(user.id, guest_session_id, db)

    token = create_access_token({"sub": user.id, "email": user.email})
    return AuthResponse(
        access_token=token,
        token_type="bearer",
        user=UserResponse.model_validate(user)
    )

@router.post("/login", response_model=AuthResponse)
async def login(
    payload: UserLoginRequest,
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    email = payload.email.lower().strip()

    res = await db.execute(select(User).where(User.email == email))
    user = res.scalars().first()

    if not user or not user.hashed_password:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password. Please check your credentials and try again."
        )

    if not verify_password(payload.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password. Please check your credentials and try again."
        )

    # Automatically convert any temporary contracts from current guest session to permanent
    guest_session_id = get_client_guest_session_id(request)
    await claim_guest_contracts(user.id, guest_session_id, db)

    token = create_access_token({"sub": user.id, "email": user.email})
    return AuthResponse(
        access_token=token,
        token_type="bearer",
        user=UserResponse.model_validate(user)
    )

@router.get("/config")
async def get_auth_config():
    """Exposes public OAuth configuration (safe to expose Client ID to browser)."""
    client_id = (settings.GOOGLE_CLIENT_ID or "").strip()
    return {
        "google_client_id": client_id,
        "google_enabled": bool(client_id)
    }

@router.post("/google", response_model=AuthResponse)
async def google_auth(
    payload: GoogleAuthRequest,
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    email = None
    full_name = payload.full_name
    avatar_url = payload.avatar_url
    google_id = payload.google_id

    # 1. Verify Google OAuth2 Access Token (from Google Identity Services Token Client popup)
    if payload.access_token:
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                if settings.GOOGLE_CLIENT_ID:
                    token_info_res = await client.get(
                        "https://oauth2.googleapis.com/tokeninfo",
                        params={"access_token": payload.access_token}
                    )
                    if token_info_res.status_code != 200:
                        raise HTTPException(
                            status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="Invalid or expired Google access token."
                        )
                    token_info = token_info_res.json()
                    aud = token_info.get("aud") or token_info.get("azp")
                    if aud and aud != settings.GOOGLE_CLIENT_ID:
                        raise HTTPException(
                            status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="Google token audience mismatch."
                        )

                userinfo_res = await client.get(
                    "https://www.googleapis.com/oauth2/v3/userinfo",
                    headers={"Authorization": f"Bearer {payload.access_token}"}
                )
                if userinfo_res.status_code != 200:
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="Unable to fetch verified Google profile. Please try again."
                    )
                profile = userinfo_res.json()
                if profile.get("email_verified") is False:
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="Your Google email address is not verified."
                    )
                email = profile.get("email")
                full_name = profile.get("name") or full_name
                avatar_url = profile.get("picture") or avatar_url
                google_id = profile.get("sub") or google_id
        except HTTPException:
            raise
        except Exception as e:
            logger.warning(f"Google access token verification failed: {e}")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Google authentication verification failed. Please try again."
            )

    # 2. Verify Google ID Token JWT (from Google One Tap / Sign-In Button credential)
    elif payload.credential:
        verified = False
        try:
            from google.oauth2 import id_token
            from google.auth.transport import requests as google_requests
            audience = settings.GOOGLE_CLIENT_ID or None
            id_info = id_token.verify_oauth2_token(
                payload.credential,
                google_requests.Request(),
                audience=audience,
                clock_skew_in_seconds=10
            )
            email = id_info.get("email")
            full_name = id_info.get("name") or full_name
            avatar_url = id_info.get("picture") or avatar_url
            google_id = id_info.get("sub") or google_id
            verified = True
        except ImportError:
            # Fallback to Google's tokeninfo endpoint if google-auth is unavailable
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    res = await client.get(
                        "https://oauth2.googleapis.com/tokeninfo",
                        params={"id_token": payload.credential}
                    )
                    if res.status_code == 200:
                        id_info = res.json()
                        if settings.GOOGLE_CLIENT_ID and id_info.get("aud") != settings.GOOGLE_CLIENT_ID:
                            raise HTTPException(
                                status_code=status.HTTP_401_UNAUTHORIZED,
                                detail="Google token audience mismatch."
                            )
                        email = id_info.get("email")
                        full_name = id_info.get("name") or full_name
                        avatar_url = id_info.get("picture") or avatar_url
                        google_id = id_info.get("sub") or google_id
                        verified = True
            except HTTPException:
                raise
            except Exception as e:
                logger.warning(f"Google tokeninfo verification failed: {e}")
        except Exception as e:
            logger.warning(f"Google ID token verification failed: {e}")

        if not verified or not email:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unable to verify Google ID token. Please try signing in again."
            )

    if not email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Google authentication requires a verified Google token."
        )

    email = email.lower().strip()

    # Find existing user by Google ID or by email
    query = select(User).where((User.email == email) | (User.google_id == google_id if google_id else False))
    res = await db.execute(query)
    user = res.scalars().first()

    if user:
        if not user.google_id and google_id:
            user.google_id = google_id
        if avatar_url and not user.avatar_url:
            user.avatar_url = avatar_url
        if full_name and not user.full_name:
            user.full_name = full_name
        await db.commit()
        await db.refresh(user)
    else:
        user = User(
            email=email,
            full_name=full_name or email.split("@")[0].capitalize(),
            avatar_url=avatar_url,
            google_id=google_id,
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)

    # Automatically convert any temporary contracts from current guest session to permanent
    guest_session_id = get_client_guest_session_id(request)
    await claim_guest_contracts(user.id, guest_session_id, db)

    token = create_access_token({"sub": user.id, "email": user.email})
    return AuthResponse(
        access_token=token,
        token_type="bearer",
        user=UserResponse.model_validate(user)
    )

@router.post("/claim")
async def claim_guest_session(
    request: Request,
    current_user: User = Depends(get_current_user_required),
    db: AsyncSession = Depends(get_db)
):
    """Explicitly converts temporary contracts from current guest session to authenticated owner."""
    guest_session_id = get_client_guest_session_id(request)
    claimed_count = await claim_guest_contracts(current_user.id, guest_session_id, db)
    return {"claimed_count": claimed_count, "user_id": current_user.id}

@router.get("/me", response_model=UserResponse)
async def get_me(current_user: User = Depends(get_current_user_required)):
    return UserResponse.model_validate(current_user)
