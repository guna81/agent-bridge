"""AgentBridge's local command-line service manager."""
from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import signal
import shutil
import shlex
import tempfile
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import urllib.parse
import webbrowser

from cryptography.fernet import Fernet
import secrets

FROZEN = bool(getattr(sys, "frozen", False))
ROOT = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parents[2]
DATA = Path(os.environ.get("AGENTBRIDGE_HOME", Path.home() / ".agentbridge")).expanduser().resolve()
STATE = DATA / "service.json"
SECRETS = DATA / "secrets.json"
CONFIG = DATA / "config.json"
DEFAULT_PORT = 43187


def child_command(command):
    if FROZEN:
        return [sys.executable, command]
    return [sys.executable, "-m", "app.tray" if command == "_tray" else "app.cli", *([] if command == "_tray" else [command])]


def background_options():
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS}
    return {"start_new_session": True}


def terminate(pid):
    if os.name == "nt":
        import psutil
        try:
            process = psutil.Process(pid)
            for child in process.children(recursive=True):
                try:
                    child.terminate()
                except psutil.Error:
                    pass
            process.terminate()
        except psutil.NoSuchProcess:
            pass
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


def credentials():
    DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not SECRETS.exists():
        values = {"secret_key": Fernet.generate_key().decode(), "key_pepper": secrets.token_urlsafe(32), "admin_token": secrets.token_urlsafe(32)}
        try:
            fd = os.open(SECRETS, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "w") as f:
                json.dump(values, f)
    return json.loads(SECRETS.read_text())


def identity(pid):
    import psutil
    try:
        process = psutil.Process(pid)
        if process.status() == psutil.STATUS_ZOMBIE:
            return None
        return f"process:{process.create_time()}:{process.exe()}"
    except (psutil.Error, OSError, TypeError):
        return None


def same_process(pid, expected):
    if not expected:
        return False
    if expected.startswith('process:'):
        return identity(pid) == expected
    if os.name == 'nt':
        current = identity(pid)
        return current is not None and current.removeprefix('process:') == expected
    # Older Unix installations recorded ps output; retain stop/upgrade compatibility.
    try:
        return subprocess.check_output(['ps', '-p', str(pid), '-o', 'lstart=', '-o', 'command='], text=True, stderr=subprocess.DEVNULL).strip() == expected
    except (OSError, subprocess.CalledProcessError, TypeError):
        return False


def state():
    try:
        value = json.loads(STATE.read_text())
        if same_process(value["pid"], value.get("identity")):
            return value
    except (OSError, ValueError, KeyError):
        pass
    return None


