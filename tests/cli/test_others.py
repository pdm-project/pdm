import json
from pathlib import Path

import httpx2
import pytest

from pdm.cli import actions
from pdm.utils import cd
from tests import FIXTURES


def test_build_distributions(project):
    from pdm.cli.commands.build import Command

    Command.do_build(project)
    dist = project.root / "dist"
    assert dist.exists()
    wheel = next(dist.glob("*.whl"))
    assert wheel.name.startswith("test_project-")
    tarball = next(dist.glob("*.tar.gz"))
    assert tarball.name.startswith("test_project-")


def test_project_no_init_error(project_no_init, pdm):
    for command in ("add", "lock", "update"):
        result = pdm([command], obj=project_no_init)
        assert result.exit_code != 0
        assert "The pyproject.toml has not been initialized yet" in result.stderr


@pytest.mark.parametrize(
    "command, option",
    [
        ("install", "--no-lock"),
        ("export", "--no-markers"),
        ("lock", "--no-cross-platform"),
        ("lock", "--static-urls"),
        ("lock", "--no-static-urls"),
    ],
)
def test_removed_options(pdm, project, command, option):
    result = pdm([command, option], obj=project)
    assert result.exit_code == 2
    assert option in result.stderr


def test_help_option(pdm):
    result = pdm(["--help"])
    assert "usage: pdm [-h]" in result.output.lower()


@pytest.mark.parametrize(
    "command, detail",
    [
        ("add", "Use --no-sync to leave the environment unchanged."),
        ("lock", "Does not install or remove packages."),
        ("install", "Creates a missing lockfile"),
        ("sync", "Does not resolve new versions or update the lockfile."),
        ("update", "Version constraints in pyproject.toml are kept unless --unconstrained is given."),
    ],
)
def test_command_help_explains_state_effects(pdm, command, detail):
    result = pdm([command, "--help"], strict=True)
    assert detail in " ".join(result.output.split())
    assert detail not in pdm(["--help"], strict=True).output


def test_pep582_option(pdm):
    result = pdm(["--pep582", "bash"])
    assert result.exit_code == 0


def test_info_command(project, pdm):
    result = pdm(["info"], obj=project)
    assert "Project Root:" in result.output
    assert project.root.as_posix() in result.output

    result = pdm(["info", "--python"], obj=project)
    assert result.output.strip() == str(project.python.executable)

    result = pdm(["info", "--where"], obj=project)
    assert result.output.strip() == str(project.root)

    result = pdm(["info", "--env"], obj=project)
    assert result.exit_code == 0


def test_info_command_json(project, pdm):
    result = pdm(["info", "--json"], obj=project, strict=True)

    data = json.loads(result.outputs)

    assert data["pdm"]["version"] == project.core.version
    assert data["python"]["version"] == project.environment.interpreter.identifier
    assert data["python"]["interpreter"] == str(project.environment.interpreter.executable)
    assert isinstance(data["python"]["markers"], dict)
    assert data["project"]["root"] == str(project.root)
    assert isinstance(data["project"]["pypackages"], str)


def test_info_global_project(pdm, tmp_path):
    with cd(tmp_path):
        result = pdm(["info", "-g", "--where"])
    assert "global-project" in result.output.strip()


def test_info_with_multiple_venvs(pdm, project):
    project.global_config["python.use_venv"] = True
    pdm(["venv", "create"], obj=project, strict=True)
    pdm(["venv", "create", "--name", "test"], obj=project, strict=True)
    project._saved_python = None
    result = pdm(["info", "--python"], obj=project, strict=True)
    assert Path(result.output.strip()).parent.parent == project.root / ".venv"
    venv_location = project.config["venv.location"]
    result = pdm(["info", "--python", "--venv", "test"], obj=project, strict=True)
    assert Path(result.output.strip()).parent.parent.parent == project.root / venv_location

    result = pdm(["info", "--python", "--venv", "test"], obj=project, strict=True, env={"PDM_IN_VENV": "test"})
    assert Path(result.output.strip()).parent.parent.parent == project.root / venv_location
    result = pdm(["info", "--python", "--venv", "default"], obj=project)
    assert "No virtualenv with key 'default' is found" in result.stderr


def test_global_project_other_location(pdm, project):
    result = pdm(["info", "-g", "-p", project.root.as_posix(), "--where"])
    assert result.stdout.strip() == str(project.root)


