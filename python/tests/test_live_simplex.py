from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import json
from solax_optimizer.optimizer import Price
from solax_optimizer.rolling import rolling_schedule
from solax_optimizer.simplex_live import simplex_plan
from solax_optimizer import simplex_live

ZONE = ZoneInfo("Europe/Riga")
NOW = datetime(2026,12,18,0,tzinfo=ZONE)
Q = timedelta(minutes=15)
EMPTY = {"charge":["00:00","00:00"], "discharge":["00:00","00:00"]}
REGISTERS = {**EMPTY, "period2":{"enabled":False,**EMPTY}}

def prices(values):
    return [Price(NOW+(i+1)*Q, NOW+(i+2)*Q,x) for i,x in enumerate(values)]

def test_live_simplex_fills_when_economic_without_forcing_every_cheap_slot(tmp_path, monkeypatch):
    profile = tmp_path / "synthetic-profile.json"
    profile.write_text(json.dumps({f"{h:02d}:{m:02d}": 0.6 for h in range(24) for m in range(0, 60, 15)}))
    monkeypatch.setattr(simplex_live, "PROFILE", profile)
    data = prices([55]*10+[240]*18+[110]*12)
    for start in (10., 77., 7.):
        sample = {}
        fn = lambda p,n,s: simplex_plan(p,n,s,sample)
        plan = fn(data, NOW, start)
        assert sample['forecast_max_soc'] == 100., sample
        charges = [w for w in plan['windows'] if w['action'] == 'CHARGE']
        assert charges
        if start == 77.:
            hours = sum((datetime.fromisoformat(w['end']) - datetime.fromisoformat(w['start'])).total_seconds()/3600
                        for w in charges)
            assert hours < 2.5  # Do not keep charging after the economic need is satisfied.
        assert rolling_schedule(data,NOW,start,REGISTERS,planner=fn)

    sample = {}
    assert rolling_schedule(prices([55]*2+[240]*18),NOW,50,REGISTERS,
                            planner=lambda p,n,s: simplex_plan(p,n,s,sample))
    assert 50 < sample['forecast_max_soc'] < 100
    flat = rolling_schedule(prices([129]*60),NOW,30,REGISTERS,planner=simplex_plan)
    assert flat and flat["charge"]==EMPTY["charge"] and flat["period2"]["charge"]==EMPTY["charge"], flat


def test_expensive_evening_discharge_can_refill_in_later_cheaper_valley(tmp_path, monkeypatch):
    profile = tmp_path / "synthetic-profile.json"
    profile.write_text(json.dumps({f"{h:02d}:{m:02d}": 0.6 for h in range(24) for m in range(0, 60, 15)}))
    monkeypatch.setattr(simplex_live, "PROFILE", profile)
    now = NOW.replace(hour=20, minute=15)
    # Expensive evening, early refill opportunity, then a cheaper valley.
    values = [180]*8+[140]*7+[70]*5+[200]*8+[50]*9+[240]*40
    data = [Price(now+(i+1)*Q, now+(i+2)*Q, x) for i,x in enumerate(values)]
    sample = {}
    fn = lambda p,n,s: simplex_plan(p,n,s,sample)
    out = rolling_schedule(data,now,55.,REGISTERS,planner=fn)
    assert out and out['discharge'][0] == '20:30', out
    assert out['discharge'][1] >= '22:30', out  # Previously stopped at 21:00.
    assert sample['forecast_max_soc'] == 100., sample


def test_morning_peak_not_lost_after_cheap_hours_expire(tmp_path, monkeypatch):
    """Past published cheap prices must still inform the end-of-horizon value."""
    profile = tmp_path / "synthetic-profile.json"
    profile.write_text(json.dumps({f"{h:02d}:{m:02d}": 0.6
                                   for h in range(24) for m in range(0, 60, 15)}))
    monkeypatch.setattr(simplex_live, "PROFILE", profile)
    values = [100] * 32 + [200] * 64
    values[34] = 250  # 08:30 peak
    values[42] = 245  # 10:30 peak
    data = [Price(NOW + i * Q, NOW + (i + 1) * Q, value)
            for i, value in enumerate(values)]
    old = {**EMPTY, "period2": {"enabled": True, **EMPTY,
                                "discharge": ["08:30", "08:45"]}}
    for hour, minute in [(7, 45), (8, 15)]:
        now = NOW.replace(hour=hour, minute=minute, second=15)
        result = rolling_schedule(data, now, 98., old, planner=simplex_plan)
        assert result is not None
        pairs = [result["discharge"]]
        if result["period2"]["enabled"]:
            pairs.append(result["period2"]["discharge"])
        assert any(left <= "08:30" < "08:45" <= right for left, right in pairs), result


def test_expensive_evening_does_not_hold_almost_full_stock_forever(tmp_path, monkeypatch):
    profile = tmp_path / 'profile.json'
    profile.write_text(json.dumps({f'{h:02d}:{m:02d}': .6 for h in range(24) for m in range(0,60,15)}))
    monkeypatch.setattr(simplex_live, 'PROFILE', profile)
    values = [130] * 192
    values[24:34] = [50] * 10  # cheap published energy sufficient for refill
    values[72:96] = [140] * 24
    values[116:132] = [100] * 16
    values[136:184] = [146] * 48
    values[168] = 155
    values[-8:] = [90] * 8
    rows = [Price(NOW + i*Q, NOW + (i+1)*Q, x) for i,x in enumerate(values)]
    plan = simplex_plan(rows, NOW.replace(hour=18,second=15), 95.)
    duration = sum((datetime.fromisoformat(w['end']) - datetime.fromisoformat(w['start'])).total_seconds()/3600
                   for w in plan['windows'] if w['action']=='DISCHARGE')
    assert duration >= 3, plan
