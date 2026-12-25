from __future__ import annotations

from collections.abc import Iterable, Iterator
from collections.abc import Set as AbstractSet
from typing import TYPE_CHECKING, TypeVar, overload

from dep_logic.markers import EmptyMarker

from pdm.models.markers import Marker, get_marker

if TYPE_CHECKING:
    from resolvelib.resolvers import Criterion, Result

    from pdm.models.candidates import Candidate
    from pdm.models.requirements import Requirement

T = TypeVar("T")


class OrderedSet(AbstractSet[T]):
    """Set with deterministic ordering."""

    __slots__ = ("_data",)

    def __init__(self, iterable: Iterable[T] = ()) -> None:
        self._data = dict.fromkeys(iterable)

    def __hash__(self) -> int:
        return self._hash()

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}({self})"

    def __str__(self) -> str:
        return f"{{{', '.join(map(repr, self._data))}}}"

    def __contains__(self, obj: object) -> bool:
        return obj in self._data

    def __iter__(self) -> Iterator[T]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)


@overload
def _identify_parent(parent: None) -> None: ...


@overload
def _identify_parent(parent: Candidate) -> str: ...


def _identify_parent(parent: Candidate | None) -> str | None:
    return parent.identify() if parent else None


def merge_markers(result: Result[Requirement, Candidate, str]) -> dict[str, Marker]:
    """Traverse through the parent dependencies till the top
    and merge any requirement markers on the path.
    Return a map of Metaset for each candidate.
    """
    all_markers: dict[str, Marker] = {}
    parents = {
        k: OrderedSet(_identify_parent(p) for p in result.criteria[k].iter_parent() if p) for k in result.mapping
    }
    unresolved = OrderedSet(result.mapping)

    while unresolved:
        # All parents must be resolved first
        ready = [k for k in unresolved if not any(p in unresolved for p in parents[k])]
        if ready:
            for k in ready:
                all_markers[k] = _build_marker(result.criteria[k], all_markers)
        else:
            # No progress, the remaining packages have circular dependencies among their ancestors.
            ready = _find_cycle(parents, unresolved)
            _resolve_cycle(result, ready, all_markers)
        unresolved -= OrderedSet(ready)  # type: ignore[assignment,operator]

    return all_markers


def _find_cycle(parents: dict[str, OrderedSet[str]], unresolved: AbstractSet[str]) -> list[str]:
    """Return packages that all depend on each other and on no other unresolved package."""

    def get_ancestors(key: str) -> list[str]:
        ancestors = {key: None}
        stack = [key]
        while stack:
            for parent in parents[stack.pop()]:
                if parent in unresolved and parent not in ancestors:
                    ancestors[parent] = None
                    stack.append(parent)
        return list(ancestors)

    cycle = get_ancestors(next(iter(unresolved)))
    # Move up until every ancestor has the same ancestors, i.e. there is nothing above the cycle.
    while smaller := next((a for k in cycle if len(a := get_ancestors(k)) < len(cycle)), None):
        cycle = smaller
    return cycle


def _resolve_cycle(
    result: Result[Requirement, Candidate, str], cycle: list[str], all_markers: dict[str, Marker]
) -> None:
    """Assume that no package in the cycle is needed, then add the conditions under which
    it is, until nothing changes. A path never has to visit a package twice, so there are
    at most as many rounds as packages.
    """
    all_markers.update(dict.fromkeys(cycle, Marker(EmptyMarker())))
    for _ in cycle:
        changed = False
        for k in cycle:
            marker = _build_marker(result.criteria[k], all_markers)
            if marker != all_markers[k]:
                all_markers[k] = marker
                changed = True
        if not changed:
            break


def _build_marker(crit: Criterion[Requirement, Candidate, str], resolved: dict[str, Marker]) -> Marker:
    marker = None

    for r, parent in crit.information:
        if parent and _identify_parent(parent) not in resolved:
            continue
        this_marker = r.marker if r.marker is not None else get_marker("")
        # Use 'and' to connect markers inherited from parent.
        if not parent:
            parent_marker = get_marker("")
        else:
            parent_marker = resolved[_identify_parent(parent)]
        merged = this_marker & parent_marker
        # Use 'or' to connect metasets inherited from different parents.
        if marker is None or marker.is_empty():
            marker = merged
        elif not merged.is_empty():
            marker = marker | merged
    return marker if marker is not None else get_marker("")


def populate_groups(result: Result[Requirement, Candidate, str]) -> None:
    """Find where the candidates come from by traversing
    the dependency tree back to the top.
    """
    for key, can in result.mapping.items():
        groups: set[str] = set()
        ancestors = {key}
        stack = [key]
        while stack:
            for req, parent in result.criteria[stack.pop()].information:
                groups.update(req.groups)
                if parent and (parent_key := _identify_parent(parent)) not in ancestors:
                    ancestors.add(parent_key)
                    stack.append(parent_key)
        can.req.groups = sorted(groups)
