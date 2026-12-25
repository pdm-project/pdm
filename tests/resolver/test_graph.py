import itertools
from types import SimpleNamespace

import pytest
from resolvelib.resolvers import Criterion, RequirementInformation

from pdm.models.candidates import Candidate
from pdm.models.requirements import parse_requirement
from pdm.resolver.graph import OrderedSet, merge_markers, populate_groups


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

    markers = merge_markers(result)
    for python_version in ("3.9", "3.11", "3.12"):
        env = {"python_version": python_version, "python_full_version": f"{python_version}.0"}
        needed = {name for name, marker in markers.items() if marker.evaluate(env)}
        assert needed == ({"baz"} if python_version == "3.11" else {"foo", "bar", "baz"})

    populate_groups(result)
    for candidate in candidates.values():
        assert candidate.req.groups == ["default", "old"]
