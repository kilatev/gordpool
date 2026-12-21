import asyncio, copy, fcntl, json, os, re, subprocess, sys, traceback
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from collections import Counter
from time import monotonic, sleep
from pathlib import Path
import pilot as p
from solax_optimizer import solax_charge as ui
from solax_optimizer.rolling import rolling_schedule
from solax_optimizer.simplex_live import simplex_plan
from solax_optimizer.solax_clock import clock_slot, observe_clock, read_clock, shift_schedule

STATE=Path("continuous-state.json")
SAMPLE=Path("continuous-sample.json")
KEYS=(("charge",0),("charge",1),("discharge",0),("discharge",1),
      ("enabled",None),("charge",0),("charge",1),("discharge",0),("discharge",1))
def flatten(s):
    a=s["period2"]
    return tuple(s["charge"]+s["discharge"]+[a["enabled"]]+a["charge"]+a["discharge"])
def expand(x):
    return {"charge":list(x[:2]),"discharge":list(x[2:4]),
            "period2":{"enabled":x[4],"charge":list(x[5:7]),"discharge":list(x[7:])}}
def active(s, now, offset):
    return p.active(shift_schedule(s,-offset),now,300)

def valid(s, now, offset=0):
    try:
        p._scheduled_windows(shift_schedule(s,-offset),now-timedelta(days=1),now+timedelta(days=2),p.ZONE.key)
        return True
    except ValueError:
        return False
def safe_order(old,target,now,allow_overlap=False,offset=0):
    old,target=flatten(old),flatten(target)
    @lru_cache(None)
    def visit(x):
        if x==target: return ()
        for i,v in enumerate(target):
            if x[i]==v or (i>4 and not x[4]): continue
            if i==4 and not v and x[5:]!=target[5:]: continue
            y=x[:i]+(v,)+x[i+1:]
            state=expand(y)
            if active(state,now,offset) or (not allow_overlap and not valid(state,now,offset)): continue
            tail=visit(y)
            if tail is not None: return (i,)+tail
        return None
    return visit(old) if valid(expand(old),now,offset) and valid(expand(target),now,offset) else None

def atomic(path,data):
    temp=path.with_suffix(".tmp")
    temp.write_text(json.dumps(data,ensure_ascii=False)+"\n")
    temp.replace(path)
def load(path):
    return json.loads(path.read_text()) if path.exists() else {}
def stamp(): return datetime.now(p.ZONE)
def log_read(stage, started, **details):
    row={"time":stamp().isoformat(),"stage":stage,"ms":round((monotonic()-started)*1000),**details}
    print("GORDPOOL_SOLAX_READ",json.dumps(row),flush=True)

def read_step(stage, fn, *args, **kwargs):
    started=monotonic()
    try:
        result=fn(*args,**kwargs)
    except Exception as exc:
        log_read(stage,started,outcome=type(exc).__name__)
        raise
    log_read(stage,started,outcome="ok")
    return result

def reload_with_diagnostics(page):
    started=monotonic()
    milestones={}
    pending=Counter()
    failure=Counter()
    http_error=Counter()
    def elapsed(event):
        milestones[event]=round((monotonic()-started)*1000)
    def request(req):
        pending[req.resource_type]+=1
    def finished(req):
        if pending[req.resource_type]>0:
            pending[req.resource_type]-=1
    def failed(req):
        finished(req)
        # Keep browser network codes only, never URL, headers, body, or raw exception.
        code=req.failure or ""
        if not re.fullmatch(r"net::ERR_[A-Z0-9_]{1,60}",code):
            code="other"
        failure[(req.resource_type,code)]+=1
    def response(resp):
        kind=resp.request.resource_type
        if kind=="document" or resp.status>=400:
            http_error[(kind,resp.status)]+=1
    listeners={"domcontentloaded":lambda: elapsed("domcontentloaded"),
               "load":lambda: elapsed("load"),
               "request":request,"requestfinished":finished,
               "requestfailed":failed,"response":response}
    for event, callback in listeners.items():
        page.on(event,callback)
    outcome="ok"
    try:
        return ui.reload_settings(page)
    except Exception as exc:
        outcome=type(exc).__name__
        raise
    finally:
        for event, callback in listeners.items():
            page.remove_listener(event,callback)
        log_read("reload",started,outcome=outcome,milestones_ms=milestones,
                 pending=dict(+pending),
                 responses=[[kind,status,n] for (kind,status),n in http_error.most_common(10)],
                 failures=[[kind,code,n] for (kind,code),n in failure.most_common(10)])

