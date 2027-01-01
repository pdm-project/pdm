from __future__ import annotations

import io
import logging
import os
import venv
from collections.abc import Callable
from pathlib import Path

import pytest
from unearth import Link

from pdm import utils
from pdm.core import Core
from pdm.environments.base import BaseEnvironment
from pdm.environments.local import PythonLocalEnvironment
from pdm.environments.python import PythonEnvironment
from pdm.installers import InstallManager
from pdm.installers.installers import InstallDestination
from pdm.models.cached_package import CachedPackage
from pdm.models.candidates import Candidate
from pdm.models.requirements import parse_requirement
from pdm.project.core import Project
from tests import FIXTURES

pytestmark = pytest.mark.usefixtures("local_finder")


@pytest.fixture()
def supports_link(preferred: str | None, monkeypatch: pytest.MonkeyPatch) -> Callable[[str], bool]:
    original = utils.fs_supports_link_method

    def mocked_support(linker: str) -> bool:
        if preferred is None:
            return False
        if preferred == "hardlink" and linker == "symlink":
            return False
        return original(linker)

    monkeypatch.setattr(utils, "fs_supports_link_method", mocked_support)
    return mocked_support


def _prepare_project_for_env(project: Project, env_cls: type[BaseEnvironment]):
    project._saved_python = None
    project._python = None
    if env_cls is PythonEnvironment:
        venv.create(project.root / ".venv", symlinks=True)
        project.project_config["python.use_venv"] = True


@pytest.fixture(params=(PythonEnvironment, PythonLocalEnvironment), autouse=True)
def environment(request: pytest.RequestFixture, project: Project) -> type[BaseEnvironment]:
    # Run all test against all environments as installation and cache behavior may differ
    env_cls: type[BaseEnvironment] = request.param
    _prepare_project_for_env(project, env_cls)
    return env_cls


def test_install_wheel_with_inconsistent_dist_info(project):
    req = parse_requirement("pyfunctional")
    candidate = Candidate(
        req,
        link=Link("http://fixtures.test/artifacts/PyFunctional-1.4.3-py3-none-any.whl"),
    )
    installer = InstallManager(project.environment)
    installer.install(candidate)
    assert "pyfunctional" in project.environment.get_working_set()


def test_install_with_file_existing(project):
    req = parse_requirement("demo")
    candidate = Candidate(
        req,
        link=Link("http://fixtures.test/artifacts/demo-0.0.1-py2.py3-none-any.whl"),
    )
    lib_path = project.environment.get_paths()["purelib"]
    os.makedirs(lib_path, exist_ok=True)
    with open(os.path.join(lib_path, "demo.py"), "w") as fp:
        fp.write("print('hello')\n")
    installer = InstallManager(project.environment)
    installer.install(candidate)


def test_uninstall_commit_rollback(project):
    req = parse_requirement("demo")
    candidate = Candidate(
        req,
        link=Link("http://fixtures.test/artifacts/demo-0.0.1-py2.py3-none-any.whl"),
    )
    installer = InstallManager(project.environment)
    lib_path = project.environment.get_paths()["purelib"]
    installer.install(candidate)
    lib_file = os.path.join(lib_path, "demo.py")
    assert os.path.exists(lib_file)
    remove_paths = installer.get_paths_to_remove(project.environment.get_working_set()["demo"])
    remove_paths.remove()
    assert not os.path.exists(lib_file)
    remove_paths.rollback()
    assert os.path.exists(lib_file)


def test_rollback_after_commit(project, caplog):
    caplog.set_level(logging.ERROR, logger="pdm.termui")
    logging.getLogger("pdm.termui").addHandler(caplog.handler)
    req = parse_requirement("demo")
    candidate = Candidate(
        req,
        link=Link("http://fixtures.test/artifacts/demo-0.0.1-py2.py3-none-any.whl"),
    )
    installer = InstallManager(project.environment)
    lib_path = project.environment.get_paths()["purelib"]
    installer.install(candidate)
    lib_file = os.path.join(lib_path, "demo.py")
    assert os.path.exists(lib_file)
    remove_paths = installer.get_paths_to_remove(project.environment.get_working_set()["demo"])
    remove_paths.remove()
    remove_paths.commit()
    assert not os.path.exists(lib_file)
    caplog.clear()
    remove_paths.rollback()
    assert not os.path.exists(lib_file)

    assert any(message == "Can't rollback, not uninstalled yet" for message in caplog.messages)


