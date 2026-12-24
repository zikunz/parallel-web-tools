"""Tests for the CLI auto-updater module."""

import contextlib
import errno
import io
import json
import os
import shutil
import stat
import sys
import time
import zipfile
from unittest import mock

import pytest

from parallel_web_tools.cli import updater


class TestVersionComparison:
    """Tests for version comparison logic."""

    def test_newer_version_detected(self):
        """Should detect when latest version is newer."""
        from parallel_web_tools.cli.updater import _is_newer_version

        assert _is_newer_version("0.0.9", "0.0.8") is True
        assert _is_newer_version("0.1.0", "0.0.9") is True
        assert _is_newer_version("1.0.0", "0.9.9") is True

    def test_same_version_not_newer(self):
        """Should return False when versions are the same."""
        from parallel_web_tools.cli.updater import _is_newer_version

        assert _is_newer_version("0.0.8", "0.0.8") is False
        assert _is_newer_version("1.0.0", "1.0.0") is False

    def test_older_version_not_newer(self):
        """Should return False when latest is older."""
        from parallel_web_tools.cli.updater import _is_newer_version

        assert _is_newer_version("0.0.7", "0.0.8") is False
        assert _is_newer_version("0.9.0", "1.0.0") is False

    def test_prerelease_versions(self):
        """Should handle prerelease versions correctly."""
        from parallel_web_tools.cli.updater import _is_newer_version

        assert _is_newer_version("0.0.9", "0.0.9rc1") is True
        assert _is_newer_version("0.0.9rc2", "0.0.9rc1") is True
        assert _is_newer_version("0.0.9rc1", "0.0.9") is False

    def test_invalid_versions_fallback_safely(self):
        """Should return False for invalid versions (safe fallback)."""
        from parallel_web_tools.cli.updater import _is_newer_version

        # Invalid versions should return False (safe - don't prompt for update)
        assert _is_newer_version("invalid", "0.0.8") is False
        # Same strings should return False
        assert _is_newer_version("same", "same") is False


class TestConfigManagement:
    """Tests for config file management."""

    def test_load_json_file_returns_empty_dict_for_missing_file(self, tmp_path):
        """Should return empty dict when file doesn't exist."""
        from parallel_web_tools.cli.updater import _load_json_file

        result = _load_json_file(tmp_path / "nonexistent.json")
        assert result == {}

    def test_load_json_file_returns_empty_dict_for_invalid_json(self, tmp_path):
        """Should return empty dict when file contains invalid JSON."""
        from parallel_web_tools.cli.updater import _load_json_file

        invalid_file = tmp_path / "invalid.json"
        invalid_file.write_text("not valid json {{{")
        result = _load_json_file(invalid_file)
        assert result == {}

    def test_load_json_file_returns_content(self, tmp_path):
        """Should return parsed JSON content."""
        from parallel_web_tools.cli.updater import _load_json_file

        valid_file = tmp_path / "valid.json"
        valid_file.write_text('{"key": "value", "num": 42}')
        result = _load_json_file(valid_file)
        assert result == {"key": "value", "num": 42}

    def test_save_json_file_creates_file(self, tmp_path):
        """Should save JSON content to file."""
        from parallel_web_tools.cli import updater

        test_file = tmp_path / "test.json"
        with mock.patch.object(updater, "CONFIG_DIR", tmp_path):
            updater._save_json_file(test_file, {"test": True, "num": 42})

        assert test_file.exists()
        content = json.loads(test_file.read_text())
        assert content == {"test": True, "num": 42}

    def test_auto_update_check_defaults_to_true(self, tmp_path):
        """Auto-update check should default to True when no config exists."""
        from parallel_web_tools.cli import updater

        with mock.patch.object(updater, "CONFIG_FILE", tmp_path / "config.json"):
            assert updater.is_auto_update_check_enabled() is True

    def test_set_and_get_auto_update_check(self, tmp_path):
        """Should be able to set and get auto_update_check setting."""
        from parallel_web_tools.cli import updater

        config_file = tmp_path / "config.json"
        with mock.patch.object(updater, "CONFIG_FILE", config_file):
            with mock.patch.object(updater, "CONFIG_DIR", tmp_path):
                # Initially True (default)
                assert updater.is_auto_update_check_enabled() is True

                # Set to False
                updater.set_auto_update_check(False)
                assert updater.is_auto_update_check_enabled() is False

                # Set back to True
                updater.set_auto_update_check(True)
                assert updater.is_auto_update_check_enabled() is True


