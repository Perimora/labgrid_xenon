import hashlib

import yaml

from labgrid import Environment


def test_kernel_driver(tmp_path):
    artifacts = tmp_path / "artifacts"
    rootfs = tmp_path / "rootfs"
    tftp = tmp_path / "tftp"

    artifacts.mkdir()
    rootfs.mkdir()
    tftp.mkdir()

    config = {
        "imports": ["labgrid_xenon.driver"],
        "targets": {
            "main": {
                "drivers": {
                    "XenonKernelDriver": {
                        "artifacts": str(artifacts),
                        "rootfs": str(rootfs),
                        "tftp_kernel": str(tftp / "VMLINUZ_"),
                    }
                }
            }
        },
    }

    config_file = tmp_path / "env.yaml"
    config_file.write_text(yaml.safe_dump(config))

    env = Environment(str(config_file))

    try:
        target = env.get_target("main")
        driver = target.get_driver("XenonKernelDriver")

        assert driver.current() == "NOT_DEPLOYED"
        assert driver.list_artifacts() == []

        for version in ("kernel-a", "kernel-b"):
            directory = artifacts / version
            directory.mkdir()

            binary = directory / "VMLINUZ_"
            binary.write_bytes(version.encode())

            checksum = hashlib.sha256(
                binary.read_bytes()
            ).hexdigest()

            (directory / "manifest.toml").write_text(
                "[artifact]\n"
                f'name = "{version}"\n'
                f'kernel_release = "{version}"\n'
                'architecture = "powerpc64"\n'
                'filename = "VMLINUZ_"\n'
                f'sha256 = "{checksum}"\n'
            )

            (
                rootfs / "usr/lib/modules" / version
            ).mkdir(parents=True)

        assert driver.list_artifacts() == [
            "kernel-a", "kernel-b"
        ]

        assert driver.deploy("kernel-a") == "kernel-a"
        assert driver.deploy("kernel-b") == "kernel-b"
        assert driver.current() == "kernel-b"
        assert driver.rollback() == "kernel-a"

    finally:
        env.cleanup()
