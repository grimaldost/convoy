"""Dependency ordering for a series' PRs (pure; no I/O).

``order`` topologically sorts PRs so each appears after everything in its
``depends_on``. The sort is stable: among PRs with no ordering constraint between
them, the input order is preserved. A cycle or an unknown ``depends_on`` id is a
``DagError`` — the graph cannot be executed. The sort itself is ``core.graph``'s,
which the series loaders use too.
"""

from collections.abc import Sequence

from convoy.core.graph import (
    DagError as DagError,  # re-exported: the type lives in a leaf module
)
from convoy.core.graph import dependency_order
from convoy.core.spec import PR


def order(prs: Sequence[PR]) -> tuple[PR, ...]:
    """Return ``prs`` in a dependency-respecting, stable topological order.

    Every PR appears after all PRs named in its ``depends_on``. Among PRs with no
    constraint between them, the input order is preserved
    (:func:`~convoy.core.graph.dependency_order`). Raises ``DagError`` on a duplicate id,
    on a cycle or if any ``depends_on`` id is not among the given PRs' ids.
    """
    return tuple(prs[at] for at in dependency_order([(pr.id, pr.depends_on) for pr in prs]))