class TestShouldCheckForUpdates:
    """Tests for the should_check_for_updates logic."""

    def test_returns_false_when_not_standalone(self):
        """Should return False when not running as standalone binary."""
        from parallel_web_tools.cli import updater

        # sys.frozen is not set in normal Python execution
        assert updater.should_check_for_updates() is False

    def test_returns_false_when_auto_update_disabled(self, tmp_path):
        """Should return False when auto-update check is disabled."""
        from parallel_web_tools.cli import updater

        with mock.patch.object(updater, "CONFIG_FILE", tmp_path / "config.json"):
            with mock.patch.object(updater, "CONFIG_DIR", tmp_path):
                with mock.patch("sys.frozen", True, create=True):
                    updater.set_auto_update_check(False)
                    assert updater.should_check_for_updates() is False

    def test_returns_false_when_checked_recently(self, tmp_path):
        """Should return False when last check was recent."""
        from parallel_web_tools.cli import updater

        state_file = tmp_path / "update-state.json"
        state_file.write_text(json.dumps({"last_check": time.time()}))

        with mock.patch.object(updater, "UPDATE_STATE_FILE", state_file):
            with mock.patch.object(updater, "CONFIG_FILE", tmp_path / "config.json"):
                with mock.patch("sys.frozen", True, create=True):
                    assert updater.should_check_for_updates() is False

    def test_returns_true_when_check_interval_passed(self, tmp_path):
        """Should return True when enough time has passed since last check."""
        from parallel_web_tools.cli import updater

        # Set last check to more than 24 hours ago
        old_time = time.time() - (updater.UPDATE_CHECK_INTERVAL + 100)
        state_file = tmp_path / "update-state.json"
        state_file.write_text(json.dumps({"last_check": old_time}))

        with mock.patch.object(updater, "UPDATE_STATE_FILE", state_file):
            with mock.patch.object(updater, "CONFIG_FILE", tmp_path / "config.json"):
                with mock.patch.object(updater, "CONFIG_DIR", tmp_path):
                    with mock.patch("sys.frozen", True, create=True):
                        assert updater.should_check_for_updates() is True


class TestGetPlatform:
    """Tests for platform detection."""

    def test_darwin_arm64(self):
        """Should detect macOS ARM64."""
        from parallel_web_tools.cli.updater import get_platform

        with mock.patch("platform.system", return_value="Darwin"):
            with mock.patch("platform.machine", return_value="arm64"):
                assert get_platform() == "darwin-arm64"

    def test_darwin_x64(self):
        """Should detect macOS x64."""
        from parallel_web_tools.cli.updater import get_platform

        with mock.patch("platform.system", return_value="Darwin"):
            with mock.patch("platform.machine", return_value="x86_64"):
                assert get_platform() == "darwin-x64"

    def test_linux_x64(self):
        """Should detect Linux x64."""
        from parallel_web_tools.cli.updater import get_platform

        with mock.patch("platform.system", return_value="Linux"):
            with mock.patch("platform.machine", return_value="x86_64"):
                assert get_platform() == "linux-x64"

    def test_linux_arm64(self):
        """Should detect Linux ARM64."""
        from parallel_web_tools.cli.updater import get_platform

        with mock.patch("platform.system", return_value="Linux"):
            with mock.patch("platform.machine", return_value="aarch64"):
                assert get_platform() == "linux-arm64"

    def test_linux_arm64_alternate(self):
        """Should detect Linux ARM64 with arm64 machine string."""
        from parallel_web_tools.cli.updater import get_platform

        with mock.patch("platform.system", return_value="Linux"):
            with mock.patch("platform.machine", return_value="arm64"):
                assert get_platform() == "linux-arm64"

    def test_windows_x64(self):
        """Should detect Windows x64."""
        from parallel_web_tools.cli.updater import get_platform

        with mock.patch("platform.system", return_value="Windows"):
            with mock.patch("platform.machine", return_value="AMD64"):
                assert get_platform() == "windows-x64"

    def test_unsupported_platform_returns_none(self):
        """Should return None for unsupported platforms."""
        from parallel_web_tools.cli.updater import get_platform

        with mock.patch("platform.system", return_value="FreeBSD"):
            with mock.patch("platform.machine", return_value="amd64"):
                assert get_platform() is None


