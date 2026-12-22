import pytest

from pdm.cli.commands.fix import Command


@pytest.fixture
def example_fixer(mocker):
    fixer = mocker.Mock(identifier="example", breaking=False)
    fixer.check.return_value = True
    fixer.get_message.return_value = "Example problem"
    mocker.patch.object(Command, "get_fixers", return_value=[fixer])


def test_fix_non_existing_problem(project, pdm):
    result = pdm(["fix", "non-existing"], obj=project)
    assert result.exit_code == 1


def test_show_fix_command(example_fixer, project, pdm):
    result = pdm(["info"], obj=project)
    assert "Run pdm fix to fix all" in result.stderr

    result = pdm(["fix", "-h"], obj=project)
    assert "Run pdm fix to fix all" not in result.stderr


def test_show_fix_command_global_project(example_fixer, core, pdm, project_no_init):
    project = core.create_project(None, True, project_no_init.global_config.config_file)
    result = pdm(["info"], obj=project)
    assert "Run pdm fix -g to fix all" in result.stderr

    result = pdm(["fix", "-h"], obj=project)
    assert "Run pdm fix -g to fix all" not in result.stderr


@pytest.mark.parametrize("existing_cache", [False, True])
def test_ignore_local_project_plugins(project, pdm, existing_cache):
    local = project.root / ".pdm-plugins"
    local.mkdir()
    (local / "plugin.py").write_text("value = 1\n")
    cache = project.project_plugins_dir
    if existing_cache:
        cache.mkdir(parents=True)
        (cache / "plugin.py").write_text("value = 0\n")

    result = pdm(["info"], obj=project, strict=True)
    assert "Run pdm fix" not in result.stderr
    result = pdm(["fix", "--dry-run"], obj=project, strict=True)
    assert "project-plugins" not in result.stderr
    result = pdm(["fix"], obj=project, strict=True)
    assert "nothing to fix" in result.stdout
    result = pdm(["fix", "project-plugins"], obj=project)
    assert result.exit_code == 1

    assert (local / "plugin.py").read_text() == "value = 1\n"
    if existing_cache:
        assert (cache / "plugin.py").read_text() == "value = 0\n"
    else:
        assert not cache.exists()
