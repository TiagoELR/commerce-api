"""User persistence."""

from __future__ import annotations

import uuid

from sqlalchemy import or_, select, update

from app.models.user import User
from app.repositories.base import BaseRepository


class UserRepository(BaseRepository[User]):
    model = User

    async def get_by_email(self, email: str) -> User | None:
        return await self.session.scalar(select(User).where(User.email == email))

    async def email_exists(self, email: str) -> bool:
        return (
            await self.session.scalar(select(User.id).where(User.email == email).limit(1))
            is not None
        )

    async def consume_totp_step(self, user_id: uuid.UUID, step: int) -> bool:
        """Atomically accept a TOTP time-step only once (strictly increasing)."""
        result = await self.session.execute(
            update(User)
            .where(
                User.id == user_id,
                or_(User.mfa_last_used_step.is_(None), User.mfa_last_used_step < step),
            )
            .values(mfa_last_used_step=step)
            .execution_options(synchronize_session=False)
        )
        return int(getattr(result, "rowcount", 0) or 0) == 1
