import os
import tarfile
import zipfile
from types import SimpleNamespace
from unittest import mock

import pytest

from pdm.cli.commands.build import Command

pytestmark = pytest.mark.usefixtures("local_finder")


def get_tarball_names(path):
    with tarfile.open(path, "r:gz") as tar:
        return tar.getnames()


def get_wheel_names(path):
    with zipfile.ZipFile(path) as zf:
        return zf.namelist()


def test_build_command(project, pdm, mocker):
    do_build = mocker.patch.object(Command, "do_build")
    # prevent the context_settings from being reset
    project.core.exit_stack.pop_all()
    pdm(["build", "--no-sdist", "-Ca=1", "--config-setting", "b=2"], obj=project)
    do_build.assert_called_with(
        project,
        sdist=False,
        wheel=True,
        dest=mock.ANY,
        clean=True,
        verbose=0,
        hooks=mock.ANY,
    )
    assert project.core.state.config_settings == {"a": "1", "b": "2"}


def test_build_global_project_forbidden(pdm):
    result = pdm(["build", "-g"])
    assert result.exit_code != 0


def test_build_single_module(fixture_project):
    project = fixture_project("demo-module")

    Command.do_build(project)
    tar_names = get_tarball_names(project.root / "dist/demo_module-0.1.0.tar.gz")
    for name in [
        "foo_module.py",
        "bar_module.py",
        "LICENSE",
        "pyproject.toml",
        "PKG-INFO",
    ]:
        assert f"demo_module-0.1.0/{name}" in tar_names

    for i in range(2):
        if i == 1:
            Command.do_build(project, sdist=False)
        zip_names = get_wheel_names(project.root / "dist/demo_module-0.1.0-py3-none-any.whl")
        for name in ["foo_module.py", "bar_module.py"]:
            assert name in zip_names

        for name in ("pyproject.toml", "LICENSE"):
            assert name not in zip_names


def test_build_single_module_with_readme(fixture_project):
    project = fixture_project("demo-module")
    project.pyproject.metadata["readme"] = "README.md"
    project.pyproject.write()
    Command.do_build(project)
    assert "demo_module-0.1.0/README.md" in get_tarball_names(project.root / "dist/demo_module-0.1.0.tar.gz")


def test_build_package(fixture_project):
    project = fixture_project("demo-package")
    Command.do_build(project)

    tar_names = get_tarball_names(project.root / "dist/my_package-0.1.0.tar.gz")
    assert "my_package-0.1.0/my_package/__init__.py" in tar_names
    assert "my_package-0.1.0/my_package/data.json" in tar_names
    assert "my_package-0.1.0/single_module.py" not in tar_names
    assert "my_package-0.1.0/data_out.json" not in tar_names

    zip_names = get_wheel_names(project.root / "dist/my_package-0.1.0-py3-none-any.whl")
    assert "my_package/__init__.py" in zip_names
    assert "my_package/data.json" in zip_names
    assert "single_module.py" not in zip_names
    assert "data_out.json" not in zip_names


def test_build_src_package(fixture_project):
    project = fixture_project("demo-src-package")
    Command.do_build(project)

    tar_names = get_tarball_names(project.root / "dist/demo_package-0.1.0.tar.gz")
    assert "demo_package-0.1.0/src/my_package/__init__.py" in tar_names
    assert "demo_package-0.1.0/src/my_package/data.json" in tar_names

    zip_names = get_wheel_names(project.root / "dist/demo_package-0.1.0-py3-none-any.whl")
    assert "my_package/__init__.py" in zip_names
    assert "my_package/data.json" in zip_names


def test_build_package_include(fixture_project):
    project = fixture_project("demo-package")
    build_config = project.pyproject.settings.setdefault("build", {})
    build_config["includes"] = [
        "my_package/",
        "single_module.py",
        "data_out.json",
    ]
    build_config["excludes"] = ["my_package/*.json"]
    project.pyproject.write()
    Command.do_build(project)

    tar_names = get_tarball_names(project.root / "dist/my_package-0.1.0.tar.gz")
    assert "my_package-0.1.0/my_package/__init__.py" in tar_names
    assert "my_package-0.1.0/my_package/data.json" not in tar_names
    assert "my_package-0.1.0/single_module.py" in tar_names
    assert "my_package-0.1.0/data_out.json" in tar_names

    zip_names = get_wheel_names(project.root / "dist/my_package-0.1.0-py3-none-any.whl")
    assert "my_package/__init__.py" in zip_names
    assert "my_package/data.json" not in zip_names
    assert "single_module.py" in zip_names
    assert "data_out.json" in zip_names


def test_build_src_package_by_include(fixture_project):
    project = fixture_project("demo-src-package")
    project.pyproject.settings.setdefault("build", {})["includes"] = ["src/my_package"]
    project.pyproject.write()
    Command.do_build(project)

    tar_names = get_tarball_names(project.root / "dist/demo_package-0.1.0.tar.gz")
    assert "demo_package-0.1.0/src/my_package/__init__.py" in tar_names
    assert "demo_package-0.1.0/src/my_package/data.json" in tar_names

    zip_names = get_wheel_names(project.root / "dist/demo_package-0.1.0-py3-none-any.whl")
    assert "my_package/__init__.py" in zip_names
    assert "my_package/data.json" in zip_names


def test_build_with_config_settings(fixture_project):
    project = fixture_project("demo-src-package")
    project.core.state.config_settings = {"--plat-name": "win_amd64"}
    Command.do_build(project)

    assert (project.root / "dist/demo_package-0.1.0-py3-none-win_amd64.whl").exists()


