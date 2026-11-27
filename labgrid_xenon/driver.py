from pathlib import Path

import attr

from labgrid.driver.common import Driver
from labgrid.factory import target_factory
from labgrid.step import step

from .artifacts import KernelArtifacts


@target_factory.reg_driver
@attr.s(eq=False)
class XenonKernelDriver(Driver):
    """Manage Xenon kernel deployment artifacts."""

    bindings = {}

    artifacts: Path = attr.ib(
        converter=Path, kw_only=True
    )
    tftp_kernel: Path = attr.ib(
        converter=Path, kw_only=True
    )
    rootfs: Path = attr.ib(
        converter=Path, kw_only=True
    )

    def on_activate(self):
        self._store = KernelArtifacts(
            artifacts=self.artifacts,
            tftp_kernel=self.tftp_kernel,
            rootfs=self.rootfs,
        )

    @Driver.check_active
    @step(result=True)
    def list_artifacts(self):
        return self._store.list_artifacts()

    @Driver.check_active
    @step(args=["version"], result=True)
    def verify(self, version):
        return self._store.verify(version)

    @Driver.check_active
    @step(result=True)
    def current(self):
        return self._store.current()

    @Driver.check_active
    @step(args=["version"], result=True)
    def deploy(self, version):
        return self._store.deploy(version)

    @Driver.check_active
    @step(result=True)
    def rollback(self):
        return self._store.rollback()

    @Driver.check_active
    @step(args=["version"], result=True)
    def kernel_release(self, version):
        self._store.verify(version)
        return self._store.load_manifest(version)["kernel_release"]