def test_uncaught_error(pdm, mocker):
    mocker.patch.object(actions, "do_lock", side_effect=RuntimeError("test error"))
    result = pdm(["lock"])
    assert "[RuntimeError]: test error" in result.stderr

    result = pdm(["lock", "-v"])
    assert isinstance(result.exception, RuntimeError)


@pytest.mark.parametrize(
    "filename",
    [
        "requirements.txt",
        "Pipfile",
        "pyproject.toml",
        "projects/flit-demo/pyproject.toml",
    ],
)
def test_import_other_format_file(project, pdm, filename):
    requirements_file = FIXTURES / filename
    result = pdm(["import", str(requirements_file)], obj=project)
    assert result.exit_code == 0


def test_import_requirement_no_overwrite(project, pdm, tmp_path):
    project.add_dependencies(["requests"])
    tmp_path.joinpath("reqs.txt").write_text("flask\nflask-login\n")
    result = pdm(["import", "-dGweb", str(tmp_path.joinpath("reqs.txt"))], obj=project)
    assert result.exit_code == 0, result.stderr
    assert [r.key for r in project.get_dependencies()] == ["requests"]
    assert [r.key for r in project.get_dependencies("web")] == ["flask", "flask-login"]


def test_import_editable_requirement_into_pdm_dev_dependencies(project, pdm, tmp_path):
    tmp_path.joinpath("reqs.txt").write_text("flask\n-e git+https://github.com/pypa/pip.git@main#egg=pip\n")
    result = pdm(["import", "-d", str(tmp_path.joinpath("reqs.txt"))], obj=project)
    assert result.exit_code == 0, result.stderr

    # Editable requirements are not valid PEP 508 strings, so they don't belong to [dependency-groups].
    assert project.pyproject.dependency_groups["dev"] == ["flask"]
    assert project.pyproject.settings["dev-dependencies"]["dev"] == [
        "-e git+https://github.com/pypa/pip.git@main#egg=pip"
    ]
    assert sorted(r.key for r in project.get_dependencies("dev")) == ["flask", "pip"]


def test_import_pipfile_without_dev_packages_skips_empty_group(project, pdm):
    pipfile = project.root / "Pipfile"
    pipfile.write_text('[packages]\nrequests = "*"\n\n[dev-packages]\n', encoding="utf-8")
    pdm(["import", str(pipfile)], obj=project, strict=True)

    project.pyproject.reload()
    assert "dependency-groups" not in project.pyproject._data
    assert [r.key for r in project.get_dependencies()] == ["requests"]


def test_import_project_poetry_file_does_not_duplicate_groups(project, pdm):
    pyproject = project.root / "pyproject.toml"
    pyproject.write_text(
        '[tool.poetry]\nname = "demo"\nversion = "0.1.0"\n'
        '[tool.poetry.dependencies]\npython = "^3.9"\nrequests = "^2.31"\n'
        '[tool.poetry.group.dev.dependencies]\npytest = "^8.0"\n',
        encoding="utf-8",
    )
    project.pyproject.reload()
    pdm(["import", "-f", "poetry", str(pyproject)], obj=project, strict=True)

    project.pyproject.reload()
    assert "dev-dependencies" not in project.pyproject.settings
    assert project.pyproject.dependency_groups["dev"] == ["pytest<9.0,>=8.0"]
    assert project.pyproject.dev_dependencies["dev"] == ["pytest<9.0,>=8.0"]


def test_search_package(pdm, tmp_path, mocker):
    from pdm.environments.base import BaseEnvironment
    from pdm.models.repositories.pypi import PyPIRepository

    search_url = httpx2.URL(PyPIRepository.SEARCH_API_URL)
    requests = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(
            200,
            json={
                "results": [
                    {"name": "requests", "latest_version": "2.32.3", "description": "Python HTTP for Humans."},
                    {"name": "requests-mock", "latest_version": "1.12.1", "description": "Mock out responses."},
                ]
            },
        )

    build_session = BaseEnvironment._build_session

    def build_mocked_session(self, *args, **kwargs):
        kwargs["mounts"] = {f"{search_url.scheme}://{search_url.host}": httpx2.MockTransport(handler)}
        return build_session(self, *args, **kwargs)

    mocker.patch.object(BaseEnvironment, "_build_session", build_mocked_session)
    with cd(tmp_path):
        result = pdm(["search", "requests"], strict=True)
    assert len(requests) == 1
    assert requests[0].url.path == search_url.path
    assert requests[0].url.params["q"] == "requests"
    lines = [line for line in result.output.splitlines() if not line.strip().startswith("INSTALLED:")]
    assert lines[0].startswith("requests ") and "Python HTTP for Humans." in lines[0]
    assert lines[1].startswith("requests-mock ") and "Mock out responses." in lines[1]
    assert not tmp_path.joinpath("__pypackages__").exists()
    assert not tmp_path.joinpath(".pdm-python").exists()


