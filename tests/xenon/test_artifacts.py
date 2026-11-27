import pytest

from labgrid_xenon.artifacts import KernelArtifacts



@pytest.fixture
def lab(tmp_path):
    artifacts = tmp_path / "artifacts"
    rootfs = tmp_path / "rootfs"
    tftp = tmp_path / "tftp"

    artifacts.mkdir()
    rootfs.mkdir()
    tftp.mkdir()

    return KernelArtifacts(
        artifacts=artifacts,
        rootfs=rootfs,
        tftp_kernel=tftp / "VMLINUZ_",
    )


def create_artifact(lab, version, content):
    artifacts, rootfs = lab.artifacts, lab.rootfs

    directory = artifacts / version
    directory.mkdir()

    binary = directory / "VMLINUZ_"
    binary.write_bytes(content)

    checksum = lab.sha256(binary)

    (directory / "manifest.toml").write_text(
        f"""
[artifact]
name = "{version}"
kernel_release = "{version}"
architecture = "powerpc64"
filename = "VMLINUZ_"
sha256 = "{checksum}"
baseline = false
"""
    )

    modules = rootfs / "usr/lib/modules" / version
    modules.mkdir(parents=True)

    return binary


def test_verify(lab):
    binary = create_artifact(lab, "kernel-a", b"test-a")

    assert lab.verify("kernel-a") == binary


def test_checksum_mismatch(lab):
    binary = create_artifact(lab, "kernel-a", b"test-a")
    binary.write_bytes(b"corrupted")

    with pytest.raises(ValueError, match="checksum"):
        lab.verify("kernel-a")


def test_missing_modules(lab):
    create_artifact(lab, "kernel-a", b"test-a")

    modules = lab.rootfs / "usr/lib/modules/kernel-a"
    modules.rmdir()

    with pytest.raises(ValueError, match="Missing"):
        lab.verify("kernel-a")


def test_unknown_artifact(lab):
    with pytest.raises(ValueError, match="Unknown"):
        lab.verify("nonexistent")


def test_deploy(lab):
    create_artifact(lab, "kernel-a", b"test-a")

    assert lab.deploy("kernel-a") == "kernel-a"
    assert lab.current() == "kernel-a"


def test_idempotent_deploy(lab):
    create_artifact(lab, "kernel-a", b"test-a")

    lab.deploy("kernel-a")

    target = lab.tftp_kernel
    before = target.stat().st_mtime_ns

    lab.deploy("kernel-a")

    assert target.stat().st_mtime_ns == before


def test_rollback(lab):
    create_artifact(lab, "kernel-a", b"test-a")
    create_artifact(lab, "kernel-b", b"test-b")

    lab.deploy("kernel-a")
    lab.deploy("kernel-b")

    assert lab.current() == "kernel-b"
    assert lab.rollback() == "kernel-a"
    assert lab.current() == "kernel-a"


def test_rejected_deployment_preserves_kernel(lab):
    create_artifact(lab, "kernel-a", b"test-a")
    binary = create_artifact(lab, "kernel-b", b"test-b")

    lab.deploy("kernel-a")
    binary.write_bytes(b"corrupted")

    with pytest.raises(ValueError):
        lab.deploy("kernel-b")

    assert lab.current() == "kernel-a"


def test_concurrent_deployment_lock(lab):
    create_artifact(lab, "kernel-a", b"test-a")

    with lab.deployment_lock(), pytest.raises(BlockingIOError):
        lab.deploy("kernel-a")


def test_lock_error_is_explicit(lab):
    from labgrid_xenon.artifacts import DeploymentLockedError

    create_artifact(lab, "kernel-a", b"test-a")

    with lab.deployment_lock(), pytest.raises(
        DeploymentLockedError, match="Another deployment"
    ):
        lab.deploy("kernel-a")


def test_deploy_duplicate_binary_returns_requested_version(lab):
    create_artifact(lab, "kernel-a", b"same")
    create_artifact(lab, "kernel-b", b"same")

    assert lab.deploy("kernel-b") == "kernel-b"


def test_unknown_kernel_does_not_replace_rollback_target(lab):
    create_artifact(lab, "kernel-a", b"test-a")
    create_artifact(lab, "kernel-b", b"test-b")
    create_artifact(lab, "kernel-c", b"test-c")

    lab.deploy("kernel-a")
    lab.deploy("kernel-b")
    lab.tftp_kernel.write_bytes(b"hand-copied")

    lab.deploy("kernel-c")

    assert lab.rollback() == "kernel-a"


def test_broken_manifest_is_ignored(lab):
    create_artifact(lab, "kernel-a", b"test-a")
    broken = lab.artifacts / "broken"
    broken.mkdir()
    (broken / "manifest.toml").write_text("not = [valid")

    lab.deploy("kernel-a")

    assert lab.current() == "kernel-a"


def test_replace_retries_busy_target(lab, monkeypatch):
    import errno
    import os

    from labgrid_xenon import artifacts

    create_artifact(lab, "kernel-a", b"test-a")
    replace = os.replace
    calls = []

    def busy_once(source, target):
        calls.append(target)
        if len(calls) == 1:
            raise PermissionError(errno.EACCES, "in use")
        replace(source, target)

    monkeypatch.setattr(artifacts.os, "replace", busy_once)
    monkeypatch.setattr(artifacts.time, "sleep", lambda _: None)

    lab.deploy("kernel-a")

    assert len(calls) == 2
    assert lab.current() == "kernel-a"