def healthy(port, token):
    request = urllib.request.Request(f"http://127.0.0.1:{port}/admin/status-bar/config", headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            return response.status == 200
    except (OSError, urllib.error.URLError):
        return False


def read_config():
    try:
        value = json.loads(CONFIG.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def write_config(config):
    DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    CONFIG.write_text(json.dumps(config))
    CONFIG.chmod(0o600)


def startup_launcher():
    _, launcher = installation_paths()
    try:
        if FROZEN:
            if os.name == 'nt':
                valid = f'"{Path(sys.executable).resolve()}" %*'.lower() in launcher.read_text(encoding='utf-8').lower()
            else:
                valid = launcher.is_symlink() and launcher.resolve() == Path(sys.executable).resolve()
        elif os.name == 'nt':
            content = launcher.read_text(encoding='utf-8').lower()
            valid = f'"{Path(sys.executable).resolve()}" -m app.cli %*'.lower() in content and str(ROOT / 'backend').lower() in content
        else:
            valid = not launcher.is_symlink() and launcher.read_text() == '#!/bin/sh\nexec ' + shlex.quote(str(ROOT / 'agentbridge')) + ' "$@"\n'
        return launcher if valid else None
    except (OSError, UnicodeError):
        return None


def autostart_command(action):
    from app import autostart
    config = read_config()
    if action == 'status':
        print('Automatic startup: ' + ('enabled' if autostart.is_registered(DATA) else 'not registered or inactive'))
        failure = autostart.macos_last_failure()
        if failure is not None:
            print(f'Last login startup exited with code {failure}; check {DATA / "autostart.log"}.', file=sys.stderr)
        return
    if action == 'enable':
        launcher = startup_launcher()
        if launcher is None:
            raise RuntimeError('Cannot find the installed AgentBridge launcher. Install the CLI first or set AGENTBRIDGE_BIN_DIR.')
        autostart.register(launcher, DATA, enable_disabled=True)
        config['autostart'] = True
        write_config(config)
        print('Automatic startup enabled for your user login.')
    else:
        autostart.unregister(DATA)
        config['autostart'] = False
        write_config(config)
        print('Automatic startup disabled.')


def ensure_autostart(config):
    if not config.get('autostart', True) or os.environ.get('AGENTBRIDGE_DISABLE_AUTOSTART') == '1':
        return
    from app import autostart
    launcher = startup_launcher()
    if launcher is None:
        print("Could not enable automatic startup: installed launcher not found. Install the CLI or set AGENTBRIDGE_BIN_DIR.", file=sys.stderr)
        return
    if not autostart.is_registered(DATA):
        try:
            autostart.register(launcher, DATA)
            print("Automatic startup enabled for your user login.")
        except (OSError, RuntimeError) as exc:
            print(f"Could not enable automatic startup: {exc}. Run 'agentbridge autostart enable' to retry.", file=sys.stderr)


def ensure_tray(info, env):
    if same_process(info.get('tray_pid'), info.get('tray_identity')):
        return
    info.pop('tray_pid', None)
    info.pop('tray_identity', None)
    if sys.platform == 'darwin':
        binary = ROOT / 'menubar' / 'LLMGatewayBar'
        if not binary.exists():
            print('Status bar unavailable. Run ./menubar/build.sh to build it.', file=sys.stderr)
            return
        log_path = DATA / 'status-bar.log'
        command = [str(binary)]
    else:
        log_path = DATA / 'tray.log'
        command = child_command('_tray')
    try:
        with log_path.open('a') as log:
            tray = subprocess.Popen(command, env=env, cwd=ROOT if FROZEN or sys.platform == 'darwin' else ROOT / 'backend',
                                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                    **background_options())
        time.sleep(1)
        running = tray.poll() is None
        tray_identity = identity(tray.pid) if running else None
        if tray_identity:
            info.update(tray_pid=tray.pid, tray_identity=tray_identity)
            STATE.write_text(json.dumps(info))
            print('Status bar started.' if sys.platform == 'darwin' else 'System tray helper started.')
            return
        if running:
            tray.terminate()  # Do not leave an untracked helper that a later start would duplicate.
    except OSError as exc:
        print(f'Could not start status indicator: {exc}.', file=sys.stderr)
    print(f'Status indicator unavailable. Check {log_path}; the gateway is still running.', file=sys.stderr)


def start(args):
    config = read_config()
    existing = state()
    if existing:
        print("AgentBridge is already running. Use 'agentbridge status' for details.")
        if not args.no_tray:
            values = credentials()
            env = os.environ.copy()
            env.update(PROXY_DATA_DIR=str(DATA), PROXY_HOST='127.0.0.1', PROXY_PORT=str(existing['port']),
                       PROXY_ADMIN_TOKEN=values['admin_token'])
            ensure_tray(existing, env)
        ensure_autostart(config)
        return
    if args.port is None:
        args.port = config.get('port', DEFAULT_PORT)
    if not isinstance(args.port, int) or not 1 <= args.port <= 65535:
        raise ValueError('port must be between 1 and 65535')
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", args.port))
        except OSError as exc:
            raise RuntimeError(f"Port {args.port} is already in use; choose another with --port.") from exc
    values = credentials()
    env = os.environ.copy()
    env.update(PROXY_DATA_DIR=str(DATA), PROXY_HOST="127.0.0.1", PROXY_PORT=str(args.port),
               PROXY_SECRET_KEY=values["secret_key"], PROXY_KEY_PEPPER=values["key_pepper"],
               PROXY_ADMIN_TOKEN=values["admin_token"], PROXY_FRONTEND_DIST=str(ROOT / "frontend" / "dist"),
               PROXY_SINGLE_USER_PERSONAL_USE="true",
               AGENTBRIDGE_SEED_PERSONAL="true")
    log = (DATA / "service.log").open("a")
    try:
        child = subprocess.Popen(child_command("_serve"), cwd=ROOT if FROZEN else ROOT / "backend", env=env,
                                 stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, **background_options())
    finally:
        log.close()
    for _ in range(100):
        if child.poll() is not None:
            raise RuntimeError(f"Gateway failed to start. Check {DATA / 'service.log'}")
        if healthy(args.port, values["admin_token"]):
            break
        time.sleep(.1)
    else:
        child.terminate()
        child.wait(timeout=5)
        raise RuntimeError(f"Gateway did not become ready. Check {DATA / 'service.log'}")
    process_identity = identity(child.pid)
    if not process_identity:
        child.terminate()
        raise RuntimeError("Could not verify the gateway process; it was stopped.")
    info = {"pid": child.pid, "identity": process_identity, "port": args.port}
    STATE.write_text(json.dumps(info))
    STATE.chmod(0o600)
    config.pop("personal", None)
    config.update(port=args.port)
    write_config(config)
    print(f"Gateway running at http://127.0.0.1:{args.port}")
    print("Provider API keys and personal CLI logins are available.")
    if not args.no_tray:
        ensure_tray(info, env)
    ensure_autostart(config)
    print("Run 'agentbridge dashboard' to open the dashboard.")


def stop():
    info = state()
    if not info:
        print("AgentBridge is not running under this CLI.")
        return
    if same_process(info.get("tray_pid"), info.get("tray_identity")):
        terminate(info["tray_pid"])
    terminate(info["pid"])
    for _ in range(50):
        if not same_process(info["pid"], info["identity"]):
            break
        time.sleep(.1)
    else:
        raise RuntimeError("Gateway did not stop; its process is still running.")
    STATE.unlink(missing_ok=True)
    print("AgentBridge stopped.")


def update_cli():
    from app.updates import check_update
    if not FROZEN:
        raise RuntimeError("This is a source checkout. Update it with git and rebuild; agentbridge update is for release installations.")
    result = check_update(DATA, force=True)
    if not result["latest"]:
        raise RuntimeError("Could not find a stable release. Check your connection or try again after a release is published.")
    if not result["available"]:
        print(f"AgentBridge {result['current']} is already up to date (latest: {result['latest']}).")
        return

    # Only replace a launcher that points to the currently running installation.
    install_root = Path(os.environ.get("AGENTBRIDGE_INSTALL_ROOT", Path(os.environ.get("LOCALAPPDATA", "")) / "AgentBridge" if os.name == "nt" else Path.home() / ".local/share/agentbridge")).expanduser()
    bin_dir = Path(os.environ.get("AGENTBRIDGE_BIN_DIR", install_root / "bin" if os.name == "nt" else Path.home() / ".local/bin")).expanduser()
    launcher = bin_dir / ("agentbridge.cmd" if os.name == "nt" else "agentbridge")
    try:
        managed = str(Path(sys.executable).resolve()).lower() in launcher.read_text(encoding="utf-8").lower() if os.name == "nt" else launcher.is_symlink() and launcher.resolve() == Path(sys.executable).resolve()
    except (OSError, UnicodeError):
        managed = False
    if not managed:
        raise RuntimeError("The current executable is not linked to the expected installer launcher. Set AGENTBRIDGE_INSTALL_ROOT and AGENTBRIDGE_BIN_DIR to the original install locations, or rerun the installer manually.")
    script = ROOT / "installer" / ("install.ps1" if os.name == "nt" else "install.sh")
    if not script.is_file():
        raise RuntimeError("This installation does not contain the updater. Rerun the installer manually to upgrade it.")
    command = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)] if os.name == "nt" else ["sh", str(script)]
    print(f"Installing AgentBridge {result['latest']}…", flush=True)
    completed = subprocess.run(command, check=False)
    if completed.returncode:
        raise RuntimeError("Update failed. Your existing installation and data were retained; see the installer output above.")
    if state():
        print("The gateway is still running the previous version. Run 'agentbridge stop' and 'agentbridge start' to use the update.")
    else:
        print("Update installed. Run 'agentbridge start' when ready.")


