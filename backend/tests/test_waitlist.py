"""End-to-end and concurrency tests for the waitlist boarding feature."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING

from core.db import transaction
from core.errors import DomainError
from domain import boarding

if TYPE_CHECKING:
    from fastapi.testclient import TestClient

STONE_E_ROUTE = {"departure": "SOUTH", "arrival": "STONE_E"}
SW_E_081 = "SW-E-081"  # 24 passenger seats, 5 bicycle spaces, 0 car spaces


def register(client: TestClient, headers: dict, utterance: str, **extra) -> dict:
    payload = {"utterance": utterance, "service_day": "2026-12-04"}
    payload.update(extra)
    response = client.post("/waitlist/registrations", json=payload, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["group"]


def recommend(client: TestClient, headers: dict, **payload) -> dict:
    response = client.post("/waitlist/recommendations", json=payload, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_prompt_example_parses_and_registers_in_order(client, operator_headers):
    g1 = register(client, operator_headers, "南岸去石港东，三个人带两辆单车")
    assert (g1["departure_dock"], g1["arrival_dock"]) == ("SOUTH", "STONE_E")
    assert (g1["people"], g1["bicycles"], g1["cars"]) == (3, 2, 0)
    assert g1["seq"] == 1
    assert g1["state"] == "waiting"

    g2 = register(client, operator_headers, "南岸去石港东，两个人带一辆自行车")
    assert (g2["people"], g2["bicycles"], g2["cars"]) == (2, 1, 0)
    assert g2["seq"] == 2

    listing = client.get("/waitlist", headers=operator_headers).json()
    assert [g["seq"] for g in listing["groups"]] == [1, 2]
    detail = client.get(f"/waitlist/registrations/{g1['id']}", headers=operator_headers)
    assert detail.status_code == 200
    assert detail.json()["group"]["utterance"] == "南岸去石港东，三个人带两辆单车"


def test_ambiguous_dock_needs_confirmation(client, operator_headers):
    response = client.post(
        "/waitlist/registrations",
        json={"utterance": "南岸去石港，三个人", "service_day": "2026-12-04"},
        headers=operator_headers,
    )
    assert response.status_code == 422
    assert "STONE_E" in response.text and "STONE_I" in response.text

    group = register(
        client, operator_headers, "南岸去石港，三个人", arrival="STONE_E",
    )
    assert group["arrival_dock"] == "STONE_E"


def test_unknown_dock_and_same_route_rejected(client, operator_headers):
    response = client.post(
        "/waitlist/registrations",
        json={"utterance": "从火星去石港东，两个人", "service_day": "2026-12-04"},
        headers=operator_headers,
    )
    assert response.status_code == 422

    response = client.post(
        "/waitlist/registrations",
        json={"utterance": "南岸去南岸，两个人", "service_day": "2026-12-04"},
        headers=operator_headers,
    )
    assert response.status_code == 422


def test_recommendation_priority_keeps_earliest_and_explains_dilemma(client, operator_headers):
    g1 = register(client, operator_headers, "南岸去石港东，三个人带两辆单车")   # (3,2,0) earliest
    g2 = register(client, operator_headers, "南岸去石港东，四个人带三辆单车")  # (4,3,0)
    g3 = register(client, operator_headers, "南岸去石港东，两个人带一辆汽车")    # (2,0,1) no car space on 081
    g4 = register(client, operator_headers, "南岸去石港东，五个人带一辆单车")   # (5,1,0)

    plan = recommend(client, operator_headers, sailing_code=SW_E_081)
    assert plan["policy"] == "priority"
    assert plan["selected_group_ids"] == [g1["id"], g4["id"]]
    assert [s["seq"] for s in plan["selected"]] == [1, 4]  # boarding order = registration order
    assert plan["totals"] == {"people": 8, "bicycles": 3, "cars": 0}
    assert plan["remaining_after"] == {"people": 16, "bicycles": 2, "cars": 0}

    left = {g["group_id"]: g for g in plan["left_behind"]}
    assert set(left) == {g2["id"], g3["id"]}
    g2_reason = " ".join(left[g2["id"]]["reasons"])
    assert "自行车位不足" in g2_reason and "需要 3" in g2_reason and "只剩 2" in g2_reason
    assert "cycle_capacity" in left[g2["id"]]["reason_codes"]
    g3_reason = " ".join(left[g3["id"]]["reasons"])
    assert "汽车位不足" in g3_reason
    assert "car_capacity" in left[g3["id"]]["reason_codes"]

    # The dilemma is reported explicitly: pure throughput would pick G2+G4 (9 people)
    # and leave the earliest group behind; the desk rule anchors G1.
    assert len(plan["tradeoffs"]) == 1
    tradeoff = plan["tradeoffs"][0]
    assert tradeoff["earliest_group_id"] == g1["id"]
    assert tradeoff["max_people_alternative"]["group_ids"] == [g2["id"], g4["id"]]
    assert tradeoff["max_people_alternative"]["totals"]["people"] == 9
    assert tradeoff["chosen_plan"]["group_ids"] == [g1["id"], g4["id"]]
    assert "最早" in tradeoff["explanation"] and "留下" in tradeoff["explanation"]

    # Alternative policies are available and deterministic.
    assert plan["alternative_plans"]["max_people"]["group_ids"] == [g2["id"], g4["id"]]
    assert plan["alternative_plans"]["fifo"]["group_ids"] == [g1["id"], g2["id"]]

    max_plan = recommend(client, operator_headers, sailing_code=SW_E_081, policy="max_people")
    assert max_plan["selected_group_ids"] == [g2["id"], g4["id"]]
    fifo_plan = recommend(client, operator_headers, sailing_code=SW_E_081, policy="fifo")
    assert fifo_plan["selected_group_ids"] == [g1["id"], g2["id"]]

    # Sailing-scoped GET alias works too.
    alias = client.get(f"/sailings/{SW_E_081}/recommendation", headers=operator_headers)
    assert alias.status_code == 200
    assert alias.json()["selected_group_ids"] == [g1["id"], g4["id"]]


def test_all_fitting_groups_are_recommended_without_left(client, operator_headers):
    g1 = register(client, operator_headers, "南岸去石港东，两个人带一辆单车")
    g2 = register(client, operator_headers, "南岸去石港东，一个人，不带车")
    plan = recommend(client, operator_headers, sailing_code=SW_E_081)
    assert plan["selected_group_ids"] == [g1["id"], g2["id"]]
    assert plan["left_behind"] == []
    assert plan["tradeoffs"] == []
    assert plan["totals"] == {"people": 3, "bicycles": 1, "cars": 0}
    assert "推荐上船 2 组、共 3 人" in plan["message"]


def test_route_based_resolution_picks_first_scheduled(client, operator_headers):
    register(client, operator_headers, "南岸去石港东，三个人带两辆单车")
    response = client.get(
        "/waitlist/resumption",
        params={"departure": "SOUTH", "arrival": "STONE_E", "service_day": "2026-12-04"},
        headers=operator_headers,
    )
    assert response.status_code == 200
    assert response.json()["first_scheduled_sailing"]["code"] == "SW-E-000"

    plan = recommend(
        client, operator_headers,
        departure="SOUTH", arrival="STONE_E", service_day="2026-12-04",
    )
    # SW-E-000 has zero bicycle spaces, so the bike group cannot be anchored/selected.
    assert plan["sailing"]["code"] == "SW-E-000"
    assert plan["selected"] == []
    assert plan["left_behind"][0]["group_id"] and "自行车位不足" in " ".join(
        plan["left_behind"][0]["reasons"])


def test_confirm_is_atomic_and_idempotent_on_retry(client, operator_headers):
    g1 = register(client, operator_headers, "南岸去石港东，三个人带两辆单车")
    g2 = register(client, operator_headers, "南岸去石港东，两个人带一辆单车")

    payload = {"sailing_code": SW_E_081, "group_ids": [g1["id"], g2["id"]],
               "idempotency_key": "receipt-key-001"}
    first = client.post("/waitlist/confirmations", json=payload, headers=operator_headers)
    assert first.status_code == 200, first.text
    receipt = first.json()
    assert receipt["replayed"] is False
    assert receipt["confirmation_id"] >= 1
    assert receipt["group_ids"] == [g1["id"], g2["id"]]
    assert receipt["totals"] == {"people": 5, "bicycles": 3, "cars": 0}
    assert receipt["remaining_after"] == {"people": 19, "bicycles": 2, "cars": 0}

    # Retry without the receipt: same key replays the same receipt, no extra deduction.
    retry = client.post("/waitlist/confirm", json=payload, headers=operator_headers)
    assert retry.status_code == 200, retry.text
    replay = retry.json()
    assert replay["replayed"] is True
    assert replay["confirmation_id"] == receipt["confirmation_id"]
    assert replay["remaining_after"] == receipt["remaining_after"]

    # Header-carried key works as well and retrieves the same receipt.
    header_retry = client.post(
        "/waitlist/confirmations",
        json={"sailing_code": SW_E_081, "group_ids": [g1["id"], g2["id"]]},
        headers={**operator_headers, "Idempotency-Key": "receipt-key-001"},
    )
    assert header_retry.status_code == 200
    assert header_retry.json()["confirmation_id"] == receipt["confirmation_id"]

    by_key = client.get("/waitlist/receipts/receipt-key-001", headers=operator_headers)
    assert by_key.status_code == 200
    assert by_key.json()["confirmation_id"] == receipt["confirmation_id"]
    by_id = client.get(f"/waitlist/confirmations/{receipt['confirmation_id']}",
                       headers=operator_headers)
    assert by_id.status_code == 200

    # Same key with a different body is rejected.
    conflict = client.post(
        "/waitlist/confirmations",
        json={"sailing_code": SW_E_081, "group_ids": [g1["id"]],
              "idempotency_key": "receipt-key-001"},
        headers=operator_headers,
    )
    assert conflict.status_code == 409

    # Groups are now confirmed and excluded from new recommendations; capacity reflects them.
    plan = recommend(client, operator_headers, sailing_code=SW_E_081)
    assert plan["selected"] == []
    assert [g["group_id"] for g in plan["already_boarded"]] == [g1["id"], g2["id"]]
    assert plan["remaining"] == {"people": 19, "bicycles": 2, "cars": 0}

    detail = client.get(f"/waitlist/registrations/{g1['id']}", headers=operator_headers).json()["group"]
    assert detail["state"] == "confirmed"
    assert detail["confirmed_sailing_code"] == SW_E_081


def test_confirm_rejects_oversell_and_cross_route(client, operator_headers):
    car_group = register(client, operator_headers, "南岸去石港东，两个人带一辆汽车")
    response = client.post(
        "/waitlist/confirmations",
        json={"sailing_code": SW_E_081, "group_ids": [car_group["id"]],
              "idempotency_key": "oversell-key"},
        headers=operator_headers,
    )
    assert response.status_code == 409
    assert "汽车位余数不足" in response.json()["detail"]

    island_group = register(client, operator_headers, "南岸去石港岛码头，两个人")
    cross = client.post(
        "/waitlist/confirmations",
        json={"sailing_code": SW_E_081, "group_ids": [island_group["id"]],
              "idempotency_key": "cross-route-key"},
        headers=operator_headers,
    )
    assert cross.status_code == 409
    assert "航线不同" in cross.json()["detail"]

    missing = client.post(
        "/waitlist/confirmations",
        json={"sailing_code": SW_E_081, "group_ids": [999999],
              "idempotency_key": "missing-key"},
        headers=operator_headers,
    )
    assert missing.status_code == 404

    unknown_sailing = client.post(
        "/waitlist/confirmations",
        json={"sailing_code": "NOPE-000", "group_ids": [car_group["id"]],
              "idempotency_key": "unknown-sailing"},
        headers=operator_headers,
    )
    assert unknown_sailing.status_code == 404


def test_permissions_and_authentication(client, viewer_headers):
    # Viewer may read recommendations but not register/confirm.
    readable = client.get("/waitlist/registrations", headers=viewer_headers)
    assert readable.status_code == 200
    forbidden = client.post(
        "/waitlist/registrations",
        json={"utterance": "南岸去石港东，两个人"},
        headers=viewer_headers,
    )
    assert forbidden.status_code == 403
    confirm_forbidden = client.post(
        "/waitlist/confirmations",
        json={"sailing_code": SW_E_081, "group_ids": [1]},
        headers=viewer_headers,
    )
    assert confirm_forbidden.status_code == 403

    unauth = client.get("/waitlist/registrations")
    assert unauth.status_code == 401
    unauth_post = client.post(
        "/waitlist/recommendations", json={"sailing_code": SW_E_081})
    assert unauth_post.status_code == 401


def test_validation_errors(client, operator_headers):
    too_short = client.post(
        "/waitlist/registrations", json={"utterance": "南"}, headers=operator_headers)
    assert too_short.status_code == 422
    bad_code = client.post(
        "/waitlist/registrations",
        json={"utterance": "南岸去石港东，两个人", "arrival": "lowercase"},
        headers=operator_headers,
    )
    assert bad_code.status_code == 422
    empty_confirm = client.post(
        "/waitlist/confirmations",
        json={"sailing_code": SW_E_081, "group_ids": []},
        headers=operator_headers,
    )
    assert empty_confirm.status_code == 422
    bad_policy = client.post(
        "/waitlist/recommendations",
        json={"sailing_code": SW_E_081, "policy": "random"},
        headers=operator_headers,
    )
    assert bad_policy.status_code == 422


# ---------------------------------------------------------------------------
# Concurrency at the transaction layer (same code path as the HTTP route)
# ---------------------------------------------------------------------------

def _confirm_thread(sailing, ids, key, actor, barrier, results, index):
    barrier.wait()
    try:
        with transaction() as conn:
            receipt = boarding.confirm_groups(
                conn, sailing_code=sailing, group_ids=ids,
                idempotency_key=key, actor=actor,
            )
        results[index] = ("ok", receipt["confirmation_id"], receipt["replayed"])
    except DomainError as exc:
        results[index] = ("err", exc.status, exc.detail)
    except Exception as exc:  # pragma: no cover - surfaced if locking breaks
        results[index] = ("exc", type(exc).__name__, str(exc))


def test_concurrent_same_key_confirmation_dedupes(client, operator_headers, operator_id, db):
    g1 = register(client, operator_headers, "南岸去石港东，三个人带两辆单车")
    g2 = register(client, operator_headers, "南岸去石港东，两个人带一辆单车")
    ids = [g1["id"], g2["id"]]
    n = 6
    barrier = threading.Barrier(n)
    results: list = [None] * n
    threads = [
        threading.Thread(
            target=_confirm_thread,
            args=(SW_E_081, ids, "race-same-key", operator_id, barrier, results, i),
        )
        for i in range(n)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    oks = [r for r in results if r and r[0] == "ok"]
    assert len(oks) == n, results
    confirmation_ids = {r[1] for r in oks}
    assert len(confirmation_ids) == 1
    assert sum(1 for r in oks if r[2] is False) == 1
    assert sum(1 for r in oks if r[2] is True) == n - 1

    alloc_count = db.execute(
        "SELECT count(*) FROM ferry_board_allocations WHERE group_id = ANY(%s)", (ids,),
    ).fetchone()[0]
    assert alloc_count == 2
    totals = db.execute(
        "SELECT COALESCE(SUM(people),0), COALESCE(SUM(bicycles),0), COALESCE(SUM(cars),0) "
        "FROM ferry_board_allocations WHERE sailing_code=%s", (SW_E_081,),
    ).fetchone()
    assert tuple(totals) == (5, 3, 0)


def test_concurrent_distinct_keys_same_group_occupies_once(client, operator_headers, operator_id, db):
    g1 = register(client, operator_headers, "南岸去石港东，三个人带两辆单车")
    g2 = register(client, operator_headers, "南岸去石港东，两个人带一辆单车")
    ids = [g1["id"], g2["id"]]
    n = 8
    barrier = threading.Barrier(n)
    results: list = [None] * n
    threads = [
        threading.Thread(
            target=_confirm_thread,
            args=(SW_E_081, ids, f"race-distinct-key-{i}", operator_id, barrier, results, i),
        )
        for i in range(n)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    oks = [r for r in results if r and r[0] == "ok"]
    conflicts = [r for r in results if r and r[0] == "err" and r[1] == 409]
    assert len(oks) == 1, results
    assert len(conflicts) == n - 1, results
    alloc_count = db.execute(
        "SELECT count(*) FROM ferry_board_allocations WHERE group_id = ANY(%s)", (ids,),
    ).fetchone()[0]
    assert alloc_count == 2


def test_concurrent_car_space_race_never_oversells(client, operator_headers, operator_id, db):
    # WT-E-094 (WEST->STONE_E) has exactly 1 car space; six one-car groups race.
    group_ids = []
    for i in range(6):
        group = register(
            client, operator_headers, f"白汐去石港东，一个人带一辆汽车（第{i + 1}组）",
        )
        group_ids.append(group["id"])

    n = 6
    barrier = threading.Barrier(n)
    results: list = [None] * n
    threads = [
        threading.Thread(
            target=_confirm_thread,
            args=("WT-E-094", [group_ids[i]], f"car-race-key-{i}", operator_id,
                  barrier, results, i),
        )
        for i in range(n)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    oks = [r for r in results if r and r[0] == "ok"]
    errs = [r for r in results if r and r[0] == "err"]
    assert len(oks) == 1, results
    assert len(errs) == 5
    used_cars = db.execute(
        "SELECT COALESCE(SUM(cars),0) FROM ferry_board_allocations WHERE sailing_code='WT-E-094'",
    ).fetchone()[0]
    assert used_cars == 1
    used_people = db.execute(
        "SELECT COALESCE(SUM(people),0) FROM ferry_board_allocations WHERE sailing_code='WT-E-094'",
    ).fetchone()[0]
    assert used_people == 1


def test_path_aliases_all_work(client, operator_headers):
    group = register(client, operator_headers, "南岸去石港东，一个人带一辆单车")
    get_alias = client.get(
        "/waitlist/recommend", params={"sailing_code": SW_E_081}, headers=operator_headers)
    assert get_alias.status_code == 200
    assert group["id"] in get_alias.json()["selected_group_ids"]

    confirm_alias = client.post(
        f"/waitlist/groups/{group['id']}/confirm",
        json={"sailing_code": SW_E_081, "idempotency_key": "group-alias-key"},
        headers=operator_headers,
    )
    assert confirm_alias.status_code == 200, confirm_alias.text
    assert confirm_alias.json()["group_ids"] == [group["id"]]

    post_root = client.post(
        "/waitlist", json={"utterance": "南岸去石港东，一个人"}, headers=operator_headers)
    assert post_root.status_code == 201


def test_alternate_payload_names_and_facade(client, operator_headers):
    from domain import waitlist as waitlist_facade

    assert callable(waitlist_facade.recommend)
    assert callable(waitlist_facade.confirm)
    g1 = register(client, operator_headers, "南岸去石港东，一个人带一辆单车")
    g2 = register(client, operator_headers, "南岸去石港东，两个人")

    # GET alias query parameter `sailing`.
    via_query = client.get(
        "/waitlist/recommend", params={"sailing": SW_E_081}, headers=operator_headers)
    assert via_query.status_code == 200
    assert set(via_query.json()["selected_group_ids"]) == {g1["id"], g2["id"]}

    # Confirm payload using `groups` instead of `group_ids`.
    response = client.post(
        "/waitlist/confirmations",
        json={"sailing_code": SW_E_081, "groups": [g1["id"], g2["id"]],
              "confirm_key": "alias-field-key"},
        headers=operator_headers,
    )
    assert response.status_code == 200, response.text
    assert response.json()["group_ids"] == [g1["id"], g2["id"]]

    # Retry via the alternate `confirm_key` body field replays.
    retry = client.post(
        "/waitlist/confirm",
        json={"sailing_code": SW_E_081, "groups": [g1["id"], g2["id"]],
              "confirm_key": "alias-field-key"},
        headers=operator_headers,
    )
    assert retry.status_code == 200
    assert retry.json()["replayed"] is True


def test_app_exposes_waitlist_routes(client):
    paths = {route.path for route in client.app.routes}
    for expected in (
        "/waitlist/registrations",
        "/waitlist/recommendations",
        "/waitlist/recommend",
        "/waitlist/confirmations",
        "/waitlist/receipts/{idempotency_key}",
        "/waitlist/groups/{group_id}/confirm",
        "/sailings/{sailing_code}/recommendation",
        "/sailings/{sailing_code}/confirm",
    ):
        assert expected in paths, expected
