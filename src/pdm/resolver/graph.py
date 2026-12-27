from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from collections.abc import Set as AbstractSet
from typing import TYPE_CHECKING, TypeVar, overload

from dep_logic.markers import EmptyMarker

from pdm.models.markers import Marker, get_marker

if TYPE_CHECKING:
    from resolvelib.resolvers import Criterion
    from resolvelib.structs import State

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


def remove_unreachable(state: State[Requirement, Candidate, str]) -> None:
    """Remove the candidates that are no longer required by anything reachable from the top.

    The resolver of resolvelib does the same, but it recurses endlessly on circular dependencies
    if one of the packages in the circle has been pinned again.
    """
    keys = {id(candidate): key for key, candidate in state.mapping.items()}
    children: dict[str | None, list[str]] = {}
    for key, crit in state.criteria.items():
        for parent in crit.iter_parent():
            if parent is None:
                children.setdefault(None, []).append(key)
            elif id(parent) in keys:
                children.setdefault(keys[id(parent)], []).append(key)

    reachable: set[str] = set()
    stack = children.get(None, [])[:]
    while stack:
        key = stack.pop()
        if key not in reachable:
            reachable.add(key)
            stack.extend(children.get(key, ()))
    for key in list(state.mapping):
        if key not in reachable:
            del state.mapping[key]


def find_components(result: State[Requirement, Candidate, str]) -> list[list[str]]:
    """Split the packages into groups that all depend on each other, parents first.

    A package without circular dependencies is a group on its own. These are the strongly
    connected components of the graph, found by Tarjan's algorithm. It is iterative so that
    long dependency chains can't exceed the recursion limit.
    """
    parents = {
        k: OrderedSet(_identify_parent(p) for p in result.criteria[k].iter_parent() if p) for k in result.mapping
    }
    components: list[list[str]] = []
    indices: dict[str, int] = {}
    low: dict[str, int] = {}
    # Packages that are visited but not in a component yet
    pending: dict[str, None] = {}

    for root, root_parents in parents.items():
        if root in indices:
            continue
        frames: list[tuple[str, Iterator[str]]] = [(root, iter(root_parents))]
        while frames:
            key, remaining = frames[-1]
            if key not in indices:
                indices[key] = low[key] = len(indices)
                pending[key] = None
            for parent in remaining:
                if parent not in parents:
                    continue
                if parent not in indices:
                    frames.append((parent, iter(parents[parent])))
                    break
                if parent in pending:
                    low[key] = min(low[key], indices[parent])
            else:
                frames.pop()
                if frames:
                    caller = frames[-1][0]
                    low[caller] = min(low[caller], low[key])
                if low[key] == indices[key]:
                    component: list[str] = []
                    while key in pending:
                        component.append(pending.popitem()[0])
                    components.append(component[::-1])
    return components


def merge_markers(result: State[Requirement, Candidate, str], components: Iterable[Sequence[str]]) -> dict[str, Marker]:
    """Traverse through the parent dependencies till the top
    and merge any requirement markers on the path.
    Return a map of Metaset for each candidate.
    """
    all_markers: dict[str, Marker] = {}
    for component in components:
        if len(component) == 1:
            # A dependency of a package on itself adds nothing to its marker
            (key,) = component
            all_markers[key] = _build_marker(result.criteria[key], all_markers)
        else:
            _resolve_cycle(result, component, all_markers)
    return all_markers


def _resolve_cycle(
    result: State[Requirement, Candidate, str], cycle: Sequence[str], all_markers: dict[str, Marker]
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


def populate_groups(result: State[Requirement, Candidate, str], components: Iterable[Sequence[str]]) -> None:
    """Find where the candidates come from by traversing
    the dependency tree back to the top.
    """
    resolved: dict[str, set[str]] = {}
    for component in components:
        # Packages that depend on each other have the same ancestors, so they have the same groups
        groups: set[str] = set()
        for key in component:
            for req, parent in result.criteria[key].information:
                groups.update(req.groups)
                if parent:
                    groups.update(resolved.get(_identify_parent(parent), ()))
        for key in component:
            resolved[key] = groups
            result.mapping[key].req.groups = sorted(groups)