def fresh(serial, browser=None, clock=False):
    if browser is None:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            return fresh(serial,read_step("browser_attach",pw.chromium.connect_over_cdp,p.CDP,timeout=15000),clock=clock)
    try:
        page=read_step("settings_before_reload",ui.open_user_settings,browser,serial,login=True)
    except AssertionError:
        # A stale Settings tab can show empty time fields until reloaded.
        pages=[page for context in browser.contexts for page in context.pages
               if ui.is_settings_url(page.url)]
        if len(pages)!=1:
            raise
        page=pages[0]
    reload_with_diagnostics(page)
    page=read_step("settings_after_reload",ui.open_user_settings,browser,serial,login=True)
    def read_fields():
        labels=ui.period_labels(1)
        vals=[ui.time_value(ui.field(page,k).get_by_role("textbox").input_value()) for k in labels]
        a,b,c,d=ui.second_period_values(page)
        return {"charge":vals[:2],"discharge":vals[2:],
                "period2":{"enabled":ui.second_period_enabled(page),"charge":[a,b],"discharge":[c,d]}}
    schedule=read_step("read_fields",read_fields)
    if not clock:
        return schedule
    try:
        device=read_step("device_clock",read_clock,page)
    except Exception:
        device=None
    return schedule,device

RETRY_DELAYS=(5,10,20)
RETRY_BUDGET=150  # Do not start retries late in the 240-second service budget.

def solax_retryable(exc):
    from playwright.sync_api import Error as BrowserError
    return isinstance(exc,(BrowserError,TimeoutError,ConnectionError)) or (
        type(exc) is RuntimeError and str(exc).startswith((
            "SolaX did not open Remote Settings", "Remote Settings did not load",
            "User Settings did not load", "Could not read the saved Period2",
            "Could not identify one valid SOC", "Period2 Function save did not persist",
            "field did not persist",
        )))

def retry_solax(sample):
    deadline=monotonic()+RETRY_BUDGET
    waits=iter(RETRY_DELAYS)
    def run(stage,attempt):
        while True:
            try:
                return attempt()
            except Exception as exc:
                if not solax_retryable(exc):
                    raise
                delay=next(waits,None)
                if delay is None or monotonic()+delay>=deadline:
                    raise
                record={"stage":stage,"delay_seconds":delay,"error":type(exc).__name__}
                sample.setdefault("retries",[]).append(record)
                print("GORDPOOL_SOLAX_RETRY",json.dumps(record),flush=True)
                sleep(delay)
                if monotonic()>=deadline:
                    raise
    return run

def verified_step(read, write, before, after, guard, retry, stage):
    attempted=False
    def attempt():
        nonlocal attempted
        saved=read()
        if attempted and saved==after:
            return  # The first click saved successfully; only its response was lost.
        if saved!=before:
            raise ValueError("schedule changed before step")
        guard()
        attempted=True
        try:
            write()
        except Exception:
            saved=read()
            if saved==after:
                return
            if saved!=before:
                raise ValueError("unexpected schedule after uncertain save")
            raise
        saved=read()
        if saved==before:
            raise RuntimeError("field did not persist")
        if saved!=after:
            raise ValueError("unexpected schedule after save")
    retry(stage,attempt)

