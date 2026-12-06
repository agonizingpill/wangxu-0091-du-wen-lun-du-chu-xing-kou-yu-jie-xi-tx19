"""Recommend a boarding list for the first resumed sailing and confirm it.

A waitlist group is an atomic party: its people and every one of its vehicles
must board together.  Capacity is a vector of three remainders
``(passenger seats, bicycle spaces, car spaces)``.

Selection policy (``priority``, the default demanded by the desk rule):

1. The earliest-registered group is anchored whenever it fits the bare
   remainder -- "不耽误最早那组".
2. Over the remaining groups an exact 3-constraint 0/1 selection maximizes the
   number of people carried ("多送几个人"); ties prefer the earlier group.
3. The unconstrained maximum-people plan is always computed too.  When it
   would drop the earliest group to carry more people, the response records a
   ``tradeoff`` explaining exactly who stays and why.

``max_people`` runs the unconstrained optimizer directly; ``fifo`` is a strict
registration-order greedy fit.
"""

from dataclasses import dataclass
import hashlib
import json
from uuid import uuid4

from core.errors import DomainError
from domain.network import SAILING_DOCKS, SAILING_FIELDS

POLICIES = ("priority", "max_people", "fifo")


@dataclass(frozen=True)
class Capacity:
    people: int
    bicycles: int
    cars: int

    def as_dict(self) -> dict:
        return {"people": self.people, "bicycles": self.bicycles, "cars": self.cars}


@dataclass(frozen=True)
class Selection:
    indices: tuple[int, ...]
    totals: Capacity

    @property
    def group_count(self) -> int:
        return len(self.indices)


# ---------------------------------------------------------------------------
# Capacity reads
# ---------------------------------------------------------------------------

def sailing_capacity(sailing: dict) -> Capacity:
    return Capacity(
        sailing["passenger_space"], sailing["cycle_space"], sailing["car_space"],
    )


def used_capacity(conn, sailing_code: str) -> Capacity:
    row = conn.execute(
        """SELECT COALESCE(SUM(people), 0) AS people,
                  COALESCE(SUM(bicycles), 0) AS bicycles,
                  COALESCE(SUM(cars), 0) AS cars
             FROM ferry_board_allocations WHERE sailing_code = %s""",
        (sailing_code,),
    ).fetchone()
    return Capacity(row["people"], row["bicycles"], row["cars"])


def remaining_capacity(conn, sailing: dict) -> Capacity:
    used = used_capacity(conn, sailing["code"])
    cap = sailing_capacity(sailing)
    return Capacity(
        cap.people - used.people,
        cap.bicycles - used.bicycles,
        cap.cars - used.cars,
    )


def resolve_sailing(
    conn, *, sailing_code: str | None = None, departure: str | None = None,
    arrival: str | None = None, service_day=None,
) -> dict:
    if sailing_code:
        row = conn.execute(
            f"SELECT {SAILING_FIELDS} FROM ferry_sailings s {SAILING_DOCKS} "
            "WHERE s.code = %s",
            (sailing_code,),
        ).fetchone()
        if row is None:
            raise DomainError(404, f"班次不存在：{sailing_code}")
        return dict(row)
    if not (departure and arrival and service_day):
        raise DomainError(
            422, "请提供 sailing_code，或同时提供 departure、arrival、service_day 定位复航首班",
        )
    row = conn.execute(
        f"""SELECT {SAILING_FIELDS} FROM ferry_sailings s {SAILING_DOCKS}
            WHERE s.sailing_day = %s AND s.departure_dock = %s AND s.arrival_dock = %s
              AND s.state = 'scheduled'
            ORDER BY s.departure_minute, s.code LIMIT 1""",
        (service_day, departure, arrival),
    ).fetchone()
    if row is None:
        raise DomainError(404, "该航线当日没有可安排的在营班次")
    return dict(row)


