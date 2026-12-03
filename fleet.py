#!/usr/bin/env python3
"""Drive the three Pi's from here instead of three SSH windows.

    uv run fleet.py status
    uv run fleet.py logs ticket-printer -n 50
    uv run fleet.py restart strobe
    uv run fleet.py deploy ticket-printer
    uv run fleet.py run 'vcgencmd measure_temp'
    uv run fleet.py shot

Which Pi runs what is in deploy/fleet.local.toml (gitignored; template in
deploy/fleet.toml.example); this file only knows how to talk to them.
Commands default to every Pi that has the role, --pi narrows it.

Authentication is your SSH key. If the Pi's do not have it yet, export
FLEET_SSH_PASS (or put it in .env) and sshpass is used instead — fine for a
first run, but PI-SETUP.md has the key steps and they are worth doing.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parent
# The real hosts live in the gitignored fleet.local.toml; fleet.toml is only a fallback.
INVENTORY = next(
    (p for p in (REPO / "deploy" / "fleet.local.toml", REPO / "deploy" / "fleet.toml") if p.exists()),
    REPO / "deploy" / "fleet.local.toml",
)
SSH_OPTS = ["-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=8"]
REMOTE_ROOT = "FLASH"


@dataclass
class Pi:
    name: str
    host: str
    user: str
    roles: list[str]
    keep: list[str]   # tracked files this Pi has its own version of; deploy skips them

    @property
    def target(self) -> str:
        return f"{self.user}@{self.host}"


def load() -> tuple[list[Pi], dict[str, dict]]:
    if not INVENTORY.exists():
        sys.exit("deploy/fleet.local.toml is missing: copy deploy/fleet.toml.example and fill in the hosts")
    with INVENTORY.open("rb") as fh:
        data = tomllib.load(fh)
    pis = [Pi(p["name"], p["host"], p["user"], p.get("roles", []), p.get("keep", [])) for p in data["pi"]]
    return pis, data.get("roles", {})


def password() -> str | None:
    """FLEET_SSH_PASS from the environment, or from .env if it is there."""
    if os.environ.get("FLEET_SSH_PASS"):
        return os.environ["FLEET_SSH_PASS"]
    env = REPO / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "FLEET_SSH_PASS":
                return value.strip().strip("'\"")
    return None


def ssh_prefix() -> tuple[list[str], dict[str, str]]:
    """Command prefix and the environment it needs, for ssh and rsync alike."""
    env = dict(os.environ)
    pw = password()
    if not pw:
        return [], env
    if not shutil.which("sshpass"):
        sys.exit("FLEET_SSH_PASS is set but sshpass is missing: brew install sshpass")
    env["SSHPASS"] = pw
    return ["sshpass", "-e"], env


def run_on(pi: Pi, command: str, *, capture: bool = True) -> subprocess.CompletedProcess:
    prefix, env = ssh_prefix()
    return subprocess.run(
        [*prefix, "ssh", *SSH_OPTS, pi.target, command],
        capture_output=capture, text=True, env=env,
    )


def pis_with(pis: list[Pi], role: str | None, only: str | None) -> list[Pi]:
    out = [p for p in pis if role is None or role in p.roles]
    if only:
        needle = only.lower()
        out = [p for p in out if needle in p.name.lower() or needle in p.host or only in p.name]
        if not out:
            sys.exit(f"no Pi matches --pi {only}")
    if not out:
        sys.exit(f"no Pi has role {role} in {INVENTORY.name}")
    return out


def service_of(roles: dict, role: str) -> str:
    spec = roles.get(role)
    if spec is None:
        sys.exit(f"unknown role {role}; known: {', '.join(roles)}")
    service = spec.get("service")
    if not service:
        sys.exit(f"role {role} has no systemd service (it is {spec.get('cli', 'not a service')})")
    return service


# --- commands ---------------------------------------------------------------

def cmd_status(args, pis, roles) -> int:
    for pi in pis_with(pis, None, args.pi):
        units = " ".join(
            roles[r]["service"] for r in pi.roles if roles.get(r, {}).get("service")
        )
        probe = (
            "uptime -p; "
            "vcgencmd measure_temp 2>/dev/null | sed 's/temp=//'; "
            "df -h / | awk 'NR==2{print $5\" of \"$2\" used\"}'; "
            + (f"systemctl is-active {units} 2>/dev/null | tr '\\n' ' '; echo" if units else "echo '-'")
        )
        res = run_on(pi, probe)
        print(f"=== {pi.name}  {pi.host}  [{', '.join(pi.roles)}]")
        if res.returncode != 0:
            print(f"    unreachable: {res.stderr.strip() or 'ssh failed'}")
            continue
        lines = [l for l in res.stdout.splitlines() if l.strip()]
        for label, value in zip(("up", "temp", "disk", "services"), lines):
            print(f"    {label:9} {value.strip()}")
        if units:
            print(f"    {'units':9} {units}")
    return 0


def cmd_logs(args, pis, roles) -> int:
    service = service_of(roles, args.role)
    for pi in pis_with(pis, args.role, args.pi):
        print(f"=== {pi.name} {service}")
        follow = "-f" if args.follow else ""
        res = run_on(
            pi, f"journalctl -u {service} -n {args.lines} --no-pager {follow}",
            capture=not args.follow,
        )
        if not args.follow:
            print(res.stdout or res.stderr)
    return 0


def cmd_service(args, pis, roles) -> int:
    service = service_of(roles, args.role)
    for pi in pis_with(pis, args.role, args.pi):
        res = run_on(pi, f"sudo systemctl {args.action} {service} && systemctl is-active {service}")
        print(f"{pi.name}: {args.action} {service} -> {(res.stdout or res.stderr).strip()}")
    return 0


def cmd_run(args, pis, roles) -> int:
    for pi in pis_with(pis, args.role, args.pi):
        res = run_on(pi, args.command)
        print(f"=== {pi.name}")
        print((res.stdout + res.stderr).rstrip())
    return 0


def cmd_shot(args, pis, roles) -> int:
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    prefix, env = ssh_prefix()
    for pi in pis_with(pis, "kiosk", args.pi):
        remote = "/tmp/kiosk.png"
        run_on(pi, f"flash-kiosk shot {remote}")
        local = out / f"{pi.name}.png"
        subprocess.run(
            [*prefix, "scp", *SSH_OPTS, f"{pi.target}:{remote}", str(local)],
            capture_output=True, text=True, env=env,
        )
        print(f"{pi.name}: {local}" if local.exists() else f"{pi.name}: no screenshot")
    return 0


def cmd_deploy(args, pis, roles) -> int:
    spec = roles.get(args.role)
    if spec is None:
        sys.exit(f"unknown role {args.role}; known: {', '.join(roles)}")
    source = (REPO / spec["source"]).resolve()
    if not source.is_dir():
        sys.exit(f"source {source} is missing — is the repo checked out next to this one?")

    files = subprocess.run(
        ["git", "-C", str(source), "ls-files", "-z"], capture_output=True, text=True, check=True,
    ).stdout

    prefix, env = ssh_prefix()
    for pi in pis_with(pis, args.role, args.pi):
        dest = f"{REMOTE_ROOT}/{spec['dir']}/"
        print(f"=== {pi.name}  {source.name} -> ~/{dest}")

        # Only git-tracked files and never --delete: whatever else lives on the Pi
        # (.env, .venv, flash_settings.json) stays untouched.
        rsync = [
            *prefix, "rsync", "-a", "--files-from=-", "--from0",
            *(f"--exclude=/{path}" for path in pi.keep),
            *(["--dry-run", "-v"] if args.dry_run else []),
            "-e", " ".join(["ssh", *SSH_OPTS]),
            f"{source}/", f"{pi.target}:{dest}",
        ]
        res = subprocess.run(rsync, input=files, capture_output=True, text=True, env=env)
        if res.returncode != 0:
            print(f"    rsync failed: {res.stderr.strip()}")
            continue
        if args.dry_run:
            print(res.stdout.strip())
            continue

        if install := spec.get("install"):
            res = run_on(pi, f"cd ~/{dest} && {install}")
            # pnpm exits non-zero on ignored build scripts; the install itself is fine.
            tail = (res.stdout + res.stderr).strip().splitlines()[-1:] or ["ok"]
            print(f"    install: {tail[0]}")

        if unit := spec.get("unit"):
            service = spec["service"]
            res = run_on(pi, (
                # Same rewrite as deploy/install.sh: the unit carries a placeholder path and user.
                f"sed \"s#/home/pi/highway-strobe#$HOME/{dest.rstrip('/')}#g; s#^User=pi\\$#User=$USER#\" "
                f"~/{dest}{unit} > /tmp/{service} && "
                f"sudo install -m 644 /tmp/{service} /etc/systemd/system/{service} && "
                f"sudo systemctl daemon-reload && "
                f"sudo systemctl enable --now {service} >/dev/null 2>&1; "
                f"sudo systemctl restart {service}; systemctl is-active {service}"
            ))
            print(f"    {service}: {(res.stdout or res.stderr).strip()}")
        elif cli := spec.get("cli"):
            res = run_on(pi, f"{cli} restart")
            print(f"    {cli} restart: {(res.stdout or res.stderr).strip() or 'ok'}")
    return 0


def main() -> int:
    pis, roles = load()
    known = ", ".join(roles)

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pi", help="only this Pi (name fragment or IP), e.g. --pi 02")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("status", help="reachability, temperature, disk, services")
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("logs", help="journalctl for a role")
    p.add_argument("role", help=known)
    p.add_argument("-n", "--lines", type=int, default=30)
    p.add_argument("-f", "--follow", action="store_true")
    p.set_defaults(fn=cmd_logs)

    for action in ("restart", "start", "stop"):
        p = sub.add_parser(action, help=f"systemctl {action} a role")
        p.add_argument("role", help=known)
        p.set_defaults(fn=cmd_service, action=action)

    p = sub.add_parser("deploy", help="sync the checkout, install, restart the unit")
    p.add_argument("role", help=known)
    p.add_argument("--dry-run", action="store_true", help="show what would be synced, change nothing")
    p.set_defaults(fn=cmd_deploy)

    p = sub.add_parser("run", help="run a shell command on the Pi's")
    p.add_argument("command")
    p.add_argument("--role", help="only Pi's with this role")
    p.set_defaults(fn=cmd_run)

    p = sub.add_parser("shot", help="grab each kiosk screen")
    p.add_argument("--out", default="/tmp/fleet-shots")
    p.set_defaults(fn=cmd_shot)

    args = ap.parse_args()
    return args.fn(args, pis, roles)


if __name__ == "__main__":
    raise SystemExit(main())
