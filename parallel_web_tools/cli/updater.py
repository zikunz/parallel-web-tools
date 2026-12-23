"""Auto-update checker for standalone CLI."""

import json
import os
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

# Update check interval (24 hours)
UPDATE_CHECK_INTERVAL = 86400

# Retry interval after another command kept an update from being installed (1 hour)
UPDATE_RETRY_INTERVAL = 3600

# Config directory
CONFIG_DIR = Path.home() / ".parallel-cli"
CONFIG_FILE = CONFIG_DIR / "config.json"
UPDATE_STATE_FILE = CONFIG_DIR / "update-state.json"

# Set once this process installed an update, so it is not installed twice.
_updated_this_process = False

# File descriptor holding this process's lock on the install directory.
_install_lock: int | None = None

# Updates put new files in a directory with this prefix inside the install directory.
STAGING_PREFIX = ".parallel-cli-update-"


def _load_json_file(path: Path) -> dict:
    """Load JSON from file, returning empty dict on any error."""
    if path.exists():
        try:
            return json.loads(path.read_text())
        except Exception:
            pass
    return {}


def _save_json_file(path: Path, data: dict, indent: int | None = None) -> None:
    """Save JSON to file, creating parent directories as needed."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=indent))


def is_auto_update_check_enabled() -> bool:
    """Check if auto-update check is enabled in config (default: True)."""
    return _load_json_file(CONFIG_FILE).get("auto_update_check", True)


def set_auto_update_check(enabled: bool) -> None:
    """Enable or disable auto-update check."""
    config = _load_json_file(CONFIG_FILE)
    config["auto_update_check"] = enabled
    _save_json_file(CONFIG_FILE, config, indent=2)


def lock_install() -> None:
    """Hold a shared lock on the install directory until this process exits.

    A frozen CLI imports modules from its own executable while it runs, so a
    command crashes if the files change under it. An update needs the exclusive
    lock, so it never replaces files that another command is using.
    """
    global _install_lock
    if not getattr(sys, "frozen", False) or sys.platform == "win32":
        return

    import fcntl

    try:
        lock = os.open(Path(sys.executable).resolve().parent, os.O_RDONLY)
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            # An update is replacing the files this process was started from. Start again once it is done.
            fcntl.flock(lock, fcntl.LOCK_SH)
            os.execve(sys.executable, sys.argv, {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"})
    except OSError:
        return  # This file system has no locks. Run without one, as on Windows.
    _install_lock = lock


class InstallInUseError(Exception):
    """Another command is running, so its files cannot be replaced."""

    def __init__(self) -> None:
        super().__init__("Another parallel-cli command is running. Run parallel-cli update after it ends.")


@contextmanager
def _exclusive_install_lock() -> Iterator[bool]:
    """Keep new commands waiting until the block ends. Fail if another one is already running.

    Yields False where the install cannot be locked, for example on Windows.
    """
    if _install_lock is None:
        yield False
        return

    import fcntl

    locked = True
    try:
        try:
            fcntl.flock(_install_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise InstallInUseError from None
        except OSError:
            locked = False  # This file system has no exclusive locks.
        yield locked
    finally:
        try:
            fcntl.flock(_install_lock, fcntl.LOCK_SH)
        except OSError:
            pass  # The file system no longer has locks. Go on without one.


def _install_in_use() -> bool:
    """Check if another command is running from this install."""
    try:
        with _exclusive_install_lock():
            return False
    except InstallInUseError:
        return True


def should_check_for_updates() -> bool:
    """Check if we should check for updates now.

    Returns True if running in standalone mode, auto-update is enabled,
    enough time has passed since last check, and no other command is running.
    """
    if not getattr(sys, "frozen", False):
        return False
    if not is_auto_update_check_enabled():
        return False
    state = _load_json_file(UPDATE_STATE_FILE)
    if time.time() <= state.get("retry_at", state.get("last_check", 0) + UPDATE_CHECK_INTERVAL):
        return False
    # Leave the update to the last command that is still running.
    return not _install_in_use()


def _is_newer_version(latest: str, current: str) -> bool:
    """Check if latest version is newer than current version."""
    from packaging.version import Version

    try:
        return Version(latest) > Version(current)
    except Exception:
        # If version parsing fails, only return True if they differ
        # and latest looks like a higher version (simple heuristic)
        if latest == current:
            return False
        # Fall back to string comparison - not perfect but safe
        # This will return False for most edge cases, avoiding false positives
        return False


def _fetch_latest_release(timeout: int = 10) -> dict | None:
    """Fetch latest release info from GitHub. Returns None on error."""
    import httpx

    try:
        resp = httpx.get(
            "https://api.github.com/repos/parallel-web/parallel-web-tools/releases/latest",
            timeout=timeout,
            follow_redirects=True,
        )
        resp.raise_for_status()
        return resp.json()
    except Exception:
        return None


def check_for_update_notification(current_version: str, save_state: bool = True) -> str | None:
    """Check for updates and return notification message if available.

    Args:
        current_version: The current CLI version
        save_state: If True, updates the last_check timestamp (for automatic checks).
                   Set to False for explicit --check calls to avoid resetting the timer.

    Returns None if no update available or on error.
    This is designed to be fast and non-blocking.
    """
    # Update last check time (so we don't spam on errors)
    if save_state:
        _save_json_file(UPDATE_STATE_FILE, {"last_check": time.time()})

    release = _fetch_latest_release(timeout=5)
    if not release:
        return None

    latest_version = release["tag_name"].lstrip("v")
    if not _is_newer_version(latest_version, current_version):
        return None

    return f"Update available: v{current_version} → v{latest_version}"


def _mark_updated() -> None:
    global _updated_this_process
    _updated_this_process = True


def get_platform() -> str | None:
    """Get platform string for downloads."""
    import platform

    system = platform.system().lower()
    machine = platform.machine().lower()

    if system == "darwin":
        return "darwin-arm64" if machine == "arm64" else "darwin-x64"
    elif system == "linux":
        return "linux-arm64" if machine in ("arm64", "aarch64") else "linux-x64"
    elif system == "windows":
        return "windows-x64"
    return None


def _extract_archive(archive_path: Path, dest: Path) -> None:
    """Extract a release archive with its symlinks, which zipfile writes as text files."""
    import stat
    import zipfile

    links = []
    with zipfile.ZipFile(archive_path, "r") as zf:
        for info in zf.infolist():
            path = Path(zf.extract(info, dest))
            if stat.S_ISLNK(info.external_attr >> 16):
                links.append(path)

    # Create links last so that no entry is written through one.
    for path in links:
        target = path.read_text()
        path.unlink()
        path.symlink_to(target)


def _back_up(path: Path, backup: Path) -> None:
    """Move part of the install to backup, which exists only once it is complete."""
    import errno
    import shutil

    try:
        os.rename(path, backup)
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
        # A directory that is part of a container image can only be copied and deleted.
        partial = backup.parent.with_name("partial")
        shutil.copytree(path, partial, symlinks=True)
        os.rename(partial, backup)
        shutil.rmtree(path)


def _replace_install(new_cli_dir: Path, install_dir: Path) -> None:
    """Swap in the new version once it is complete on disk, and swap back if that fails."""
    import shutil
    import tempfile

    # Stage inside the install directory so that each move is a quick rename.
    with tempfile.TemporaryDirectory(prefix=STAGING_PREFIX, dir=install_dir, ignore_cleanup_errors=True) as tmp_dir:
        staged = Path(tmp_dir) / "new"
        previous = Path(tmp_dir) / "old"
        shutil.copytree(new_cli_dir, staged, symlinks=True)
        previous.mkdir()

        with _exclusive_install_lock():
            try:
                for item in sorted(staged.iterdir()):
                    dest = install_dir / item.name
                    if dest.exists():
                        _back_up(dest, previous / item.name)
                    os.rename(item, dest)
            except BaseException:
                for item in sorted(previous.iterdir()):
                    dest = install_dir / item.name
                    if dest.exists():
                        shutil.move(dest, staged / item.name)
                    os.rename(item, dest)
                raise


def download_and_install_update(current_version: str, console, force: bool = False) -> bool:
    """Download and install the latest update.

    Args:
        current_version: The current CLI version
        console: Rich console for output
        force: If True, reinstall even if already at latest version

    Returns True on success, False on failure.
    """
    import hashlib
    import platform
    import shutil
    import tempfile

    import httpx

    plat = get_platform()
    if not plat:
        console.print("[red]Unsupported platform[/red]")
        return False

    console.print("[dim]Checking for updates...[/dim]")
    release = _fetch_latest_release(timeout=10)
    if not release:
        console.print("[red]Failed to check for updates[/red]")
        return False

    latest_version = release["tag_name"].lstrip("v")

    if not _is_newer_version(latest_version, current_version) and not force:
        console.print(f"[green]Already up to date (v{current_version})[/green]")
        return True

    if force and not _is_newer_version(latest_version, current_version):
        console.print(f"[cyan]Reinstalling v{latest_version}...[/cyan]")
    else:
        console.print(f"[cyan]Updating: v{current_version} → v{latest_version}[/cyan]")

    # Find the asset for our platform
    archive_name = f"parallel-cli-{plat}.zip"
    checksum_name = f"{archive_name}.sha256"

    archive_url = None
    checksum_url = None
    for asset in release["assets"]:
        if asset["name"] == archive_name:
            archive_url = asset["browser_download_url"]
        elif asset["name"] == checksum_name:
            checksum_url = asset["browser_download_url"]

    if not archive_url:
        console.print(f"[red]No release found for platform: {plat}[/red]")
        return False

    try:
        # Stop before the download if the update cannot be installed yet.
        with _exclusive_install_lock() as locked:
            if locked:
                # No other update is running, so these are from updates that were killed.
                for leftover in Path(sys.executable).resolve().parent.glob(f"{STAGING_PREFIX}*"):
                    shutil.rmtree(leftover, ignore_errors=True)

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            archive_path = tmp_path / archive_name

            # Download archive
            console.print("[dim]Downloading...[/dim]")
            with httpx.stream("GET", archive_url, timeout=120, follow_redirects=True) as resp:
                resp.raise_for_status()
                with open(archive_path, "wb") as f:
                    for chunk in resp.iter_bytes():
                        f.write(chunk)

            # Verify checksum if available
            if checksum_url:
                try:
                    resp = httpx.get(checksum_url, timeout=10, follow_redirects=True)
                    expected_checksum = resp.text.strip()

                    with open(archive_path, "rb") as f:
                        actual_checksum = hashlib.sha256(f.read()).hexdigest()

                    if actual_checksum != expected_checksum:
                        console.print("[red]Checksum verification failed[/red]")
                        return False
                except Exception:
                    console.print("[yellow]Warning: Could not verify checksum[/yellow]")

            # Extract archive
            console.print("[dim]Installing...[/dim]")
            extract_dir = tmp_path / "extracted"
            _extract_archive(archive_path, extract_dir)

            # Find the current executable location (resolve symlinks so we
            # update the real install dir, not e.g. ~/.local/bin/)
            current_exe = Path(sys.executable).resolve()
            install_dir = current_exe.parent

            # The archive contains a parallel-cli folder
            new_cli_dir = extract_dir / "parallel-cli"
            if not new_cli_dir.exists():
                console.print("[red]Invalid archive structure[/red]")
                return False

            # Replace the installation
            system = platform.system().lower()
            if system == "windows":
                # Rename current to .old, copy new
                backup_dir = install_dir.parent / "parallel-cli.old"
                if backup_dir.exists():
                    shutil.rmtree(backup_dir)
                shutil.move(str(install_dir), str(backup_dir))
                shutil.copytree(str(new_cli_dir), str(install_dir))
                console.print(f"[green]Updated to v{latest_version}[/green]")
                console.print("[dim]Please restart the CLI to use the new version[/dim]")
                _mark_updated()
            else:
                # zipfile doesn't preserve Unix permissions, so we need to
                # set the executable bit (equivalent to chmod +x)
                main_exe = new_cli_dir / "parallel-cli"
                if main_exe.exists():
                    main_exe.chmod(main_exe.stat().st_mode | 0o111)

                _replace_install(new_cli_dir, install_dir)
                console.print(f"[green]Updated to v{latest_version}[/green]")
                _mark_updated()

            return True

    except InstallInUseError as e:
        # A daily attempt could keep failing on a machine where commands often overlap.
        state = _load_json_file(UPDATE_STATE_FILE)
        state["retry_at"] = time.time() + UPDATE_RETRY_INTERVAL
        _save_json_file(UPDATE_STATE_FILE, state)
        console.print(f"[yellow]{e}[/yellow]")
        return False
    except Exception as e:
        console.print(f"[red]Update failed: {e}[/red]")
        return False


# Deprecation-triggered updates bypass the daily interval but are still
# rate-limited, so repeated commands don't hit the GitHub API every time.
DEPRECATION_CHECK_INTERVAL = 3600


def detect_install_method(executable: str | None = None, frozen: bool | None = None) -> str:
    """Return how this CLI was installed: standalone, homebrew, npm, uv-tool, or pip."""
    exe = (executable or sys.executable).replace("\\", "/")
    try:
        exe = str(Path(exe).resolve()).replace("\\", "/")
    except Exception:
        pass
    is_frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    if "/Caskroom/" in exe or "/Cellar/" in exe:
        return "homebrew"
    if "/node_modules/" in exe:
        return "npm"
    if is_frozen:
        return "standalone"
    if "/uv/tools/" in exe:
        return "uv-tool"
    return "pip"


UPDATE_COMMANDS = {
    "standalone": "parallel-cli update",
    "homebrew": "brew upgrade --cask parallel-cli",
    "npm": "npm install -g parallel-web-cli@latest",
    "uv-tool": "uv tool upgrade parallel-web-tools",
    "pip": "pip install --upgrade parallel-web-tools",
}


def _deprecation_check_due() -> bool:
    last = _load_json_file(UPDATE_STATE_FILE).get("last_deprecation_check", 0)
    return (time.time() - last) > DEPRECATION_CHECK_INTERVAL


def _save_deprecation_check(latest_version: str | None) -> None:
    state = _load_json_file(UPDATE_STATE_FILE)
    state["last_deprecation_check"] = time.time()
    if latest_version:
        state["latest_version"] = latest_version
    _save_json_file(UPDATE_STATE_FILE, state)


def _latest_version_for_deprecation() -> str | None:
    """Latest release version, from GitHub at most once per interval, else from saved state."""
    if not _deprecation_check_due():
        return _load_json_file(UPDATE_STATE_FILE).get("latest_version")
    release = _fetch_latest_release(timeout=5)
    latest = release["tag_name"].lstrip("v") if release and release.get("tag_name") else None
    _save_deprecation_check(latest)
    return latest


def _describe_notice(notice) -> str:
    parts = [notice.message or f"{notice.endpoint or 'An API endpoint'} is deprecated."]
    if notice.successor:
        parts.append(f"Replacement: {notice.successor}")
    if notice.link:
        parts.append(f"Docs: {notice.link}")
    if notice.sunset:
        parts.append(f"Sunset: {notice.sunset}")
    return " ".join(parts)


def handle_deprecation_notices(current_version: str, notices: list, console) -> str | None:
    """React to deprecated API calls made by this CLI run.

    Standalone installs with auto-update enabled update themselves when a newer
    release exists. In every other case, print a notice on ``console`` (stderr)
    that tells the user or the invoking agent how to update.

    Returns "updated", "notified", or None when there was nothing to do.
    """
    global _updated_this_process
    if not notices:
        return None

    for notice in notices:
        console.print(f"[yellow][deprecated] {_describe_notice(notice)}[/yellow]", highlight=False)

    method = detect_install_method()
    try:
        latest = _latest_version_for_deprecation()
    except Exception:
        latest = None
    newer_available = bool(latest) and _is_newer_version(latest, current_version)

    if _updated_this_process:
        return "updated"

    must_wait = time.time() <= _load_json_file(UPDATE_STATE_FILE).get("retry_at", 0) or _install_in_use()
    if newer_available and method == "standalone" and is_auto_update_check_enabled() and not must_wait:
        console.print("[dim]This parallel-cli version calls deprecated Parallel APIs. Updating...[/dim]")
        try:
            if download_and_install_update(current_version, console):
                _updated_this_process = True
                console.print("[dim]Run the command again to use the new version.[/dim]")
                return "updated"
        except Exception:
            pass

    command = UPDATE_COMMANDS[method]
    if newer_available:
        console.print(
            f"[yellow][parallel-cli] UPDATE REQUIRED: parallel-cli v{current_version} calls deprecated "
            f"Parallel APIs. v{latest} is available. Update with: {command}[/yellow]",
            highlight=False,
        )
    else:
        console.print(
            f"[yellow][parallel-cli] parallel-cli v{current_version} calls deprecated Parallel APIs. "
            f"Update when a newer release is available: {command}[/yellow]",
            highlight=False,
        )
    return "notified"
