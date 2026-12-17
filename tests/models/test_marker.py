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
        ("python_version < '3.7' or os_name == 'nt'", EnvSpec.from_spec(">=3.10"), False),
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


@pytest.mark.parametrize(
    "marker, extras, groups, expected",
    [
        ("", (), (), ""),
        ("<empty>", (), (), "<empty>"),
        ("os_name == 'nt'", (), ("dev",), "os_name == 'nt'"),
        (
            "'dev' in dependency_groups or sys_platform == 'win32'",
            (),
            ("dev",),
            "",
        ),
        (
            "'dev' in dependency_groups or sys_platform == 'win32'",
            (),
            (),
            'sys_platform == "win32"',
        ),
        (
            "('dev' in dependency_groups and sys_platform == 'darwin') or ('default' in dependency_groups and sys_platform == 'linux')",
            (),
            ("default",),
            'sys_platform == "linux"',
        ),
        (
            "('dev' in dependency_groups and sys_platform == 'darwin') or ('test' in dependency_groups and sys_platform == 'linux')",
            (),
            ("default",),
            "<empty>",
        ),
        (
            "('dev' in dependency_groups and extra == 'foo' and sys_platform == 'darwin') or ('default' in dependency_groups and sys_platform == 'linux')",
            ("foo",),
            ("dev",),
            'sys_platform == "darwin"',
        ),
    ],
)
def test_evaluate_extras_and_groups(marker, extras, groups, expected):
    assert get_marker(marker).evaluate_extras_and_groups(extras, groups) == get_marker(expected)


@pytest.mark.parametrize(
    "marker, extras, groups, expected",
    [
        ("", (), (), ""),
        ("<empty>", (), (), "<empty>"),
        ("os_name == 'nt'", (), ("dev",), "os_name == 'nt'"),
        (
            "'dev' in dependency_groups or sys_platform == 'win32'",
            (),
            ("dev",),
            "",
        ),
        (
            "'dev' in dependency_groups or sys_platform == 'win32'",
            (),
            (),
            'sys_platform == "win32"',
        ),
        (
            "('dev' in dependency_groups and sys_platform == 'darwin') or ('default' in dependency_groups and sys_platform == 'linux')",
            (),
            ("default",),
            'sys_platform == "linux"',
        ),
        (
            "('dev' in dependency_groups and sys_platform == 'darwin') or ('test' in dependency_groups and sys_platform == 'linux')",
            (),
            ("default",),
            "<empty>",
        ),
        (
            "('dev' in dependency_groups and extra == 'foo' and sys_platform == 'darwin') or ('default' in dependency_groups and sys_platform == 'linux')",
            ("foo",),
            ("dev",),
            'sys_platform == "darwin"',
        ),
    ],
)
def test_evaluate_extras_and_groups(marker, extras, groups, expected):
    assert get_marker(marker).evaluate_extras_and_groups(extras, groups) == get_marker(expected)
