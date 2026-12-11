"""HTTP 层：路由权限、两张交班单回查，以及两个管理员同时提交签字。"""
import threading

import fakeredis
import pytest
from fastapi.testclient import TestClient

from core import readiness
from core.db import transaction
from domain import helper_dispatch_store
from tests.conftest import (
    OVEN_A, OVEN_B, WORK_DAY, add_calibration, base_seed,
    five_tray_scenario_values, make_ready_handoff, recreate_database,
)


@pytest.fixture()
def client(monkeypatch):
    fake = fakeredis.FakeRedis()
    monkeypatch.setattr(readiness, "cache", fake)
    recreate_database()
    with transaction() as conn:
        base_seed(conn)
        a_values, b_values = five_tray_scenario_values()
        add_calibration(conn, OVEN_A, a_values, "CAL-A")
        add_calibration(conn, OVEN_B, b_values, "CAL-B")
        form_a = make_ready_handoff(conn, OVEN_A, "BAKE-A")
        form_b = make_ready_handoff(conn, OVEN_B, "BAKE-B")
    from main import app
    with TestClient(app) as test_client:
        yield test_client, form_a, form_b


def _token(client, username, password):
    response = client.post("/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


def test_http_create_sign_and_query_from_each_form(client):
    http, form_a, form_b = client
    operator = _token(http, "operator", "operator-pw")
    admin = _token(http, "admin", "admin-pw")

    payload = {
        "work_day": WORK_DAY.isoformat(),
        "first_handoff": form_a, "second_handoff": form_b,
        "first_estimate_min": 42, "second_estimate_min": 42,
    }
    created = http.post("/helper-dispatches", json=payload,
                        headers={"Authorization": f"Bearer {operator}"})
    assert created.status_code == 201, created.text
    batch_id = created.json()["id"]
    assert created.json()["chosen_oven_preview"] == OVEN_A

    signed = http.post(f"/helper-dispatches/{batch_id}/sign", json={"note": "甲炉晚场更多"},
                       headers={"Authorization": f"Bearer {admin}"})
    assert signed.status_code == 200, signed.text
    assert signed.json()["chosen_oven"] == OVEN_A

    # 批次查询与两张交班单各自的回查，指向同一去向。
    assert http.get(f"/helper-dispatches/{batch_id}",
                    headers={"Authorization": f"Bearer {admin}"}).json()["chosen_oven"] == OVEN_A
    for form_id in (form_a, form_b):
        via_form = http.get(f"/handoffs/{form_id}/helper-dispatch",
                            headers={"Authorization": f"Bearer {admin}"})
        assert via_form.status_code == 200
        assert via_form.json()["id"] == batch_id
        handoff = http.get(f"/handoffs/{form_id}",
                           headers={"Authorization": f"Bearer {admin}"})
        assert handoff.json()["helper_oven"] == OVEN_A
        assert handoff.json()["estimate_min"] == 42

    listing = http.get(f"/helper-dispatches?work_day={WORK_DAY.isoformat()}",
                       headers={"Authorization": f"Bearer {admin}"})
    assert listing.status_code == 200 and len(listing.json()) == 1


def test_http_estimate_outside_tolerance_rejected(client):
    http, form_a, form_b = client
    operator = _token(http, "operator", "operator-pw")
    response = http.post(
        "/helper-dispatches",
        json={"work_day": WORK_DAY.isoformat(), "first_handoff": form_a, "second_handoff": form_b,
              "first_estimate_min": 37, "second_estimate_min": 37},
        headers={"Authorization": f"Bearer {operator}"},
    )
    assert response.status_code == 409
    assert "deviates" in response.json()["detail"]


def test_http_roles_are_enforced(client):
    http, form_a, form_b = client
    viewer = _token(http, "viewer", "viewer-pw")
    admin = _token(http, "admin", "admin-pw")
    payload = {"work_day": WORK_DAY.isoformat(), "first_handoff": form_a,
               "second_handoff": form_b, "first_estimate_min": 42, "second_estimate_min": 42}
    # viewer 不能建批次。
    assert http.post("/helper-dispatches", json=payload,
                     headers={"Authorization": f"Bearer {viewer}"}).status_code == 403
    created = http.post("/helper-dispatches", json=payload,
                        headers={"Authorization": f"Bearer {_token(http, 'operator', 'operator-pw')}"})
    batch_id = created.json()["id"]
    # operator 不能签字。
    assert http.post(f"/helper-dispatches/{batch_id}/sign", json={"note": "越权"},
                     headers={"Authorization": f"Bearer {_token(http, 'operator', 'operator-pw')}"}
                     ).status_code == 403
    # 未认证拒绝。
    assert http.post("/helper-dispatches", json=payload).status_code == 401
    # admin 正常签字。
    assert http.post(f"/helper-dispatches/{batch_id}/sign", json={"note": "准予"},
                     headers={"Authorization": f"Bearer {admin}"}).status_code == 200


def test_http_concurrent_signatures_agree(client):
    http, form_a, form_b = client
    operator = _token(http, "operator", "operator-pw")
    admin = _token(http, "admin", "admin-pw")
    batch_id = http.post(
        "/helper-dispatches",
        json={"work_day": WORK_DAY.isoformat(), "first_handoff": form_a, "second_handoff": form_b,
              "first_estimate_min": 42, "second_estimate_min": 42},
        headers={"Authorization": f"Bearer {operator}"},
    ).json()["id"]

    barrier = threading.Barrier(2)
    results = []

    def sign():
        barrier.wait()
        results.append(http.post(
            f"/helper-dispatches/{batch_id}/sign", json={"note": "并发签字"},
            headers={"Authorization": f"Bearer {admin}"},
        ))

    threads = [threading.Thread(target=sign), threading.Thread(target=sign)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert len(results) == 2
    assert all(response.status_code == 200 for response in results)
    assert {response.json()["chosen_oven"] for response in results} == {OVEN_A}
    assert {response.json()["id"] for response in results} == {batch_id}
