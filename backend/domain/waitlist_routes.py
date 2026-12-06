"""Waitlist intake, first-resumed-sailing recommendation and confirmed boarding.

Primary contract (consistent with the rest of the API):

* ``POST /waitlist/registrations``          register one group from 原话
* ``GET  /waitlist/registrations``          list groups in registration order
* ``GET  /waitlist/registrations/{id}``     group detail
* ``POST /waitlist/recommendations``        recommended boarding list + reasons
* ``POST /waitlist/confirmations``         atomically confirm groups (idempotent)
* ``GET  /waitlist/confirmations/{id}``     receipt by confirmation id
* ``GET  /waitlist/receipts/{key}``         receipt by idempotency key
* ``GET  /waitlist/resumption``             resolve the first resumed sailing
"""

from datetime import date

from fastapi import APIRouter, Depends, Header, Query

from core.access import allow
from core.db import transaction
from core.errors import DomainError
from domain import boarding
from domain.waitlist_contracts import (
    ConfirmRequest,
    RecommendRequest,
    SailingConfirmRequest,
    SingleGroupConfirm,
    WaitlistRegistration,
)
from domain.waitlist_parsing import register_group

router = APIRouter(prefix="/waitlist", tags=["Waitlist boarding"])
sailing_router = APIRouter(tags=["Waitlist boarding"])

_GROUP_FIELDS = """
    id,seq,utterance,service_day,context_scope,departure_dock,arrival_dock,
    people,bicycles,cars,parse,state,registered_by,confirmed_sailing_code,created_at
"""


def _extra(data) -> dict:
    return data.model_extra or {}


def _pick_alias(data, names: tuple[str, ...]):
    extra = _extra(data)
    for name in names:
        value = extra.get(name)
        if value is not None:
            return value
    return None


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

@router.post("/registrations", status_code=201)
@router.post("", status_code=201)
def create_registration(
    data: WaitlistRegistration,
    user=Depends(allow("operator", "admin")),
):
    extra = _extra(data)
    people = data.people if data.people is not None else _pick_alias(
        data, ("passengers", "person_count", "people_count", "pax", "members"))
    bicycles = data.bicycles if data.bicycles is not None else _pick_alias(
        data, ("bikes", "bicycle_count", "bike_count", "cycle_count", "cycles"))
    cars = data.cars if data.cars is not None else _pick_alias(
        data, ("car_count", "cars_count", "automobiles", "motor_cars"))
    with transaction() as conn:
        group = register_group(
            conn,
            utterance=data.utterance,
            service_day=data.service_day,
            context_scope=data.context_scope,
            departure=data.departure or extra.get("from_dock") or extra.get("origin"),
            arrival=data.arrival or extra.get("to_dock") or extra.get("destination"),
            actor=user["id"],
            people_override=int(people) if people is not None else None,
            bicycles_override=int(bicycles) if bicycles is not None else None,
            cars_override=int(cars) if cars is not None else None,
        )
    return {"group": group, "message": f"候补 #{group['seq']} 已按登记顺序收下"}


@router.get("/registrations")
@router.get("")
def list_registrations(
    departure: str | None = None,
    arrival: str | None = None,
    service_day: date | None = None,
    state: str | None = Query(default=None, pattern=r"^(waiting|confirmed)$"),
    limit: int = Query(default=200, ge=1, le=500),
    _user=Depends(allow()),
):
    with transaction() as conn:
        rows = conn.execute(
            f"""SELECT {_GROUP_FIELDS} FROM ferry_waitlist_groups
                WHERE (%s::text IS NULL OR departure_dock=%s)
                  AND (%s::text IS NULL OR arrival_dock=%s)
                  AND (%s::date IS NULL OR service_day=%s)
                  AND (%s::text IS NULL OR state=%s)
                ORDER BY seq,id LIMIT %s""",
            (departure, departure, arrival, arrival,
             service_day, service_day, state, state, limit),
        ).fetchall()
    return {"groups": [dict(row) for row in rows], "count": len(rows)}


@router.get("/registrations/{group_id}")
def read_registration(group_id: int, _user=Depends(allow())):
    with transaction() as conn:
        row = conn.execute(
            """SELECT g.*, a.confirmation_id, a.sailing_code AS allocation_sailing
               FROM ferry_waitlist_groups g
               LEFT JOIN ferry_board_allocations a ON a.group_id = g.id
               WHERE g.id=%s""",
            (group_id,),
        ).fetchone()
    if row is None:
        raise DomainError(404, "候补组别不存在")
    return {"group": dict(row)}


# ---------------------------------------------------------------------------
# Recommendation
# ---------------------------------------------------------------------------

def _plan_from_body(conn, data: RecommendRequest) -> dict:
    extra = _extra(data)
    group_ids = data.group_ids or _pick_alias(data, ("groups", "group_id_list"))
    if isinstance(group_ids, int):
        group_ids = [group_ids]
    policy = data.policy or extra.get("strategy") or "priority"
    return boarding.build_plan(
        conn,
        sailing_code=data.sailing_code or extra.get("sailing"),
        departure=data.departure or extra.get("from_dock"),
        arrival=data.arrival or extra.get("to_dock"),
        service_day=data.service_day,
        group_ids=list(group_ids) if group_ids else None,
        policy=policy,
    )


