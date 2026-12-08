from __future__ import annotations

import base64
import json
import logging

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, EmailStr, field_validator

from ...core.logging import get_auth_logger, mask_email
from ...db.schemas.auth_schema import UserRole
from ...services.auth_service import AuthService

logger = logging.getLogger(__name__)
auth_log = get_auth_logger()

router = APIRouter()
auth_service = AuthService()
bearer_scheme = HTTPBearer()
revoked_tokens: set[str] = set()


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str
    full_name: str
    role: str = "student"

    @field_validator("password")
    @classmethod
    def validate_password_strength(cls, value: str) -> str:
        AuthService.validate_password(value)
        return value


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class GoogleLoginRequest(BaseModel):
    id_token: str
    role: str = "student"


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str

    @field_validator("new_password")
    @classmethod
    def validate_password_strength(cls, value: str) -> str:
        AuthService.validate_password(value)
        return value


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str

    @field_validator("new_password")
    @classmethod
    def validate_password_strength(cls, value: str) -> str:
        AuthService.validate_password(value)
        return value


@router.post("/register", status_code=status.HTTP_201_CREATED)
async def register(payload: RegisterRequest) -> dict:
    auth_log.info(
        "Register attempt | email=%s role=%s", mask_email(payload.email), payload.role
    )
    try:
        user = await auth_service.register_user(
            email=payload.email,
            full_name=payload.full_name,
            password=payload.password,
            role=UserRole(payload.role),
        )
        token = auth_service.generate_token(
            user["id"],
            user["email"],
            user.get("role"),
        )
        auth_log.info(
            "Register success | user_id=%s email=%s role=%s",
            user["id"],
            mask_email(user["email"]),
            user.get("role"),
        )
        return {
            "message": "User registered successfully",
            "data": {
                "user_id": user["id"],
                "email": user["email"],
                "user": {
                    "id": user["id"],
                    "email": user["email"],
                    "full_name": user.get("full_name"),
                    "role": user.get("role"),
                },
                "access_token": token,
                "token_type": "bearer",
            },
        }
    except ValueError as e:
        auth_log.warning(
            "Register rejected | email=%s reason=%s", mask_email(payload.email), e
        )
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        auth_log.exception("Register crashed | email=%s", mask_email(payload.email))
        raise HTTPException(status_code=500, detail="Registration failed")


@router.post("/login", status_code=status.HTTP_200_OK)
async def login(payload: LoginRequest) -> dict:
    auth_log.info("Login attempt | email=%s", mask_email(payload.email))
    user = await auth_service.login_user(email=payload.email, password=payload.password)
    if not user:
        auth_log.warning("Login failed | email=%s", mask_email(payload.email))
        raise HTTPException(status_code=401, detail="Invalid email or password")
    auth_log.info(
        "Login success | user_id=%s role=%s", user["id"], user.get("role")
    )
    token = auth_service.generate_token(
        user["id"],
        user["email"],
        user.get("role"),
    )
    return {
        "message": "Login successful",
        "data": {
            "user": {
                "id": user["id"],
                "email": user["email"],
                "full_name": user.get("full_name"),
                "role": user.get("role"),
            },
            "access_token": token,
            "token_type": "bearer",
        },
    }


@router.post("/google-login", status_code=status.HTTP_200_OK)
async def google_login(payload: GoogleLoginRequest) -> dict:
    auth_log.info("Google login attempt | requested_role=%s", payload.role)
    try:
        user = await auth_service.login_with_google(
            google_token=payload.id_token,
            role=UserRole(payload.role),
        )
    except ValueError as exc:
        auth_log.warning("Google login rejected | reason=%s", exc)
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not user:
        auth_log.warning("Google login failed | invalid token")
        raise HTTPException(status_code=401, detail="Invalid Google token")
    auth_log.info("Google login success | user_id=%s role=%s", user["id"], user.get("role"))

    token = auth_service.generate_token(
        user["id"],
        user["email"],
        user.get("role"),
    )
    return {
        "message": "Google login successful",
        "data": {
            "user": {
                "id": user["id"],
                "email": user["email"],
                "full_name": user.get("full_name"),
                "role": user.get("role"),
            },
            "access_token": token,
            "token_type": "bearer",
        },
    }


