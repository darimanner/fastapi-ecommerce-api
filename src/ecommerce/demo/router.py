from datetime import UTC, datetime
import secrets

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel

from ecommerce.core.rate_limit import RateLimit
from ecommerce.demo.reset import next_reset
from ecommerce.modules.auth.models import Role
from ecommerce.modules.auth.router import Service
from ecommerce.modules.auth.schemas import RegisterRequest

router = APIRouter(prefix="/demo", tags=["demo"])


class DemoAccountCreate(BaseModel):
    role: Role


class DemoAccount(BaseModel):
    email: str
    password: str
    role: Role
    expires_at: datetime


@router.post(
    "/accounts",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(RateLimit("demo_accounts"))],
)
async def create_demo_account(
    service: Service, payload: DemoAccountCreate, response: Response
) -> DemoAccount:
    """Get a throwaway admin or customer account.

    The password is random and shown once. Log in with it at `/api/v1/auth/login`.
    The hourly reset at `expires_at` deletes the account with everything else.
    """
    password = secrets.token_urlsafe(16)
    user = await service.register(
        RegisterRequest(
            email=f"demo-{secrets.token_hex(8)}@example.com", password=password
        ),
        payload.role,
    )
    response.headers["Cache-Control"] = "no-store"
    return DemoAccount(
        email=user.email,
        password=password,
        role=user.role,
        expires_at=next_reset(datetime.now(UTC)),
    )
