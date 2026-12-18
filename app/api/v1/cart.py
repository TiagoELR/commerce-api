"""Shopping cart endpoints."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends

from app.api.deps import Uow, require_scope
from app.core.rate_limit import api_key_limiter
from app.models.enums import ApiScope
from app.models.user import User
from app.schemas.cart import CartItemAdd, CartItemUpdate, CartRead
from app.services import cart as cart_service

router = APIRouter(prefix="/cart", tags=["cart"], dependencies=[Depends(api_key_limiter)])


@router.get("", response_model=CartRead)
async def get_cart(
    user: Annotated[User, Depends(require_scope(ApiScope.CART_READ))], uow: Uow
) -> CartRead:
    cart = await cart_service.get_cart(uow, user)
    return CartRead.from_model(cart)


@router.post("/items", response_model=CartRead, status_code=201)
async def add_item(
    payload: CartItemAdd,
    user: Annotated[User, Depends(require_scope(ApiScope.CART_WRITE))],
    uow: Uow,
) -> CartRead:
    cart = await cart_service.add_item(uow, user, payload.product_id, payload.quantity)
    return CartRead.from_model(cart)


@router.patch("/items/{item_id}", response_model=CartRead)
async def update_item(
    item_id: uuid.UUID,
    payload: CartItemUpdate,
    user: Annotated[User, Depends(require_scope(ApiScope.CART_WRITE))],
    uow: Uow,
) -> CartRead:
    cart = await cart_service.update_item(uow, user, item_id, payload.quantity)
    return CartRead.from_model(cart)


@router.delete("/items/{item_id}", response_model=CartRead)
async def remove_item(
    item_id: uuid.UUID,
    user: Annotated[User, Depends(require_scope(ApiScope.CART_WRITE))],
    uow: Uow,
) -> CartRead:
    cart = await cart_service.remove_item(uow, user, item_id)
    return CartRead.from_model(cart)


@router.delete("", response_model=CartRead)
async def clear_cart(
    user: Annotated[User, Depends(require_scope(ApiScope.CART_WRITE))], uow: Uow
) -> CartRead:
    cart = await cart_service.clear_cart(uow, user)
    return CartRead.from_model(cart)
