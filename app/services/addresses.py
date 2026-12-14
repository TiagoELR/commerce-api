"""Address use cases."""

from __future__ import annotations

import uuid

from app.core.errors import NotFoundError
from app.db.uow import UnitOfWork
from app.models.user import Address, User
from app.schemas.user import AddressCreate, AddressUpdate


async def list_addresses(uow: UnitOfWork, user: User) -> list[Address]:
    return await uow.addresses.list_for_user(user.id)


async def create_address(uow: UnitOfWork, user: User, data: AddressCreate) -> Address:
    existing = await uow.addresses.list_for_user(user.id)
    is_default = data.is_default or not existing
    if is_default and existing:
        await uow.addresses.clear_defaults(user.id)
    address = Address(
        user_id=user.id,
        **data.model_dump(exclude={"is_default"}),
        is_default=is_default,
    )
    uow.addresses.add(address)
    await uow.commit()
    return address


async def update_address(
    uow: UnitOfWork, user: User, address_id: uuid.UUID, data: AddressUpdate
) -> Address:
    address = await uow.addresses.get_for_user(address_id, user.id)
    if address is None:
        raise NotFoundError("ADDRESS_NOT_FOUND", "Address not found")
    changes = data.model_dump(exclude_unset=True)
    if changes.get("is_default") is True:
        await uow.addresses.clear_defaults(user.id, except_id=address.id)
    for field, value in changes.items():
        setattr(address, field, value)
    await uow.commit()
    return address


async def delete_address(uow: UnitOfWork, user: User, address_id: uuid.UUID) -> None:
    address = await uow.addresses.get_for_user(address_id, user.id)
    if address is None:
        raise NotFoundError("ADDRESS_NOT_FOUND", "Address not found")
    await uow.addresses.delete(address)
    await uow.commit()