class TestCheckForUpdateNotification:
    """Tests for update notification checking."""

    def test_returns_notification_when_update_available(self):
        """Should return notification string when update is available."""
        from parallel_web_tools.cli import updater

        mock_release = {"tag_name": "v0.0.9", "assets": []}

        with mock.patch.object(updater, "_fetch_latest_release", return_value=mock_release):
            with mock.patch.object(updater, "_save_json_file"):
                result = updater.check_for_update_notification("0.0.8")
                assert result is not None
                assert "0.0.8" in result
                assert "0.0.9" in result

    def test_returns_none_when_up_to_date(self):
        """Should return None when already at latest version."""
        from parallel_web_tools.cli import updater

        mock_release = {"tag_name": "v0.0.8", "assets": []}

        with mock.patch.object(updater, "_fetch_latest_release", return_value=mock_release):
            with mock.patch.object(updater, "_save_json_file"):
                result = updater.check_for_update_notification("0.0.8")
                assert result is None

    def test_returns_none_on_network_error(self):
        """Should return None when GitHub API call fails."""
        from parallel_web_tools.cli import updater

        with mock.patch.object(updater, "_fetch_latest_release", return_value=None):
            with mock.patch.object(updater, "_save_json_file"):
                result = updater.check_for_update_notification("0.0.8")
                assert result is None

    def test_saves_state_by_default(self):
        """Should save state (last_check timestamp) by default."""
        from parallel_web_tools.cli import updater

        mock_release = {"tag_name": "v0.0.8", "assets": []}

        with mock.patch.object(updater, "_fetch_latest_release", return_value=mock_release):
            with mock.patch.object(updater, "_save_json_file") as mock_save:
                updater.check_for_update_notification("0.0.8", save_state=True)
                mock_save.assert_called_once()

    def test_does_not_save_state_when_disabled(self):
        """Should not save state when save_state=False."""
        from parallel_web_tools.cli import updater

        mock_release = {"tag_name": "v0.0.8", "assets": []}

        with mock.patch.object(updater, "_fetch_latest_release", return_value=mock_release):
            with mock.patch.object(updater, "_save_json_file") as mock_save:
                updater.check_for_update_notification("0.0.8", save_state=False)
                mock_save.assert_not_called()