@router.post("/recommendations")
@router.post("/recommend")
def recommend_boarding(data: RecommendRequest, _user=Depends(allow())):
    with transaction() as conn:
        return _plan_from_body(conn, data)


@router.get("/recommendations")
@router.get("/recommend")
def recommend_boarding_get(
    sailing_code: str | None = None,
    sailing: str | None = None,
    departure: str | None = None,
    arrival: str | None = None,
    service_day: date | None = None,
    policy: str = "priority",
    group_ids: list[int] | None = Query(default=None),
    _user=Depends(allow()),
):
    with transaction() as conn:
        return boarding.build_plan(
            conn, sailing_code=sailing_code or sailing, departure=departure, arrival=arrival,
            service_day=service_day, group_ids=group_ids, policy=policy,
        )


@router.get("/resumption")
def resumption(
    departure: str, arrival: str, service_day: date, _user=Depends(allow()),
):
    with transaction() as conn:
        sailing = boarding.resolve_sailing(
            conn, departure=departure, arrival=arrival, service_day=service_day)
        cancelled = boarding.cancelled_on_route(conn, sailing)
    return {
        "route": {"departure": departure, "arrival": arrival},
        "first_scheduled_sailing": sailing,
        "cancelled_sailings": cancelled,
        "note": "取该航线当日最早的在营班次作为复航首班；若运营指定其他复航班次，"
                "可在推荐请求中直接传 sailing_code。",
    }


# ---------------------------------------------------------------------------
# Confirmation (atomic deduction + idempotent retry)
# ---------------------------------------------------------------------------

def _idem_key(body_key: str | None, header_key: str | None, data=None) -> str | None:
    if body_key:
        return body_key
    if header_key:
        return header_key
    if data is not None:
        return _pick_alias(data, ("confirm_key", "idempotencyKey", "request_key"))
    return None


def _resolve_group_ids(data) -> list[int]:
    raw = data.group_ids
    if raw is None:
        raw = _pick_alias(data, ("groups", "ids", "group_id_list", "groupIds"))
    if raw is None:
        singular = _pick_alias(data, ("group_id", "groupId"))
        raw = [singular] if singular is not None else []
    if isinstance(raw, int):
        raw = [raw]
    return [int(gid) for gid in raw]


@router.post("/confirmations")
@router.post("/confirm")
def confirm_boarding(
    data: ConfirmRequest,
    idempotency_key_header: str | None = Header(default=None, alias="Idempotency-Key"),
    user=Depends(allow("operator", "admin")),
):
    key = _idem_key(data.idempotency_key, idempotency_key_header, data)
    with transaction() as conn:
        receipt = boarding.confirm_groups(
            conn,
            sailing_code=data.sailing_code,
            group_ids=_resolve_group_ids(data),
            idempotency_key=key,
            actor=user["id"],
        )
    return receipt


@router.post("/registrations/{group_id}/confirm")
@router.post("/groups/{group_id}/confirm")
def confirm_one_group(
    group_id: int,
    data: SingleGroupConfirm,
    idempotency_key_header: str | None = Header(default=None, alias="Idempotency-Key"),
    user=Depends(allow("operator", "admin")),
):
    key = _idem_key(data.idempotency_key, idempotency_key_header, data)
    with transaction() as conn:
        return boarding.confirm_groups(
            conn, sailing_code=data.sailing_code, group_ids=[group_id],
            idempotency_key=key, actor=user["id"],
        )


@router.get("/confirmations/{confirmation_id}")
def read_confirmation(confirmation_id: int, _user=Depends(allow())):
    with transaction() as conn:
        row = conn.execute(
            "SELECT * FROM ferry_board_confirmations WHERE id=%s", (confirmation_id,),
        ).fetchone()
        if row is None:
            raise DomainError(404, "确认回执不存在")
        return boarding._receipt(conn, dict(row), replayed=False)


@router.get("/receipts/{idempotency_key}")
def read_receipt_by_key(idempotency_key: str, _user=Depends(allow())):
    with transaction() as conn:
        confirmation = boarding.get_confirmation_by_key(conn, idempotency_key)
        if confirmation is None:
            raise DomainError(404, "该幂等键没有确认回执")
        return boarding._receipt(conn, confirmation, replayed=False)


# ---------------------------------------------------------------------------
# Sailing-scoped aliases for the same operations
# ---------------------------------------------------------------------------

@sailing_router.get("/sailings/{sailing_code}/recommendation")
@sailing_router.get("/sailings/{sailing_code}/boarding-plan")
def sailing_recommendation(
    sailing_code: str,
    policy: str = "priority",
    group_ids: list[int] | None = Query(default=None),
    _user=Depends(allow()),
):
    with transaction() as conn:
        return boarding.build_plan(
            conn, sailing_code=sailing_code, group_ids=group_ids, policy=policy,
        )


@sailing_router.post("/sailings/{sailing_code}/confirm")
def sailing_confirm(
    sailing_code: str,
    data: SailingConfirmRequest,
    idempotency_key_header: str | None = Header(default=None, alias="Idempotency-Key"),
    user=Depends(allow("operator", "admin")),
):
    key = _idem_key(data.idempotency_key, idempotency_key_header, data)
    with transaction() as conn:
        return boarding.confirm_groups(
            conn, sailing_code=sailing_code, group_ids=_resolve_group_ids(data),
            idempotency_key=key, actor=user["id"],
        )