def cancelled_on_route(conn, sailing: dict) -> list[dict]:
    return [
        dict(row) for row in conn.execute(
            """SELECT code, departure_minute, state FROM ferry_sailings
               WHERE sailing_day = %s AND departure_dock = %s AND arrival_dock = %s
                 AND state = 'cancelled'
               ORDER BY departure_minute, code""",
            (sailing["sailing_day"], sailing["departure_dock"], sailing["arrival_dock"]),
        ).fetchall()
    ]


# ---------------------------------------------------------------------------
# Selection algorithms (pure over ordered group dicts)
# ---------------------------------------------------------------------------

def _fits(need: Capacity, cap: Capacity) -> bool:
    return (
        need.people <= cap.people
        and need.bicycles <= cap.bicycles
        and need.cars <= cap.cars
    )


def _need(group: dict) -> Capacity:
    return Capacity(group["people"], group["bicycles"], group["cars"])


def optimize_selection(groups: list[dict], cap: Capacity,
                        force_index: int | None = None) -> Selection | None:
    """Exact optimum over atomic groups for three capacity dimensions.

    Score is ``(total people, earliest-inclusion mask)`` maximized, so among
    equally-sized passenger loads the registration-earlier set wins.  A
    ``force_index`` group is mandatory; returns ``None`` when it cannot fit
    alone.
    """
    n = len(groups)

    def priority_bit(index: int) -> int:
        return 1 << (n - 1 - index)

    if force_index is not None:
        if not _fits(_need(groups[force_index]), cap):
            return None
        initial = _need(groups[force_index])
        states: dict[tuple[int, int, int], tuple[int, int]] = {
            (initial.people, initial.bicycles, initial.cars):
                (groups[force_index]["people"], priority_bit(force_index)),
        }
    else:
        states = {(0, 0, 0): (0, 0)}

    for i, group in enumerate(groups):
        if i == force_index:
            continue
        need = _need(group)
        next_states = dict(states)  # option: leave this group behind
        for (used_p, used_b, used_c), (people, mask) in states.items():
            new_usage = (used_p + need.people, used_b + need.bicycles, used_c + need.cars)
            if not (
                new_usage[0] <= cap.people
                and new_usage[1] <= cap.bicycles
                and new_usage[2] <= cap.cars
            ):
                continue
            candidate = (people + group["people"], mask | priority_bit(i))
            previous = next_states.get(new_usage)
            if previous is None or candidate > previous:
                next_states[new_usage] = candidate
        states = next_states

    best_usage = max(states, key=lambda usage: states[usage])
    people, mask = states[best_usage]
    indices = tuple(i for i in range(n) if mask & priority_bit(i))
    return Selection(indices=indices, totals=Capacity(*best_usage))


def fifo_selection(groups: list[dict], cap: Capacity) -> Selection:
    used = Capacity(0, 0, 0)
    chosen: list[int] = []
    for i, group in enumerate(groups):
        need = _need(group)
        candidate = Capacity(used.people + need.people,
                             used.bicycles + need.bicycles,
                             used.cars + need.cars)
        if _fits(candidate, cap):
            chosen.append(i)
            used = candidate
    return Selection(indices=tuple(chosen), totals=used)


def summarize_selection(groups: list[dict], selection: Selection) -> dict:
    return {
        "group_ids": [groups[i]["id"] for i in selection.indices],
        "seqs": [groups[i]["seq"] for i in selection.indices],
        "group_count": selection.group_count,
        "totals": selection.totals.as_dict(),
    }


# ---------------------------------------------------------------------------
# Explanations
# ---------------------------------------------------------------------------

_RESOURCE_LABELS = (
    # (group field, API resource name, Chinese label, unit)
    ("people", "passenger", "客位", "个"),
    ("bicycles", "cycle", "自行车位", "辆"),
    ("cars", "car", "汽车位", "辆"),
)


def shortfall_reasons(group: dict, residual: Capacity) -> tuple[list[str], list[str], dict]:
    reasons: list[str] = []
    codes: list[str] = []
    detail: dict = {}
    for field, resource, label, unit in _RESOURCE_LABELS:
        need = group[field]
        left = getattr(residual, field)
        if need > left:
            codes.append(f"{resource}_capacity")
            reasons.append(
                f"{label}不足：本组需要 {need} {unit}，推荐名单安排后余数只剩 {left} {unit}"
            )
            detail[field] = {"need": need, "remaining": left, "short": need - left}
    return reasons, codes, detail