class TestDownloadAndInstallUpdate:
    """Tests for the download and install update functionality."""

    def test_sets_executable_permission_on_unix(self, tmp_path):
        """Should set executable permission on the binary after update on Unix."""
        import stat
        import zipfile

        from parallel_web_tools.cli import updater

        # Create a mock install directory with a non-executable "parallel-cli" file
        install_dir = tmp_path / "install"
        install_dir.mkdir()
        exe_file = install_dir / "parallel-cli"
        exe_file.write_text("#!/bin/bash\necho 'test'")
        # Remove executable permissions
        exe_file.chmod(0o644)

        # Verify it's not executable initially
        assert not (exe_file.stat().st_mode & stat.S_IXUSR)

        # Create a mock zip archive with a parallel-cli folder structure
        archive_dir = tmp_path / "archive"
        archive_dir.mkdir()
        cli_dir = archive_dir / "parallel-cli"
        cli_dir.mkdir()
        new_exe = cli_dir / "parallel-cli"
        new_exe.write_text("#!/bin/bash\necho 'updated'")
        # zipfile doesn't preserve permissions, so this will be non-executable
        new_exe.chmod(0o644)

        zip_path = tmp_path / "parallel-cli-darwin-arm64.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.write(new_exe, "parallel-cli/parallel-cli")

        # Create mock release data
        mock_release = {
            "tag_name": "v99.0.0",
            "assets": [{"name": "parallel-cli-darwin-arm64.zip", "browser_download_url": f"file://{zip_path}"}],
        }

        # Mock the console
        class MockConsole:
            def print(self, *args, **kwargs):
                pass

        # Mock httpx to return our local zip file
        class MockResponse:
            def __init__(self, path):
                self.path = path
                self._content = open(path, "rb").read()

            def raise_for_status(self):
                pass

            def iter_bytes(self):
                yield self._content

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

        def mock_stream(method, url, **kwargs):
            return MockResponse(zip_path)

        with mock.patch.object(updater, "_fetch_latest_release", return_value=mock_release):
            with mock.patch.object(updater, "get_platform", return_value="darwin-arm64"):
                with mock.patch("sys.executable", str(exe_file)):
                    with mock.patch("platform.system", return_value="Darwin"):
                        with mock.patch("httpx.stream", mock_stream):
                            result = updater.download_and_install_update("0.0.1", MockConsole(), force=False)

        # The update should succeed
        assert result is True

        # The executable should now have the executable bit set
        mode = exe_file.stat().st_mode
        assert mode & stat.S_IXUSR, "User execute bit should be set"
        assert mode & stat.S_IXGRP, "Group execute bit should be set"
        assert mode & stat.S_IXOTH, "Other execute bit should be set"

    def test_resolves_symlink_to_real_install_dir(self, tmp_path):
        """Should resolve symlinks so update targets the real install dir, not the symlink parent."""
        import stat
        import zipfile

        from parallel_web_tools.cli import updater

        # Simulate the real install layout:
        #   ~/.local/share/parallel-cli/parallel-cli  (real binary)
        #   ~/.local/bin/parallel-cli                  (symlink)
        real_install_dir = tmp_path / "share" / "parallel-cli"
        real_install_dir.mkdir(parents=True)
        real_exe = real_install_dir / "parallel-cli"
        real_exe.write_text("#!/bin/bash\necho 'old'")
        real_exe.chmod(0o755)

        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        symlink_exe = bin_dir / "parallel-cli"
        symlink_exe.symlink_to(real_exe)

        # Create a zip archive with updated content
        archive_dir = tmp_path / "archive"
        archive_dir.mkdir()
        cli_dir = archive_dir / "parallel-cli"
        cli_dir.mkdir()
        new_exe = cli_dir / "parallel-cli"
        new_exe.write_text("#!/bin/bash\necho 'updated'")

        zip_path = tmp_path / "parallel-cli-darwin-arm64.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.write(new_exe, "parallel-cli/parallel-cli")

        mock_release = {
            "tag_name": "v99.0.0",
            "assets": [{"name": "parallel-cli-darwin-arm64.zip", "browser_download_url": f"file://{zip_path}"}],
        }

        class MockConsole:
            def print(self, *args, **kwargs):
                pass

        class MockResponse:
            def __init__(self, path):
                self._content = open(path, "rb").read()

            def raise_for_status(self):
                pass

            def iter_bytes(self):
                yield self._content

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

        def mock_stream(method, url, **kwargs):
            return MockResponse(zip_path)

        # Point sys.executable at the SYMLINK (as the OS would when running via symlink)
        with mock.patch.object(updater, "_fetch_latest_release", return_value=mock_release):
            with mock.patch.object(updater, "get_platform", return_value="darwin-arm64"):
                with mock.patch("sys.executable", str(symlink_exe)):
                    with mock.patch("platform.system", return_value="Darwin"):
                        with mock.patch("httpx.stream", mock_stream):
                            result = updater.download_and_install_update("0.0.1", MockConsole(), force=False)

        assert result is True

        # The REAL install dir should have been updated, not the bin dir
        assert real_exe.read_text() == "#!/bin/bash\necho 'updated'"
        assert real_exe.stat().st_mode & stat.S_IXUSR

        # The bin dir should NOT have had archive contents dumped into it
        assert not (bin_dir / "parallel-cli" / "parallel-cli").exists()


OLD_FILES = {"parallel-cli": "old exe", "_internal/base.txt": "old lib", "other-tool": "not ours"}


