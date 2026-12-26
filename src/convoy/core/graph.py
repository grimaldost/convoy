"""The order of a ``depends_on`` graph, and what makes one unusable (pure; no I/O).

``core.dag`` orders a series' PRs with it, and ``core.spec`` judges the graph of ``[[prs]]``
with it before it resolves ``phases_from``. It imports neither, so that both can use it.
"""

from collections.abc import Sequence


class DagError(ValueError):
    """A PR dependency graph is invalid (a cycle, or an unknown dependency)."""


def dependency_order(nodes: Sequence[tuple[str, Sequence[str]]]) -> tuple[int, ...]:
    """The positions of *nodes*, each ``(id, depends_on)``, in a stable dependency order.

    Every node comes after all the ids its ``depends_on`` names. Among nodes with no
    constraint between them, the input order is preserved (Kahn's algorithm, ready nodes
    taken in input order). Raises ``DagError`` on an id given twice, on a ``depends_on``
    that names no node, and on a cycle.
    """
    index_of: dict[str, int] = {}
    for position, (node_id, _) in enumerate(nodes):
        if node_id in index_of:
            raise DagError(f'duplicate PR id {node_id!r}')
        index_of[node_id] = position

    # Validate edges up front so an unknown dependency is reported plainly rather
    # than surfacing later as a phantom cycle.
    for node_id, depends_on in nodes:
        for dependency in depends_on:
            if dependency not in index_of:
                raise DagError(f'PR {node_id!r}: unknown dependency {dependency!r}')

    # Kahn's algorithm. remaining_deps counts each node's unsatisfied dependencies;
    # dependents maps a node to those that depend on it. A node is ready when its count
    # reaches zero. ``set(depends_on)`` collapses a repeated edge so it is counted
    # once. Choosing the input-earliest ready node each step keeps the sort stable.
    remaining_deps: dict[str, int] = {node_id: len(set(needs)) for node_id, needs in nodes}
    dependents: dict[str, list[str]] = {node_id: [] for node_id, _ in nodes}
    for node_id, depends_on in nodes:
        for dependency in set(depends_on):
            dependents[dependency].append(node_id)

    ordered: list[int] = []
    # ``ready`` is used as an ordered set (dict keys); membership matters, values do not.
    ready: dict[str, None] = {node_id: None for node_id, _ in nodes if remaining_deps[node_id] == 0}
    while ready:
        current_id = min(ready, key=lambda node_id: index_of[node_id])
        del ready[current_id]
        ordered.append(index_of[current_id])
        for dependent_id in dependents[current_id]:
            remaining_deps[dependent_id] -= 1
            if remaining_deps[dependent_id] == 0:
                ready[dependent_id] = None

    if len(ordered) != len(index_of):
        unresolved = sorted(node_id for node_id, _ in nodes if remaining_deps[node_id] > 0)
        raise DagError(f'dependency cycle among PRs: {unresolved}')

    return tuple(ordered)