@pytest.mark.network
def test_show_package_on_pypi(pdm):
    result = pdm(["show", "ipython"])
    assert result.exit_code == 0
    assert "ipython" in result.output.splitlines()[0]

    result = pdm(["show", "requests"])
    assert result.exit_code == 0
    assert "requests" in result.output.splitlines()[0]

    result = pdm(["show", "--name", "requests"])
    assert result.exit_code == 0
    assert "requests" in result.output.splitlines()[0]

    result = pdm(["show", "--name", "sphinx-data-viewer"])
    assert result.exit_code == 0
    assert "sphinx-data-viewer" in result.output.splitlines()[0]


def test_show_self_package(project, pdm):
    result = pdm(["show"], obj=project)
    assert result.exit_code == 0, result.stderr

    result = pdm(["show", "--name", "--version"], obj=project)
    assert result.exit_code == 0
    assert "test-project\n0.0.0\n" == result.output


def test_export_pylock_requires_lockfile(pdm, project):
    output = project.root / "exported.pylock.toml"
    result = pdm(["export", "-f", "pylock", "-o", str(output)], obj=project)

    assert result.exit_code == 1
    assert "No lockfile found, please run `pdm lock` first." in result.stderr
    assert not output.exists()


def test_export_pylock_rejects_pyproject(pdm, fixture_project):
    project = fixture_project("demo-package")
    result = pdm(["export", "-f", "pylock", "--pyproject"], obj=project)

    assert result.exit_code == 1
    assert "The --pyproject option is only supported for requirements export." in result.stderr


def test_export_to_requirements_txt(pdm, fixture_project):
    project = fixture_project("demo-package")
    requirements_txt = project.root / "requirements.txt"
    requirements_no_hashes = project.root / "requirements_simple.txt"
    requirements_pyproject = project.root / "requirements.ini"

    result = pdm(["export"], obj=project)
    assert result.exit_code == 0
    assert result.output.strip() == requirements_txt.read_text().strip()

    result = pdm(["export", "--self"], obj=project)
    assert result.exit_code == 1

    result = pdm(["export", "--editable-self"], obj=project)
    assert result.exit_code == 1

    result = pdm(["export", "--no-hashes", "--self"], obj=project)
    assert result.exit_code == 0
    assert ".  # this package\n" in result.output.strip()

    result = pdm(["export", "--no-hashes", "--editable-self"], obj=project)
    assert result.exit_code == 0
    assert "-e .  # this package\n" in result.output.strip()

    result = pdm(["export", "--no-hashes"], obj=project)
    assert result.exit_code == 0
    assert result.output.strip() == requirements_no_hashes.read_text().strip()

    result = pdm(["export", "--pyproject"], obj=project)
    assert result.exit_code == 0
    assert result.output.strip() == requirements_pyproject.read_text().strip()

    result = pdm(["export", "-o", str(project.root / "requirements_output.txt")], obj=project)
    assert result.exit_code == 0
    assert (project.root / "requirements_output.txt").read_text() == requirements_txt.read_text()


@pytest.mark.parametrize("extra_opt", [[], ["--no-extras"]])
def test_export_doesnt_include_dep_with_extras(pdm, fixture_project, extra_opt):
    project = fixture_project("demo-package-has-dep-with-extras")

    result = pdm(["export", "--without-hashes", *extra_opt], obj=project)
    assert result.exit_code == 0
    if extra_opt:
        assert "requests==2.26.0" in result.output.splitlines()
    else:
        assert "requests[security]==2.26.0" in result.output.splitlines()


