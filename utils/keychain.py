"""
API secret storage in the macOS login Keychain, through the built-in `security` tool.

The secret is kept as one line (newlines written as a literal backslash-n, the same form
.env uses) so `security -w` prints it verbatim. It is written through `security -i` on
stdin, hex-encoded, so it never appears on a command line where other processes could
read it. Items created by `security` can be read back by `security` without a prompt.
"""

import subprocess
from pathlib import Path
from typing import Optional

SECURITY = Path("/usr/bin/security")
SERVICE = "coinbase-buys"
ACCOUNT = "COINBASE_API_SECRET"
_ITEM_NOT_FOUND = 44
_TIMEOUT = 120  # a locked keychain shows an unlock prompt; give the user time to answer


class KeychainError(Exception):
    """The Keychain could not be read or written (message never contains the secret)."""


def available() -> bool:
    return SECURITY.exists()


def read_secret(keychain: Optional[str] = None) -> Optional[str]:
    """The stored one-line secret, or None if there is none. Raises KeychainError if unreadable."""
    if not available():
        return None
    cmd = [str(SECURITY), "find-generic-password", "-s", SERVICE, "-a", ACCOUNT, "-w"]
    if keychain:
        cmd.append(keychain)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise KeychainError(f"Keychain read failed: {type(e).__name__}") from None
    if r.returncode == _ITEM_NOT_FOUND:
        return None
    if r.returncode != 0:
        raise KeychainError(f"Keychain read failed (security exit {r.returncode})")
    return r.stdout.rstrip("\n") or None


def store_secret(one_line_secret: str, keychain: Optional[str] = None) -> None:
    """Create or replace the item, then read it back to prove it was stored intact."""
    if not available():
        raise KeychainError("macOS Keychain is not available on this computer")
    if "\n" in one_line_secret or not one_line_secret.strip():
        raise KeychainError("secret must be a single non-empty line")
    command = (f"add-generic-password -U -s {SERVICE} -a {ACCOUNT} "
               f"-X {one_line_secret.encode().hex()}")
    if keychain:
        command += f" {keychain}"
    try:
        subprocess.run([str(SECURITY), "-i"], input=command + "\n", capture_output=True,
                       text=True, timeout=_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise KeychainError(f"Keychain write failed: {type(e).__name__}") from None
    if read_secret(keychain) != one_line_secret:
        raise KeychainError("Keychain write could not be verified")