@router.get("/me", status_code=status.HTTP_200_OK)
async def me(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
) -> dict:
    try:
        token = credentials.credentials
        if token in revoked_tokens:
            auth_log.warning("/me rejected | revoked token used")
            raise HTTPException(status_code=401, detail="Token has been revoked")

        try:
            payload_segment = token.split(".")[1]
            payload_segment += "=" * (-len(payload_segment) % 4)
            payload = json.loads(
                base64.urlsafe_b64decode(payload_segment).decode("utf-8")
            )
        except (IndexError, ValueError, json.JSONDecodeError):
            auth_log.warning("/me rejected | malformed token")
            raise HTTPException(status_code=401, detail="Invalid token")

        user_id = payload.get("user_id") or payload.get("sub")
        if not user_id:
            auth_log.warning("/me rejected | token has no user id")
            raise HTTPException(status_code=401, detail="Invalid token")

        user = await auth_service.get_user(user_id)
        if not user:
            auth_log.warning("/me | user not found | user_id=%s", user_id)
            raise HTTPException(status_code=404, detail="User not found")
        logger.debug("/me resolved user_id=%s", user_id)

        # Format user response, excluding password_hash
        user_data = {
            "id": user.get("id") or str(user.get("_id")),
            "email": user.get("email"),
            "full_name": user.get("full_name"),
            "role": user.get("role"),
        }

        return {
            "message": "Current user retrieved successfully",
            "data": {"user": user_data},
        }
    except HTTPException:
        raise
    except Exception:
        logger.exception("/me failed unexpectedly")
        raise HTTPException(
            status_code=500, detail="Failed to retrieve user information"
        )


@router.post("/logout", status_code=status.HTTP_200_OK)
async def logout(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
) -> dict:
    revoked_tokens.add(credentials.credentials)
    auth_log.info("Logout | token revoked (revoked_total=%d)", len(revoked_tokens))
    return {"message": "Logged out successfully"}


@router.post("/forgot-password", status_code=status.HTTP_200_OK)
async def forgot_password(payload: ForgotPasswordRequest) -> dict:
    # Intentionally return the same response for unknown emails to avoid user enumeration.
    auth_log.info("Password reset requested | email=%s", mask_email(payload.email))
    await auth_service.request_password_reset(payload.email)
    return {
        "message": "If an account exists, a password reset link has been sent",
    }


@router.post("/reset-password", status_code=status.HTTP_200_OK)
async def reset_password(payload: ResetPasswordRequest) -> dict:
    success = await auth_service.reset_password(payload.token, payload.new_password)
    if not success:
        auth_log.warning("Password reset failed | invalid or expired token")
        raise HTTPException(status_code=400, detail="Invalid or expired reset token")
    auth_log.info("Password reset completed")
    return {"message": "Password reset successful"}


@router.post("/change-password", status_code=status.HTTP_200_OK)
async def change_password(
    payload: ChangePasswordRequest,
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
) -> dict:
    try:
        payload_segment = credentials.credentials.split(".")[1]
        payload_segment += "=" * (-len(payload_segment) % 4)
        token_payload = json.loads(
            base64.urlsafe_b64decode(payload_segment).decode("utf-8")
        )
    except (IndexError, ValueError, json.JSONDecodeError):
        auth_log.warning("Change password rejected | malformed token")
        raise HTTPException(status_code=401, detail="Invalid token")

    user_id = token_payload.get("user_id") or token_payload.get("sub")
    if not user_id:
        auth_log.warning("Change password rejected | token has no user id")
        raise HTTPException(status_code=401, detail="Invalid token")

    auth_log.info("Change password attempt | user_id=%s", user_id)
    try:
        success = await auth_service.change_password(
            user_id=user_id,
            current_password=payload.current_password,
            new_password=payload.new_password,
        )
    except ValueError as exc:
        auth_log.warning("Change password rejected | user_id=%s reason=%s", user_id, exc)
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not success:
        auth_log.warning("Change password failed | user_id=%s (wrong current password)", user_id)
        raise HTTPException(status_code=400, detail="Current password is incorrect")

    auth_log.info("Change password success | user_id=%s (session token revoked)", user_id)
    revoked_tokens.add(credentials.credentials)
    return {
        "message": "Password changed successfully. Please login again.",
        "data": {"logged_out": True},
    }