def _group_public(group: dict) -> dict:
    return {
        "group_id": group["id"],
        "seq": group["seq"],
        "utterance": group["utterance"],
        "service_day": group["service_day"],
        "departure_dock": group["departure_dock"],
        "arrival_dock": group["arrival_dock"],
        "people": group["people"],
        "bicycles": group["bicycles"],
        "cars": group["cars"],
        "state": group["state"],
        "created_at": group["created_at"],
        "parse": group["parse"],
    }


# ---------------------------------------------------------------------------
# Recommendation plan
# ---------------------------------------------------------------------------

def load_route_groups(conn, sailing: dict, group_ids: list[int] | None) -> list[dict]:
    if group_ids:
        rows = conn.execute(
            """SELECT * FROM ferry_waitlist_groups WHERE id = ANY(%s) ORDER BY seq, id""",
            (group_ids,),
        ).fetchall()
        by_id = {row["id"]: dict(row) for row in rows}
        missing = [gid for gid in group_ids if gid not in by_id]
        if missing:
            raise DomainError(404, f"候补组别不存在：{missing}")
        # Registration order (seq), never the caller's array order, defines who waited longest.
        groups = sorted((by_id[gid] for gid in dict.fromkeys(group_ids)),
                       key=lambda group: (group["seq"], group["id"]))
        for group in groups:
            if (group["departure_dock"], group["arrival_dock"]) != (
                sailing["departure_dock"], sailing["arrival_dock"]
            ):
                raise DomainError(
                    409,
                    f"组别 #{group['seq']} 路线与班次 {sailing['code']} 不同航线，不能排入本班",
                )
            if group["state"] == "confirmed":
                raise DomainError(409, f"组别 #{group['seq']} 已确认上船，无需重复推荐")
        return groups
    rows = conn.execute(
        """SELECT * FROM ferry_waitlist_groups
           WHERE departure_dock=%s AND arrival_dock=%s AND state='waiting'
           ORDER BY seq, id""",
        (sailing["departure_dock"], sailing["arrival_dock"]),
    ).fetchall()
    return [dict(row) for row in rows]


def already_boarded(conn, sailing_code: str) -> list[dict]:
    rows = conn.execute(
        """SELECT g.*, a.confirmation_id FROM ferry_board_allocations a
           JOIN ferry_waitlist_groups g ON g.id = a.group_id
           WHERE a.sailing_code=%s ORDER BY g.seq, g.id""",
        (sailing_code,),
    ).fetchall()
    return [_group_public(dict(row)) | {"confirmation_id": row["confirmation_id"]} for row in rows]


