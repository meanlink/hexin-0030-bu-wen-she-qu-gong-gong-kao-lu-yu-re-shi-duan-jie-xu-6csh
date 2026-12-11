from fastapi import APIRouter

from domain import handoff_routes, helper_dispatch_routes, schedule_routes

router = APIRouter()
router.include_router(schedule_routes.router)
router.include_router(handoff_routes.router)
router.include_router(helper_dispatch_routes.router)
