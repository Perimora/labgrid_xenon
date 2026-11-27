from __future__ import annotations

from enum import Enum, auto
from time import monotonic, sleep
from typing import TYPE_CHECKING

import attr

from labgrid.factory import target_factory
from labgrid.protocol import PowerProtocol
from labgrid.step import step
from labgrid.strategy.common import Strategy, StrategyError

if TYPE_CHECKING:
    from labgrid.driver import SSHDriver
    from labgrid.target import Target

    from .driver import XenonKernelDriver


class XenonStrategyError(StrategyError):
    """StrategyError with an explicit constructor.

    labgrid's StrategyError is an attrs class without type annotations,
    which type checkers read as taking no arguments.
    """

    def __init__(self, msg: str) -> None:
        super().__init__(msg)  # pyright: ignore[reportCallIssue]


class Status(Enum):
    unknown = auto()
    shell = auto()
    kernel_staged = auto()
    rebooting = auto()
    kernel_running = auto()


@target_factory.reg_driver
@attr.s(eq=False)
class XenonStrategy(Strategy):
    """Orchestrate the Xenon DUT lifecycle."""

    bindings = {
        "ssh": "SSHDriver",
        "kernel": "XenonKernelDriver",
        "power": {PowerProtocol, None},
    }

    if TYPE_CHECKING:
        # Set by labgrid from `bindings` at runtime. Declared as
        # init=False fields so type checkers don't treat them as
        # constructor arguments; this block never runs.
        target: Target = attr.ib(init=False)
        ssh: SSHDriver = attr.ib(init=False)
        kernel: XenonKernelDriver = attr.ib(init=False)
        power: PowerProtocol | None = attr.ib(init=False)

    kernel_version: str | None = attr.ib(
        default=None,
        kw_only=True,
    )

    boot_timeout: float = attr.ib(default=120.0, kw_only=True)
    poll_interval: float = attr.ib(default=2.0, kw_only=True)
    reboot_delay: int = attr.ib(default=3, kw_only=True)

    status: Status = attr.ib(
        default=Status.unknown,
        init=False,
    )
    # kernel_version the current status was reached with
    _status_version: str | None = attr.ib(default=None, init=False)

    @step(args=["status"])
    def transition(self, status):
        if self.broken:
            raise XenonStrategyError(
                "Strategy is broken, manual recovery required"
            ) from self.broken

        if isinstance(status, str):
            try:
                status = Status[status]
            except KeyError as error:
                raise XenonStrategyError(
                    f"Unknown state: {status}"
                ) from error

        if status not in (
            Status.shell,
            Status.kernel_staged,
            Status.kernel_running,
        ):
            raise XenonStrategyError(
                f"Unsupported state: {status}"
            )

        if (
            status == self.status
            and self.kernel_version == self._status_version
        ):
            return

        self.status = Status.unknown

        if status == Status.shell:
            self.target.activate(self.ssh)
            self.ssh.run_check("true")

        elif status == Status.kernel_staged:
            if not self.kernel_version:
                raise XenonStrategyError(
                    "No kernel version configured"
                )

            self.target.activate(self.kernel)
            deployed = self.kernel.deploy(
                self.kernel_version
            )

            if deployed != self.kernel_version:
                raise XenonStrategyError(
                    f"Unexpected deployment: {deployed}"
                )

        elif status == Status.kernel_running:
            try:
                self._boot_kernel()
            except Exception:
                self.status = Status.unknown
                raise

        self.status = status
        self._status_version = self.kernel_version

    @step(result=True)
    def boot_identity(self):
        self.target.activate(self.ssh)

        result = self.ssh.run_check(
            "cat /proc/sys/kernel/random/boot_id && uname -r",
            timeout=10,
        )

        if len(result) != 2 or not all(result):
            raise XenonStrategyError("Invalid boot identity")

        return result[0].strip(), result[1].strip()

    @step()
    def _boot_kernel(self):
        if not self.kernel_version:
            raise XenonStrategyError("No kernel version configured")

        old_boot_id, running = self.boot_identity()

        self.target.activate(self.kernel)

        expected = self.kernel.kernel_release(
            self.kernel_version
        )
        previous = self.kernel.current()

        if previous == self.kernel_version and running == expected:
            # Requested kernel is deployed and already running.
            return

        try:
            self._stage_and_reboot(old_boot_id, expected)
        except Exception as error:
            if previous != self.kernel_version:
                self._recover(error)
            raise

    def _recover(self, error):
        """Restore the previous kernel and power cycle the DUT if possible.

        Without this, a broken kernel stays in TFTP and every further reboot
        (watchdog, crash, manual) boots it again.
        """
        self.logger.error("Kernel boot failed, rolling back: %s", error)

        try:
            self.target.activate(self.kernel)
            restored = self.kernel.rollback()
            self.logger.warning("Restored previous kernel %s", restored)

            if self.power is not None:
                self.target.deactivate(self.ssh)
                self.target.activate(self.power)
                self.power.cycle()
        except Exception as recovery_error:
            self.logger.error(
                "Recovery failed, DUT needs manual attention: %s",
                recovery_error,
            )
            recovery_error.__cause__ = error
            self.broken = recovery_error

    def _stage_and_reboot(self, old_boot_id, expected):
        self.transition(Status.kernel_staged)
        self.status = Status.rebooting

        # Schedule reboot remotely to acknowledge the request
        # before the SSH transport disappears.
        self.ssh.run_check(
            f"systemd-run --on-active={int(self.reboot_delay)}s "
            "--timer-property=AccuracySec=1s "
            "/usr/bin/systemctl reboot",
            timeout=10,
        )

        self.target.deactivate(self.ssh)

        # Don't open a new SSH connection into the shutdown window: if the
        # peer disappears while the driver is active, deactivating it can
        # block for a long time in the keepalive teardown.
        sleep(self.reboot_delay + self.poll_interval)

        deadline = monotonic() + self.boot_timeout
        last_error = None

        while monotonic() < deadline:
            try:
                boot_id, release = self.boot_identity()
            except Exception as error:
                last_error = error
            else:
                if boot_id != old_boot_id:
                    if release != expected:
                        raise XenonStrategyError(
                            f"Expected {expected}, running {release}"
                        )

                    return

            self.target.deactivate(self.ssh)
            sleep(self.poll_interval)

        raise XenonStrategyError(
            "Timeout waiting for a verified kernel boot"
        ) from last_error
