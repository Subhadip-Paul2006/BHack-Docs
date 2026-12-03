"""Router registration and compatibility exports for case endpoints."""

from fastapi import APIRouter

from ps05.api.cases import CaseCreate, CaseOut, cases_router, create_cases_router
from ps05.api.health import router as health_router


def all_routers() -> list[APIRouter]:
    """Routers attached to the app, in order."""
    return [health_router, cases_router]


__all__ = ["CaseCreate", "CaseOut", "cases_router", "create_cases_router", "all_routers"]
