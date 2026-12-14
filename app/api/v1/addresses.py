"""Address book endpoints."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Response

from app.api.deps import CurrentUser, Uow
from app.schemas.user import AddressCreate, AddressRead, AddressUpdate
from app.services import addresses as address_service

router = APIRouter(prefix="/addresses", tags=["addresses"])


@router.get("", response_model=list[AddressRead])
async def list_addresses(user: CurrentUser, uow: Uow) -> list[AddressRead]:
    rows = await address_service.list_addresses(uow, user)
    return [AddressRead.model_validate(row) for row in rows]


@router.post("", response_model=AddressRead, status_code=201)
async def create_address(payload: AddressCreate, user: CurrentUser, uow: Uow) -> AddressRead:
    address = await address_service.create_address(uow, user, payload)
    return AddressRead.model_validate(address)


@router.patch("/{address_id}", response_model=AddressRead)
async def update_address(
    address_id: uuid.UUID, payload: AddressUpdate, user: CurrentUser, uow: Uow
) -> AddressRead:
    address = await address_service.update_address(uow, user, address_id, payload)
    return AddressRead.model_validate(address)


@router.delete("/{address_id}", status_code=204)
async def delete_address(address_id: uuid.UUID, user: CurrentUser, uow: Uow) -> Response:
    await address_service.delete_address(uow, user, address_id)
    return Response(status_code=204)
