"""Shared embossed-roll stock: rolls, material lists, cuts and cancellations."""
from fastapi import APIRouter, Depends

from core.access import allow
from core.db import transaction
from domain import materials

router = APIRouter(tags=["Embossed material"])


@router.post("/material-rolls", status_code=201)
def register_roll(body: materials.Roll, _actor=Depends(allow("admin"))):
    with transaction() as conn:
        return materials.add_roll(conn, body)


@router.get("/material-rolls")
def list_rolls(_actor=Depends(allow())):
    with transaction() as conn:
        return materials.rolls(conn)


@router.post("/materials", status_code=201)
def request_material(body: materials.Create, actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return materials.create(conn, body, actor["username"])


@router.get("/materials/{ident}")
def material_list(ident: int, _actor=Depends(allow())):
    with transaction() as conn:
        return materials.detail(conn, ident)


@router.post("/materials/{ident}/cuts", status_code=201)
def cut_stock(ident: int, body: materials.Cut, actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return materials.add_cut(conn, ident, body, actor["username"])


@router.post("/materials/{ident}/cancel", status_code=201)
def cancel_request(ident: int, actor=Depends(allow("admin"))):
    with transaction() as conn:
        return materials.cancel(conn, ident, actor["username"])