def build_plan(
    conn, *, sailing_code: str | None = None, departure: str | None = None,
    arrival: str | None = None, service_day=None, group_ids: list[int] | None = None,
    policy: str = "priority",
) -> dict:
    if policy not in POLICIES:
        raise DomainError(422, f"未知排法策略：{policy}（可选 priority/max_people/fifo）")
    sailing = resolve_sailing(
        conn, sailing_code=sailing_code, departure=departure,
        arrival=arrival, service_day=service_day,
    )
    if sailing["state"] != "scheduled":
        raise DomainError(409, f"班次 {sailing['code']} 已取消，不能作为复航首班安排")
    groups = load_route_groups(conn, sailing, group_ids)
    cap_total = sailing_capacity(sailing)
    used = used_capacity(conn, sailing["code"])
    remaining = Capacity(
        cap_total.people - used.people,
        cap_total.bicycles - used.bicycles,
        cap_total.cars - used.cars,
    )

    free_selection = optimize_selection(groups, remaining) if groups else Selection((), Capacity(0, 0, 0))
    fifo = fifo_selection(groups, remaining)

    anchor_feasible = bool(groups) and _fits(_need(groups[0]), remaining)
    anchored = (
        optimize_selection(groups, remaining, force_index=0)
        if groups and anchor_feasible else None
    )

    if policy == "max_people":
        chosen = free_selection
        active_policy = "max_people"
    elif policy == "fifo":
        chosen = fifo
        active_policy = "fifo"
    else:
        chosen = anchored if anchored is not None else free_selection
        active_policy = "priority" if anchored is not None else "priority-no-earliest-fit"

    chosen_set = set(chosen.indices)
    selected = []
    for order, index in enumerate(chosen.indices, start=1):
        group = groups[index]
        item = _group_public(group)
        item.update({
            "boarding_order": order,
            "allocation": {
                "passenger": group["people"],
                "cycle": group["bicycles"],
                "car": group["cars"],
            },
            "selection_reason": (
                "登记最早的一组，按“不耽误最早那组”优先整组保留"
                if index == 0 and active_policy.startswith("priority") and anchor_feasible
                else "在客位与各类车位余数内整组安排，同组人车同行"
            ),
        })
        selected.append(item)

    remaining_after = Capacity(
        remaining.people - chosen.totals.people,
        remaining.bicycles - chosen.totals.bicycles,
        remaining.cars - chosen.totals.cars,
    )

    left_behind = []
    for index, group in enumerate(groups):
        if index in chosen_set:
            continue
        reasons, codes, detail = shortfall_reasons(group, remaining_after)
        entry = _group_public(group)
        entry.update({
            "left": True,
            "reason_codes": codes,
            "reasons": reasons or ["本组未进入本次推荐名单"],
            "capacity_check": detail,
            "earliest_waiting": index == 0,
        })
        if index == 0 and not reasons:
            entry["reasons"] = ["最早登记组在当前排法下未被选中"]
        left_behind.append(entry)

    tradeoffs = []
    if anchored is not None and free_selection.indices != anchored.indices:
        free_summary = summarize_selection(groups, free_selection)
        anchor_summary = summarize_selection(groups, anchored)
        earliest = groups[0]
        tradeoffs.append({
            "type": "throughput_vs_earliest_wait",
            "earliest_group_id": earliest["id"],
            "earliest_seq": earliest["seq"],
            "earliest_utterance": earliest["utterance"],
            "chosen_plan": anchor_summary,
            "max_people_alternative": free_summary,
            "explanation": (
                f"纯按运量最大可安排 {free_selection.totals.people} 人"
                f"（序号 {free_summary['seqs']}），但会留下登记最早、等待最久的 "
                f"#{earliest['seq']} 组；按“能多带人又不耽误最早那组”优先，"
                f"本次先保留 #{earliest['seq']} 组，再在余数内求最大运量，"
                f"实际安排 {anchored.totals.people} 人（序号 {anchor_summary['seqs']}）。"
                "未选组的具体缺口见 left_behind。"
            ),
        })

    alternative_plans = {
        "priority": summarize_selection(groups, anchored or free_selection),
        "max_people": summarize_selection(groups, free_selection),
        "fifo": summarize_selection(groups, fifo),
    }

    message = _build_message(sailing, selected, left_behind, chosen, tradeoffs)

    return {
        "sailing": sailing,
        "route": {
            "departure": sailing["departure_dock"],
            "arrival": sailing["arrival_dock"],
            "departure_label": sailing.get("departure_label"),
            "arrival_label": sailing.get("arrival_label"),
        },
        "policy": active_policy,
        "requested_policy": policy,
        "capacity": cap_total.as_dict(),
        "used": used.as_dict(),
        "remaining": remaining.as_dict(),
        "selected": selected,
        "selected_group_ids": [item["group_id"] for item in selected],
        "totals": chosen.totals.as_dict(),
        "remaining_after": remaining_after.as_dict(),
        "left_behind": left_behind,
        "already_boarded": already_boarded(conn, sailing["code"]),
        "tradeoffs": tradeoffs,
        "alternative_plans": alternative_plans,
        "cancelled_sailings_on_route": cancelled_on_route(conn, sailing),
        "message": message,
    }


