#!/usr/bin/env python3
"""Nova Bots regression gate producer.

Writes ``~/.nova/gates/nova_bots.json`` in the same gate shape the ops
console already renders. Checks are read-only and bounded; never prints
secrets.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
NOVA_BOTS_ROOT = Path.home() / "Desktop" / "Nova-Bots"
GATES_DIR = Path.home() / ".nova" / "gates"
GATES_DIR.mkdir(parents=True, exist_ok=True)
GATE_FILE = GATES_DIR / "nova_bots.json"

GREEN, YELLOW, RED = "green", "yellow", "red"

TIMEOUT = 5.0
PUBLIC_URL = "https://bots.alilabsx.com/"
LOCAL_WEB = "http://127.0.0.1:13080/"
PORTAL_HEALTH = "http://127.0.0.1:13081/health"
ENGINE_API = "http://127.0.0.1:13083/api/bot"
ENGINE_CONTAINER = "nova-bots"
WEB_CONTAINER = "nova-bots-web"
NOVA_BOTS_DIR = NOVA_BOTS_ROOT / "ds-bot"
PORTAL_DIR = NOVA_BOTS_ROOT / "portal"
COMPOSE_FILE = NOVA_BOTS_ROOT / "docker" / "compose.yml"
DOCKERFILE = NOVA_BOTS_ROOT / "docker" / "Dockerfile"
STATE_FILE = NOVA_BOTS_ROOT / "docker" / "data" / "bot" / "state.json"
DS_BOT_PKG = NOVA_BOTS_DIR / "package.json"
PORTAL_PKG = Path.home() / "Desktop" / "Nova-Bots" / "portal" / "package.json"

GREEN, YELLOW, RED = "green", "yellow", "red"


def _now_epoch() -> float:
    return time.time()


def _overall(statuses: list[str]) -> str:
    if RED in statuses:
        return RED
    if YELLOW in statuses:
        return YELLOW
    return GREEN


def http_probe(url: str, timeout: float = 5.0, headers: dict[str, str] | None = None) -> tuple[int | None, float, str]:
    req = urllib.request.Request(url, headers=headers or {"User-Agent": "nova-bots-gate"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    started = time.perf_counter()
    try:
        with opener.open(req, timeout=5.0) as resp:
            return resp.status, (time.perf_counter() - started) * 1000, resp.read(4096).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, (time.perf_counter() - started) * 1000, ""
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return None, (time.perf_counter() - started) * 1000, str(exc)


def http_json_probe(url: str, method: str = "POST", payload: dict | None = None, headers: dict[str, str] | None = None, timeout: float = 5.0) -> tuple[int | None, float, dict | str]:
    start = time.perf_counter()
    data = json.dumps(payload).encode() if payload else None
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "User-Agent": "nova-bots-gate", **(headers or {})},
        method=method,
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            body = resp.read(4096).decode("utf-8", "replace")
            try:
                parsed = json.loads(body)
            except json.JSONDecodeError:
                parsed = body
            return resp.status, (time.perf_counter() - start) * 1000, parsed
    except urllib.error.HTTPError as exc:
        return exc.code, (time.perf_counter() - start) * 1000, ""
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return None, (time.perf_counter() - start) * 1000, str(exc)


def docker_ps(container: str) -> dict | None:
    try:
        result = subprocess.run(
            ["docker", "inspect", container],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if result.returncode != 0:
            return None
        data = json.loads(result.stdout)
        if not data:
            return None
        return data[0]
    except (OSError, json.JSONDecodeError, subprocess.TimeoutExpired):
        return None


def run_cmd(argv: list[str], timeout: float = 15.0, cwd: str | Path | None = None) -> tuple[int, str]:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False, cwd=cwd)
        return proc.returncode, proc.stdout + proc.stderr
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""


def file_exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def probe_public() -> dict:
    # 1. public landing
    status, latency, body = http_probe(PUBLIC_URL, 5.0)
    if status != 200 or "Nova Bots" not in (body or ""):
        return item("public", "down", f"landing failed: status={status}, latency={latency:.1f}ms", endpoint=PUBLIC_URL)
    # 2. login page
    status2, _, body2 = http_probe(PUBLIC_URL + "login", 5.0)
    if status2 != 200:
        return item("public", "down", f"login page status={status2}", endpoint=PUBLIC_URL + "login")
    return item("public", "healthy", "landing + login both 200", endpoint=PUBLIC_URL, latency_ms=latency)


def probe_local() -> dict:
    status, latency, body = http_probe(LOCAL_WEB, 3.0)
    if status != 200:
        return item("frontend", "down", f"nginx {status}", endpoint=LOCAL_WEB)
    status2, _, _ = http_probe(PORTAL_HEALTH, 3.0)
    if status2 != 200:
        return item("frontend", "degraded", f"nginx ok, portal {status2}", endpoint=LOCAL_WEB)
    return item("frontend", "healthy", "nginx 200, portal ok", endpoint=LOCAL_WEB, latency_ms=latency)


def probe_engine() -> dict:
    # container
    container = docker_ps(ENGINE_CONTAINER)
    if not container or container.get("State", {}).get("Running") is not True:
        return item("engine", "down", "container not running", endpoint=ENGINE_API)
    # API
    status, latency, body = http_json_probe(ENGINE_API, "POST", {"endpoint": "state", "payload": None})
    if status == 401:
        return item("engine", "healthy", "engine 401 (auth wall up)", endpoint=ENGINE_API, latency_ms=latency)
    if status == 200:
        return item("engine", "healthy", "engine 200", endpoint=ENGINE_API, latency_ms=latency)
    if status is None:
        return item("engine", "down", f"engine unreachable: {body}", endpoint=ENGINE_API)
    return item("engine", "degraded", f"engine HTTP {status}", endpoint=ENGINE_API, latency_ms=latency)


def probe_bundle() -> dict:
    # run the check script
    rc, out = run_cmd(["node", "scripts/build-client.mjs", "--check"], cwd=NOVA_BOTS_DIR, timeout=30.0)
    if rc == 0:
        return item("bundle", "healthy", "client.js matches src/client", endpoint=str(NOVA_BOTS_DIR))
    if "stale" in out.lower() or "check" in out.lower():
        return item("bundle", "degraded", "client.js stale", endpoint=str(NOVA_BOTS_DIR))
    return item("bundle", "down", f"build check failed (rc={rc}): {out[:200]}", endpoint=str(NOVA_BOTS_DIR))


def probe_team() -> dict:
    state = read_json(STATE_FILE)
    if not state:
        return item("team", "down", "state.json missing or unreadable", endpoint=str(STATE_FILE))
    bots = state.get("bots", {})
    if not bots:
        return item("team", "down", "no bots in state.json", endpoint=str(STATE_FILE))
    main_ids = state.get("mainBotIds", [])
    if not main_ids:
        return item("team", "degraded", f"{len(bots)} bots but no mainBotIds", endpoint=str(STATE_FILE))
    main = bots.get(main_ids[0]) if main_ids else None
    if not main:
        return item("team", "degraded", f"mainBotIds points to missing bot", endpoint=str(STATE_FILE))
    # The gate asks whether the team still has its main bot, not who it is: the team is the owner's to rename
    if not main.get("name"):
        return item("team", "degraded", "the main bot has no name", endpoint=str(STATE_FILE))
    no_dir = [b.get("name") or bid for bid, b in bots.items() if not b.get("workDir")]
    note = f", {len(no_dir)} without a workDir" if no_dir else ""
    return item("team", "healthy", f"{len(bots)} bots, main={main.get('name')}{note}", endpoint=str(STATE_FILE), latency_ms=None)


def probe_accounts() -> dict:
    # read the portal env for DB URL
    portal_env = {}
    env_file = PORTAL_DIR / "portal.env"
    if file_exists(PORTAL_DIR / "portal.env"):
        for line in (PORTAL_DIR / "portal.env").read_text().splitlines():
            if line.strip() and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                portal_env[k.strip()] = v.strip()
    db_url = portal_env.get("NOVA_DATABASE_URL", "")
    if not db_url:
        return item("accounts", "down", "NOVA_DATABASE_URL not in portal.env", endpoint="nova_bots db")
    # test connectivity with psql
    rc, out = run_cmd(["psql", db_url, "-tAc", "SELECT COUNT(*)::int FROM users;"], timeout=10.0)
    if rc != 0:
        return item("accounts", "down", f"psql failed: {out[:200]}", endpoint="nova_bots db")
    try:
        total = int(out.strip())
    except ValueError:
        return item("accounts", "degraded", f"psql output not an int: {out[:100]}", endpoint="nova_bots db")
    # tables
    rc2, out2 = run_cmd(["psql", db_url, "-tAc", "SELECT 1 FROM information_schema.tables WHERE table_name IN ('users','audit_log');"], timeout=10.0)
    tables_ok = (rc2 == 0 and "1\n1" in out2)
    if not tables_ok:
        return item("accounts", "degraded", "users/audit_log tables missing", endpoint="nova_bots db")
    return item("accounts", "healthy", f"{total} accounts, users + audit_log present", endpoint="nova_bots db")


def probe_pins() -> dict:
    issues = []
    # compose.yml images
    if file_exists(COMPOSE_FILE):
        text = COMPOSE_FILE.read_text()
        if "@sha256:" not in text:
            issues.append("compose.yml: no digest pins")
    # Dockerfile
    if file_exists(DOCKERFILE):
        text = DOCKERFILE.read_text()
        if "@sha256:" not in text:
            issues.append("Dockerfile: base image not pinned by digest")
    # package.json exact versions (only runtime deps)
    for pkg_path in (DS_BOT_PKG, PORTAL_PKG):
        if file_exists(pkg_path):
            data = read_json(Path(pkg_path))
            if data:
                deps = data.get("dependencies", {})
                for v in deps.values():
                    if isinstance(v, str) and v and not v.startswith("file:") and (v.startswith("^") or v.startswith("~")):
                        issues.append(f"{pkg_path.name}: ranged dependency {v}")
    if not issues:
        return item("pins", "healthy", "all images and packages pinned exactly", endpoint="docker/compose.yml + Dockerfile + package.json")
    if any("ranged" in i for i in issues):
        return item("pins", "degraded", "; ".join(issues), endpoint="package.json")
    return item("pins", "degraded", "; ".join(issues), endpoint="docker/compose.yml + Dockerfile")


def probe_boot() -> dict:
    checks = []
    for unit in ("nova-bots.service", "nova-bots-portal.service", "cloudflared-bots.service"):
        rc, out = run_cmd(["systemctl", "--user", "is-enabled", unit])
        if rc != 0 or out.strip() != "enabled":
            checks.append(f"{unit} not enabled")
        rc2, out2 = run_cmd(["systemctl", "--user", "is-active", unit])
        if rc2 != 0 or out2.strip() != "active":
            checks.append(f"{unit} not active")
    # linger
    rc, out = run_cmd(["loginctl", "show-user", "jahanzaib", "-p", "Linger"])
    if rc != 0 or out.strip() != "Linger=yes":
        checks.append("linger not on")
    # containers
    for c in (ENGINE_CONTAINER, WEB_CONTAINER):
        cinfo = docker_ps(c)
        if not cinfo:
            checks.append(f"{c} container missing")
        elif cinfo.get("HostConfig", {}).get("RestartPolicy", {}).get("Name") != "unless-stopped":
            checks.append(f"{c} restart policy != unless-stopped")
    if not checks:
        return item("boot", "healthy", "all units enabled/active, linger on, containers unless-stopped", endpoint="systemd + docker")
    return item("boot", "degraded", "; ".join(checks), endpoint="systemd + docker")


def item(name: str, health: str, detail: str, endpoint: str | None = None, latency_ms: float | None = None) -> dict:
    status = {"healthy": GREEN, "degraded": YELLOW, "down": RED}[health]
    return {
        "name": name,
        "status": status,
        "detail": detail,
        "id": name,
        "kind": "nova_bots_check",
        "display_name": name.replace("_", " ").title(),
        "endpoint": endpoint,
        "health": health,
        "latency_ms": None if latency_ms is None else round(latency_ms, 1),
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "capabilities": [],
    }


CHECKS = [
    ("public", probe_public),
    ("frontend", probe_local),
    ("engine", probe_engine),
    ("bundle", probe_bundle),
    ("team", probe_team),
    ("accounts", probe_accounts),
    ("pins", probe_pins),
    ("boot", probe_boot),
]


def build_gate(print_json: bool = False) -> dict:
    results = []
    for name, fn in CHECKS:
        try:
            results.append(fn())
        except Exception as exc:
            results.append(item(name, "down", f"probe crashed: {exc}", endpoint=""))
    overall = _overall([r["status"] for r in results])
    gate = {
        "gate": "nova_bots",
        "checked_at_epoch": time.time(),
        "overall": overall,
        "ok": overall == GREEN,
        "checks": results,
    }
    if print_json:
        print(json.dumps(gate, indent=2, sort_keys=True))
    return gate


def atomic_write(path: Path, data: dict) -> None:
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, suffix=".json") as tmp:
        json.dump(data, tmp, indent=2, sort_keys=True)
        tmp.write("\n")
    os.replace(tmp.name, path)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true", help="print JSON to stdout")
    parser.add_argument("--print", action="store_true", help="print gate summary, do not write")
    args = parser.parse_args()
    gate = build_gate(print_json=args.json)
    if args.print:
        print(json.dumps(gate, indent=2))
        return 0
    atomic_write(GATE_FILE, gate)
    print(f"wrote {GATE_FILE}  overall={gate['overall']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())