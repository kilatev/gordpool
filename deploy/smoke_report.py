"""Verify a built image in disposable offline containers, never a Coolify deploy.

The tests simulate Serve's trusted header locally. Tailnet enrollment/ACLs must
be verified separately by the operator. All test volumes are uniquely named.
"""
import argparse
import json
import subprocess
import time
import uuid


def docker(*args, check=True):
    return subprocess.run(["docker", *args], check=check, capture_output=True, text=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="solax-report-ci")
    image = parser.parse_args().image
    name = "solax-report-smoke-" + uuid.uuid4().hex[:10]
    api, scheduler = name+"-api", name+"-scheduler"
    volumes = [name+"-state", name+"-profile", name+"-tailnet"]
    try:
        for volume in volumes:
            docker("volume", "create", volume)
        mounts = ["-v", volumes[0]+":/app/state", "-v", volumes[1]+":/var/lib/solax/chromium",
                  "-v", volumes[2]+":/var/lib/tailscale"]
        docker("run", "--rm", "--network", "none", "--user", "0:0", *mounts, image, "init-volumes")
        docker("run", "-d", "--init", "--name", api, "--network", "none",
               "-e", "SOLAX_CONTROL_ENABLED=0", "-e", "REPORT_ALLOWED_USERS=owner@example.test",
               "-v", volumes[0]+":/app/state", image, "api")
        # A container-only loopback check; no host ports or tailnet are needed.
        request = """
import urllib.request
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
assert opener.open('http://127.0.0.1:8080/healthz',timeout=2).status==200
"""
        for _ in range(50):
            if docker("exec", api, "python", "-c", request, check=False).returncode == 0:
                break
            time.sleep(.2)
        else:
            raise AssertionError("Report did not become ready")
        docker("exec", api, "python", "-c", """
import json,os,stat
from datetime import datetime,timedelta,timezone
from pathlib import Path
assert os.geteuid()==10001
assert stat.S_IMODE(Path('state').stat().st_mode)==0o700
assert not {'SOLAX_USERNAME','SOLAX_PASSWORD','SOLAX_CDP_URL'} & set(os.environ)
start=datetime.now(timezone.utc).replace(second=0,microsecond=0)
start-=timedelta(minutes=start.minute%15)
rows=[dict(start=(start+timedelta(minutes=15*i)).isoformat(),
           end=(start+timedelta(minutes=15*(i+1))).isoformat(),eur_mwh=p) for i,p in enumerate((10,400))]
Path('state/prices.json').write_text(json.dumps(dict(fetched_at=start.isoformat(),warnings=['offline-smoke'],prices=rows)))
""")
        verify = """
import json,urllib.request,urllib.error
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
try: opener.open('http://127.0.0.1:8080/')
except urllib.error.HTTPError as error: assert error.code==403
else: raise AssertionError('Anonymous report access succeeded')
headers={'Tailscale-User-Login':'owner@example.test'}
request=urllib.request.Request('http://127.0.0.1:8080/v1/prices',headers=headers)
prices=json.load(opener.open(request));assert prices['warnings']==['offline-smoke']
request=urllib.request.Request('http://127.0.0.1:8080/v1/plan',data=b'{}',headers={**headers,'Content-Type':'application/json'})
plan=json.load(opener.open(request));assert plan['slots'] and plan['executable'] is False
"""
        docker("exec", api, "python", "-c", verify)
        docker("restart", api)
        for _ in range(50):
            if docker("exec", api, "python", "-c", request, check=False).returncode == 0:
                break
            time.sleep(.2)
        docker("exec", api, "python", "-c", verify)
        config = json.loads(docker("inspect", api).stdout)[0]
        assert not config["HostConfig"]["PortBindings"]
        assert {v["Destination"] for v in config["Mounts"]} == {"/app/state"}
        docker("run", "--rm", "--network", "none", "--entrypoint", "python",
               "-v", volumes[1]+":/var/lib/solax/chromium", image, "-c",
               "import pathlib,stat; p=pathlib.Path('/var/lib/solax/chromium'); "
               "assert p.stat().st_uid==10001 and stat.S_IMODE(p.stat().st_mode)==0o700")
        refused = docker("run", "--rm", "--network", "none", "-e", "SOLAX_CONTROL_ENABLED=1",
                         image, "scheduler", check=False)
        assert refused.returncode != 0 and "refuses" in refused.stderr
        # Real Rocketry starts/restarts offline; failing to fetch prices must not
        # enable control. Price HTTP behavior is covered by the separate suite.
        docker("run", "-d", "--init", "--no-healthcheck", "--name", scheduler,
               "--network", "none", "-e", "SOLAX_CONTROL_ENABLED=0",
               "-v", volumes[0]+":/app/state", image, "scheduler")
        time.sleep(1)
        assert json.loads(docker("inspect", scheduler).stdout)[0]["State"]["Running"]
        docker("restart", scheduler)
        time.sleep(1)
        assert json.loads(docker("inspect", scheduler).stdout)[0]["State"]["Running"]
        print("OK: offline API/plan, identity checks, restart, volumes, no ports, report-only guard, scheduler startup/restart")
    finally:
        for container in (api, scheduler):
            docker("rm", "-f", container, check=False)
        for volume in volumes:
            docker("volume", "rm", volume, check=False)


if __name__ == "__main__":
    main()
