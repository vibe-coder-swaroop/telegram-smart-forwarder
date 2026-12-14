"""One process per Telegram session, and private permissions for the files that hold secrets.

Two programs sharing one session file make Telegram answer "Server replied with a wrong session ID", so the
session is locked while a process uses it.
"""
import os
import sys

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None


class SessionBusy(Exception):
    pass


class SessionLock:
    def __init__(self, path: str):
        self.path, self.fd = path, None

    def acquire(self) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if fcntl:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            owner = os.read(fd, 200).decode(errors="replace").strip() or "another process"
            os.close(fd)
            raise SessionBusy(
                f"Another process is already using this Telegram session ({owner}).\n"
                "Two programs sharing one session cause 'Server replied with a wrong session ID'.\n"
                "Stop the other one first (Docker: `docker compose stop`), or control it from the Telegram bot.")
        os.ftruncate(fd, 0)
        os.write(fd, f"pid {os.getpid()}: {' '.join(sys.argv)[:120]}".encode())
        self.fd = fd

    def release(self) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)  # closing drops the lock
            finally:
                self.fd = None


def harden(sessions_dir: str, resources_dir: str) -> None:
    """Telegram login sessions and API credentials must not be readable by other users."""
    secret = []
    try:
        os.chmod(sessions_dir, 0o700)
        secret += [os.path.join(sessions_dir, n) for n in os.listdir(sessions_dir) if ".session" in n]
    except OSError:
        pass
    secret.append(os.path.join(resources_dir, "credentials.json"))
    for path in secret:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
