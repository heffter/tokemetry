"""Behaviour of the Linux/macOS installer, with stand-ins for the system tools.

``uv``, ``systemctl``, ``launchctl`` and the collector are fakes on ``PATH``, so
nothing is installed. ``uname`` chooses the platform, which also covers the
macOS path on Linux.
"""

from __future__ import annotations

import os
import plistlib
import shutil
import stat
import subprocess
import tomllib
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.name != "posix" or shutil.which("bash") is None, reason="requires a POSIX bash"
)

_INSTALLER = Path(__file__).parents[4] / "deploy" / "collector" / "install.sh"


class Machine:
    """A throwaway home directory with fake system tools."""

    def __init__(self, root: Path, system: str) -> None:
        self.home = root / "home"
        self.bin = self.home / ".local" / "bin"
        self.bin.mkdir(parents=True)
        self.calls = root / "calls.log"
        self.calls.touch()
        self.config = self.home / ".config" / "tokemetry" / "collector.toml"
        self.fake("uname", f'[ "$1" = -n ] && echo this-host || echo {system}')
        self.uv()
        self.program = self.home / ".local/share/tokemetry/collector/bin/tokemetry-collector"
        self.program.parent.mkdir(parents=True)
        self.collector("exit 0")
        for name in ("systemctl", "loginctl", "launchctl"):
            self.fake(name, self._log(name))

    def uv(self, *, reads_lock: bool = True, old_tool: bool = False) -> None:
        """A stand-in for uv."""
        self.fake(
            "uv",
            'case "$1 $2" in\n'
            f'"tree --quiet") exit {0 if reads_lock else 2} ;;\n'
            f'"tool list") echo "{"tokemetry-collector v0.1.0" if old_tool else ""}" ;;\n'
            f"*) {self._log('uv')} ;;\nesac",
        )

    def collector(self, body: str) -> None:
        """What the installed collector does."""
        self.program.write_text(
            f"#!/bin/sh\n{self._log('collector')}\n{body}\n", encoding="utf-8"
        )
        self.program.chmod(0o755)

    def _log(self, name: str) -> str:
        return f'echo "{name} $*" >> "{self.calls}"'

    def fake(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)

    def install(self, *args: str, token: str = "") -> subprocess.CompletedProcess[str]:
        env = {
            "HOME": str(self.home),
            "USER": "tester",
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "TOKEMETRY_TOKEN": token,
        }
        return subprocess.run(
            ["bash", str(_INSTALLER), *args],
            cwd=self.home, env=env, stdin=subprocess.DEVNULL, capture_output=True,
            text=True, check=False,
        )

    def settings(self) -> dict[str, object]:
        return tomllib.loads(self.config.read_text(encoding="utf-8"))

    def called(self) -> str:
        return self.calls.read_text(encoding="utf-8")


@pytest.fixture
def linux(tmp_path: Path) -> Machine:
    return Machine(tmp_path, "Linux")


def test_linux_install_checks_the_server_then_starts_the_service(linux: Machine) -> None:
    result = linux.install("--server-url", "http://nas:8787", token=" tkm_a\r\n")

    assert result.returncode == 0, result.stderr
    settings = linux.settings()
    assert settings["server_url"] == "http://nas:8787"
    assert settings["api_token"] == "tkm_a"
    assert settings["machine_name"] == "this-host"
    assert stat.S_IMODE(linux.config.stat().st_mode) == 0o600
    called = linux.called()
    # Checksums come from the lock file; without --reinstall-package uv keeps an
    # outdated build of the same directory.
    assert "uv sync --quiet --frozen " in called
    assert "--reinstall-package tokemetry-collector" in called
    assert "uninstall" not in called
    assert stat.S_IMODE(linux.config.parent.stat().st_mode) == 0o700
    assert called.index("--check") < called.index("systemctl --user restart tokemetry-collector")
    unit = linux.home / ".config/systemd/user/tokemetry-collector.service"
    command = f'ExecStart="{linux.program}" --config "{linux.config}"'
    assert command in unit.read_text(encoding="utf-8")