@pytest.mark.parametrize("use_install_cache", [False, True])
def test_uninstall_with_console_scripts(project, use_install_cache):
    req = parse_requirement("celery")
    candidate = Candidate(
        req,
        link=Link("http://fixtures.test/artifacts/celery-4.4.2-py2.py3-none-any.whl"),
    )
    installer = InstallManager(project.environment, use_install_cache=use_install_cache)
    installer.install(candidate)
    celery_script = os.path.join(
        project.environment.get_paths()["scripts"],
        "celery.exe" if os.name == "nt" else "celery",
    )
    assert os.path.exists(celery_script)
    installer.uninstall(project.environment.get_working_set()["celery"])
    assert not os.path.exists(celery_script)


@pytest.mark.parametrize("preferred", ["symlink", "hardlink", None])
def test_install_wheel_with_cache(project, pdm, supports_link):
    req = parse_requirement("future-fstrings")
    candidate = Candidate(
        req,
        link=Link("http://fixtures.test/artifacts/future_fstrings-1.2.0-py2.py3-none-any.whl"),
    )
    installer = InstallManager(project.environment, use_install_cache=True)
    installer.install(candidate)

    lib_path = project.environment.get_paths()["purelib"]
    if supports_link("symlink"):
        assert os.path.islink(os.path.join(lib_path, "future_fstrings.py"))
        assert os.path.islink(os.path.join(lib_path, "aaaaa_future_fstrings.pth"))
    else:
        assert os.path.isfile(os.path.join(lib_path, "future_fstrings.py"))
        assert os.path.isfile(os.path.join(lib_path, "aaaaa_future_fstrings.pth"))

    for file in CachedPackage.cache_files:
        assert not os.path.exists(os.path.join(lib_path, file))

    cache_name = "future_fstrings-1.2.0-py2.py3-none-any.whl.cache"
    assert any(p.path.name == cache_name for p in project.package_cache.iter_packages())
    pdm(["run", "python", "-m", "site"], object=project)
    r = pdm(["run", "python", "-c", "import future_fstrings"], obj=project)
    assert r.exit_code == 0
    pdm(["cache", "clear", "packages"], obj=project, strict=True)
    assert supports_link("symlink") is any(p.path.name == cache_name for p in project.package_cache.iter_packages())

    dist = project.environment.get_working_set()["future-fstrings"]
    installer.uninstall(dist)
    assert not os.path.exists(os.path.join(lib_path, "future_fstrings.py"))
    assert not os.path.exists(os.path.join(lib_path, "aaaaa_future_fstrings.pth"))
    assert not dist.read_text("direct_url.json")

    pdm(["cache", "clear", "packages"], obj=project, strict=True)
    assert not any(p.path.name == cache_name for p in project.package_cache.iter_packages())


@pytest.mark.parametrize("preferred", ["symlink", "hardlink", None])
def test_can_install_wheel_with_cache_in_multiple_projects(
    project: Project, core: Core, supports_link, tmp_path_factory, environment
):
    projects = []

    for idx in range(3):
        path: Path = tmp_path_factory.mktemp(f"project-{idx}")
        p = core.create_project(path, global_config=project.global_config.config_file)
        _prepare_project_for_env(p, environment)
        projects.append(p)

    req = parse_requirement("future-fstrings")
    candidate = Candidate(
        req,
        link=Link("http://fixtures.test/artifacts/future_fstrings-1.2.0-py2.py3-none-any.whl"),
    )

    for p in projects:
        installer = InstallManager(p.environment, use_install_cache=True)
        installer.install(candidate)

        lib_path = p.environment.get_paths()["purelib"]
        if supports_link("symlink"):
            assert os.path.islink(os.path.join(lib_path, "future_fstrings.py"))
            assert os.path.islink(os.path.join(lib_path, "aaaaa_future_fstrings.pth"))
        else:
            assert os.path.isfile(os.path.join(lib_path, "future_fstrings.py"))
            assert os.path.isfile(os.path.join(lib_path, "aaaaa_future_fstrings.pth"))

        for file in CachedPackage.cache_files:
            assert not os.path.exists(os.path.join(lib_path, file))


def test_url_requirement_is_not_cached(project):
    req = parse_requirement(
        "future-fstrings @ http://fixtures.test/artifacts/future_fstrings-1.2.0-py2.py3-none-any.whl"
    )
    candidate = Candidate(req)
    installer = InstallManager(project.environment, use_install_cache=True)
    installer.install(candidate)
    cache_path = project.cache("packages") / "future_fstrings-1.2.0-py2.py3-none-any"
    assert not cache_path.is_dir()
    lib_path = project.environment.get_paths()["purelib"]
    assert os.path.isfile(os.path.join(lib_path, "future_fstrings.py"))
    assert os.path.isfile(os.path.join(lib_path, "aaaaa_future_fstrings.pth"))
    dist = project.environment.get_working_set()["future-fstrings"]
    assert dist.read_text("direct_url.json")


