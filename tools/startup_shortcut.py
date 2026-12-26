"""Create or remove a Startup-folder or Ctrl+Alt+S Start Menu shortcut (no console window).
    python tools\\startup_shortcut.py create [--launch|--all]   (alias: --install)
    python tools\\startup_shortcut.py remove [--launch|--all]   (alias: --remove)
    python tools\\startup_shortcut.py status [--launch|--all]   (alias: --status)
On live first run, the app auto-bootstraps both the Windows Startup shortcut and the
Ctrl+Alt+S Start Menu launch shortcut (configurable in Settings -> General)."""
import os
import subprocess
import sys
from pathlib import Path

NAME = "Stock Alert Widget.lnk"
LAUNCH_HOTKEY = "Ctrl+Alt+S"
ROOT = Path(__file__).resolve().parent.parent
ALIASES = {"--install": "create", "--remove": "remove", "--status": "status"}


def programs_dir() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs"


def startup_dir() -> Path:
    return programs_dir() / "Startup"


def shortcut_path() -> Path:
    return startup_dir() / NAME


def launch_shortcut_path() -> Path:
    return programs_dir() / NAME


def is_installed() -> bool:
    return shortcut_path().exists()


def is_launch_shortcut_installed() -> bool:
    return launch_shortcut_path().exists()


def _create_lnk(lnk: Path, *, hotkey: str = "") -> Path:
    pyw = Path(sys.executable).with_name("pythonw.exe")
    if not pyw.exists():
        raise FileNotFoundError(f"pythonw.exe not found next to {sys.executable}")
    lnk.parent.mkdir(parents=True, exist_ok=True)
    # paths go through the environment, not into the PowerShell text, so apostrophes in a path are safe
    ps = ("$ErrorActionPreference='Stop';"
          "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:SAW_LNK);"
          "$s.TargetPath=$env:SAW_TARGET;$s.Arguments=$env:SAW_ARGS;$s.WorkingDirectory=$env:SAW_DIR;"
          "if($env:SAW_HOTKEY){$s.Hotkey=$env:SAW_HOTKEY};"
          "$s.Description='Stock Alert Widget';$s.Save()")
    env = dict(
        os.environ,
        SAW_LNK=str(lnk),
        SAW_TARGET=str(pyw),
        SAW_ARGS=f'"{ROOT / "main.py"}"',
        SAW_DIR=str(ROOT),
        SAW_HOTKEY=hotkey,
    )
    run_kw = {
        "check": True,
        "env": env,
        "timeout": 30,
        "capture_output": True,
        "text": True,
    }
    if sys.platform == "win32":
        run_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            **run_kw,
        )
    except subprocess.CalledProcessError as exc:
        raw_err = (exc.stderr or exc.stdout or "").strip()
        first_line = next((ln.strip() for ln in raw_err.splitlines() if ln.strip()), "")
        detail = first_line[:160] if first_line else f"exit code {exc.returncode}"
        raise RuntimeError(f"Could not create shortcut: {detail}") from None
    except subprocess.TimeoutExpired:
        raise RuntimeError("Could not create shortcut: timed out waiting for PowerShell") from None
    except OSError as exc:
        raise RuntimeError(f"Could not create shortcut: {exc}") from None
    return lnk


def create_startup_shortcut() -> Path:
    return _create_lnk(shortcut_path())


def create_launch_shortcut(hotkey: str = LAUNCH_HOTKEY) -> Path:
    return _create_lnk(launch_shortcut_path(), hotkey=hotkey)


def remove_launch_shortcut() -> bool:
    lnk = launch_shortcut_path()
    if lnk.exists():
        lnk.unlink()
        return True
    return False


def ensure_default_shortcuts(hotkey: str = LAUNCH_HOTKEY) -> dict[str, bool]:
    """Ensure both Windows Startup and Ctrl+Alt+S Start Menu launch shortcuts exist."""
    if not is_installed():
        create_startup_shortcut()
    if not is_launch_shortcut_installed():
        create_launch_shortcut(hotkey=hotkey)
    return {"startup": is_installed(), "launch_hotkey": is_launch_shortcut_installed()}


def create() -> Path:
    try:
        return create_startup_shortcut()
    except (FileNotFoundError, RuntimeError) as exc:
        sys.exit(str(exc))


def remove() -> bool:
    lnk = shortcut_path()
    if lnk.exists():
        lnk.unlink()
        return True
    return False


def status() -> str:
    lnk = shortcut_path()
    return f"Startup shortcut ({lnk}): {'INSTALLED' if lnk.exists() else 'NOT INSTALLED'}"


def launch_status() -> str:
    lnk = launch_shortcut_path()
    return f"Start Menu launch shortcut ({lnk}, {LAUNCH_HOTKEY}): {'CONFIGURED' if lnk.exists() else 'MISSING'}"


def main(argv=None) -> int:
    raw = [ALIASES.get(a, a) for a in (sys.argv[1:] if argv is None else argv)]
    if len(raw) not in (1, 2) or raw[0] not in ("create", "remove", "status"):
        print("usage: python tools\\startup_shortcut.py create|remove|status [--launch|--all]")
        return 2
    cmd = raw[0]
    scope = "startup"
    if len(raw) == 2:
        if raw[1] == "--launch":
            scope = "launch"
        elif raw[1] == "--all":
            scope = "all"
        else:
            print("usage: python tools\\startup_shortcut.py create|remove|status [--launch|--all]")
            return 2

    if cmd == "status":
        if scope in ("startup", "all"):
            print(status())
        if scope in ("launch", "all"):
            print(launch_status())
    elif cmd == "remove":
        if scope in ("startup", "all"):
            print(f"Startup shortcut {'removed' if remove() else 'was not present'}: {shortcut_path()}")
        if scope in ("launch", "all"):
            print(
                f"Start Menu launch shortcut {'removed' if remove_launch_shortcut() else 'was not present'}: "
                f"{launch_shortcut_path()}"
            )
    else:
        if sys.platform != "win32":
            print("Creating the shortcut only works on Windows.")
            return 1
        try:
            if scope == "startup":
                print(f"Created {create()}")
            elif scope == "launch":
                print(f"Created {create_launch_shortcut()}")
            else:
                print(f"Created {create()}")
                print(f"Created {create_launch_shortcut()}")
        except (FileNotFoundError, RuntimeError) as exc:
            sys.exit(str(exc))
    return 0


if __name__ == "__main__":
    sys.exit(main())