def operate(serial,old,target,order,repair=False,sample=None,offset=0,retry=None):
    from playwright.sync_api import sync_playwright
    if retry is None:
        retry=retry_solax(sample if sample is not None else {})
    x=flatten(old)
    wanted=flatten(target)
    with sync_playwright() as pw:
        browser=retry("write_browser_attach",lambda: pw.chromium.connect_over_cdp(p.CDP,timeout=15000))
        def read(): return fresh(serial,browser)
        for i in order:
            next_x=x[:i]+(wanted[i],)+x[i+1:]
            before,after=expand(x),expand(next_x)
            def guard(log_overlap=False):
                now=stamp()
                if not repair and (active(before,now,offset) or active(after,now,offset)):
                    raise ValueError("active or imminent window at write time")
                if log_overlap and not valid(after,now,offset):
                    if sample is not None:
                        sample.setdefault("transient_overlap_steps",[]).append(i)
                    print("GORDPOOL_TRANSITION_WARNING",json.dumps({"time":now.isoformat(),
                          "step":i,"reason":"transient_window_overlap"}),flush=True)
            def write():
                page=ui.open_user_settings(browser,serial)
                if i==4:
                    guard(log_overlap=True)
                    ui.save_second_function(page,serial,next_x[i])
                else:
                    n=1 if i<4 else 2
                    ui.open_period(page,serial,period_number=n)
                    guard(log_overlap=True)
                    ui.set_time(page,ui.period_labels(n)[i if n==1 else i-5],next_x[i])
            verified_step(read,write,before,after,guard,retry,f"save_field_{i}")
            x=next_x
        if expand(x)!=target or retry("final_readback",read)!=target:
            raise ValueError("final schedule mismatch")

def check(serial, sample):
    retry=retry_solax(sample)
    now=stamp()
    s=load(STATE)
    slot=clock_slot(now)
    if s.get("clock_slot")!=slot:
        live,device=retry("read_clock_settings",lambda: fresh(serial,clock=True))
        s["clock_slot"]=slot
        atomic(STATE,s)
        now=stamp()
        previous=s.get("clock_offset_minutes")
        observation,_=observe_clock(device,now,None) if device else (None,False)
        sample["clock_check"]="unavailable" if not observation else "unchanged"
        if device:
            sample["inverter_clock"]=device.isoformat()
        if observation and (observation["offset_minutes"]!=previous or s.get("clock_hold")):
            s["clock_hold"]=True
            atomic(STATE,s)
            # A second advancing read is needed only for a new offset.
            # Wait across a minute boundary, not on normal 15-minute cycles.
            sleep(65)
            live,device=retry("confirm_clock_settings",lambda: fresh(serial,clock=True))
            now=stamp()
            second,confirmed=observe_clock(device,now,observation) if device else (None,False)
            if device:
                sample["inverter_clock"]=device.isoformat()
            if confirmed:
                s.update(clock_offset_minutes=second["offset_minutes"],clock_hold=False)
                sample["clock_check"]="confirmed"
            else:
                sample["clock_check"]="unconfirmed_change"
        if observation and not s.get("clock_hold"):
            s["clock_checked_at"]=now.isoformat()
        atomic(STATE,s)
    else:
        live=retry("read_settings",lambda: fresh(serial))
        now=stamp()
    sample["live"]=live
    offset=s.get("clock_offset_minutes")
    if s.get("clock_hold") or offset is None:
        return "skip_unverified_inverter_clock"
    sample["clock_offset_minutes"]=offset
    sample["live_riga"]=shift_schedule(live,-offset)
    if not valid(live,now,offset):
        # One-time repair of the witnessed mixed start/end, not a rollback:
        # only the start is changed to make a short window already over today.
        witness={"charge":["17:15","13:15"],"discharge":["13:30","17:15"],
                 "period2":{"enabled":True,"charge":["17:15","19:30"],"discharge":["19:30","23:15"]}}
        if offset or live!=witness or str(now.date())!="2026-12-06" or not "13:25"<=now.strftime("%H:%M")<"16:55":
            return "skip_invalid_saved_windows"
        target=copy.deepcopy(live);target["charge"][0]="13:00"
        sample["target"]=target
        if not valid(target,now) or not valid(target,now+timedelta(minutes=5)):
            return "skip_unsafe_repair"
        sample["write_attempt"]=True
        operate(serial,live,target,(0,),repair=True,retry=retry)
        s.update(last=target,last_write=stamp().isoformat())
        atomic(STATE,s)
        sample["live"]=target
        return "verified_one_field_repair"
    if s.get("last") and s["last"]!=live:
        # A manual edit or a previously uncertain write is observed, not overwritten.
        s.update(last=live,last_write=now.isoformat()); atomic(STATE,s)
        return "observed_schedule_change"
    if "last" not in s:
        s["last"]=live; atomic(STATE,s)
    soc=retry("read_soc",lambda: p.read_soc(p.CDP,serial))
    sample["soc"]=soc
    now=stamp()
    if active(live,now,offset): return "skip_active_window"
    if s.get("last_write") and now-datetime.fromisoformat(s["last_write"])<timedelta(minutes=15):
        return "skip_cooldown"
    store=p.PriceStore(Path("prices.json"))
    asyncio.run(store.refresh())
    rows,meta=store.read()
    sample["price_intervals"]=len(rows)
    sample["price_warnings"]=meta.get("warnings",[])
    now=stamp()
    if active(live,now,offset): return "skip_active_window_after_prices"
    sample["planner"]="simplex"
    target=rolling_schedule(rows,now,soc,sample["live_riga"],p.ZONE.key,
                            planner=lambda rows, now, soc: simplex_plan(rows, now, soc, sample))
    sample["target_riga"]=target
    if not target: return "no_plan"
    target=shift_schedule(target,offset)
    if not target["period2"]["enabled"]:
        target["period2"]={**live["period2"], "enabled":False}
    sample["target"]=target
    if target==live: return "unchanged"
    order=safe_order(live,target,now,offset=offset)
    if order is None:
        order=safe_order(live,target,now,allow_overlap=True,offset=offset)
        if order is not None:
            sample["transition_warning"]="transient_window_overlap"
    sample["write_order"]=order
    if order is None: return "skip_active_or_invalid_transition"
    sample["write_attempt"]=True
    operate(serial,live,target,order,sample=sample,offset=offset,retry=retry)
    s.update(last=target,last_write=stamp().isoformat());atomic(STATE,s)
    sample["live"]=target
    sample["live_riga"]=shift_schedule(target,-offset)
    return "verified_write"

