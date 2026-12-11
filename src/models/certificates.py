"""Plain-English help for when a secure website's certificate can't be checked.

Every secure (https) website proves who it is with a certificate, and the
program checks that proof against a list of organisations it trusts. Python
installed straight from python.org on a Mac comes with no such list until
someone runs its "Install Certificates" step. Until then every lookup fails
with "CERTIFICATE_VERIFY_FAILED", which means nothing to most people. This
spots that failure and says what to do about it.
"""

import ssl
import sys
import urllib.error
from pathlib import Path
from typing import Optional


def certificate_advice(error: BaseException) -> Optional[str]:
    """Say what to do if an error means this computer has no list of trusted certificates.

    Args:
        error: Whatever went wrong while contacting a website.

    Returns:
        A few sentences of instructions, or ``None`` if the error is something
        else (a dropped connection, say), so the caller can report it as usual.
    """
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    if not isinstance(reason, ssl.SSLCertVerificationError):
        return None

    command = Path(f"/Applications/Python {sys.version_info.major}.{sys.version_info.minor}"
                   "/Install Certificates.command")
    where = (f"Double-click it in Finder, or paste this into Terminal:  open \"{command}\""
             if command.exists() else
             "Open Finder, then Applications, then the folder named for your Python version, "
             "and double-click \"Install Certificates.command\".")
    return (
        "This computer's Python has no list of trusted website certificates yet, which is "
        "usual for Python installed from python.org. It is a one-time fix: run the "
        f"\"Install Certificates.command\" file that came with Python. {where} "
        "Then try again."
    )
