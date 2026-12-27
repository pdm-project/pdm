import json
from unittest import mock

import pytest
from rich.box import ASCII


@mock.patch("pdm.termui.ROUNDED", ASCII)
@pytest.mark.usefixtures("working_set")
def test_outdated(project, pdm, index):
    pdm(["add", "requests"], obj=project, strict=True, cleanup=False)
    project.project_config["pypi.url"] = "https://my.pypi.org/simple"
    del project.pyproject.settings["source"]
    project.pyproject.write()
    index["/simple/requests/"] = b"""\
<!DOCTYPE html>
<html>
  <body>
    <h1>requests</h1>
    <a
      href="http://fixtures.test/artifacts/requests-2.20.0-py3-none-any.whl"
      data-requires-python=">=3.7"
    >
      requests-2.20.0-py3-none-any.whl
    </a>
  </body>
</html>

"""

    result = pdm(["outdated"], obj=project, strict=True, cleanup=False)
    assert "| requests | default | 2.19.1    | 2.19.1 | 2.20.0 |" in result.stdout

    result = pdm(["outdated", "re*"], obj=project, strict=True, cleanup=False)
    assert "| requests | default | 2.19.1    | 2.19.1 | 2.20.0 |" in result.stdout

    result = pdm(["outdated", "--json"], obj=project, strict=True, cleanup=False)
    json_output = json.loads(result.stdout)
    assert json_output == [
        {
            "package": "requests",
            "groups": ["default"],
            "installed_version": "2.19.1",
            "pinned_version": "2.19.1",
            "latest_version": "2.20.0",
        }
    ]


@pytest.mark.usefixtures("local_finder")
def test_outdated_in_given_venv(project, pdm):
    project.pyproject.metadata["requires-python"] = ">=3.7"
    project.pyproject.write()
    project.global_config["python.use_venv"] = True
    pdm(["venv", "create"], obj=project, strict=True)
    pdm(["venv", "create", "--name", "second"], obj=project, strict=True)
    project._saved_python = None
    pdm(["add", "first", "--no-self"], obj=project, strict=True)
    second_lockfile = str(project.root / "pdm.2.lock")
    pdm(
        ["add", "-G", "second", "--no-self", "-L", second_lockfile, "--venv", "second", "zipp==3.6.0"],
        obj=project,
        strict=True,
    )
    project.environment = None
    result1 = pdm(["outdated", "--json"], obj=project, strict=True)
    result2 = pdm(["outdated", "--json", "--venv", "second"], obj=project, strict=True)
    outdated_in_default = {p["package"]: p for p in json.loads(result1.stdout)}
    outdated_in_second = {p["package"]: p for p in json.loads(result2.stdout)}
    # zipp is only installed in the second venv
    assert outdated_in_default.get("zipp", {}).get("installed_version", "") == "", result1.stdout
    assert outdated_in_second["zipp"]["installed_version"] == "3.6.0", result2.stdout
    assert outdated_in_second["zipp"]["latest_version"] == "3.7.0", result2.stdout


@mock.patch("pdm.termui.ROUNDED", ASCII)
@pytest.mark.usefixtures("working_set")
def test_outdated_skips_package_newer_than_index(project, pdm, index):
    pdm(["add", "requests"], obj=project, strict=True, cleanup=False)
    project.project_config["pypi.url"] = "https://my.pypi.org/simple"
    del project.pyproject.settings["source"]
    project.pyproject.write()
    index["/simple/requests/"] = b"""\
<!DOCTYPE html>
<html>
  <body>
    <h1>requests</h1>
    <a href="http://fixtures.test/artifacts/requests-2.19.0-py3-none-any.whl">
      requests-2.19.0-py3-none-any.whl
    </a>
  </body>
</html>
"""

    result = pdm(["outdated", "--json"], obj=project, strict=True, cleanup=False)
    assert json.loads(result.stdout) == []


@pytest.mark.usefixtures("working_set")
def test_outdated_fails_when_index_is_unreachable(project, pdm, mocker):
    pdm(["add", "requests"], obj=project, strict=True, cleanup=False)
    mocker.patch("unearth.PackageFinder.find_best_match", side_effect=OSError("Connection refused"))

    result = pdm(["outdated"], obj=project, cleanup=False)

    assert result.exit_code == 1
    assert "Connection refused" in result.stderr


@pytest.mark.parametrize(
    "installed, latest, expected",
    [
        ("2.19.1", "2.20.0", True),
        ("2.19.1", "2.19.0", False),
        ("2.19.1", "2.19.1", False),
        ("", "2.20.0", True),
        ("2.19.1", "", False),
        ("not-a-version", "2.20.0", True),
        ("not-a-version", "not-a-version", False),
    ],
)
def test_outdated_compares_versions(installed, latest, expected):
    from pdm.cli.commands.outdated import Command, ListPackage

    package = ListPackage("requests", ["default"], installed, installed, latest)
    assert Command._is_outdated(package) is expected


@mock.patch("pdm.termui.ROUNDED", ASCII)
@pytest.mark.usefixtures("working_set")
def test_outdated_groups_are_deduplicated_and_sorted(project, pdm, index, mocker):
    from pdm.models.requirements import parse_requirement

    pdm(["add", "requests"], obj=project, strict=True, cleanup=False)
    project.project_config["pypi.url"] = "https://my.pypi.org/simple"
    del project.pyproject.settings["source"]
    project.pyproject.write()
    index["/simple/requests/"] = b"""\
<!DOCTYPE html>
<html>
  <body>
    <h1>requests</h1>
    <a
      href="http://fixtures.test/artifacts/requests-2.20.0-py3-none-any.whl"
      data-requires-python=">=3.7"
    >
      requests-2.20.0-py3-none-any.whl
    </a>
  </body>
</html>
"""
    req_win = parse_requirement("requests>=2.18; sys_platform == 'win32'")
    req_other = parse_requirement("requests>=2.18; sys_platform != 'win32'")
    req_plain = parse_requirement("requests")
    mocker.patch.object(
        type(project),
        "all_dependencies",
        new_callable=mock.PropertyMock,
        return_value={
            "test": [req_plain],
            "docs": [req_plain],
            "default": [req_win, req_other],
            "dev": [req_plain],
        },
    )

    result = pdm(["outdated", "--json"], obj=project, strict=True, cleanup=False)
    json_output = json.loads(result.stdout)
    assert json_output == [
        {
            "package": "requests",
            "groups": ["default", "dev", "docs", "test"],
            "installed_version": "2.19.1",
            "pinned_version": "2.19.1",
            "latest_version": "2.20.0",
        }
    ]

    table = pdm(["outdated"], obj=project, strict=True, cleanup=False)
    assert "| requests | default, dev, docs, test | 2.19.1    | 2.19.1 | 2.20.0 |" in table.stdout