def _build_message(sailing: dict, selected: list[dict], left: list[dict],
                    selection: Selection, tradeoffs: list[dict]) -> str:
    route = f"{sailing['departure_dock']}→{sailing['arrival_dock']} {sailing['code']}"
    if not selected:
        if left:
            first = left[0]
            return (
                f"{route} 复航首班当前余数无法安排任何候补组："
                f"最早 #{first['seq']}（{first['utterance']}）{('；'.join(first['reasons']))}。"
            )
        return f"{route} 没有同航线的待安排候补组。"
    parts = [
        f"{route} 推荐上船 {selection.group_count} 组、共 {selection.totals.people} 人"
        f"（单车 {selection.totals.bicycles} 辆、汽车 {selection.totals.cars} 辆），"
        "同组人与车整组同行。"
    ]
    if left:
        names = "、".join(f"#{g['seq']}({g['utterance'][:12]})" for g in left[:5])
        reasons = "；".join(left[0]["reasons"][:2])
        parts.append(f"留下 {len(left)} 组：{names}；原因如 {reasons}。")
    if tradeoffs:
        parts.append(tradeoffs[0]["explanation"])
    return "".join(parts)


# ---------------------------------------------------------------------------
# Confirmation with idempotency and atomic capacity deduction
# ---------------------------------------------------------------------------

