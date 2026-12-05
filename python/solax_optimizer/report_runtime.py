"""Container entrypoint for stage 1: reporting and prices, never hardware control."""
import os
import sys
from pathlib import Path


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1 or argv[0] not in ("api", "scheduler", "init-volumes"):
        raise SystemExit("Expected api, scheduler or init-volumes")
    if os.environ.get("SOLAX_CONTROL_ENABLED", "0") != "0":
        raise SystemExit("Report-only container refuses SOLAX_CONTROL_ENABLED other than 0")
    os.environ["SOLAX_CONTROL_ENABLED"] = "0"
    os.umask(0o077)
    if argv[0] == "init-volumes":
        for directory, uid in (("/app/state", 10001), ("/var/lib/solax/chromium", 10001),
                               ("/var/lib/tailscale", 0)):
            path = Path(directory)
            path.mkdir(parents=True, exist_ok=True)
            os.chown(path, uid, uid)
            path.chmod(0o700)
        return
    if argv[0] == "scheduler":
        from .scheduler import main as scheduler_main
        scheduler_main()
        return
    from .api import allowed_report_users
    if not allowed_report_users():
        raise SystemExit("Set REPORT_ALLOWED_USERS before starting the private report")
    os.execvp("uvicorn", ["uvicorn", "solax_optimizer.api:app", "--host", "127.0.0.1",
                          "--port", "8080", "--workers", "1"])


if __name__ == "__main__":
    main()