def watcher():
    try:
        out=subprocess.check_output(["systemctl","--user","show","gordpool-pilot.service",
                                     "-p","ActiveState","-p","Result"],text=True,timeout=5)
        service=dict(line.split("=",1) for line in out.splitlines())
        print("GORDPOOL_WATCH",json.dumps({"time":stamp().isoformat(),"service":service,
              "last_sample":load(SAMPLE)},ensure_ascii=False),flush=True)
        return 0
    except Exception as e:
        print("GORDPOOL_WATCH_ERROR",type(e).__name__,flush=True)
        return 1

def main():
    if "--watchdog" in sys.argv: return watcher()
    serial=os.environ.get("SOLAX_SERIAL","")
    if not re.fullmatch(r"[A-Z0-9]+",serial): return 1
    sample={"time":stamp().isoformat()}
    with Path("pilot.lock").open("a") as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            print("GORDPOOL_SAMPLE lock_busy",flush=True);return 0
        try:
            sample["outcome"]=check(serial,sample)
        except Exception as e:
            sample["outcome"]="error_"+type(e).__name__
            sample["error_frames"]=[f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}"
                                    for frame in traceback.extract_tb(e.__traceback__)
                                    if Path(frame.filename).name in
                                    {"continuous.py","pilot.py","solax_charge.py","solax_soc.py"}]
        sample["ended"]=stamp().isoformat()
        atomic(SAMPLE,sample)
        print("GORDPOOL_SAMPLE",json.dumps(sample,ensure_ascii=False),flush=True)
        return 0 if not sample["outcome"].startswith("error_") else 1
if __name__=="__main__":
    raise SystemExit(main())