def canonical_request_hash(sailing_code: str, group_ids: list[int]) -> str:
    payload = json.dumps(
        {"sailing_code": sailing_code, "group_ids": sorted(group_ids)},
        ensure_ascii=False, sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _receipt(conn, confirmation: dict, *, replayed: bool) -> dict:
    sailing = resolve_sailing(conn, sailing_code=confirmation["sailing_code"])
    alloc_rows = conn.execute(
        """SELECT a.group_id, a.confirmation_id, a.people AS alloc_people,
                  a.bicycles AS alloc_bicycles, a.cars AS alloc_cars,
                  g.seq, g.utterance, g.departure_dock, g.arrival_dock,
                  g.people, g.bicycles, g.cars, g.state, g.confirmed_sailing_code
           FROM ferry_board_allocations a
           JOIN ferry_waitlist_groups g ON g.id = a.group_id
           WHERE a.confirmation_id = %s ORDER BY g.seq, g.id""",
        (confirmation["id"],),
    ).fetchall()
    groups = []
    for row in alloc_rows:
        item = dict(row)
        groups.append({
            "group_id": item["group_id"],
            "seq": item["seq"],
            "utterance": item["utterance"],
            "departure_dock": item["departure_dock"],
            "arrival_dock": item["arrival_dock"],
            "people": item["people"],
            "bicycles": item["bicycles"],
            "cars": item["cars"],
            "state": item["state"],
            "allocation": {
                "passenger": item["alloc_people"],
                "cycle": item["alloc_bicycles"],
                "car": item["alloc_cars"],
            },
        })
    used = used_capacity(conn, sailing["code"])
    cap = sailing_capacity(sailing)
    return {
        "confirmation_id": confirmation["id"],
        "idempotency_key": confirmation["idempotency_key"],
        "replayed": replayed,
        "sailing": sailing,
        "group_ids": [g["group_id"] for g in groups],
        "groups": groups,
        "totals": {
            "people": confirmation["people_total"],
            "bicycles": confirmation["cycle_total"],
            "cars": confirmation["car_total"],
        },
        "capacity": cap.as_dict(),
        "used_after": used.as_dict(),
        "remaining_after": Capacity(
            cap.people - used.people, cap.bicycles - used.bicycles, cap.cars - used.cars,
        ).as_dict(),
        "created_at": confirmation["created_at"],
    }


def get_confirmation_by_key(conn, key: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM ferry_board_confirmations WHERE idempotency_key=%s", (key,),
    ).fetchone()
    return dict(row) if row else None


def confirm_groups(
    conn, *, sailing_code: str, group_ids: list[int], idempotency_key: str | None,
    actor: int,
) -> dict:
    if not group_ids:
        raise DomainError(422, "请至少选择一个候补组别提交确认")
    ids = list(dict.fromkeys(int(gid) for gid in group_ids))
    key = (idempotency_key or "").strip() or f"auto-{uuid4().hex}"
    request_hash = canonical_request_hash(sailing_code, ids)

    # Single sailing-row lock serializes every confirmation against this trip,
    # so remainder checks and deductions cannot interleave into an overbooking.
    sailing_row = conn.execute(
        "SELECT * FROM ferry_sailings WHERE code=%s FOR UPDATE", (sailing_code,),
    ).fetchone()
    if sailing_row is None:
        raise DomainError(404, f"班次不存在：{sailing_code}")
    sailing = dict(sailing_row)
    if sailing["state"] != "scheduled":
        raise DomainError(409, f"班次 {sailing_code} 已取消，不能确认上船")

    existing = get_confirmation_by_key(conn, key)
    if existing is not None:
        if existing["request_hash"] != request_hash:
            raise DomainError(409, "该幂等键已用于不同的确认内容，拒绝重复提交")
        return _receipt(conn, existing, replayed=True)

    group_rows = conn.execute(
        "SELECT * FROM ferry_waitlist_groups WHERE id = ANY(%s) ORDER BY seq, id FOR UPDATE",
        (ids,),
    ).fetchall()
    groups = [dict(row) for row in group_rows]
    if len(groups) != len(ids):
        missing = sorted(set(ids) - {g["id"] for g in groups})
        raise DomainError(404, f"候补组别不存在：{missing}")
    for group in groups:
        if (group["departure_dock"], group["arrival_dock"]) != (
            sailing["departure_dock"], sailing["arrival_dock"]
        ):
            raise DomainError(
                409,
                f"组别 #{group['seq']} 与班次 {sailing_code} 航线不同，不能同船确认",
            )
        if group["state"] == "confirmed" or group["confirmed_sailing_code"] is not None:
            raise DomainError(
                409,
                f"组别 #{group['seq']} 已确认上船，同一组别不能占两遍",
            )

    used = used_capacity(conn, sailing_code)
    need = Capacity(
        sum(g["people"] for g in groups),
        sum(g["bicycles"] for g in groups),
        sum(g["cars"] for g in groups),
    )
    cap = sailing_capacity(sailing)
    over = []
    for field, label in (("people", "客位"), ("bicycles", "自行车位"), ("cars", "汽车位")):
        available = getattr(cap, field) - getattr(used, field)
        if getattr(need, field) > available:
            over.append(
                f"{label}余数不足：需 {getattr(need, field)}，仅剩 {available}"
            )
    if over:
        raise DomainError(409, "确认名单超出本班余数，未扣任何位：" + "；".join(over))

    confirmation = conn.execute(
        """INSERT INTO ferry_board_confirmations
               (idempotency_key, sailing_code, request_hash, actor,
                people_total, cycle_total, car_total)
           VALUES (%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (idempotency_key) DO NOTHING
           RETURNING *""",
        (key, sailing_code, request_hash, actor,
         need.people, need.bicycles, need.cars),
    ).fetchone()
    if confirmation is None:
        # Concurrent retry with the same key won the insert; replay its receipt.
        winner = get_confirmation_by_key(conn, key)
        if winner is not None and winner["request_hash"] == request_hash:
            return _receipt(conn, winner, replayed=True)
        raise DomainError(409, "幂等键冲突且请求内容不一致")
    confirmation = dict(confirmation)

    for group in groups:
        conn.execute(
            """INSERT INTO ferry_board_allocations
                   (confirmation_id, group_id, sailing_code, people, bicycles, cars)
               VALUES (%s,%s,%s,%s,%s,%s)""",
            (confirmation["id"], group["id"], sailing_code,
             group["people"], group["bicycles"], group["cars"]),
        )
        conn.execute(
            """UPDATE ferry_waitlist_groups
                  SET state='confirmed', confirmed_sailing_code=%s
                WHERE id=%s""",
            (sailing_code, group["id"]),
        )
    return _receipt(conn, confirmation, replayed=False)
