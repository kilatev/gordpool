from copy import deepcopy
import json

import pytest
from fastapi.testclient import TestClient

from solax_optimizer.api import create_app


@pytest.fixture
def request_body():
    return {
        "battery": {"capacity_kwh": 10, "start_pct": 10, "end_pct": 10,
                    "round_trip_efficiency": 1},
        "slots": [
            {"start": "2026-12-11T00:00:00+02:00", "minutes": 15,
             "net_load_kwh": 1, "import_eur_kwh": .10},
            {"start": "2026-12-11T00:15:00+02:00", "minutes": 15,
             "net_load_kwh": 1, "import_eur_kwh": .40},
        ],
    }


def test_simplex_is_read_only(tmp_path, monkeypatch, request_body):
    monkeypatch.setenv("REPORT_ALLOWED_USERS", "owner@example.test")
    path = tmp_path / "nonexistent.json"
    with TestClient(create_app(path)) as client:
        url = "/v1/plan/simplex"
        assert client.post(url, json=request_body).status_code == 403
        response = client.post(url, json=request_body, headers={"Tailscale-User-Login":"owner@example.test"})
        assert response.status_code == 200, response.text
        plan = response.json()
        assert plan["executable"] is False
        assert plan["solver"] == "highs-ds"
        assert plan["cost_eur"] == pytest.approx(.23)
        assert plan["slots"][1]["discharge_to_home_kwh"] == pytest.approx(1)
        assert plan["slots"][-1]["end_soc_pct"] == pytest.approx(10)
    assert not path.exists()


def test_simplex_reads_snapshot_but_validates_timeline(tmp_path, request_body):
    path = tmp_path / "prices.json"
    state = {"fetched_at":"2026-12-10T12:00:00Z", "warnings":[], "prices":[
        {"start":"2026-12-10T22:00:00Z", "end":"2026-12-10T22:15:00Z", "eur_mwh":100},
        {"start":"2026-12-10T22:15:00Z", "end":"2026-12-10T22:30:00Z", "eur_mwh":400}]}
    path.write_text(json.dumps(state))
    body = deepcopy(request_body)
    for slot in body["slots"]:
        del slot["import_eur_kwh"]
    with TestClient(create_app(path)) as client:
        url = "/v1/plan/simplex"
        response = client.post(url, json=body)
        assert response.status_code == 200, response.text
        assert response.json()["price_source"] == "gordpool_snapshot"
        body["slots"][1]["start"] = "2026-12-11T00:30:00+02:00"
        assert client.post(url, json=body).status_code == 422
    assert json.loads(path.read_text()) == state
