import shlex
from argparse import Namespace

from pdm.formats import requirements
from pdm.models.requirements import parse_requirement
from pdm.utils import cd


def test_export_editable_local_path_as_relative(project):
    package = project.root / "packages" / "pkg-core"
    package.mkdir(parents=True)
    package.joinpath("pyproject.toml").write_text(
        '[project]\nname = "pkg-core"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )

    with cd(project.root):
        req = parse_requirement("./packages/pkg-core", True)
        req.relocate(project.backend)

    options = Namespace(expandvars=False, hashes=False, editable_self=False)
    options.self = False
    result = requirements.export(project, [req], options)

    assert "-e ./packages/pkg-core" in result.splitlines()
    assert "file://" not in result
    assert "#egg=" not in result


def test_export_editable_local_path_keeps_extras_and_marker(project):
    package = project.root / "packages" / "pkg-core"
    package.mkdir(parents=True)
    package.joinpath("pyproject.toml").write_text(
        '[project]\nname = "pkg-core"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )

    with cd(project.root):
        req = parse_requirement('./packages/pkg-core[cli]; python_version >= "3.10"', True)
        req.relocate(project.backend)

    options = Namespace(expandvars=False, hashes=False, editable_self=False)
    options.self = False
    result = requirements.export(project, [req], options)

    assert '-e ./packages/pkg-core[cli] ; python_version >= "3.10"' in result.splitlines()


def test_export_editable_local_subdirectory_keeps_extras_and_marker(project):
    """pip 26 rejects ``#egg=name[extra]``; extras belong on the relative path."""
    parent = project.root / "packages" / "mono"
    package = parent / "pkg-core"
    package.mkdir(parents=True)
    package.joinpath("pyproject.toml").write_text(
        '[project]\nname = "pkg-core"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )

    with cd(project.root):
        req = parse_requirement(
            f'pkg-core[cli] @ {parent.as_uri()}#subdirectory=pkg-core ; python_version >= "3.10"',
            True,
        )
        req.relocate(project.backend)

    options = Namespace(expandvars=False, hashes=False, editable_self=False)
    options.self = False
    result = requirements.export(project, [req], options)

    assert '-e ./packages/mono/pkg-core[cli] ; python_version >= "3.10"' in result.splitlines()
    assert "file://" not in result
    assert "#egg=" not in result


def test_export_editable_local_subdirectory_as_relative(project):
    """Same relative form as an editable with no subdirectory, including without extras."""
    parent = project.root / "packages" / "mono"
    package = parent / "pkg-core"
    package.mkdir(parents=True)
    package.joinpath("pyproject.toml").write_text(
        '[project]\nname = "pkg-core"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )

    with cd(project.root):
        req = parse_requirement(f"pkg-core @ {parent.as_uri()}#subdirectory=pkg-core", True)
        req.relocate(project.backend)

    options = Namespace(expandvars=False, hashes=False, editable_self=False)
    options.self = False
    result = requirements.export(project, [req], options)

    assert "-e ./packages/mono/pkg-core" in result.splitlines()
    assert "file://" not in result
    assert "#egg=" not in result
    assert "#subdirectory=" not in result


def test_export_editable_local_subdirectory_with_whitespace_quotes_path(project):
    """Paths containing whitespace must be quoted so pip parses the full path+extras token."""
    parent = project.root / "packages" / "mono repo"
    package = parent / "pkg-core"
    package.mkdir(parents=True)
    package.joinpath("pyproject.toml").write_text(
        '[project]\nname = "pkg-core"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )

    with cd(project.root):
        req = parse_requirement(
            f'pkg-core[cli] @ {parent.as_uri()}#subdirectory=pkg-core ; python_version >= "3.10"',
            True,
        )
        req.relocate(project.backend)

    options = Namespace(expandvars=False, hashes=False, editable_self=False)
    options.self = False
    result = requirements.export(project, [req], options)

    assert "-e './packages/mono repo/pkg-core[cli]' ; python_version >= \"3.10\"" in result.splitlines()
    assert "file://" not in result
    assert "#egg=" not in result
    assert "#subdirectory=" not in result


def test_export_editable_subdirectory_keeps_absolute_path(project):
    """An absolute checkout outside the project stays absolute after the subdirectory is joined."""
    outside = project.root.parent / f"abs-{project.root.name}"
    package = outside / "pkg-core"
    package.mkdir(parents=True)
    package.joinpath("pyproject.toml").write_text(
        '[project]\nname = "pkg-core"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )

    with cd(project.root):
        req = parse_requirement(f"pkg-core @ {outside.as_uri()}#subdirectory=pkg-core", True)

    options = Namespace(expandvars=False, hashes=False, editable_self=False)
    options.self = False
    result = requirements.export(project, [req], options)

    assert f"-e {(outside / 'pkg-core').as_posix()}" in result.splitlines()
    assert "file://" not in result
    assert "#egg=" not in result
    assert "#subdirectory=" not in result


def test_export_editable_subdirectory_keeps_parent_relative_path(project):
    """A subdirectory that climbs above the project root stays ``../``, not ``./../``."""
    parent = project.root / "packages" / "mono"
    parent.mkdir(parents=True)

    with cd(project.root):
        req = parse_requirement(f"pkg-core @ {parent.as_uri()}#subdirectory=../../../escaped", True)
        req.relocate(project.backend)

    options = Namespace(expandvars=False, hashes=False, editable_self=False)
    options.self = False
    result = requirements.export(project, [req], options)

    assert "-e ../escaped" in result.splitlines()
    assert "file://" not in result
    assert "#subdirectory=" not in result


def test_export_editable_subdirectory_keeps_dot_path(project):
    """A subdirectory that walks back to the project root is ``.``, not ``./.``."""
    parent = project.root / "packages" / "mono"
    parent.mkdir(parents=True)

    with cd(project.root):
        req = parse_requirement(f"pkg-core @ {parent.as_uri()}#subdirectory=../..", True)
        req.relocate(project.backend)

    options = Namespace(expandvars=False, hashes=False, editable_self=False)
    options.self = False
    result = requirements.export(project, [req], options)

    assert "-e ." in result.splitlines()
    assert "file://" not in result
    assert "#subdirectory=" not in result


def test_export_editable_local_subdirectory_with_apostrophe_quotes_path(project):
    """Paths containing quote characters must be quoted so pip's shlex.split parses them."""
    parent = project.root / "packages" / "O'Brien"
    package = parent / "pkg-core"
    package.mkdir(parents=True)
    package.joinpath("pyproject.toml").write_text(
        '[project]\nname = "pkg-core"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )

    with cd(project.root):
        req = parse_requirement(f"pkg-core @ {parent.as_uri()}#subdirectory=pkg-core", True)
        req.relocate(project.backend)

    options = Namespace(expandvars=False, hashes=False, editable_self=False)
    options.self = False
    result = requirements.export(project, [req], options)

    editable_lines = [line for line in result.splitlines() if line.startswith("-e ")]
    assert len(editable_lines) == 1
    assert shlex.split(editable_lines[0]) == ["-e", "./packages/O'Brien/pkg-core"]
    assert "file://" not in result
    assert "#subdirectory=" not in result
