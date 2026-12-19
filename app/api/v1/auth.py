"""Authentication endpoints."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Request, Response

from app.api.deps import CurrentUser, TokenPayload, Uow
from app.core.captcha import verify_captcha
from app.core.errors import AppError
from app.core.metrics import AUTH_REQUESTS
from app.core.rate_limit import (
    login_limiter,
    mfa_limiter,
    recovery_limiter,
    refresh_limiter,
    register_limiter,
)
from app.schemas.auth import (
    ForgotPasswordRequest,
    LoginRequest,
    LogoutRequest,
    MfaCodeRequest,
    MfaDisableRequest,
    MfaSetupRequest,
    MfaSetupResponse,
    RefreshRequest,
    RegisterRequest,
    ResendVerificationRequest,
    ResetPasswordRequest,
    TokenPair,
    VerifyEmailRequest,
)
from app.schemas.common import Message
from app.schemas.user import UserRead
from app.services import auth as auth_service

router = APIRouter(prefix="/auth", tags=["auth"])


def _request_meta(request: Request) -> tuple[str | None, str | None]:
    ip = request.client.host if request.client else None
    return ip, request.headers.get("user-agent")


@router.post(
    "/register",
    response_model=UserRead,
    status_code=201,
    dependencies=[Depends(register_limiter)],
)
async def register(payload: RegisterRequest, request: Request, uow: Uow) -> UserRead:
    ip, user_agent = _request_meta(request)
    try:
        await verify_captcha(payload.captcha_token, remote_ip=ip)
        user = await auth_service.register_user(uow, payload, ip_address=ip, user_agent=user_agent)
    except AppError as exc:
        AUTH_REQUESTS.labels(action="register", result=exc.code.lower()).inc()
        raise
    AUTH_REQUESTS.labels(action="register", result="success").inc()
    return UserRead.model_validate(user)


@router.post("/login", response_model=TokenPair, dependencies=[Depends(login_limiter)])
async def login(payload: LoginRequest, request: Request, uow: Uow) -> TokenPair:
    ip, user_agent = _request_meta(request)
    try:
        await verify_captcha(payload.captcha_token, remote_ip=ip)
        tokens = await auth_service.authenticate(
            uow,
            payload.email,
            payload.password,
            otp=payload.otp,
            ip_address=ip,
            user_agent=user_agent,
        )
    except AppError as exc:
        AUTH_REQUESTS.labels(action="login", result=exc.code.lower()).inc()
        raise
    AUTH_REQUESTS.labels(action="login", result="success").inc()
    return tokens


@router.post("/refresh", response_model=TokenPair, dependencies=[Depends(refresh_limiter)])
async def refresh(payload: RefreshRequest, request: Request, uow: Uow) -> TokenPair:
    ip, user_agent = _request_meta(request)
    try:
        tokens = await auth_service.rotate_refresh_token(
            uow, payload.refresh_token, ip_address=ip, user_agent=user_agent
        )
    except AppError as exc:
        AUTH_REQUESTS.labels(action="refresh", result=exc.code.lower()).inc()
        raise
    AUTH_REQUESTS.labels(action="refresh", result="success").inc()
    return tokens


@router.post("/logout", status_code=204)
async def logout(
    payload: LogoutRequest,
    user: CurrentUser,
    uow: Uow,
    token: TokenPayload,
) -> Response:
    await auth_service.revoke_session(
        uow,
        payload.refresh_token,
        user_id=user.id,
        access_jti=token["jti"],
        access_expires_at=datetime.fromtimestamp(token["exp"], UTC),
    )
    return Response(status_code=204)


@router.post("/verify-email", response_model=Message)
async def verify_email(payload: VerifyEmailRequest, uow: Uow) -> Message:
    await auth_service.verify_email(uow, payload.token)
    return Message(detail="E-mail verified successfully")


@router.post(
    "/resend-verification",
    response_model=Message,
    status_code=202,
    dependencies=[Depends(recovery_limiter)],
)
async def resend_verification(payload: ResendVerificationRequest, uow: Uow) -> Message:
    await auth_service.resend_verification(uow, payload.email)
    return Message(
        detail="If the account exists and is unverified, a verification e-mail has been sent"
    )


@router.post(
    "/forgot-password",
    response_model=Message,
    status_code=202,
    dependencies=[Depends(recovery_limiter)],
)
async def forgot_password(payload: ForgotPasswordRequest, uow: Uow) -> Message:
    await auth_service.request_password_reset(uow, payload.email)
    return Message(detail="If the account exists, a reset link has been sent")


@router.post("/reset-password", response_model=Message)
async def reset_password(payload: ResetPasswordRequest, uow: Uow) -> Message:
    await auth_service.reset_password(uow, payload.token, payload.new_password)
    return Message(detail="Password updated successfully")


@router.post(
    "/mfa/setup",
    response_model=MfaSetupResponse,
    dependencies=[Depends(mfa_limiter)],
)
async def mfa_setup(payload: MfaSetupRequest, user: CurrentUser, uow: Uow) -> MfaSetupResponse:
    secret, uri = await auth_service.setup_mfa(uow, user, payload.password, code=payload.code)
    return MfaSetupResponse(secret=secret, otpauth_uri=uri)


@router.post("/mfa/enable", response_model=Message, dependencies=[Depends(mfa_limiter)])
async def mfa_enable(payload: MfaCodeRequest, user: CurrentUser, uow: Uow) -> Message:
    await auth_service.enable_mfa(uow, user, payload.code)
    return Message(detail="MFA enabled successfully")


@router.post("/mfa/disable", response_model=Message, dependencies=[Depends(mfa_limiter)])
async def mfa_disable(payload: MfaDisableRequest, user: CurrentUser, uow: Uow) -> Message:
    await auth_service.disable_mfa(uow, user, payload.password, payload.code)
    return Message(detail="MFA disabled successfully")
