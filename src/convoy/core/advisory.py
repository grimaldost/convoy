"""The :class:`Advisory` value, in a leaf module so any core module can raise one.

``core.preflight`` imports ``core.gate``, so ``core.gate`` cannot import the type from
``core.preflight`` without a cycle. This module imports nothing from ``convoy``;
``core.preflight`` re-exports :class:`Advisory`, so ``from convoy.core.preflight import
Advisory`` keeps working.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Advisory:
    """Something worth telling the operator that does **not** stop the run.

    Same located shape as :class:`~convoy.core.preflight.Problem` and deliberately a
    distinct type: an advisory can never reach the list that decides runnability, so no
    surface can turn advice into a failure (or lose a failure among advice) by accident.
    The type is shared with the post-run external-write advisory
    (:mod:`convoy.core.external_writes`) and the gate envelope's shell advisories
    (:func:`convoy.core.gate.shell_advisories`). ``kind`` is a coarse category: ``gate``
    and ``lineup`` from pre-flight, ``pins`` from ``convoy validate``, ``external_write`` after a
    spawn, ``spec`` from reading a series file or the machine's settings (a name convoy does not
    read, or, in a file with ``phases_from``, two phases that differ only in case or end
    spaces), ``shell``, ``record`` and ``slot`` from the gate envelope; ``where`` names the
    section it concerns (for an external write, the PR and the spawn role); ``message``
    explains it.
    """

    kind: str
    where: str
    message: str
