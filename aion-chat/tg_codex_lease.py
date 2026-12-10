"""Persistent exclusive gate for one trusted, isolated TG SDK profile.

The deployment owner must provision a dedicated 0700 directory and a 0600
regular 'sdk.lease' file containing exactly b'idle\n', only for a new
profile. Runtime never creates, replaces or resets the file. All workers
must use the same persistent local Linux filesystem, not a network mount.
Do not restore/delete/replace it while any SDK unit may be alive. Recovery
requires separately authorized verification that the entire old unit is
gone; process exit alone does not establish upstream request outcome.
This protects cooperative workers, not malicious code under the same UID.
"""
from __future__ import annotations

import fcntl
import os
import stat


class Refused(ValueError):
    pass


class Lease:
    def __init__(self, directory):
        self.directory = os.fspath(directory)
        if not os.path.isabs(self.directory):
            raise Refused("lease_directory_required")

    def acquire(self):
        dfd = fd = None
        try:
            dfd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY |
                          os.O_CLOEXEC | os.O_NOFOLLOW)
            ds = os.fstat(dfd)
            if ds.st_uid != os.geteuid() or stat.S_IMODE(ds.st_mode) != 0o700:
                raise Refused("lease_directory_invalid")
            fd = os.open("sdk.lease", os.O_RDWR | os.O_CLOEXEC |
                         os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
            guard = Held(self.directory, dfd, fd)
            guard.verify()
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Refused("runtime_busy") from None
            guard.verify()
            if os.pread(fd, 32, 0) != b"idle\n":
                raise Refused("runtime_cleanup_unconfirmed")
            # Durable marker BEFORE any child setup, not merely an advisory
            # lock which disappears automatically after worker death.
            guard.write(b"active\n")
            dfd = fd = None
            return guard
        except OSError:
            raise Refused("lease_unavailable") from None
        finally:
            if fd is not None:
                os.close(fd)
            if dfd is not None:
                os.close(dfd)


class Held:
    def __init__(self, directory, dfd, fd):
        self._directory = directory
        self._dfd = dfd
        self._fd = fd

    def verify(self):
        if self._fd is None:
            raise Refused("lease_closed")
        ds = os.fstat(self._dfd)
        dn = os.stat(self._directory, follow_symlinks=False)
        if (not stat.S_ISDIR(dn.st_mode) or ds.st_uid != os.geteuid() or
                stat.S_IMODE(ds.st_mode) != 0o700 or
                (ds.st_dev, ds.st_ino) != (dn.st_dev, dn.st_ino)):
            raise Refused("lease_directory_invalid")
        s = os.fstat(self._fd)
        named = os.stat("sdk.lease", dir_fd=self._dfd, follow_symlinks=False)
        if (not stat.S_ISREG(s.st_mode) or s.st_uid != os.geteuid() or
                s.st_nlink != 1 or stat.S_IMODE(s.st_mode) != 0o600 or
                (s.st_dev, s.st_ino) != (named.st_dev, named.st_ino)):
            raise Refused("lease_identity_invalid")

    def write(self, value):
        self.verify()
        # Any partial write is non-idle or malformed and fails closed.
        # The active marker must be fsynced before returning a lease.
        os.ftruncate(self._fd, 0)
        if os.pwrite(self._fd, value, 0) != len(value):
            raise Refused("lease_write_failed")
        os.fsync(self._fd)
        self.verify()

    def confirm_clean(self):
        self.verify()
        if os.pread(self._fd, 32, 0) != b"active\n":
            raise Refused("lease_state_invalid")
        self.write(b"idle\n")

    def close(self):
        if self._fd is not None:
            fd, dfd = self._fd, self._dfd
            self._fd = self._dfd = None
            try:
                os.close(fd)
            finally:
                os.close(dfd)