def test_a_relative_config_path_is_made_absolute(linux: Machine) -> None:
    assert linux.install("--config", "mine.toml", token="tkm_a").returncode == 0
    unit = linux.home / ".config/systemd/user/tokemetry-collector.service"
    assert f'--config "{linux.home}/mine.toml"' in unit.read_text(encoding="utf-8")


def test_an_outdated_uv_is_named_before_anything_is_changed(linux: Machine) -> None:
    linux.uv(reads_lock=False)
    result = linux.install("--server-url", "http://nas:8787", token="tkm_a")
    assert result.returncode != 0
    assert "uv self update" in result.stderr
    assert linux.called() == ""


def test_a_refused_token_registers_nothing_unless_told_to(linux: Machine) -> None:
    linux.collector("exit 1")
    result = linux.install("--server-url", "http://nas:8787", token="tkm_bad")
    assert result.returncode != 0
    assert "NOT registered" in result.stderr
    assert "restart" not in linux.called()

    assert linux.install("--skip-check").returncode == 0
    assert "restart" in linux.called()


def test_a_second_run_changes_only_what_it_is_given(linux: Machine) -> None:
    linux.install("--server-url", "http://old:8787", "--machine-name", "mine", token="tkm_a")
    with linux.config.open("a", encoding="utf-8") as config:
        config.write('\n[sources.other]\nserver_url = "not the top level"\n')

    assert linux.install("--server-url", "http://nas:8787").returncode == 0

    settings = linux.settings()
    assert settings["server_url"] == "http://nas:8787"
    assert settings["api_token"] == "tkm_a"
    assert settings["machine_name"] == "mine"
    assert settings["sources"]["other"]["server_url"] == "not the top level"  # type: ignore[index]


def test_a_key_that_was_removed_is_added_above_the_tables(linux: Machine) -> None:
    linux.config.parent.mkdir(parents=True)
    linux.config.write_text(
        'server_url = "http://a:1"\napi_token = "tkm_a"\n\n[sources.claude_code]\nenabled = true\n',
        encoding="utf-8",
    )
    assert linux.install("--machine-name", "added").returncode == 0
    assert linux.settings()["machine_name"] == "added"


def test_a_value_that_would_break_the_config_is_refused(linux: Machine) -> None:
    linux.install("--server-url", "http://nas:8787", token="tkm_a")
    before = linux.config.read_bytes()
    assert linux.install("--machine-name", 'my "pc"').returncode != 0
    assert linux.config.read_bytes() == before


def test_macos_loads_an_agent_with_the_paths_of_this_user(tmp_path: Path) -> None:
    mac = Machine(tmp_path, "Darwin")
    result = mac.install("--server-url", "http://nas:8787", token="tkm_a")

    assert result.returncode == 0, result.stderr
    agent = mac.home / "Library/LaunchAgents/com.tokemetry.collector.plist"
    plist = plistlib.loads(agent.read_bytes())
    assert plist["ProgramArguments"] == [
        str(mac.program), "--config", str(mac.config),
    ]
    assert plist["StandardErrorPath"].startswith(str(mac.home))
    assert plist["RunAtLoad"] is True
    assert plist["KeepAlive"] is True
    assert f"launchctl load {agent}" in mac.called()


def test_the_copy_of_an_earlier_version_goes_after_the_new_service_runs(linux: Machine) -> None:
    linux.uv(old_tool=True)
    assert linux.install("--server-url", "http://nas:8787", token="tkm_a").returncode == 0
    called = linux.called()
    assert called.index("--user restart") < called.index("uv tool uninstall --quiet")


@pytest.mark.parametrize("system", ["Linux", "Darwin"])
def test_uninstall_keeps_the_config(tmp_path: Path, system: str) -> None:
    machine = Machine(tmp_path, system)
    machine.install("--server-url", "http://nas:8787", token="tkm_a")
    assert machine.install("--uninstall").returncode == 0
    assert machine.config.exists()
    assert not machine.program.exists()
    assert not list(machine.home.rglob("*.service"))
    assert not list(machine.home.rglob("*.plist"))