@pytest.fixture
def install(tmp_path, monkeypatch):
    """A CLI with its files directly in the install directory, and a release that updates it."""
    if sys.platform == "win32":
        pytest.skip("Windows updates take a different path")
    install_dir = tmp_path / "install"
    for name, content in OLD_FILES.items():
        path = install_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    archive = tmp_path / "release.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        for name, content, mode in (
            ("_internal/Python", "Python.framework/Python", stat.S_IFLNK | 0o755),
            ("_internal/Python.framework/Python", "new runtime", stat.S_IFREG | 0o644),
            ("_internal/base.txt", "new lib", stat.S_IFREG | 0o644),
            ("parallel-cli", "new exe", stat.S_IFREG | 0o644),
        ):
            info = zipfile.ZipInfo(f"parallel-cli/{name}")
            info.external_attr = mode << 16
            zf.writestr(info, content)

    response = mock.MagicMock()
    response.__enter__.return_value.iter_bytes.side_effect = lambda: [archive.read_bytes()]
    release = {
        "tag_name": "v99.0.0",
        "assets": [{"name": "parallel-cli-linux-x64.zip", "browser_download_url": "https://example.com/release.zip"}],
    }
    monkeypatch.setattr(updater, "_fetch_latest_release", lambda timeout=10: release)
    monkeypatch.setattr(updater, "get_platform", lambda: "linux-x64")
    monkeypatch.setattr(updater, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(updater, "UPDATE_STATE_FILE", tmp_path / "update-state.json")
    monkeypatch.setattr(updater, "_updated_this_process", False)
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr("httpx.stream", lambda *args, **kwargs: response)
    monkeypatch.setattr(sys, "executable", str(install_dir / "parallel-cli"))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    return install_dir


def update():
    """Update the CLI with a command that is started now."""
    time.sleep(0.02)  # The clock of a file system can have steps of 10 ms.
    with mock.patch("sys.executable", os.path.realpath(sys.executable)):  # PyInstaller resolves it at startup.
        return updater.download_and_install_update("0.0.1", mock.Mock())


def installed_version(install):
    """The directory of the version that the next command runs from."""
    return (install / "parallel-cli").resolve().parent


def files_in(directory):
    return {str(path.relative_to(directory)): path.read_text() for path in directory.rglob("*") if path.is_file()}


@pytest.fixture
def deprecation_notice(monkeypatch):
    notice = mock.Mock(message="This endpoint is deprecated.", successor=None, link=None, sunset=None)
    monkeypatch.setattr("parallel_web_tools.core.deprecation.get_notices", lambda: [notice])


class TestInstallVersion:
    """An update must not touch files that commands use, and the CLI must start whatever happens during it."""

    def test_first_update(self, install):
        assert update() is True

        version = installed_version(install)
        assert version.name.startswith("v99.0.0-")
        assert os.readlink(install / "parallel-cli") == f"parallel-cli-versions/{version.name}/parallel-cli"
        assert os.readlink(version / "_internal/Python") == "Python.framework/Python"
        assert files_in(version) == {
            "_internal/Python": "new runtime",
            "_internal/Python.framework/Python": "new runtime",
            "_internal/base.txt": "new lib",
            "parallel-cli": "new exe",
        }
        assert os.access(version / "parallel-cli", os.X_OK)
        assert version.stat().st_mode == version.parent.stat().st_mode  # Not only for the user who updates.
        assert (install / "_internal/base.txt").read_text() == "old lib"
        assert (install / "other-tool").read_text() == "not ours"

    def test_running_version_is_not_touched(self, install):
        update()
        running = installed_version(install)
        files = {path: path.stat().st_ino for path in running.rglob("*")}

        assert update() is True
        assert installed_version(install) != running
        assert {path: path.stat().st_ino for path in running.rglob("*")} == files

    def test_removes_what_an_earlier_update_replaced(self, install):
        versions = install / "parallel-cli-versions"
        update()
        first = installed_version(install)
        update()
        second = installed_version(install)
        assert set(versions.iterdir()) == {first, second}
        assert not (install / "_internal").exists()

        os.utime(second, (2**32, 2**32))  # An archive can set the modification time.
        time.sleep(0.02)
        simultaneous_update = versions / "v99.0.0-other"
        simultaneous_update.mkdir()
        update()
        assert set(versions.iterdir()) == {second, simultaneous_update, installed_version(install)}
        assert (install / "other-tool").read_text() == "not ours"

    def test_command_that_was_started_before_another_update(self, install):
        update()
        installed = installed_version(install)

        assert updater.download_and_install_update("0.0.1", mock.Mock()) is True
        assert list(installed.parent.iterdir()) == [installed]

        release = updater._fetch_latest_release()
        assert release
        release["tag_name"] = "v99.0.1"
        assert updater.download_and_install_update("0.0.1", mock.Mock()) is True
        assert installed_version(install).name.startswith("v99.0.1-")
        assert (install / "_internal/base.txt").read_text() == "old lib"

    def test_new_version_stays_when_the_clock_was_wrong(self, install, monkeypatch):
        update()
        running = installed_version(install)
        monkeypatch.setattr(os.path, "getctime", lambda path: 2 if path == running else 1)

        assert update() is True
        assert (install / "parallel-cli").read_text() == "new exe"

    @pytest.mark.parametrize("error", [OSError(errno.ENOSPC, "No space left on device"), KeyboardInterrupt()])
    def test_failed_copy_keeps_the_current_version(self, install, monkeypatch, error):
        def copytree(src, dst, **kwargs):
            (dst / "parallel-cli").write_text("incomplete")
            raise error

        monkeypatch.setattr(shutil, "copytree", copytree)

        with contextlib.suppress(KeyboardInterrupt):
            assert update() is False
        assert files_in(install) == OLD_FILES

    def test_failed_switch_keeps_the_current_version(self, install, monkeypatch):
        monkeypatch.setattr(os, "replace", mock.Mock(side_effect=PermissionError))

        assert update() is False
        assert files_in(install) == OLD_FILES

    def test_interrupt_after_the_switch_keeps_the_new_version(self, install, monkeypatch):
        replace = os.replace

        def replace_then_interrupt(src, dst):
            replace(src, dst)
            raise KeyboardInterrupt

        monkeypatch.setattr(os, "replace", replace_then_interrupt)

        with pytest.raises(KeyboardInterrupt):
            update()
        assert (install / "parallel-cli").read_text() == "new exe"

    def test_archive_without_the_executable_is_not_installed(self, install, tmp_path):
        with zipfile.ZipFile(tmp_path / "release.zip", "w") as zf:
            zf.writestr("parallel-cli/_internal/base.txt", "new lib")

        assert update() is False
        assert files_in(install) == OLD_FILES

    def test_archive_cannot_write_through_its_links(self, install, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        with zipfile.ZipFile(tmp_path / "release.zip", "w") as zf:
            link = zipfile.ZipInfo("parallel-cli/_internal")
            link.external_attr = (stat.S_IFLNK | 0o755) << 16
            zf.writestr(link, str(outside))
            zf.writestr("parallel-cli/_internal/base.txt", "new lib")

        assert update() is False
        assert files_in(install) == OLD_FILES
        assert not any(outside.iterdir())

    def test_auto_update_keeps_stdout_clean(self, install, capsys):
        from parallel_web_tools.cli.commands import _auto_update

        _auto_update()

        output = capsys.readouterr()
        assert output.out == ""
        assert "Updated to v99.0.0" in output.err

    @pytest.mark.parametrize("start_update", ["_auto_update", "_handle_deprecations"])
    def test_output_is_handed_over_before_an_update(self, install, monkeypatch, deprecation_notice, start_update):
        """A command that is killed during the update must not lose the result it already has."""
        from parallel_web_tools.cli import commands

        pipe = io.BytesIO()
        received = []
        monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(pipe))
        monkeypatch.setattr(updater, "_fetch_latest_release", lambda timeout: received.append(pipe.getvalue()))

        print("result")
        getattr(commands, start_update)()

        assert received == [b"result\n"]

    @pytest.mark.parametrize("start_update", ["_auto_update", "_handle_deprecations"])
    def test_update_does_not_need_stdout(self, install, monkeypatch, deprecation_notice, capsys, start_update):
        """For example when the output of the command goes to head."""
        from parallel_web_tools.cli import commands

        monkeypatch.setattr(sys, "stdout", mock.Mock(flush=mock.Mock(side_effect=BrokenPipeError)))

        getattr(commands, start_update)()

        assert "Updated to v99.0.0" in capsys.readouterr().err
