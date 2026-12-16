"""Cart use cases."""

from __future__ import annotations

import uuid

from sqlalchemy.exc import IntegrityError

from app.core.errors import ConflictError, NotFoundError
from app.db.uow import UnitOfWork
from app.models.cart import Cart, CartItem
from app.models.user import User


async def get_or_create_cart(uow: UnitOfWork, user: User) -> Cart:
    cart = await uow.carts.get_active_for_user(user.id)
    if cart is not None:
        return cart
    cart = Cart(user_id=user.id)
    cart.items = []  # mark the collection as loaded for the pending instance
    try:
        # Savepoint only: a concurrent request creating the same active cart must
        # not roll back the caller's transaction (e.g. already-loaded products).
        async with uow.session.begin_nested():
            uow.carts.add(cart)
            await uow.flush()
    except IntegrityError:
        existing = await uow.carts.get_active_for_user(user.id)
        if existing is None:  # pragma: no cover - unreachable under the unique index
            raise
        return existing
    return cart


async def get_cart(uow: UnitOfWork, user: User) -> Cart:
    cart = await get_or_create_cart(uow, user)
    await uow.commit()
    return cart


async def add_item(uow: UnitOfWork, user: User, product_id: uuid.UUID, quantity: int) -> Cart:
    product = await uow.products.get(product_id)
    if product is None or not product.is_active:
        raise NotFoundError("PRODUCT_NOT_FOUND", "Product not found")

    cart = await get_or_create_cart(uow, user)
    item = next((entry for entry in cart.items if entry.product_id == product_id), None)
    new_quantity = (item.quantity if item else 0) + quantity
    if new_quantity > product.stock:
        raise ConflictError(
            "INSUFFICIENT_STOCK",
            f"Only {product.stock} unit(s) of '{product.name}' available",
        )
    if item is None:
        cart.items.append(CartItem(product_id=product.id, quantity=quantity, product=product))
    else:
        item.quantity = new_quantity
    await uow.commit()
    return cart


async def update_item(uow: UnitOfWork, user: User, item_id: uuid.UUID, quantity: int) -> Cart:
    cart = await get_or_create_cart(uow, user)
    item = next((entry for entry in cart.items if entry.id == item_id), None)
    if item is None:
        raise NotFoundError("CART_ITEM_NOT_FOUND", "Cart item not found")
    if quantity > item.product.stock:
        raise ConflictError(
            "INSUFFICIENT_STOCK",
            f"Only {item.product.stock} unit(s) of '{item.product.name}' available",
        )
    item.quantity = quantity
    await uow.commit()
    return cart


async def remove_item(uow: UnitOfWork, user: User, item_id: uuid.UUID) -> Cart:
    cart = await get_or_create_cart(uow, user)
    item = next((entry for entry in cart.items if entry.id == item_id), None)
    if item is None:
        raise NotFoundError("CART_ITEM_NOT_FOUND", "Cart item not found")
    cart.items.remove(item)
    await uow.commit()
    return cart


async def clear_cart(uow: UnitOfWork, user: User) -> Cart:
    cart = await get_or_create_cart(uow, user)
    cart.items.clear()
    await uow.commit()
    return cart
