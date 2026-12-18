"""Aggregate v1 router."""

from fastapi import APIRouter, Depends

from app.api.v1 import (
    addresses,
    admin,
    auth,
    cart,
    catalog,
    orders,
    payments,
    users,
    webhooks,
)
from app.core.rate_limit import general_limiter

api_router = APIRouter(dependencies=[Depends(general_limiter)])
api_router.include_router(auth.router)
api_router.include_router(users.router)
api_router.include_router(addresses.router)
api_router.include_router(catalog.router)
api_router.include_router(cart.router)
api_router.include_router(orders.router)
api_router.include_router(payments.router)
api_router.include_router(admin.router)
api_router.include_router(webhooks.router)
