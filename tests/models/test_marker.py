import pytest

from pdm.models.markers import EnvSpec, get_marker
from pdm.models.specifiers import PySpecSet


@pytest.mark.parametrize(
    "original,marker,py_spec",
    [
        ("python_version > '3'", "", ">=3.1"),
        ("python_version > '3.8'", "", ">=3.9"),
        ("python_version <= '3.8'", "", "<3.9"),
        ("python_version > '3.8.0'", "", ">=3.9"),
        ("python_version <= '3.8.0'", "", "<3.9"),
        ("python_version >= '3.8.1'", "", ">=3.9"),
        ("python_version < '3.8.1'", "", "<3.9"),
        ("python_version >= '3.8.0'", "", ">=3.8"),
        ("python_version != '3.8'", "", "!=3.8.*"),
        ("python_version == '3.7'", "", "==3.7.*"),
        ("python_version == '3.*'", "", "==3.*"),
        ("python_version != '3.*'", "", "!=3.*"),
        ("python_version in '3.6 3.7'", "", ">=3.6.0,<3.8.0"),
        ("python_full_version >= '3.6.0'", "", ">=3.6"),
        ("python_full_version not in '3.8.3'", "", "!=3.8.3"),
        # mixed marker and python version
        ("python_version > '3.7' and os_name == 'nt'", 'os_name == "nt"', ">=3.8"),
        (
            "python_version > '3.7' or os_name == 'nt'",
            'python_version > "3.7" or os_name == "nt"',
            "",
        ),
        (
            "python_version >= '3.8' and (os_name == 'nt' or platform_machine == 'arm64')",
            'os_name == "nt" or platform_machine == "arm64"',
            ">=3.8",
        ),
        # can't be split, but the Python range is still known
        (
            "python_version >= '3.8' and os_name == 'nt' or python_version >= '3.9'",
            'python_version >= "3.8" and os_name == "nt" or python_version >= "3.9"',
            ">=3.8",
        ),
    ],
)
def test_split_pyspec(original, marker, py_spec):
    m = get_marker(original)
    a, b = m.split_pyspec()
    assert marker == str(a)
    assert b == PySpecSet(py_spec)


def test_split_pyspec_empty_marker():
    m = get_marker("sys_platform == 'win32' and sys_platform == 'linux'")
    assert m.is_empty()
    a, b = m.split_pyspec()
    assert isinstance(a, type(m)) and a.is_empty()
    assert b.is_empty()


@pytest.mark.parametrize(
    "marker,env_spec,expected",
    [
        ("os_name == 'nt'", EnvSpec.from_spec(">=3.10", "windows"), True),
        ("os_name == 'nt'", EnvSpec.from_spec(">=3.10"), True),
        ("os_name != 'nt'", EnvSpec.from_spec(">=3.10", "windows"), False),
        ("python_version >= '3.7' and os_name == 'nt'", EnvSpec.from_spec(">=3.10"), True),
        ("python_version < '3.7' and os_name == 'nt'", EnvSpec.from_spec(">=3.10"), False),
        ("python_version <= '3.10'", EnvSpec.from_spec("==3.10.4"), True),
        ("python_version < '3.7' or os_name == 'nt'", EnvSpec.from_spec(">=3.10"), True),
        ("python_version < '3.7' or os_name == 'nt'", EnvSpec.from_spec(">=3.10", "linux"), False),
        (
            "python_version >= '3.8' and os_name == 'nt' or python_version >= '3.9'",
            EnvSpec.from_spec("==3.10.4", "linux"),
            True,
        ),
        (
            "python_version >= '3.8' and os_name == 'nt' or python_version >= '3.9'",
            EnvSpec.from_spec("==3.8.1", "linux"),
            False,
        ),
        (
            "(python_version < '3.9' or os_name == 'nt') and platform_machine == 'arm64'",
            EnvSpec.from_spec(">=3.10"),
            True,
        ),
        (
            "python_version < '3.9' and os_name == 'nt' or python_version >= '3.10' and os_name == 'posix'",
            EnvSpec.from_spec("==3.10.4", "windows"),
            False,
        ),
        ("python_version >= '3.7' and os_name == 'nt'", EnvSpec.from_spec(">=3.10", "linux"), False),
        ("python_version >= '3.7' or os_name == 'nt'", EnvSpec.from_spec(">=3.10", "linux"), True),
        ("python_version >= '3.7' and implementation_name == 'pypy'", EnvSpec.from_spec(">=3.10"), True),
        (
            "python_version >= '3.7' and implementation_name == 'pypy'",
            EnvSpec.from_spec(">=3.10", implementation="cpython"),
            False,
        ),
    ],
)
def test_match_env_spec(marker, env_spec, expected):
    m = get_marker(marker)
    assert m.matches(env_spec) is expected


@pytest.mark.parametrize(
    "marker, extras, expected",
    [
        ("", ("a",), ""),
        ("<empty>", ("a",), "<empty>"),
        ('extra == "a" or os_name == "nt"', ("a",), ""),
        ('extra == "a" or os_name == "nt"', ("b",), 'os_name == "nt"'),
        ('extra == "a" or os_name == "nt"', (), 'os_name == "nt"'),
        ('extra != "a" and extra != "b"', ("a",), "<empty>"),
        ('extra != "a" and extra != "b"', ("c",), ""),
        ('extra == ""', (), ""),
        ('extra == ""', ("a",), "<empty>"),
        ('extra == "my-extra"', ("My_Extra",), ""),
        ('"a" == extra', ("a",), ""),
        ('"a" == extra', ("b",), "<empty>"),
        ('"dev" in dependency_groups and extra == "a"', ("a",), '"dev" in dependency_groups'),
        ('"a" in extras and extra == "a"', ("a",), '"a" in extras'),
    ],
)
def test_evaluate_extra_markers(marker, extras, expected):
    assert get_marker(marker).evaluate_extras(extras) == get_marker(expected)
