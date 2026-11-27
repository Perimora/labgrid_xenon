import errno
import fcntl
import hashlib
import logging
import os
import re
import tempfile
import time
import tomllib
from contextlib import contextmanager
from pathlib import Path

from dataclasses import dataclass

logger = logging.getLogger(__name__)


class DeploymentLockedError(BlockingIOError):
    """Another deployment holds the TFTP lock."""


@dataclass
class KernelArtifacts:
    artifacts: Path
    tftp_kernel: Path
    rootfs: Path

    def sha256(self, path: Path) -> str:
        digest = hashlib.sha256()

        with path.open("rb") as file:
            for chunk in iter(lambda: file.read(1024 * 1024), b""):
                digest.update(chunk)

        return digest.hexdigest()


    def list_artifacts(self) -> list[str]:
        return sorted(
            entry.name
            for entry in self.artifacts.iterdir()
            if entry.is_dir() and (entry / "manifest.toml").is_file()
        )


    def load_manifest(self, version: str) -> dict:
        if version not in self.list_artifacts():
            raise ValueError(f"Unknown artifact: {version}")

        path = self.artifacts / version / "manifest.toml"

        with path.open("rb") as file:
            return tomllib.load(file)["artifact"]


    def verify(self, version: str) -> Path:
        manifest = self.load_manifest(version)

        if manifest["architecture"] != "powerpc64":
            raise ValueError("Unsupported architecture")

        release = manifest["kernel_release"]

        if not re.fullmatch(r"[a-zA-Z0-9._+-]+", release):
            raise ValueError("Invalid kernel release")

        if release in (".", ".."):
            raise ValueError("Invalid kernel release")

        if manifest["filename"] != "VMLINUZ_":
            raise ValueError("Unexpected kernel filename")

        binary = self.artifacts / version / manifest["filename"]

        if not binary.is_file():
            raise FileNotFoundError(binary)

        if self.sha256(binary) != manifest["sha256"]:
            raise ValueError("Kernel checksum mismatch")

        rootfs = self.rootfs
        modules = rootfs / "usr/lib/modules" / release

        if not modules.is_dir():
            raise ValueError(f"Missing kernel modules: {modules}")

        return binary


    def checksums(self):
        """Yield (version, sha256) of all artifacts with a readable manifest.

        A single broken manifest must not make current()/rollback() fail for
        all other artifacts.
        """
        for version in self.list_artifacts():
            try:
                yield version, self.load_manifest(version)["sha256"]
            except (OSError, KeyError, TypeError, tomllib.TOMLDecodeError) as error:
                logger.warning("Ignoring artifact %s: %r", version, error)

    def find_version(self, checksum: str) -> str | None:
        for version, artifact_checksum in self.checksums():
            if artifact_checksum == checksum:
                return version

        return None

    def current(self) -> str:
        target = self.tftp_kernel

        if not target.is_file():
            return "NOT_DEPLOYED"

        checksum = self.sha256(target)

        return self.find_version(checksum) or f"UNKNOWN ({checksum})"


    @contextmanager
    def deployment_lock(self):
        lock = self.tftp_kernel.parent / ".xenonctl.lock"

        with lock.open("a") as file:
            try:
                fcntl.flock(
                    file.fileno(),
                    fcntl.LOCK_EX | fcntl.LOCK_NB,
                )
            except BlockingIOError as error:
                raise DeploymentLockedError(
                    error.errno,
                    f"Another deployment is in progress ({lock})",
                ) from error

            try:
                yield
            finally:
                fcntl.flock(file.fileno(), fcntl.LOCK_UN)


    def atomic_copy(
        self, source: Path, target: Path, expected: str | None = None
    ) -> None:
        """Copy source to target atomically.

        The copy is verified against ``expected`` (the manifest checksum) or,
        for backups, against the checksum of the data read during the copy.
        Re-reading the source for verification would allow it to change
        between verify() and the copy.
        """
        fd, filename = tempfile.mkstemp(
            prefix=".xenon-",
            dir=target.parent,
        )

        temporary = Path(filename)

        try:
            # mkstemp creates 0600, the TFTP server must be able to read it
            os.fchmod(fd, 0o644)

            digest = hashlib.sha256()

            with os.fdopen(fd, "wb") as output:
                with source.open("rb") as input_file:
                    for chunk in iter(
                        lambda: input_file.read(1024 * 1024), b""
                    ):
                        digest.update(chunk)
                        output.write(chunk)

                output.flush()
                os.fsync(output.fileno())

            if expected is not None and digest.hexdigest() != expected:
                raise ValueError("Kernel checksum mismatch during copy")

            if self.sha256(temporary) != digest.hexdigest():
                raise ValueError("Deployment copy verification failed")

            self._replace(temporary, target)

        finally:
            temporary.unlink(missing_ok=True)


    @staticmethod
    def _replace(source: Path, target: Path, attempts: int = 10) -> None:
        """os.replace() with retries.

        On /mnt/c (drvfs) Windows semantics apply: replacing a file that the
        Windows TFTP server currently has open fails with EACCES/EBUSY until
        the transfer finished.
        """
        for attempt in range(attempts):
            try:
                os.replace(source, target)
                return
            except OSError as error:
                if error.errno not in (errno.EACCES, errno.EBUSY, errno.EPERM):
                    raise
                if attempt == attempts - 1:
                    raise
                logger.warning(
                    "%s busy, retrying replace (%s)", target, error
                )
                time.sleep(0.5 * (attempt + 1))

    def deploy(self, version: str) -> str:
        with self.deployment_lock():
            source = self.verify(version)
            expected = self.load_manifest(version)["sha256"]
            target = self.tftp_kernel

            # Compare checksums, not names: two artifacts may share a binary.
            current = self.sha256(target) if target.is_file() else None

            if current == expected:
                return version

            previous = target.with_name(f"{target.name}.previous")

            # Only keep verified kernels as rollback target, otherwise an
            # unknown kernel would replace the last good .previous.
            if current is not None and self.find_version(current):
                self.atomic_copy(target, previous, current)
            elif current is not None:
                logger.warning(
                    "Deployed kernel %s is not a known artifact, "
                    "keeping existing rollback target",
                    current,
                )

            self.atomic_copy(source, target, expected)

            return version


    def rollback(self) -> str:
        with self.deployment_lock():
            target = self.tftp_kernel
            previous = target.with_name(f"{target.name}.previous")

            if not previous.is_file():
                raise FileNotFoundError("No previous deployment")

            checksum = self.sha256(previous)
            version = self.find_version(checksum)

            if version is None:
                raise ValueError("Previous kernel is not a verified artifact")

            source = self.verify(version)
            self.atomic_copy(source, target, checksum)

            return version
