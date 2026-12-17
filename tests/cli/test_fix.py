def test_fix_non_existing_problem(project, pdm):
    result = pdm(["fix", "non-existing"], obj=project)
    assert result.exit_code == 1


def test_show_fix_command(project, pdm):
    (project.root / ".pdm-plugins").mkdir()
    result = pdm(["info"], obj=project)
    assert "Run pdm fix to fix all" in result.stderr

    result = pdm(["fix", "-h"], obj=project)
    assert "Run pdm fix to fix all" not in result.stderr


def test_show_fix_command_global_project(core, pdm, project_no_init):
    project = core.create_project(None, True, project_no_init.global_config.config_file)
    (project.root / ".pdm-plugins").mkdir()
    result = pdm(["info"], obj=project)
    assert "Run pdm fix -g to fix all" in result.stderr

    result = pdm(["fix", "-h"], obj=project)
    assert "Run pdm fix -g to fix all" not in result.stderr


def test_fix_project_plugins(project, pdm):
    old_plugin_dir = project.root / ".pdm-plugins"
    old_plugin_dir.mkdir()
    old_plugin_dir.joinpath("plugin.py").write_text("value = 1\n")

    pdm(["fix"], obj=project, strict=True)

    assert not old_plugin_dir.exists()
    assert project.project_plugins_dir.joinpath("plugin.py").read_text() == "value = 1\n"


def test_fix_project_plugins_replaces_existing_cache_dir(project, pdm):
    old_plugin_dir = project.root / ".pdm-plugins"
    old_plugin_dir.mkdir()
    old_plugin_dir.joinpath("plugin.py").write_text("value = 1\n")
    project.project_plugins_dir.mkdir(parents=True)
    project.project_plugins_dir.joinpath("stale.py").write_text("value = 0\n")

    pdm(["fix", "project-plugins"], obj=project, strict=True)

    assert not old_plugin_dir.exists()
    assert not project.project_plugins_dir.joinpath("stale.py").exists()
    assert project.project_plugins_dir.joinpath("plugin.py").read_text() == "value = 1\n"
