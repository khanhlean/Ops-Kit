"""Kernel locks shared with systemd, CI and the release switch."""

import fcntl
import os
from contextlib import contextmanager


@contextmanager
def lock(path, *, create=True, shared=False):
    flags = os.O_NOFOLLOW | (os.O_CREAT | os.O_RDWR if create else os.O_RDONLY)
    fd = os.open(path, flags, 0o600)
    try:
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)
