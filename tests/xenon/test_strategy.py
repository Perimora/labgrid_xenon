import hashlib
from unittest.mock import Mock

import pytest
import yaml

from labgrid import Environment
from labgrid.driver import SSHDriver
from labgrid.strategy.common import StrategyError

from labgrid_xenon.strategy import Status


def test_xenon_strategy(tmp_path, monkeypatch):
    artifacts = tmp_path / "artifacts"
    rootfs = tmp_path / "rootfs"
    tftp = tmp_path / "tftp"

    version = "kernel-a"
    directory = artifacts / version

    directory.mkdir(parents=True)
    tftp.mkdir()
    (rootfs / "usr/lib/modules" / version).mkdir(
        parents=True
    )

    binary = directory / "VMLINUZ_"
    binary.write_bytes(b"test-kernel")

    checksum = hashlib.sha256(
        binary.read_bytes()
    ).hexdigest()

    manifest = "\n".join([
        "[artifact]",
        f'name = "{version}"',
        f'kernel_release = "{version}"',
        'architecture = "powerpc64"',
        'filename = "VMLINUZ_"',
        f'sha256 = "{checksum}"',
        "",
    ])

    (directory / "manifest.toml").write_text(manifest)

    command = Mock(return_value=[])

    monkeypatch.setattr(
        SSHDriver, "on_activate", lambda self: None
    )
    monkeypatch.setattr(
        SSHDriver, "on_deactivate", lambda self: None
    )
    monkeypatch.setattr(
        SSHDriver, "run_check", command
    )

    config = {
        "imports": [
            "labgrid_xenon.driver",
            "labgrid_xenon.strategy",
        ],
        "targets": {
            "main": {
                "resources": {
                    "NetworkService": {
                        "address": "127.0.0.1",
                        "username": "root",
                    }
                },
                "drivers": {
                    "SSHDriver": {},
                    "XenonKernelDriver": {
                        "artifacts": str(artifacts),
                        "rootfs": str(rootfs),
                        "tftp_kernel": str(tftp / "VMLINUZ_"),
                    },
                    "XenonStrategy": {
                        "kernel_version": version,
                    },
                },
            }
        },
    }

    path = tmp_path / "env.yaml"
    path.write_text(yaml.safe_dump(config))

    env = Environment(str(path))

    try:
        target = env.get_target("main")
        strategy = target.get_strategy()

        assert strategy.status == Status.unknown

        strategy.transition("shell")

        assert strategy.status == Status.shell
        command.assert_called_once_with("true")

        strategy.transition("kernel_staged")

        assert strategy.status == Status.kernel_staged
        assert (tftp / "VMLINUZ_").read_bytes() == b"test-kernel"

        strategy.kernel_version = None

        with pytest.raises(StrategyError):
            strategy.transition("kernel_staged")

        assert strategy.status == Status.unknown

    finally:
        env.cleanup()
