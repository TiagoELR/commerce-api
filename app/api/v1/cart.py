"""Shopping cart endpoints."""

from __future__ import annotations

import uuid

from fastapi import APIRouter

from app.api.deps import CurrentUser, Uow
from app.schemas.cart import CartItemAdd, CartItemUpdate, CartRead
from app.services import cart as cart_service

router = APIRouter(prefix="/cart", tags=["cart"])


@router.get("", response_model=CartRead)
async def get_cart(user: CurrentUser, uow: Uow) -> CartRead:
    cart = await cart_service.get_cart(uow, user)
    return CartRead.from_model(cart)


@router.post("/items", response_model=CartRead, status_code=201)
async def add_item(payload: CartItemAdd, user: CurrentUser, uow: Uow) -> CartRead:
    cart = await cart_service.add_item(uow, user, payload.product_id, payload.quantity)
    return CartRead.from_model(cart)


@router.patch("/items/{item_id}", response_model=CartRead)
async def update_item(
    item_id: uuid.UUID, payload: CartItemUpdate, user: CurrentUser, uow: Uow
) -> CartRead:
    cart = await cart_service.update_item(uow, user, item_id, payload.quantity)
    return CartRead.from_model(cart)


@router.delete("/items/{item_id}", response_model=CartRead)
async def remove_item(item_id: uuid.UUID, user: CurrentUser, uow: Uow) -> CartRead:
    cart = await cart_service.remove_item(uow, user, item_id)
    return CartRead.from_model(cart)


@router.delete("", response_model=CartRead)
async def clear_cart(user: CurrentUser, uow: Uow) -> CartRead:
    cart = await cart_service.clear_cart(uow, user)
    return CartRead.from_model(cart)
