from unittest.mock import Mock

import pytest
import yaml

from labgrid import Environment
from labgrid.driver import SSHDriver
from labgrid.strategy.common import StrategyError

from labgrid_xenon import strategy as lifecycle
from labgrid_xenon.driver import XenonKernelDriver
from labgrid_xenon.strategy import Status


VERSION = "6.18.11-xenon"
OLD_BOOT = "79b80f7c-92a0-422a-b562-92fe63cf91b1"
NEW_BOOT = "89b80f7c-92a0-422a-b562-92fe63cf91b1"


@pytest.mark.parametrize(
    "identities,error",
    [
        (
            [[NEW_BOOT, VERSION]],
            None,
        ),
        (
            [[OLD_BOOT, VERSION], [NEW_BOOT, VERSION]],
            None,
        ),
        (
            [[NEW_BOOT, "wrong-kernel"]],
            "Expected",
        ),
        (
            [[OLD_BOOT, VERSION]],
            "Timeout",
        ),
    ],
    ids=[
        "successful-boot",
        "delayed-boot",
        "wrong-kernel",
        "boot-timeout",
    ],
)
def test_boot_lifecycle(tmp_path, monkeypatch, identities, error):

    monkeypatch.setattr(
        SSHDriver, "on_activate", lambda self: None
    )
    monkeypatch.setattr(
        SSHDriver, "on_deactivate", lambda self: None
    )

    command = Mock(
        side_effect=[
            [OLD_BOOT, VERSION],
            [],
            *identities,
        ]
    )

    monkeypatch.setattr(SSHDriver, "run_check", command)

    deploy = Mock(return_value=VERSION)

    monkeypatch.setattr(
        XenonKernelDriver, "deploy", deploy
    )
    monkeypatch.setattr(
        XenonKernelDriver,
        "kernel_release",
        Mock(return_value=VERSION),
    )

    monkeypatch.setattr(
        lifecycle, "sleep", lambda _: None
    )

    clock = [0, 0, 121] if error == "Timeout" else [0, 0, 1]

    monkeypatch.setattr(
        lifecycle, "monotonic", Mock(side_effect=clock)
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
                        "artifacts": str(tmp_path / "artifacts"),
                        "rootfs": str(tmp_path / "rootfs"),
                        "tftp_kernel": str(tmp_path / "VMLINUZ_"),
                    },
                    "XenonStrategy": {
                        "kernel_version": VERSION,
                        "boot_timeout": 120,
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

        if error:
            with pytest.raises(StrategyError, match=error):
                strategy.transition("kernel_running")

            assert strategy.status == Status.unknown
        else:
            strategy.transition("kernel_running")

            assert strategy.status == Status.kernel_running

        deploy.assert_called_once_with(VERSION)

        reboot_commands = [
            call.args[0]
            for call in command.call_args_list
            if call.args[0].startswith("systemd-run")
        ]

        assert len(reboot_commands) == 1

    finally:
        env.cleanup()
