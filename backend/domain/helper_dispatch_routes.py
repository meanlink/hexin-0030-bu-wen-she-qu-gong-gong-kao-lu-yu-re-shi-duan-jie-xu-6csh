from datetime import date

from fastapi import APIRouter, Depends

from core.access import allow
from core.db import transaction
from domain import helper_dispatch_store
from domain.contracts import DispatchIn, DispatchSignIn, DispatchState

router = APIRouter(tags=["Weekend helper dispatch"])


@router.post("/helper-dispatches", status_code=201)
def create_dispatch(body: DispatchIn, user=Depends(allow("operator"))):
    with transaction() as conn:
        return helper_dispatch_store.create_batch(conn, body, user["id"])


@router.post("/helper-dispatches/{batch_id}/sign")
def sign_dispatch(batch_id: int, body: DispatchSignIn, user=Depends(allow("admin"))):
    with transaction() as conn:
        return helper_dispatch_store.sign_batch(conn, batch_id, body.note, user["id"])


@router.get("/helper-dispatches/{batch_id}")
def dispatch_detail(batch_id: int, _user=Depends(allow())):
    with transaction() as conn:
        return helper_dispatch_store.detail(conn, batch_id)


@router.get("/helper-dispatches")
def dispatch_list(work_day: date, state: DispatchState | None = None, _user=Depends(allow())):
    with transaction() as conn:
        return helper_dispatch_store.list_batches(conn, work_day, state)


@router.get("/handoffs/{item_id}/helper-dispatch")
def dispatch_for_handoff(item_id: int, _user=Depends(allow())):
    with transaction() as conn:
        return helper_dispatch_store.find_by_handoff(conn, item_id)