def test_editable_is_not_cached(project, tmp_path_factory):
    editable_path: Path = tmp_path_factory.mktemp("editable-project")

    editable_setup = editable_path / "setup.py"
    editable_setup.write_text("""
from setuptools import setup

setup(name='editable-project',
      version='0.1.0',
      description='',
      py_modules=['module'],
)
""")
    editable_module = editable_path / "module.py"
    editable_module.write_text("")

    req = parse_requirement(f"{editable_path.as_uri()}#egg=editable-project", True)
    candidate = Candidate(req)
    installer = InstallManager(project.environment, use_install_cache=True)
    installer.install(candidate)

    cache_path = project.cache("packages") / "editable_project-0.1.0-0.editable-py3-none-any.whl.cache"
    assert not cache_path.is_dir()
    lib_path = Path(project.environment.get_paths()["purelib"])
    for pth in lib_path.glob("*editable_project*.pth"):
        assert pth.is_file()
        assert not pth.is_symlink()


@pytest.mark.parametrize("use_install_cache", [False, True])
def test_install_wheel_with_data_scripts(project, use_install_cache):
    req = parse_requirement("jmespath")
    candidate = Candidate(
        req,
        link=Link("http://fixtures.test/artifacts/jmespath-0.10.0-py2.py3-none-any.whl"),
    )
    installer = InstallManager(project.environment, use_install_cache=use_install_cache)
    installer.install(candidate)
    bin_path = os.path.join(project.environment.get_paths()["scripts"], "jp.py")
    assert os.path.isfile(bin_path)
    if os.name != "nt":
        assert os.stat(bin_path).st_mode & 0o100

    dist = project.environment.get_working_set()["jmespath"]
    installer.uninstall(dist)
    assert not os.path.exists(bin_path)


def test_windows_record_uses_relative_paths_for_data_scripts(tmp_path, mocker):
    from installer.records import RecordEntry

    from pdm.installers.installers import InstallDestination

    mocker.patch("pdm.installers.installers._WINDOWS", True)
    destination = InstallDestination(
        scheme_dict={
            "purelib": str(tmp_path / "Lib" / "site-packages"),
            "scripts": str(tmp_path / "Scripts"),
        },
        interpreter="python",
        script_kind="posix",
    )

    destination.finalize_installation(
        "purelib",
        "jmespath-0.10.0.dist-info/RECORD",
        [("scripts", RecordEntry("jp.py", None, 1685))],
    )

    record = tmp_path.joinpath("Lib", "site-packages", "jmespath-0.10.0.dist-info", "RECORD").read_text()
    assert record.splitlines()[0] == "../../Scripts/jp.py,,1685"


def test_compress_file_list_for_rename():
    from pdm.installers.uninstallers import compress_for_rename

    project_root = str(FIXTURES / "projects")

    paths = {
        "test-removal/subdir",
        "test-removal/subdir/__init__.py",
        "test-removal/__init__.py",
        "test-removal/bar.py",
        "test-removal/foo.py",
        "test-removal/non_exist.py",
    }
    abs_paths = {os.path.join(project_root, path) for path in paths}
    assert sorted(compress_for_rename(abs_paths)) == [os.path.join(project_root, "test-removal" + os.sep)]


def _build_wheel(
    tmp_path: Path,
    dist_name: str,
    *,
    version: str = "1.0.0",
    files: dict[str, str] | None = None,
    scripts: dict[str, str] | None = None,
) -> Path:
    """Build a minimal wheel.

    ``files`` are installed into purelib, ``scripts`` into the scripts scheme
    (via ``{dist}-{version}.data/scripts``), like the split PySide6 wheels that
    all ship ``PySide6/__init__.py``.
    """
    import csv
    import zipfile

    # PEP 427: distribution names are underscored in wheel file names.
    wheel_name = dist_name.replace("-", "_")
    dist_info = f"{wheel_name}-{version}.dist-info"
    data_dir = f"{wheel_name}-{version}.data"
    contents: dict[str, bytes] = {}
    record_rows: list[str] = []
    for rel, content in (files or {}).items():
        contents[rel] = content.encode()
        record_rows.append(rel)
    for name, content in (scripts or {}).items():
        contents[f"{data_dir}/scripts/{name}"] = content.encode()
        record_rows.append(f"{data_dir}/scripts/{name}")
    # RECORD is CSV: filenames containing commas must be quoted on write.
    record_stream = io.StringIO()
    writer = csv.writer(record_stream, lineterminator="\n")
    for row in [*record_rows, f"{dist_info}/METADATA", f"{dist_info}/WHEEL"]:
        writer.writerow([row, "", ""])
    contents[f"{dist_info}/METADATA"] = f"Metadata-Version: 2.1\nName: {dist_name}\nVersion: {version}\n".encode()
    contents[f"{dist_info}/WHEEL"] = b"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    contents[f"{dist_info}/RECORD"] = record_stream.getvalue().encode()

    wheel_path = tmp_path / f"{wheel_name}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(wheel_path, "w") as zf:
        for name, content in contents.items():
            zf.writestr(name, content)
    return wheel_path