def test_cli_build_with_config_settings(fixture_project, pdm):
    project = fixture_project("demo-src-package")
    result = pdm(["build", "-C--plat-name=win_amd64"], obj=project)
    assert result.exit_code == 0
    assert (project.root / "dist/demo_package-0.1.0-py3-none-win_amd64.whl").exists()


@pytest.mark.usefixtures("local_finder")
def test_build_with_no_isolation(pdm, project):
    result = pdm(["build", "--no-isolation"], obj=project)
    assert result.exit_code == 1
    pdm(["add", "pdm-backend", "--no-self"], obj=project, strict=True)
    result = pdm(["build", "--no-isolation"], obj=project)
    assert result.exit_code == 0


def test_build_ignoring_pip_environment(fixture_project, monkeypatch):
    project = fixture_project("demo-module")
    monkeypatch.setenv("PIP_REQUIRE_VIRTUALENV", "1")
    Command.do_build(project)


@pytest.mark.parametrize(
    ("verbose", "sdist", "wheel", "verbosity_arg"),
    [
        (-1, False, True, "-q"),
        (2, True, False, "-vv"),
    ],
)
def test_uv_build_filters_artifacts(tmp_path, mocker, verbose, sdist, wheel, verbosity_arg):
    dest = tmp_path / "dist"
    dest.mkdir()
    (dest / ".gitignore").write_text("*\n")
    sdist_file = dest / "demo-1.0.tar.gz"
    wheel_file = dest / "demo-1.0-py3-none-any.whl"
    sdist_file.touch()
    wheel_file.touch()
    ui = mocker.MagicMock()
    project = SimpleNamespace(
        is_global=False,
        is_distribution=True,
        root=tmp_path,
        environment=mocker.sentinel.environment,
        config={"use_uv": True},
        core=SimpleNamespace(
            state=SimpleNamespace(config_settings={"key": "value"}),
            ui=ui,
            uv_cmd=["uv"],
        ),
    )
    hooks = mocker.Mock()
    run = mocker.patch("subprocess.run")

    Command.do_build(
        project,
        sdist=sdist,
        wheel=wheel,
        dest=str(dest),
        clean=False,
        verbose=verbose,
        hooks=hooks,
    )

    run.assert_called_once_with(
        ["uv", "build", "--out-dir", str(dest), verbosity_arg],
        check=True,
    )
    assert sdist_file.exists() is sdist
    assert wheel_file.exists() is wheel
    assert not (dest / ".gitignore").exists()
    expected_artifact = str(sdist_file if sdist else wheel_file)
    hooks.try_emit.assert_any_call(
        "post_build",
        artifacts=[expected_artifact],
        config_settings={"key": "value"},
    )


@pytest.mark.parametrize(
    ("use_dir", "expected_var"),
    [(False, "SSL_CERT_FILE"), (True, "SSL_CERT_DIR")],
)
def test_build_propagates_ca_certs_to_subprocess(project, mocker, monkeypatch, tmp_path, use_dir, expected_var):
    from pdm.builders.base import EnvBuilder

    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    ca_path = str(tmp_path) if use_dir else str(tmp_path / "ca.pem")
    project.global_config["pypi.ca_certs"] = ca_path
    mock_log = mocker.patch("pdm.builders.base.log_subprocessor")

    builder = EnvBuilder(project.root, project.environment)
    builder.subprocess_runner(["python", "-c", "pass"])

    extra_environ = mock_log.call_args.kwargs["extra_environ"]
    assert extra_environ[expected_var] == ca_path
    other_var = "SSL_CERT_DIR" if expected_var == "SSL_CERT_FILE" else "SSL_CERT_FILE"
    assert other_var not in extra_environ

    monkeypatch.setenv(expected_var, str(tmp_path / "existing.pem"))
    mock_log.reset_mock()
    builder.subprocess_runner(["python", "-c", "pass"])
    assert expected_var not in mock_log.call_args.kwargs["extra_environ"]


def test_build_resolves_relative_ca_certs_path(project, mocker, monkeypatch, tmp_path):
    from pdm.builders.base import EnvBuilder

    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    cert_file = tmp_path / "certs" / "ca.pem"
    cert_file.parent.mkdir()
    cert_file.write_text("dummy", encoding="utf-8")
    project.global_config["pypi.ca_certs"] = os.path.join("certs", "ca.pem")
    mock_log = mocker.patch("pdm.builders.base.log_subprocessor")

    builder = EnvBuilder(project.root, project.environment)
    builder.subprocess_runner(["python", "-c", "pass"])

    extra_environ = mock_log.call_args.kwargs["extra_environ"]
    assert extra_environ["SSL_CERT_FILE"] == str(cert_file.resolve())
    assert "SSL_CERT_DIR" not in extra_environ


@pytest.mark.parametrize(
    ("use_dir", "preset_var"),
    [(False, "SSL_CERT_DIR"), (True, "SSL_CERT_FILE")],
)
def test_build_respects_other_existing_ssl_cert_var(project, mocker, monkeypatch, tmp_path, use_dir, preset_var):
    from pdm.builders.base import EnvBuilder

    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.setenv(preset_var, str(tmp_path / "preset"))
    project.global_config["pypi.ca_certs"] = str(tmp_path) if use_dir else str(tmp_path / "ca.pem")
    mock_log = mocker.patch("pdm.builders.base.log_subprocessor")

    builder = EnvBuilder(project.root, project.environment)
    builder.subprocess_runner(["python", "-c", "pass"])

    extra_environ = mock_log.call_args.kwargs["extra_environ"]
    assert "SSL_CERT_FILE" not in extra_environ or preset_var == "SSL_CERT_FILE"
    assert "SSL_CERT_DIR" not in extra_environ or preset_var == "SSL_CERT_DIR"
    target_var = "SSL_CERT_DIR" if use_dir else "SSL_CERT_FILE"
    assert target_var not in extra_environ
