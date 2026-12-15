from datetime import datetime, timedelta, timezone
from itertools import product

from fastapi.testclient import TestClient
import pytest

from solax_optimizer.api import create_app
from solax_optimizer.tournament import MODES, _objective, plan, window_counts


def profile(n=16):
    now = datetime(2026, 12, 14, tzinfo=timezone.utc)
    return [dict(start=(now+timedelta(minutes=15*i)).isoformat(), hours=.25, minutes=15,
                 net_load_kwh=.7, pv_surplus_kwh=0.,
                 import_eur_kwh=.10 if 1 <= i < n//2 else .35) for i in range(n)]


CFG = dict(capacity_kwh=14., min_pct=10., max_pct=100., charge_kw=6.5,
           discharge_kw=5., round_trip_efficiency=.85, wear_eur_kwh=.03, switch_eur=.04,
           max_windows=2, start_pct=25., end_pct=25.)


@pytest.mark.parametrize("kind", ["milp", "dynamic", "valleys"])
def test_endpoint_moves_charge_to_cheap_block_and_does_not_export(tmp_path, kind):
    client = TestClient(create_app(tmp_path/"prices.json"))
    slots = profile()
    res = client.post("/v1/plan/"+kind, json=dict(battery=CFG, slots=slots, locked_modes=["HOLD"]))
    assert res.status_code == 200, res.text
    result = res.json()
    assert result["executable"] is False
    assert result["slots"][0]["action"] == "HOLD"
    assert sum(s["grid_charge_kwh"] for s in result["slots"][1:8]) > 1
    assert sum(s["discharge_to_home_kwh"] for s in result["slots"][8:]) > 1
    assert max(window_counts([s["action"] for s in result["slots"]])) <= 2
    for slot in result["slots"]:
        assert 10-1e-8 <= slot["end_soc_pct"] <= 100+1e-8
        assert 0 <= slot["grid_import_kwh"] and slot["discharge_to_home_kwh"] <= .7
    assert result["cost_eur"] < sum(s["net_load_kwh"] * s["import_eur_kwh"] for s in slots)
    slots[0]["minutes"] = 5
    assert client.post("/v1/plan/"+kind,json=dict(battery=CFG,slots=slots)).status_code == 422


@pytest.mark.parametrize("kind", ["milp", "dynamic", "valleys"])
def test_locked_full_permission_clips_to_real_headroom(kind):
    result = plan(kind, profile(2), dict(CFG, start_pct=98.), prefix=["CHARGE"])
    assert result["slots"][0]["end_soc_pct"] == pytest.approx(100.)
    assert 0 < result["slots"][0]["grid_charge_kwh"] < 6.5*.25


def test_milp_matches_exhaustive_executable_modes():
    rows = profile(5)
    rows[2].update(net_load_kwh=0., pv_surplus_kwh=.8)
    cfg = dict(CFG, max_windows=1, terminal_eur_kwh=.15)
    candidates = (s for s in product(MODES, repeat=5)
                  if s[0]=="HOLD" and max(window_counts(s))<=1)
    brute = min(_objective(rows,cfg,s,"HOLD") for s in candidates)
    assert plan("milp", rows, cfg, prefix=["HOLD"])["objective_eur"] == pytest.approx(brute, abs=.001)


def test_replay_calls_all_five_api_paths(tmp_path):
    from solax_optimizer.tournament_replay import compare_day, METHODS

    rows = profile(9)
    for r in rows:
        r.update(spot_eur_mwh=(r["import_eur_kwh"]/1.21 - .03962)/.995*1000)
    rows[1]["soc"] = 25.
    result = compare_day(TestClient(create_app(tmp_path/"prices.json")), rows,
                         [datetime.fromisoformat(r["start"]) for r in rows], 1, len(rows), CFG)
    assert set(result) == set(METHODS)
    assert all(r["start_soc_pct"] == 25. and r["api_errors"] == 0 for r in result.values())


def test_continuous_replay_keeps_inventory_and_schedule_across_boundary(tmp_path):
    from solax_optimizer.tournament_replay import compare_day, METHODS

    rows = profile(15)
    boundary = datetime(2026, 12, 14, 15, tzinfo=timezone.utc)  # 17:00 Riga
    times = [boundary + timedelta(minutes=15*(i-7)) for i in range(len(rows))]
    for r, t in zip(rows, times, strict=True):
        r.update(start=t.isoformat(), spot_eur_mwh=(r["import_eur_kwh"]/1.21 - .03962)/.995*1000)
    rows[1]["soc"] = 25.
    rows[7]["soc"] = 99.  # production's SOC must not reset any of the simulated batteries
    client = TestClient(create_app(tmp_path/"prices.json"))
    uninterrupted, split = {}, {}
    total = compare_day(client, rows, times, 1, len(rows), CFG, uninterrupted)
    before = compare_day(client, rows, times, 1, 7, CFG, split)
    after = compare_day(client, rows, times, 7, len(rows), CFG, split)
    for name in METHODS:
        assert after[name]["start_soc_pct"] == before[name]["soc"]
        assert after[name]["start_soc_pct"] != 99.
        assert before[name]["raw_cost_eur"]+after[name]["raw_cost_eur"] == pytest.approx(total[name]["raw_cost_eur"])
        assert after[name]["soc"] == pytest.approx(total[name]["soc"])
    assert split == uninterrupted
    with pytest.raises(ValueError, match="checkpoint does not meet"):
        compare_day(client, rows, times, 8, len(rows), CFG, split)