def _visible_output(capsys) -> str:
    """The text a user would see on stderr, with rich line wrapping collapsed."""
    return " ".join(capsys.readouterr().err.split())


@pytest.mark.parametrize("use_install_cache", [False, True])
def test_warn_when_another_distribution_overwrites_a_file(project, use_install_cache, tmp_path, capsys):
    """Two distributions shipping the same file must not silently shadow each other.

    The split PySide6 distributions all provide ``PySide6/__init__.py``; with the
    install cache the second install replaces the first one's symlink with no
    message at all (issue #3651). The warning must reach the user through the
    regular warning channel, not the install log file.
    """
    wheel_a = _build_wheel(tmp_path, "dist-alpha", files={"shared/__init__.py": "ORIGIN = 'alpha'\n"})
    wheel_b = _build_wheel(tmp_path, "dist-beta", files={"shared/__init__.py": "ORIGIN = 'beta'\n"})

    installer = InstallManager(project.environment, use_install_cache=use_install_cache)
    req_a = parse_requirement(f"dist-alpha @ {wheel_a.as_uri()}")
    installer.install(Candidate(req_a))

    # Reinstalling the same distribution overwrites its own file: no warning.
    installer.install(Candidate(req_a))
    assert "overwrites" not in _visible_output(capsys)

    # A different distribution shipping the same file must warn, visibly.
    req_b = parse_requirement(f"dist-beta @ {wheel_b.as_uri()}")
    installer.install(Candidate(req_b))
    output = _visible_output(capsys)
    assert "overwrites" in output, f"expected an overwrite warning, got: {output!r}"
    assert "dist-alpha" in output and "dist-beta" in output, output
    assert "shared/__init__.py" in output, output


def test_overwrite_warning_for_script_collisions(project, tmp_path, capsys):
    """Script files are recorded as ``../../../bin/tool`` in the owner's RECORD.

    Ownership must be resolved across schemes so script collisions warn too.
    """
    wheel_a = _build_wheel(tmp_path, "dist-alpha", files={"alpha/__init__.py": ""}, scripts={"tool": "#!/bin/sh\n"})
    wheel_b = _build_wheel(tmp_path, "dist-beta", files={"beta/__init__.py": ""}, scripts={"tool": "#!/bin/sh\n"})
    installer = InstallManager(project.environment, use_install_cache=False)
    req_a = parse_requirement(f"dist-alpha @ {wheel_a.as_uri()}")
    installer.install(Candidate(req_a))
    _visible_output(capsys)

    req_b = parse_requirement(f"dist-beta @ {wheel_b.as_uri()}")
    installer.install(Candidate(req_b))
    output = _visible_output(capsys)
    assert "overwrites" in output and "dist-alpha" in output and "tool" in output, output

    # A fresh install session must resolve the owner from the library RECORD,
    # whose entry points into the scripts scheme via a relative path.
    destination = InstallDestination(
        scheme_dict=project.environment.get_paths(),
        interpreter="python",
        script_kind="posix",
        dist_name="dist-gamma",
    )
    with io.BytesIO(b"#!/bin/sh\n") as stream:
        destination.write_to_fs("scripts", "tool", stream, False)
    assert destination.overwritten_files["tool"] == ["dist-alpha", "dist-beta"]


