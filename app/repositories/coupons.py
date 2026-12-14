"""Coupon persistence."""

from __future__ import annotations

from sqlalchemy import func, select

from app.models.coupon import Coupon, CouponRedemption
from app.repositories.base import BaseRepository


class CouponRepository(BaseRepository[Coupon]):
    model = Coupon

    async def get_by_code(self, code: str, *, lock: bool = False) -> Coupon | None:
        stmt = select(Coupon).where(Coupon.code == code)
        if lock:
            stmt = stmt.with_for_update()
        return await self.session.scalar(stmt)

    async def list_paginated(self, *, limit: int, offset: int) -> tuple[list[Coupon], int]:
        total = await self.session.scalar(select(func.count()).select_from(Coupon))
        rows = await self.session.scalars(
            select(Coupon).order_by(Coupon.created_at.desc()).limit(limit).offset(offset)
        )
        return list(rows), int(total or 0)

    def add_redemption(self, redemption: CouponRedemption) -> CouponRedemption:
        self.session.add(redemption)
        return redemption
