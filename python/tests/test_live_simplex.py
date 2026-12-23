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

def test_live_simplex_uses_contiguous_cheap_refill(tmp_path, monkeypatch):
    profile = tmp_path / "synthetic-profile.json"
    profile.write_text(json.dumps({f"{h:02d}:{m:02d}": 0.6 for h in range(24) for m in range(0, 60, 15)}))
    monkeypatch.setattr(simplex_live, "PROFILE", profile)

    for start, want in [(10.,100.),(77.,100.),(7.,100.)]:
        data = prices([55]*10+[240]*18+[110]*12)
        sample = {}
        fn = lambda p,n,s: simplex_plan(p,n,s,sample)
        out = rolling_schedule(data,NOW,start,REGISTERS,planner=fn)
        assert out and out["charge"] == ["00:15","02:45"], out
        assert sample['cheap_refill']['target_percent']==want, sample

    sample={}
    data=prices([55]*2+[240]*18)
    assert rolling_schedule(data,NOW,50,REGISTERS,planner=lambda p,n,s: simplex_plan(p,n,s,sample))
    assert 50 < sample['cheap_refill']['target_percent'] < 100
    flat = rolling_schedule(prices([129]*60),NOW,30,REGISTERS,planner=simplex_plan)
    assert flat and flat["charge"]==EMPTY["charge"] and flat["period2"]["charge"]==EMPTY["charge"], flat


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
