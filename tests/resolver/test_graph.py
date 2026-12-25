import itertools
import sys
from types import SimpleNamespace

import pytest
from resolvelib.resolvers import Criterion, RequirementInformation

from pdm.models.candidates import Candidate
from pdm.models.markers import get_marker
from pdm.models.requirements import parse_requirement
from pdm.resolver.graph import OrderedSet, find_components, merge_markers, populate_groups


def test_ordered_set():
    elems = ["A", "bb", "c3"]
    all_sets = set()
    for case in itertools.permutations(elems):
        s = OrderedSet(case)
        all_sets.add(s)
        assert list(s) == list(case)
        assert len(s) == len(case)
        for e in elems:
            assert e in s
            assert e + "1" not in s
        assert str(s) == f"{{{', '.join(map(repr, case))}}}"
        assert repr(s) == f"OrderedSet({{{', '.join(map(repr, case))}}})"

    assert len(all_sets) == 1


@pytest.mark.parametrize("order", itertools.permutations(["foo", "bar", "baz"]))
def test_metadata_of_circular_dependencies(order):
    candidates = {name: Candidate(parse_requirement(name), name=name, version="1.0") for name in order}

    def criterion(*information):
        return Criterion([], [RequirementInformation(req, candidates.get(parent)) for req, parent in information], [])

    old = parse_requirement("foo; python_version < '3.10'")
    old.groups = ["old"]
    default = parse_requirement("baz")
    default.groups = ["default"]
    # foo -> bar -> baz -> foo, where both foo and baz are required by the project
    criteria = {
        "foo": criterion((old, None), (parse_requirement("foo; python_version >= '3.12'"), "baz")),
        "bar": criterion((parse_requirement("bar"), "foo")),
        "baz": criterion((default, None), (parse_requirement("baz"), "bar")),
    }
    result = SimpleNamespace(mapping=candidates, criteria=criteria)

    components = find_components(result)
    markers = merge_markers(result, components)
    for python_version in ("3.9", "3.11", "3.12"):
        env = {"python_version": python_version, "python_full_version": f"{python_version}.0"}
        needed = {name for name, marker in markers.items() if marker.evaluate(env)}
        assert needed == ({"baz"} if python_version == "3.11" else {"foo", "bar", "baz"})

    populate_groups(result, components)
    for candidate in candidates.values():
        assert candidate.req.groups == ["default", "old"]


def test_merge_markers_ignores_contradictory_paths():
    candidates = {name: Candidate(parse_requirement(name), name=name, version="1.0") for name in ("foo", "bar")}
    direct = [
        "foo; sys_platform == 'linux' and platform_machine == 'arm64'",
        "foo; platform_python_implementation == 'CPython' and platform_machine == 'arm64'",
        "foo; platform_python_implementation == 'CPython' and sys_platform == 'win32'",
        "foo; python_version >= '3.10' and sys_platform == 'win32'",
    ]
    information = [RequirementInformation(parse_requirement(line), None) for line in direct]
    # foo is never needed by bar, because the markers contradict each other
    information.append(RequirementInformation(parse_requirement("foo; os_name == 'nt'"), candidates["bar"]))
    criteria = {
        "foo": Criterion([], information, []),
        "bar": Criterion([], [RequirementInformation(parse_requirement("bar; os_name == 'posix'"), None)], []),
    }

    result = SimpleNamespace(mapping=candidates, criteria=criteria)
    marker = str(merge_markers(result, find_components(result))["foo"])
    assert "os_name" not in marker
    assert get_marker(marker).evaluate({"sys_platform": "linux", "platform_machine": "arm64"})


def _make_result(edges):
    """Build a result from a map of packages to the packages that depend on them, None is the project"""
    candidates = {name: Candidate(parse_requirement(name), name=name, version="1.0") for name in edges}
    criteria = {}
    for name, parents in edges.items():
        information = []
        for parent in parents:
            req = parse_requirement(name)
            req.groups = ["default"] if parent is None else []
            information.append(RequirementInformation(req, candidates.get(parent)))
        criteria[name] = Criterion([], information, [])
    return SimpleNamespace(mapping=candidates, criteria=criteria)


def test_find_components():
    # Two circles, of which the second depends on the first, with single packages before, between and after
    result = _make_result(
        {
            "g": ["f", "g"],
            "e": ["d", "f"],
            "f": ["e"],
            "d": ["b"],
            "b": ["a", "c"],
            "c": ["b"],
            "a": [None],
        }
    )
    components = [sorted(component) for component in find_components(result)]
    assert components == [["a"], ["b", "c"], ["d"], ["e", "f"], ["g"]]


def test_metadata_of_long_dependency_chain():
    size = sys.getrecursionlimit() + 100
    edges = {f"p{i}": [f"p{i + 1}"] for i in range(size)}
    edges[f"p{size}"] = [None]
    result = _make_result(edges)

    components = find_components(result)
    assert components == [[name] for name in reversed(edges)]
    assert merge_markers(result, components)["p0"].is_any()
    populate_groups(result, components)
    assert result.mapping["p0"].req.groups == ["default"]