@pytest.mark.usefixtures("repository")
def test_export_keeps_dep_when_extras_have_narrower_marker(pdm, project):
    pdm(
        ["add", "--no-sync", "requests", 'requests[security]; sys_platform == "win32"'],
        obj=project,
        strict=True,
    )
    result = pdm(["export", "--no-hashes"], obj=project, strict=True)
    result_lines = result.output.splitlines()
    assert 'requests[security]==2.19.1; sys_platform == "win32"' in result_lines
    # requests is needed on every platform, not only where the extra applies
    assert "requests==2.19.1" in result_lines

    result = pdm(["export", "--no-hashes", "--no-extras"], obj=project, strict=True)
    result_lines = result.output.splitlines()
    assert "requests==2.19.1" in result_lines
    assert not any(line.startswith("requests[") for line in result_lines)


def test_completion_command(pdm):
    result = pdm(["completion", "bash"])
    assert result.exit_code == 0
    assert "_python_argcomplete" in result.output


@pytest.mark.network
def test_show_update_hint(pdm, project, monkeypatch):
    monkeypatch.delenv("PDM_CHECK_UPDATE", raising=False)
    prev_version = project.core.version
    try:
        project.core.version = "0.0.0"
        r = pdm(["config"], obj=project)
    finally:
        project.core.version = prev_version
    assert "to upgrade." in r.stderr
    assert "Run `pdm config check_update false` to disable the check." in r.stderr


def test_update_check_caches_failure(project, mocker):
    mocked = mocker.patch("pdm.cli.actions.get_latest_pdm_version_from_pypi", side_effect=Exception("network is down"))

    assert actions.get_latest_version(project) is None
    assert actions.get_latest_version(project) is None

    assert mocked.call_count == 1


@pytest.mark.usefixtures("repository")
def test_export_with_platform_markers(pdm, project):
    pdm(
        ["add", "--no-sync", 'urllib3; sys_platform == "fake"', 'idna; python_version >= "3.7"'],
        obj=project,
        strict=True,
    )
    result = pdm(["export", "--no-hashes"], obj=project, strict=True)
    result_lines = result.output.splitlines()
    assert 'urllib3==1.22; sys_platform == "fake"' in result_lines
    assert 'idna==2.7; python_version >= "3.7"' in result_lines


@pytest.mark.usefixtures("repository", "vcs")
def test_export_with_vcs_deps(pdm, project):
    pdm(["add", "--no-sync", "git+https://github.com/test-root/demo.git"], obj=project, strict=True)
    result = pdm(["export"], obj=project)
    assert result.exit_code != 0

    result = pdm(["export", "--no-hashes"], obj=project)
    assert result.exit_code == 0
    assert "demo @ git+https://github.com/test-root/demo.git@1234567890abcdef" in result.output.splitlines()


@pytest.mark.usefixtures("repository")
def test_keep_log_on_failure(pdm, project, tmp_path):
    log_dir = tmp_path / "logs"
    project.global_config["log_dir"] = str(log_dir)
    pdm(["add", "non_exist_package"], obj=project)
    log_files = list(log_dir.glob("pdm-lock-*.log"))
    assert len(log_files) == 1


@pytest.mark.usefixtures("repository")
def test_truncated_log_on_failure(pdm, project, tmp_path, monkeypatch):
    monkeypatch.setattr("pdm.termui.UI.MAX_LOG_SIZE", 100)  # 100 bytes
    project.global_config["log_dir"] = str(tmp_path / "logs")
    pdm(["add", "non_exist_package"], obj=project)
    log_file = next((tmp_path / "logs").glob("pdm-lock-*.log"))
    assert log_file.stat().st_size < 200
    assert "[truncated]" in log_file.read_text()


@pytest.mark.parametrize(
    "args",
    [
        ["config"],
        ["publish"],
        ["self", "list"],
        ["plugin", "list"],
        ["python", "list"],
        ["py", "list"],
        ["cache", "info"],
        ["venv", "list"],
        ["use", "3.11"],
        ["--conf", "install", "config"],
        ["-vc", "install", "cache", "info"],
    ],
)
def test_host_commands_ignore_project_options(project, pdm, mocker, args):
    project.pyproject.settings["options"] = {arg: ["--unexpected"] for arg in args if not arg.startswith("-")}
    handle = mocker.patch("pdm.core.Core.handle")
    original = args.copy()
    result = pdm(args, obj=project)
    assert result.exit_code == 0, result.stderr
    handle.assert_called_once()
    assert args == original
