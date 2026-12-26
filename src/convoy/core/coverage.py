"""Which blocking checks a tree has passed, from what gates recorded (pure; no I/O).

``convoy verify`` asks about one git tree and the blocking checks of one file. Its answer rests
on the envelopes gates wrote; ``convoy.interface.verify_service`` reads them and asks git, and
hands both here as data.
"""

import hashlib
import json

from convoy.core.spec import Check, CheckText


def definition(check: Check) -> str:
    """A SHA-256, in hexadecimal, over what *check* is; an envelope records it for each check.

    Over the text of the file before ``${CONVOY_*}`` expands, so that two machines with their
    own paths give one check one definition. Of the environment only the names: a digest of a
    short secret can be guessed, so a changed value is not noticed.
    """
    written = check.written or CheckText(run=check.run, asset=check.asset)
    what = {
        'run': written.run,
        'independent': check.independent,
        'asset': written.asset,
        'env_names': sorted(check.env),
    }
    return hashlib.sha256(json.dumps(what, sort_keys=True).encode('utf-8')).hexdigest()
