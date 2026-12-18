"""Current user endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Request, Response

from app.api.deps import CurrentUser, Uow
from app.schemas.auth import ChangePasswordRequest, DeleteAccountRequest
from app.schemas.common import Message
from app.schemas.user import UserRead, UserUpdate
from app.services import auth as auth_service

router = APIRouter(prefix="/users", tags=["users"])


@router.get("/me", response_model=UserRead)
async def read_me(user: CurrentUser) -> UserRead:
    return UserRead.model_validate(user)


@router.patch("/me", response_model=UserRead)
async def update_me(payload: UserUpdate, user: CurrentUser, uow: Uow) -> UserRead:
    if payload.full_name is not None:
        user.full_name = payload.full_name.strip()
        await uow.commit()
    return UserRead.model_validate(user)


@router.post("/me/change-password", response_model=Message)
async def change_password(payload: ChangePasswordRequest, user: CurrentUser, uow: Uow) -> Message:
    await auth_service.change_password(uow, user, payload.current_password, payload.new_password)
    return Message(detail="Password changed; please sign in again")


@router.delete("/me", status_code=204)
async def delete_me(
    payload: DeleteAccountRequest,
    request: Request,
    user: CurrentUser,
    uow: Uow,
) -> Response:
    ip = request.client.host if request.client else None
    await auth_service.delete_account(uow, user, payload.password, ip_address=ip)
    return Response(status_code=204)