def installation_paths():
    install_root = Path(os.environ.get("AGENTBRIDGE_INSTALL_ROOT", Path(os.environ.get("LOCALAPPDATA", "")) / "AgentBridge" if os.name == "nt" else Path.home() / ".local/share/agentbridge")).expanduser().resolve()
    bin_dir = Path(os.environ.get("AGENTBRIDGE_BIN_DIR", install_root / "bin" if os.name == "nt" else Path.home() / ".local/bin")).expanduser().resolve()
    return install_root, bin_dir / ("agentbridge.cmd" if os.name == "nt" else "agentbridge")


def uninstall_cli(purge=False):
    install_root, launcher = installation_paths()
    executable = Path(sys.executable).resolve()
    try:
        if FROZEN:
            if os.name == "nt":
                managed = f'"{executable}" %*'.lower() in launcher.read_text(encoding="utf-8").lower()
            else:
                managed = launcher.is_symlink() and launcher.resolve() == executable
            # Never remove release directories for a manually extracted package.
            release_dir = executable.parent.parent
            managed = managed and executable.parent.name == "agentbridge" and release_dir.parent == install_root / "releases" and (release_dir.name.startswith("release.") or release_dir.name.startswith("release-"))
        elif os.name == "nt":
            content = launcher.read_text(encoding="utf-8").lower()
            managed = f'"{executable}" -m app.cli %*'.lower() in content and str(ROOT / "backend").lower() in content
        else:
            managed = not launcher.is_symlink() and launcher.read_text() == '#!/bin/sh\nexec ' + shlex.quote(str(ROOT / 'agentbridge')) + ' "$@"\n'
    except (OSError, UnicodeError):
        managed = False
    if not managed:
        raise RuntimeError("Could not verify an installer-managed launcher for this installation. Set AGENTBRIDGE_INSTALL_ROOT and AGENTBRIDGE_BIN_DIR to the original locations, or remove it manually.")

    if purge and DATA.exists():
        # A custom AGENTBRIDGE_HOME must contain our credentials, and must not
        # encompass a home, checkout, launcher, or installation directory.
        protected = [Path.home().resolve(), ROOT.resolve(), install_root, launcher.parent]
        if any(path == DATA or path.is_relative_to(DATA) for path in protected):
            raise RuntimeError("Refusing to remove an unsafe AgentBridge data directory.")
        try:
            values = json.loads((DATA / "secrets.json").read_text())
            if not all(isinstance(values.get(k), str) and values[k] for k in ("secret_key", "key_pepper", "admin_token")):
                raise ValueError("invalid credentials")
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            raise RuntimeError("Cannot verify the AgentBridge data directory; remove it manually if appropriate.") from exc

    release_dirs = []
    releases = install_root / "releases"
    if FROZEN and releases.is_dir() and not releases.is_symlink():
        binary_name = "agentbridge.exe" if os.name == "nt" else "agentbridge"
        release_dirs = [path for path in releases.iterdir() if not path.is_symlink() and path.is_dir()
                        and (path.name.startswith("release.") or path.name.startswith("release-"))
                        and (path / "agentbridge" / binary_name).is_file()]
    from app import autostart
    autostart.unregister(DATA)
    stop()
    if os.name == "nt" and FROZEN:
        # Windows cannot delete the executable while this process is running.
        # A detached PowerShell process waits for it to exit before removing files.
        def ps_quote(path):
            return "'" + str(path).replace("'", "''") + "'"
        log = Path(tempfile.gettempdir()) / f"agentbridge-uninstall-{os.getpid()}.log"
        paths = [launcher, *release_dirs, *([DATA] if purge and DATA.exists() else [])]
        path_array = ",".join(ps_quote(path) for path in paths)
        script = (f"$ErrorActionPreference='Stop'; try {{ Wait-Process -Id {os.getpid()} -ErrorAction SilentlyContinue; "
                  f"foreach ($p in @({path_array})) {{ for ($i=0; $i -lt 15; $i++) {{ "
                  f"if (-not (Test-Path -LiteralPath $p)) {{ break }}; "
                  f"try {{ Remove-Item -LiteralPath $p -Force -Recurse; break }} catch {{ if ($i -eq 14) {{ throw }}; Start-Sleep -Seconds 1 }} }} }}; "
                  f"'Uninstall complete' | Set-Content -LiteralPath {ps_quote(log)} }} "
                  f"catch {{ $_ | Out-String | Set-Content -LiteralPath {ps_quote(log)}; exit 1 }}")
        encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
        subprocess.Popen(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                         cwd=tempfile.gettempdir(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, **background_options())
        print(f"Uninstall scheduled after this command exits. Check {log} for the result.")
    else:
        launcher.unlink()
        for path in release_dirs:
            shutil.rmtree(path)
        if purge and DATA.exists():
            shutil.rmtree(DATA)
        print("AgentBridge uninstalled.")
    if not purge:
        print(f"User data retained at {DATA}. Use --purge during uninstall to remove it.")
    if not FROZEN:
        print(f"Source checkout retained at {ROOT}.")


def _admin_request(port: int, token: str, method: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Authorization": f"Bearer {token}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"http://127.0.0.1:{port}/admin{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            if not raw:
                raise RuntimeError(
                    f"AgentBridge gateway at http://127.0.0.1:{port} returned an empty response. "
                    "Run 'agentbridge status' or restart it with 'agentbridge stop && agentbridge start'."
                )
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                raise RuntimeError(
                    f"Unexpected non-JSON response from http://127.0.0.1:{port}/admin{path}. "
                    "Make sure AgentBridge is running on this port ('agentbridge status')."
                ) from None
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        try:
            msg = json.loads(detail).get("error", {}).get("message", detail)
        except ValueError:
            msg = detail or exc.reason
        raise RuntimeError(f"API error ({exc.code}): {msg}") from None
    except (urllib.error.URLError, TimeoutError) as exc:
        reason = getattr(exc, "reason", exc)
        raise RuntimeError(
            f"Could not reach AgentBridge gateway at http://127.0.0.1:{port} ({reason}). "
            "Run 'agentbridge status' or 'agentbridge start'."
        ) from None


def captain_command(args) -> None:
    info = state()
    if not info:
        raise RuntimeError("Start AgentBridge first with 'agentbridge start'.")
    port = info["port"]
    token = credentials()["admin_token"]
    projects = _admin_request(port, token, "GET", "/projects")
    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()

    project = None
    if args.project:
        project = next((p for p in projects if p["slug"] == args.project or p["name"].lower() == args.project.lower()), None)
        if not project:
            raise RuntimeError(f"Project {args.project!r} not found.")
    else:
        for p in projects:
            rp = Path(p["repo_path"]).resolve()
            if repo_dir == rp or rp in repo_dir.parents:
                project = p
                break

    if args.goal in (None, "status"):
        if not projects:
            print("No Captain projects registered yet. Run: agentbridge captain \"<order>\" inside a git repo.")
            return
        targets = [project] if project else projects
        for p in targets:
            print(f"[{p['slug']}] {p['name']} ({p['repo_path']})")
            missions = _admin_request(port, token, "GET", f"/projects/{p['id']}/missions?limit=5")
            if not missions:
                print("  No missions yet.")
            for m in missions:
                print(f"  - {m['id']} [{m['status']}] {m['title']}")
        return

    if not project:
        print(f"Registering {repo_dir} as Captain project '{repo_dir.name}'...")
        project = _admin_request(port, token, "POST", "/projects", {"name": repo_dir.name, "repo_path": str(repo_dir)})

    mission = _admin_request(port, token, "POST", f"/projects/{project['id']}/missions", {"goal": args.goal, "channel": "cli"})
    mid = mission["id"]
    print(f"Mission {mid} started in project '{project['name']}' (Captain: {mission['captain_provider']}). Planning...")

    approved = False
    while True:
        time.sleep(1.5)
        cur = _admin_request(port, token, "GET", f"/missions/{mid}")
        st = cur["status"]
        if st == "awaiting_approval" and not approved:
            print(f"\nPlan ready: {cur['title']}")
            if cur.get("plan_summary"):
                print(cur["plan_summary"])
            for i, t in enumerate(cur.get("tasks") or [], 1):
                print(f"  {i}. {t['title']} -> {t['provider_name']}/{t['model']}")
            if args.auto:
                ans = "y"
            else:
                ans = input("\nApprove and run tasks? [y/N]: ").strip().lower()
            if ans in ("y", "yes"):
                _admin_request(port, token, "POST", f"/missions/{mid}/approve", {})
                approved = True
                print("Approved. Running tasks...")
            else:
                _admin_request(port, token, "POST", f"/missions/{mid}/cancel", {})
                print("Mission cancelled.")
                return
        elif st in ("completed", "failed", "cancelled", "needs_input"):
            print(f"\nMission {mid} finished with status: {st}")
            if cur.get("final_summary"):
                print("\n" + cur["final_summary"])
            for t in cur.get("tasks") or []:
                branch = f" (branch: {t['branch_name']})" if t.get("branch_name") else ""
                print(f"  - [{t['status']}] {t['title']} [{t['provider_name']}]{branch}")
            return


def main():
    parser = argparse.ArgumentParser(
        prog="agentbridge",
        description="Run a local AI gateway and monitor subscription usage in your menu bar or system tray.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Quick start:
  agentbridge start              Start with your own CLI logins
  agentbridge dashboard          Open the signed-in dashboard
  agentbridge status             Check whether the gateway is running

Use 'agentbridge COMMAND --help' for details and examples.
Data and credentials are stored in ~/.agentbridge (override with AGENTBRIDGE_HOME).
Documentation: https://github.com/guna81/agent-bridge#readme""",
    )
    from app.updates import VERSION, check_update
    parser.add_argument("--version", action="version", version=f"AgentBridge {VERSION}" + (" (development)" if not FROZEN else ""))
    sub = parser.add_subparsers(dest="command", required=True, title="commands",
                                metavar="{start,stop,status,dashboard,captain,autostart,update,uninstall}")
    start_parser = sub.add_parser("start", help="start the gateway and status indicator",
        description="Start the local gateway and menu bar or system tray indicator in the background.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  agentbridge start
  agentbridge start --port 43188 --no-tray

Provider API keys and personal CLI logins are both available.
The gateway listens on 127.0.0.1. Install and sign in to provider CLIs separately.""")
    start_parser.add_argument("--port", type=int, default=None, help=f"local gateway port (default: saved port, otherwise {DEFAULT_PORT})")
    start_parser.add_argument("--no-tray", action="store_true", help="start the gateway without a menu bar or tray indicator")
    sub.add_parser("stop", help="stop the managed gateway and indicator",
                   description="Stop the gateway and status indicator started by this CLI. User data is retained.")
    sub.add_parser("status", help="show the gateway's health and address",
                   description="Show whether the managed gateway is running, its health, address, and process ID.")
    auto_parser = sub.add_parser("autostart", help="manage automatic startup at user login",
        description="Enable, disable, or check starting AgentBridge when you sign in.")
    auto_parser.add_argument("action", choices=("enable", "disable", "status"))
    sub.add_parser("update", help="install the latest stable release",
        description="Check for and install a newer stable release for an installer-managed package.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""A running gateway keeps using the old version until restarted:
  agentbridge stop
  agentbridge start

Source checkouts are updated with Git and rebuilt instead.""")
    uninstall_parser = sub.add_parser("uninstall", help="remove the installed CLI and stop its gateway",
        description="Stop the managed gateway and remove the verified launcher and installed release files.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""User data is kept by default. A source checkout and launcher backups are retained.
On Windows, packaged removal completes after this command exits; check the printed log.

Examples:
  agentbridge uninstall           Keep settings, credentials, and database
  agentbridge uninstall --purge   Delete those user data files as well""")
    uninstall_parser.add_argument("--purge", action="store_true", help="also delete AgentBridge settings, credentials, and database")
    dashboard_parser = sub.add_parser("dashboard", help="open the signed-in dashboard",
        description="Open the dashboard in your browser and sign in using the local admin token. Start the gateway first.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  agentbridge dashboard
  agentbridge dashboard --show-token

Treat the admin token as a secret. --show-token prints it for manual sign-in.""")
    dashboard_parser.add_argument("--show-token", action="store_true", help="print the admin token for manual sign-in")
    captain_parser = sub.add_parser("captain", help="give an order to the project Captain admin agent",
        description="Send an order to AgentBridge Captain for the current git repository (or a named project) and stream progress.")
    captain_parser.add_argument("goal", nargs="?", default=None, help="order for the Captain, or 'status' to list recent missions")
    captain_parser.add_argument("--project", default=None, help="project slug or name (default: match current directory)")
    captain_parser.add_argument("--repo", default=None, help="repository path (default: current directory)")
    captain_parser.add_argument("--auto", action="store_true", help="automatically approve the Captain's proposed plan")
    # Internal subprocess commands remain callable but are omitted from public help.
    sub.add_parser("_serve")
    sub.add_parser("_tray")
    args = parser.parse_args()
    if args.command not in ("_serve", "_tray", "update", "uninstall"):
        update = check_update(DATA)
        if update["available"]:
            print(f"Update available: AgentBridge {update['current']} → {update['latest']}. "
                  "Run 'agentbridge update' to install it.", file=sys.stderr)
    try:
        if args.command == "start":
            start(args)
        elif args.command == "stop":
            stop()
        elif args.command == "status":
            info = state()
            if info:
                print(f"Gateway: {'ready' if healthy(info['port'], credentials()['admin_token']) else 'not responding'} at http://127.0.0.1:{info['port']} (PID {info['pid']})")
            else:
                print("AgentBridge is not running under this CLI.")
        elif args.command == "autostart":
            autostart_command(args.action)
        elif args.command == "update":
            update_cli()
        elif args.command == "uninstall":
            uninstall_cli(purge=args.purge)
        elif args.command == "dashboard":
            info = state()
            if not info:
                raise RuntimeError("Start AgentBridge first with 'agentbridge start'.")
            print(f"Dashboard: http://127.0.0.1:{info['port']}")
            token = credentials()['admin_token']
            if args.show_token:
                print(f"Admin token: {token}")
            url = f"http://127.0.0.1:{info['port']}/#admin_token={urllib.parse.quote(token, safe='')}"
            if not webbrowser.open(url):
                raise RuntimeError("Could not open a browser. Run 'agentbridge dashboard --show-token' to sign in manually.")
        elif args.command == "captain":
            captain_command(args)
        elif args.command == "_tray":
            from app.tray import Tray
            Tray().run()
        else:
            import uvicorn
            from app.config import get_settings
            s = get_settings()
            uvicorn.run("app.main:app", host=s.host, port=s.port)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