def test_overwrite_warning_for_paths_with_commas(project, tmp_path):
    """RECORD is CSV: a filename with a comma is quoted and must be parsed as such."""
    wheel_a = _build_wheel(tmp_path, "dist-alpha", files={"shared/a,b.py": "a = 1\n"})
    installer = InstallManager(project.environment)
    req_a = parse_requirement(f"dist-alpha @ {wheel_a.as_uri()}")
    installer.install(Candidate(req_a))

    # A fresh install session finds the owner only by parsing the installed RECORD.
    destination = InstallDestination(
        scheme_dict=project.environment.get_paths(),
        interpreter="python",
        script_kind="posix",
        dist_name="dist-beta",
    )
    with io.BytesIO(b"b = 2\n") as stream:
        destination.write_to_fs("purelib", "shared/a,b.py", stream, False)
    assert destination.overwritten_files["shared/a,b.py"] == ["dist-alpha"]


def test_shared_file_keeps_all_claimants(project, tmp_path, capsys):
    """With copy installs both RECORDs stay: updating one distribution must not
    silently clobber the other's file."""
    wheel_a = _build_wheel(tmp_path, "dist-alpha", files={"shared/__init__.py": "ORIGIN = 'alpha'\n"})
    wheel_b = _build_wheel(tmp_path, "dist-beta", files={"shared/__init__.py": "ORIGIN = 'beta'\n"})
    installer = InstallManager(project.environment, use_install_cache=False)
    req_a = parse_requirement(f"dist-alpha @ {wheel_a.as_uri()}")
    req_b = parse_requirement(f"dist-beta @ {wheel_b.as_uri()}")
    installer.install(Candidate(req_a))
    _visible_output(capsys)
    installer.install(Candidate(req_b))
    assert "dist-alpha" in _visible_output(capsys)

    # Updating A rewrites B's file and must say so.
    installer.install(Candidate(req_a))
    output = _visible_output(capsys)
    assert "overwrites" in output and "dist-beta" in output, output

    # Both claimants are preserved when ownership is read back from RECORDs.
    destination = InstallDestination(
        scheme_dict=project.environment.get_paths(),
        interpreter="python",
        script_kind="posix",
        dist_name="dist-gamma",
    )
    with io.BytesIO(b"gamma\n") as stream:
        destination.write_to_fs("purelib", "shared/__init__.py", stream, False)
    assert destination.overwritten_files["shared/__init__.py"] == ["dist-alpha", "dist-beta"]


def test_sequential_pth_overwrite_with_rename_pth(tmp_path):
    """``rename_pth`` stages writes to ``<name>.pdmtmp``: a sequential overwrite
    must still be reported although the final ``.pth`` does not exist yet."""
    from pdm.installers.installers import _FileOwnership

    ownership = _FileOwnership()
    scheme_dict = {"purelib": str(tmp_path / "purelib"), "scripts": str(tmp_path / "bin")}
    dest_a = InstallDestination(
        scheme_dict=scheme_dict,
        interpreter="python",
        script_kind="posix",
        dist_name="dist-alpha",
        ownership=ownership,
        rename_pth=True,
    )
    with io.BytesIO(b"a = 1\n") as stream:
        dest_a.write_to_fs("purelib", "shared.pth", stream, False)
    assert not dest_a.overwritten_files

    dest_b = InstallDestination(
        scheme_dict=scheme_dict,
        interpreter="python",
        script_kind="posix",
        dist_name="dist-beta",
        ownership=ownership,
        rename_pth=True,
    )
    with io.BytesIO(b"b = 2\n") as stream:
        dest_b.write_to_fs("purelib", "shared.pth", stream, False)
    assert dest_b.overwritten_files["shared.pth"] == ["dist-alpha"]
    assert not dest_a.overwritten_files


def test_unfinished_install_is_reported_as_previous_owner(tmp_path):
    """A parallel install may overwrite a file before the first one writes RECORD."""
    from pdm.installers.installers import _FileOwnership

    ownership = _FileOwnership()
    scheme_dict = {"purelib": str(tmp_path / "purelib"), "scripts": str(tmp_path / "bin")}
    dest_a = InstallDestination(
        scheme_dict=scheme_dict,
        interpreter="python",
        script_kind="posix",
        dist_name="dist-alpha",
        ownership=ownership,
    )
    with io.BytesIO(b"a = 1\n") as stream:
        dest_a.write_to_fs("purelib", "shared/__init__.py", stream, False)
    # A has written the file but not finalized: its RECORD does not exist yet.

    dest_b = InstallDestination(
        scheme_dict=scheme_dict,
        interpreter="python",
        script_kind="posix",
        dist_name="dist-beta",
        ownership=ownership,
    )
    with io.BytesIO(b"b = 2\n") as stream:
        dest_b.write_to_fs("purelib", "shared/__init__.py", stream, False)
    assert dest_b.overwritten_files["shared/__init__.py"] == ["dist-alpha"]
    assert not dest_a.overwritten_files
