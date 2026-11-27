import hashlib
import stat
from unittest.mock import Mock

import pytest
import yaml

from labgrid import Environment
from labgrid.driver import SSHDriver
from labgrid.strategy.common import StrategyError

from labgrid_xenon import strategy as lifecycle
from labgrid_xenon.artifacts import KernelArtifacts
from labgrid_xenon.strategy import Status


OLD_BOOT = "79b80f7c-92a0-422a-b562-92fe63cf91b1"
NEW_BOOT = "89b80f7c-92a0-422a-b562-92fe63cf91b1"


def create_artifact(artifacts, rootfs, version, content):
    directory = artifacts / version
    directory.mkdir(parents=True)
    (directory / "VMLINUZ_").write_bytes(content)
    checksum = hashlib.sha256(content).hexdigest()
    (directory / "manifest.toml").write_text(
        "[artifact]\n"
        f'name = "{version}"\n'
        f'kernel_release = "{version}"\n'
        'architecture = "powerpc64"\n'
        'filename = "VMLINUZ_"\n'
        f'sha256 = "{checksum}"\n'
    )
    (rootfs / "usr/lib/modules" / version).mkdir(parents=True)
    return directory / "VMLINUZ_"


class FakeDut:
    """Answers SSH commands like a DUT that boots whatever `boots` returns."""

    def __init__(self, running, boots):
        self.boot_id = OLD_BOOT
        self.running = running
        self.boots = boots
        self.reboots = 0

    def __call__(self, cmd, **kwargs):
        if cmd.startswith("systemd-run"):
            self.reboots += 1
            self.boot_id = NEW_BOOT
            self.running = self.boots
            return []
        if "boot_id" in cmd:
            return [self.boot_id, self.running]
        return []


@pytest.fixture
def lab(tmp_path, monkeypatch):
    artifacts = tmp_path / "artifacts"
    rootfs = tmp_path / "rootfs"
    tftp = tmp_path / "tftp"
    tftp.mkdir()

    create_artifact(artifacts, rootfs, "kernel-a", b"kernel-a")
    create_artifact(artifacts, rootfs, "kernel-b", b"kernel-b")

    monkeypatch.setattr(SSHDriver, "on_activate", lambda self: None)
    monkeypatch.setattr(SSHDriver, "on_deactivate", lambda self: None)
    monkeypatch.setattr(lifecycle, "sleep", lambda _: None)

    store = KernelArtifacts(artifacts, tftp / "VMLINUZ_", rootfs)
    envs = []

    def make(dut, version="kernel-b", power=False):
        monkeypatch.setattr(SSHDriver, "run_check", Mock(side_effect=dut))
        drivers = {
            "SSHDriver": {},
            "XenonKernelDriver": {
                "artifacts": str(artifacts),
                "rootfs": str(rootfs),
                "tftp_kernel": str(tftp / "VMLINUZ_"),
            },
            "XenonStrategy": {
                "kernel_version": version,
                "boot_timeout": 0.5,
                "poll_interval": 0,
            },
        }
        resources = {
            "NetworkService": {"address": "127.0.0.1", "username": "root"},
        }
        if power:
            resources["NetworkPowerPort"] = {"model": "simplerest", "host": "http://x/{index}", "index": "0"}
            drivers["NetworkPowerDriver"] = {}
        config = {
            "imports": ["labgrid_xenon.driver", "labgrid_xenon.strategy"],
            "targets": {"main": {"resources": resources, "drivers": drivers}},
        }
        path = tmp_path / f"env{len(envs)}.yaml"
        path.write_text(yaml.safe_dump(config))
        env = Environment(str(path))
        envs.append(env)
        return env.get_target("main").get_strategy()

    yield store, make

    for env in envs:
        env.cleanup()


def test_deployed_kernel_is_world_readable(lab):
    store, _ = lab
    store.deploy("kernel-a")
    mode = stat.S_IMODE(store.tftp_kernel.stat().st_mode)
    assert mode & stat.S_IROTH


def test_source_changed_after_verify_is_rejected(lab, monkeypatch):
    store, _ = lab
    store.deploy("kernel-a")
    verify = store.verify

    def verify_then_tamper(version):
        binary = verify(version)
        binary.write_bytes(b"tampered")
        return binary

    monkeypatch.setattr(store, "verify", verify_then_tamper)

    with pytest.raises(ValueError, match="checksum"):
        store.deploy("kernel-b")

    assert store.current() == "kernel-a"


def test_transition_is_idempotent(lab):
    _, make = lab
    dut = FakeDut(running="kernel-a", boots="kernel-b")
    strategy = make(dut)

    strategy.transition("kernel_running")
    strategy.transition("kernel_running")

    assert strategy.status == Status.kernel_running
    assert dut.reboots == 1


def test_no_reboot_when_kernel_already_running(lab):
    store, make = lab
    store.deploy("kernel-b")
    dut = FakeDut(running="kernel-b", boots="kernel-b")
    strategy = make(dut)

    strategy.transition("kernel_running")

    assert strategy.status == Status.kernel_running
    assert dut.reboots == 0


def test_failed_boot_rolls_back(lab):
    store, make = lab
    store.deploy("kernel-a")
    dut = FakeDut(running="kernel-a", boots="garbage")
    strategy = make(dut)

    with pytest.raises(StrategyError, match="Expected"):
        strategy.transition("kernel_running")

    assert strategy.status == Status.unknown
    assert store.current() == "kernel-a"
    assert strategy.broken is None


def test_failed_boot_power_cycles(lab, monkeypatch):
    from labgrid.driver.powerdriver import NetworkPowerDriver

    cycle = Mock()
    monkeypatch.setattr(NetworkPowerDriver, "on_activate", lambda self: None)
    monkeypatch.setattr(NetworkPowerDriver, "cycle", cycle)

    store, make = lab
    store.deploy("kernel-a")
    strategy = make(FakeDut(running="kernel-a", boots="garbage"), power=True)

    with pytest.raises(StrategyError):
        strategy.transition("kernel_running")

    assert store.current() == "kernel-a"
    cycle.assert_called_once()


def test_failed_boot_without_previous_breaks_strategy(lab):
    store, make = lab
    dut = FakeDut(running="kernel-a", boots="garbage")
    strategy = make(dut)

    with pytest.raises(StrategyError, match="Expected"):
        strategy.transition("kernel_running")

    assert strategy.broken is not None

    with pytest.raises(StrategyError, match="broken"):
        strategy.transition("shell")
