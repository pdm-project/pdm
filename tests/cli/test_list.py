import json
import os
import pathlib
from unittest import mock

import pytest
from rich.box import ASCII

from pdm.cli.commands.list import Command, Listable
from pdm.models.specifiers import PySpecSet
from pdm.pytest import Distribution
from tests import FIXTURES


def test_list_command(project, pdm, mocker):
    # Calls the correct handler within the Command
    m = mocker.patch.object(Command, "handle_list")
    pdm(["list"], obj=project)
    m.assert_called_once()


@pytest.mark.usefixtures("working_set")
def test_list_graph_command(project, pdm, mocker):
    # Calls the correct handler within the list command
    m = mocker.patch.object(Command, "handle_graph")
    pdm(["list", "--tree"], obj=project)
    m.assert_called_once()


@mock.patch("rich.console.ConsoleOptions.ascii_only", lambda: True)
@pytest.mark.usefixtures("working_set")
def test_list_dependency_graph(project, pdm):
    # Shows a line that contains a sub requirement (any order).
    pdm(["add", "requests"], obj=project, strict=True)
    result = pdm(["list", "--tree"], obj=project)
    expected = "-- urllib3 1.22 [ required: <1.24,>=1.21.1 ]" in result.outputs
    assert expected, result.outputs


@mock.patch("rich.console.ConsoleOptions.ascii_only", lambda: True)
@pytest.mark.usefixtures("working_set")
def test_list_dependency_graph_include_exclude(project, pdm):
    # Just include dev packages in the graph
    project.environment.python_requires = PySpecSet(">=3.6")
    dep_path = FIXTURES.joinpath("projects/demo").as_posix()
    pdm(["add", "-de", f"{dep_path}[security]"], obj=project, strict=True)

    # Output full graph
    result = pdm(["list", "--tree"], obj=project)
    expects = (
        "demo 0.0.1 [ Not required ]\n",
        "+-- chardet 3.0.4 [ required: Any ]\n" if os.name == "nt" else "",
        "`-- idna 2.7 [ required: Any ]\n",
        "requests 2.19.1 [ Not required ]\n",
        "+-- certifi 2018.11.17 [ required: >=2017.4.17 ]\n",
        "+-- chardet 3.0.4 [ required: <3.1.0,>=3.0.2 ]\n",
        "+-- idna 2.7 [ required: <2.8,>=2.5 ]\n",
        "`-- urllib3 1.22 [ required: <1.24,>=1.21.1 ]\n",
    )
    expects = "".join(expects)
    assert expects == result.outputs

    # Now exclude the dev dep.
    result = pdm(["list", "--tree", "--exclude", "dev"], obj=project)
    expects = ""
    assert expects == result.outputs

    # Only include the dev dep
    result = pdm(["list", "--tree", "--include", "dev", "--exclude", "*"], obj=project)
    expects = "demo[security] 0.0.1 [ required: Any ]\n"
    expects = "".join(expects)
    assert expects == result.outputs


@pytest.mark.usefixtures("working_set")
def test_list_dependency_graph_with_circular_forward(project, pdm, repository):
    # shows a circular dependency
    repository.add_candidate("foo", "0.1.0")
    repository.add_candidate("foo-bar", "0.1.0")
    repository.add_dependencies("foo", "0.1.0", ["foo-bar"])
    repository.add_dependencies("foo-bar", "0.1.0", ["foo"])
    pdm(["add", "foo"], obj=project, strict=True)
    result = pdm(["list", "--tree"], obj=project)
    circular_found = "foo [circular]" in result.outputs
    assert circular_found


@mock.patch("rich.console.ConsoleOptions.ascii_only", lambda: True)
@pytest.mark.usefixtures("working_set")
def test_list_dependency_graph_with_circular_reverse(project, pdm, repository):
    repository.add_candidate("foo", "0.1.0")
    repository.add_candidate("foo-bar", "0.1.0")
    repository.add_candidate("baz", "0.1.0")
    repository.add_dependencies("foo", "0.1.0", ["foo-bar"])
    repository.add_dependencies("foo-bar", "0.1.0", ["foo", "baz"])
    repository.add_dependencies("baz", "0.1.0", [])
    pdm(["add", "foo"], obj=project, strict=True)

    # --reverse flag shows packages reversed and with [circular]
    result = pdm(["list", "--tree", "--reverse"], obj=project)
    expected = (
        "baz 0.1.0 \n"
        "`-- foo-bar 0.1.0 [ requires: Any ]\n"
        "    `-- foo 0.1.0 [ requires: Any ]\n"
        "        +-- foo-bar [circular] [ requires: Any ]\n"
        "        `-- test-project 0.0.0 [ requires: >=0.1.0 ]\n"
    )
    assert expected in result.outputs

    # -r flag shows packages reversed and with [circular]
    result = pdm(["list", "--tree", "-r"], obj=project)
    assert expected in result.outputs


@pytest.mark.usefixtures("working_set")
@pytest.mark.parametrize("args", [(), ("--reverse",), ("--json",), ("--reverse", "--json")])
def test_list_dependency_graph_with_circular_and_unmatched_pattern(project, pdm, repository, args):
    repository.add_candidate("foo", "0.1.0")
    repository.add_candidate("foo-bar", "0.1.0")
    repository.add_candidate("baz", "0.1.0")
    repository.add_dependencies("foo", "0.1.0", ["foo-bar"])
    repository.add_dependencies("foo-bar", "0.1.0", ["foo", "baz"])
    repository.add_dependencies("baz", "0.1.0", [])
    pdm(["add", "foo"], obj=project, strict=True)

    result = pdm(["list", "--tree", *args, "unknown"], obj=project, strict=True)
    assert "foo" not in result.stdout


@mock.patch("rich.console.ConsoleOptions.ascii_only", lambda: True)
@pytest.mark.usefixtures("working_set")
def test_list_dependency_graph_with_circular_top_level(project, pdm, repository):
    # foo and bar only depend on each other, so there is no package without a parent
    project.pyproject.settings["distribution"] = False
    repository.add_candidate("foo", "0.1.0")
    repository.add_candidate("bar", "0.1.0")
    repository.add_candidate("baz", "0.1.0")
    repository.add_dependencies("foo", "0.1.0", ["bar"])
    repository.add_dependencies("bar", "0.1.0", ["foo"])
    pdm(["add", "foo", "baz"], obj=project, strict=True)

    result = pdm(["list", "--tree"], obj=project, strict=True)
    assert result.stdout == (
        "baz 0.1.0 [ required: >=0.1.0 ]\n"
        "foo 0.1.0 [ required: >=0.1.0&&Any ]\n"
        "`-- bar 0.1.0 [ required: Any ]\n"
        "    `-- foo [circular] [ required: Any ]\n"
    )
    result = pdm(["list", "--tree", "--json"], obj=project, strict=True)
    assert [package["package"] for package in json.loads(result.stdout)] == ["baz", "foo"]

    result = pdm(["list", "--tree", "--reverse"], obj=project, strict=True)
    assert result.stdout == (
        "bar 0.1.0 \n`-- foo 0.1.0 [ requires: Any ]\n    `-- bar [circular] [ requires: Any ]\nbaz 0.1.0 \n"
    )
    result = pdm(["list", "--tree", "--reverse", "--json"], obj=project, strict=True)
    assert [package["package"] for package in json.loads(result.stdout)] == ["bar", "baz"]

    result = pdm(["list", "--tree", "unknown"], obj=project, strict=True)
    assert result.stdout == ""


@mock.patch("rich.console.ConsoleOptions.ascii_only", lambda: True)
@pytest.mark.usefixtures("working_set")
@pytest.mark.parametrize(
    "marker, expected",
    [
        (
            "python_version < '3.0'",
            (
                "foo 0.1.0 [ required: >=0.1.0&&Any ]\n"
                "`-- bar 0.1.0 [ required: Any ]\n"
                "    `-- foo [circular] [ required: Any ]\n"
            ),
        ),
        (
            "python_version >= '3.0'",
            (
                "bar 0.1.0 [ required: >=0.1.0&&Any ]\n"
                "`-- foo 0.1.0 [ required: Any ]\n"
                "    `-- bar [circular] [ required: Any ]\n"
            ),
        ),
    ],
)
def test_list_dependency_graph_with_circular_top_level_and_marker(project, pdm, repository, marker, expected):
    # a requirement for another environment is not a direct dependency in this one
    project.pyproject.settings["distribution"] = False
    repository.add_candidate("foo", "0.1.0")
    repository.add_candidate("bar", "0.1.0")
    repository.add_dependencies("foo", "0.1.0", ["bar"])
    repository.add_dependencies("bar", "0.1.0", ["foo"])
    pdm(["add", "foo"], obj=project, strict=True)
    project.pyproject.metadata["dependencies"] = ["foo>=0.1.0", f"bar>=0.1.0; {marker}"]

    result = pdm(["list", "--tree"], obj=project, strict=True)
    assert result.stdout == expected


def test_list_reverse_without_graph_flag(project, pdm):
    # results in PDMUsageError since --reverse needs --tree
    result = pdm(["list", "--reverse"], obj=project)
    assert "[PdmUsageError]" in result.stderr
    assert "--reverse cannot be used without --tree" in result.stderr

    result = pdm(["list", "-r"], obj=project)
    assert "[PdmUsageError]" in result.stderr
    assert "--reverse cannot be used without --tree" in result.stderr


@mock.patch("rich.console.ConsoleOptions.ascii_only", lambda: True)
@pytest.mark.usefixtures("working_set")
def test_list_reverse_dependency_graph(project, pdm):
    # requests visible on leaf node
    pdm(["add", "requests"], obj=project, strict=True)
    result = pdm(["list", "--tree", "--reverse"], obj=project)
    assert "`-- requests 2.19.1 [ requires: <1.24,>=1.21.1 ]" in result.outputs


@pytest.mark.usefixtures("working_set")
def test_list_json(project, pdm):
    # check json output matches graph output
    pdm(["add", "requests", "--no-self"], obj=project, strict=True)
    result = pdm(["list", "--tree", "--json"], obj=project)

    expected = [
        {
            "package": "requests",
            "version": "2.19.1",
            "required": ">=2.19.1",
            "dependencies": [
                {
                    "package": "certifi",
                    "version": "2018.11.17",
                    "required": ">=2017.4.17",
                    "dependencies": [],
                },
                {
                    "package": "chardet",
                    "version": "3.0.4",
                    "required": "<3.1.0,>=3.0.2",
                    "dependencies": [],
                },
                {
                    "package": "idna",
                    "version": "2.7",
                    "required": "<2.8,>=2.5",
                    "dependencies": [],
                },
                {
                    "package": "urllib3",
                    "version": "1.22",
                    "required": "<1.24,>=1.21.1",
                    "dependencies": [],
                },
            ],
        }
    ]
    assert expected == json.loads(result.outputs)


@pytest.mark.usefixtures("working_set")
def test_list_json_with_pattern(project, pdm):
    pdm(["add", "requests", "--no-self"], obj=project, strict=True)
    result = pdm(["list", "--tree", "--json", "chardet"], obj=project)

    expected = [
        {
            "package": "chardet",
            "version": "3.0.4",
            "required": "<3.1.0,>=3.0.2",
            "dependencies": [],
        },
    ]
    assert expected == json.loads(result.outputs)


@pytest.mark.usefixtures("working_set")
def test_list_json_reverse(project, pdm):
    # check json output matches reversed graph
    pdm(["add", "requests", "--no-self"], obj=project, strict=True)
    result = pdm(["list", "--tree", "--reverse", "--json"], obj=project)
    expected = [
        {
            "package": "certifi",
            "version": "2018.11.17",
            "requires": None,
            "dependents": [
                {
                    "package": "requests",
                    "version": "2.19.1",
                    "requires": ">=2017.4.17",
                    "dependents": [],
                }
            ],
        },
        {
            "package": "chardet",
            "version": "3.0.4",
            "requires": None,
            "dependents": [
                {
                    "package": "requests",
                    "version": "2.19.1",
                    "requires": "<3.1.0,>=3.0.2",
                    "dependents": [],
                }
            ],
        },
        {
            "package": "idna",
            "version": "2.7",
            "requires": None,
            "dependents": [
                {
                    "package": "requests",
                    "version": "2.19.1",
                    "requires": "<2.8,>=2.5",
                    "dependents": [],
                }
            ],
        },
        {
            "package": "urllib3",
            "version": "1.22",
            "requires": None,
            "dependents": [
                {
                    "package": "requests",
                    "version": "2.19.1",
                    "requires": "<1.24,>=1.21.1",
                    "dependents": [],
                }
            ],
        },
    ]

    assert expected == json.loads(result.outputs)


@pytest.mark.usefixtures("working_set")
def test_list_reverse_json_with_pattern(project, pdm):
    # check json output matches reversed graph
    pdm(["add", "requests", "--no-self"], obj=project, strict=True)
    result = pdm(["list", "--tree", "--reverse", "--json", "certifi"], obj=project)
    expected = [
        {
            "package": "certifi",
            "version": "2018.11.17",
            "requires": None,
            "dependents": [
                {
                    "package": "requests",
                    "version": "2.19.1",
                    "requires": ">=2017.4.17",
                    "dependents": [],
                }
            ],
        },
    ]

    assert expected == json.loads(result.outputs)


@pytest.mark.usefixtures("working_set")
def test_list_json_with_circular_forward(project, pdm, repository):
    # circulars are handled in json exports
    repository.add_candidate("foo", "0.1.0")
    repository.add_candidate("foo-bar", "0.1.0")
    repository.add_candidate("baz", "0.1.0")
    repository.add_dependencies("baz", "0.1.0", ["foo"])
    repository.add_dependencies("foo", "0.1.0", ["foo-bar"])
    repository.add_dependencies("foo-bar", "0.1.0", ["foo"])
    pdm(["add", "baz", "--no-self"], obj=project, strict=True)
    result = pdm(["list", "--tree", "--json"], obj=project)
    expected = [
        {
            "package": "baz",
            "version": "0.1.0",
            "required": ">=0.1.0",
            "dependencies": [
                {
                    "package": "foo",
                    "version": "0.1.0",
                    "required": "Any",
                    "dependencies": [
                        {
                            "package": "foo-bar",
                            "version": "0.1.0",
                            "required": "Any",
                            "dependencies": [
                                {
                                    "package": "foo",
                                    "version": "0.1.0",
                                    "required": "Any",
                                    "dependencies": [],
                                }
                            ],
                        }
                    ],
                }
            ],
        },
    ]
    assert expected == json.loads(result.outputs)


@pytest.mark.usefixtures("working_set")
def test_list_json_with_circular_reverse(project, pdm, repository):
    # circulars are handled in reversed json exports
    repository.add_candidate("foo", "0.1.0")
    repository.add_candidate("foo-bar", "0.1.0")
    repository.add_candidate("baz", "0.1.0")
    repository.add_dependencies("foo", "0.1.0", ["foo-bar"])
    repository.add_dependencies("foo-bar", "0.1.0", ["foo", "baz"])
    repository.add_dependencies("baz", "0.1.0", [])
    pdm(["add", "foo", "--no-self"], obj=project, strict=True)
    result = pdm(["list", "--tree", "--reverse", "--json"], obj=project)
    expected = [
        {
            "package": "baz",
            "version": "0.1.0",
            "requires": None,
            "dependents": [
                {
                    "package": "foo-bar",
                    "version": "0.1.0",
                    "requires": "Any",
                    "dependents": [
                        {
                            "package": "foo",
                            "version": "0.1.0",
                            "requires": "Any",
                            "dependents": [
                                {
                                    "package": "foo-bar",
                                    "version": "0.1.0",
                                    "requires": "Any",
                                    "dependents": [],
                                }
                            ],
                        }
                    ],
                }
            ],
        },
    ]
    assert expected == json.loads(result.outputs)


def test_list_field_unknown(project, pdm):
    # unknown list fields flagged to user
    result = pdm(["list", "--fields", "notvalid"], obj=project)
    assert "[PdmUsageError]" in result.stderr
    assert "--fields must specify one or more of:" in result.stderr


def test_list_sort_unknown(project, pdm):
    # unknown sort fields flagged to user
    result = pdm(["list", "--sort", "notvalid"], obj=project)
    assert "[PdmUsageError]" in result.stderr
    assert "--sort key must be one of:" in result.stderr


def test_list_freeze_banned_options(project, pdm):
    # other flags cannot be used with --freeze
    result = pdm(["list", "--freeze", "--tree"], obj=project)
    expected = "--tree cannot be used with --freeze"
    assert expected in result.outputs

    result = pdm(["list", "--freeze", "--reverse"], obj=project)
    expected = "--reverse cannot be used without --tree"
    assert expected in result.outputs

    result = pdm(["list", "--freeze", "-r"], obj=project)
    expected = "--reverse cannot be used without --tree"
    assert expected in result.outputs

    result = pdm(["list", "--freeze", "--fields", "name"], obj=project)
    expected = "--fields cannot be used with --freeze"
    assert expected in result.outputs

    result = pdm(["list", "--freeze", "--resolve"], obj=project)
    expected = "--resolve cannot be used with --freeze"
    assert expected in result.outputs

    result = pdm(["list", "--freeze", "--sort", "version"], obj=project)
    expected = "--sort cannot be used with --freeze"
    assert expected in result.outputs

    result = pdm(["list", "--freeze", "--csv"], obj=project)
    expected = "--csv cannot be used with --freeze"
    assert expected in result.outputs

    result = pdm(["list", "--freeze", "--json"], obj=project)
    expected = "--json cannot be used with --freeze"
    assert expected in result.outputs

    result = pdm(["list", "--freeze", "--markdown"], obj=project)
    expected = "--markdown cannot be used with --freeze"
    assert expected in result.outputs

    result = pdm(["list", "--freeze", "--include", "dev"], obj=project)
    expected = "--include/--exclude cannot be used with --freeze"
    assert expected in result.outputs

    result = pdm(["list", "--freeze", "--exclude", "dev"], obj=project)
    expected = "--include/--exclude cannot be used with --freeze"
    assert expected in result.outputs


def test_list_multiple_export_formats(project, pdm):
    # export formats cannot be used with each other
    result = pdm(["list", "--csv", "--markdown"], obj=project)
    expected = "--markdown: not allowed with argument --csv"
    assert expected in result.outputs

    result = pdm(["list", "--csv", "--json"], obj=project)
    expected = "--json: not allowed with argument --csv"
    assert expected in result.outputs

    result = pdm(["list", "--markdown", "--csv"], obj=project)
    expected = "--csv: not allowed with argument --markdown"
    assert expected in result.outputs

    result = pdm(["list", "--markdown", "--json"], obj=project)
    expected = "--json: not allowed with argument --markdown"
    assert expected in result.outputs

    result = pdm(["list", "--json", "--markdown"], obj=project)
    expected = "--markdown: not allowed with argument --json"
    assert expected in result.outputs

    result = pdm(["list", "--json", "--csv"], obj=project)
    expected = "--csv: not allowed with argument --json"
    assert expected in result.outputs


@mock.patch("pdm.termui.ROUNDED", ASCII)
@pytest.mark.usefixtures("working_set")
def test_list_bare(project, pdm):
    pdm(["add", "requests"], obj=project, strict=True)
    result = pdm(["list"], obj=project)
    # Ordering can be different on different platforms
    # and python versions.
    assert "| name         | version    | location |\n" in result.output
    assert "| certifi      | 2018.11.17 |          |\n" in result.output
    assert "| chardet      | 3.0.4      |          |\n" in result.output
    assert "| idna         | 2.7        |          |\n" in result.output
    assert "| requests     | 2.19.1     |          |\n" in result.output
    assert "| urllib3      | 1.22       |          |\n" in result.output
    assert "| test-project | 0.0.0      |          |\n" in result.output


@mock.patch("pdm.termui.ROUNDED", ASCII)
@pytest.mark.usefixtures("working_set")
def test_list_bare_sorted_name(project, pdm):
    pdm(["add", "requests"], obj=project, strict=True)
    result = pdm(["list", "--sort", "name"], obj=project)
    expected = (
        "+--------------------------------------+\n"
        "| name         | version    | location |\n"
        "|--------------+------------+----------|\n"
        "| certifi      | 2018.11.17 |          |\n"
        "| chardet      | 3.0.4      |          |\n"
        "| idna         | 2.7        |          |\n"
        "| requests     | 2.19.1     |          |\n"
        "| test-project | 0.0.0      |          |\n"
        "| urllib3      | 1.22       |          |\n"
        "+--------------------------------------+\n"
    )
    assert expected == result.output


@mock.patch("pdm.termui.ROUNDED", ASCII)
@pytest.mark.usefixtures("working_set")
def test_list_with_pattern(project, pdm):
    pdm(["add", "requests"], obj=project, strict=True)
    result = pdm(["list", "--sort", "name", "c*"], obj=project)
    expected = (
        "+---------------------------------+\n"
        "| name    | version    | location |\n"
        "|---------+------------+----------|\n"
        "| certifi | 2018.11.17 |          |\n"
        "| chardet | 3.0.4      |          |\n"
        "+---------------------------------+\n"
    )
    assert expected == result.output


@pytest.fixture()
def fake_working_set(working_set):
    """Create fake packages with license data
    for testing.
    """

    class _MockPackagePath(pathlib.PurePosixPath):
        def read_text(self, *args, **kwargs):
            return self.license_text

    # Foo package (adapted to contain newlines in License field)
    # e.g. via license = { file="LICENSE" }
    foo = Distribution(
        "foo",
        "0.1.0",
        metadata={
            "License": "A License\n\nextra\ntext",
            "Classifier": "License :: A License",
        },
    )
    foo_l = _MockPackagePath("foo-0.1.0.dist-info", "LICENSE")
    foo_l.license_text = "license text for foo here"
    foo.files = [foo_l]

    # Bar package.
    bar = Distribution("bar", "3.0.1", metadata={"License": "B License"})
    bar_l = _MockPackagePath("bar-3.0.1.dist-info", "LICENSE")
    bar_l.license_text = "license text for bar here"
    bar.files = [bar_l]

    # Baz package.
    baz = Distribution("baz", "2.7", metadata={"License": "C License"})
    baz_l = _MockPackagePath("bar-2.7.dist-info", "LICENSE")
    baz_l.license_text = "license text for baz here"
    baz.files = [baz_l]

    # missing package- License is set to UNKNOWN, text saved in COPYING
    unknown = Distribution(
        "unknown",
        "1.0",
        metadata={
            "License": "UNKNOWN",
            "Classifier": "License :: OSI Approved :: Apache Software License",
        },
    )
    unknown_l = _MockPackagePath("unknown-1.0.dist-info", "COPYING")
    unknown_l.license_text = "license text for UNKNOWN here"
    unknown.files = [unknown_l]

    # missing package- License is set to UNKNOWN, text saved in LICENCE
    # using UK spelling
    classifier = Distribution("classifier", "1.0", metadata={"Classifier": "License :: PDM TEST D"})
    classifier_l = _MockPackagePath("classifier-1.0.dist-info", "LICENCE")
    classifier_l.license_text = "license text for CLASSIFIER here"
    classifier_l.read_text = lambda *a, **kw: 1 / 0  # make it throw an error
    classifier.files = [classifier_l]

    # Place our fake packages in the working set.
    for candidate in [foo, bar, baz, unknown, classifier]:
        working_set.add_distribution(candidate)
    return working_set


@pytest.fixture()
def fake_metadata(mocker, repository):
    def prepare_metadata(self):
        can = self.candidate
        version, dependencies = repository.get_raw_dependencies(can)
        dist = Distribution(can.name, version, can.req.editable)
        dist.dependencies = dependencies
        return dist

    return mocker.patch(
        "pdm.models.candidates.PreparedCandidate.prepare_metadata",
        prepare_metadata,
    )


@mock.patch("pdm.termui.ROUNDED", ASCII)
@pytest.mark.usefixtures("working_set")
def test_list_freeze(project, pdm):
    pdm(["add", "requests"], obj=project, strict=True)
    result = pdm(["list", "--freeze"], obj=project)
    expected = "certifi==2018.11.17\nchardet==3.0.4\nidna==2.7\nrequests==2.19.1\ntest-project==0.0.0\nurllib3==1.22\n"
    assert expected == result.output


@mock.patch("pdm.termui.ROUNDED", ASCII)
@pytest.mark.usefixtures("working_set")
def test_list_bare_sorted_version(project, pdm):
    pdm(["add", "requests"], obj=project, strict=True)
    result = pdm(["list", "--sort", "version"], obj=project)
    expected = (
        "+--------------------------------------+\n"
        "| name         | version    | location |\n"
        "|--------------+------------+----------|\n"
        "| test-project | 0.0.0      |          |\n"
        "| urllib3      | 1.22       |          |\n"
        "| requests     | 2.19.1     |          |\n"
        "| idna         | 2.7        |          |\n"
        "| certifi      | 2018.11.17 |          |\n"
        "| chardet      | 3.0.4      |          |\n"
        "+--------------------------------------+\n"
    )
    assert expected == result.output


@pytest.mark.parametrize("homepage", [None, "UNKNOWN"])
def test_list_sort_missing_homepage(project, pdm, working_set, homepage):
    for name, value in [
        ("known-z", "https://z.example"),
        ("unknown-b", homepage),
        ("known-a", "https://A.example"),
        ("unknown-a", homepage),
    ]:
        working_set.add_distribution(Distribution(name, "1.0", metadata={"Home-Page": value}))

    result = pdm(["list", "--sort", "homepage,name", "--fields", "name,homepage", "--json"], obj=project, strict=True)

    assert json.loads(result.output) == [
        {"name": "unknown-a", "homepage": None},
        {"name": "unknown-b", "homepage": None},
        {"name": "known-a", "homepage": "https://A.example"},
        {"name": "known-z", "homepage": "https://z.example"},
    ]


@pytest.mark.parametrize(
    "metadata,expected_homepage",
    [
        (
            {"Project-URL": ["Homepage, https://example.com", "Source, https://example.com/src"]},
            "https://example.com",
        ),
        (
            {"Project-URL": ["Home Page, https://example.com"]},
            "https://example.com",
        ),
        (
            {"Project-URL": ["home-page, https://example.com"]},
            "https://example.com",
        ),
        (
            {"Home-Page": "https://old.example.com", "Project-URL": ["Homepage, https://new.example.com"]},
            "https://old.example.com",
        ),
        (
            {"Home-Page": "UNKNOWN", "Project-URL": ["Homepage, https://fallback.example.com"]},
            "https://fallback.example.com",
        ),
        (
            {"Project-URL": ["Homepage, https://example.com/a,b"]},
            "https://example.com/a,b",
        ),
        (
            {"Project-URL": ["Docs, https://example.com/docs"]},
            None,
        ),
    ],
)
def test_list_homepage_from_project_url(project, pdm, working_set, metadata, expected_homepage):
    working_set.add_distribution(Distribution("foo", "1.0", metadata=metadata))

    result = pdm(["list", "--fields", "name,homepage", "--json"], obj=project, strict=True)
    assert json.loads(result.output) == [{"name": "foo", "homepage": expected_homepage}]


@mock.patch("pdm.termui.ROUNDED", ASCII)
@pytest.mark.usefixtures("fake_metadata")
def test_list_bare_sorted_version_resolve(project, pdm, working_set):
    project.environment.python_requires = PySpecSet(">=3.6")
    pdm(["add", "requests", "--no-sync"], obj=project, strict=True)

    result = pdm(["list", "--sort", "version", "--resolve"], obj=project, strict=True)
    assert "requests" not in working_set
    expected = (
        "+----------------------------------+\n"
        "| name     | version    | location |\n"
        "|----------+------------+----------|\n"
        "| urllib3  | 1.22       |          |\n"
        "| requests | 2.19.1     |          |\n"
        "| idna     | 2.7        |          |\n"
        "| certifi  | 2018.11.17 |          |\n"
        "| chardet  | 3.0.4      |          |\n"
        "+----------------------------------+\n"
    )
    assert expected == result.outputs, result.outputs


@mock.patch("pdm.termui.ROUNDED", ASCII)
@pytest.mark.usefixtures("fake_working_set")
def test_list_bare_fields_licences(project, pdm):
    result = pdm(["list", "--fields", "name,version,groups,licenses"], obj=project)
    expected = (
        "+---------------------------------------------------------+\n"
        "| name       | version | groups | licenses                |\n"
        "|------------+---------+--------+-------------------------|\n"
        "| bar        | 3.0.1   | :sub   | B License               |\n"
        "| baz        | 2.7     | :sub   | C License               |\n"
        "| classifier | 1.0     | :sub   | PDM TEST D              |\n"
        "| foo        | 0.1.0   | :sub   | A License               |\n"
        "| unknown    | 1.0     | :sub   | Apache Software License |\n"
        "+---------------------------------------------------------+\n"
    )
    assert expected == result.output


@pytest.mark.usefixtures("fake_working_set")
def test_list_csv_fields_licences(project, pdm):
    result = pdm(["list", "--csv", "--fields", "name,version,licenses"], obj=project)
    expected = (
        "name,version,licenses\n"
        "bar,3.0.1,B License\n"
        "baz,2.7,C License\n"
        "classifier,1.0,PDM TEST D\n"
        "foo,0.1.0,A License\n"
        "unknown,1.0,Apache Software License\n"
    )
    assert expected == result.output


@pytest.mark.usefixtures("fake_working_set")
def test_list_json_fields_licences(project, pdm):
    result = pdm(["list", "--json", "--fields", "name,version,licenses"], obj=project)
    expected = [
        {"name": "bar", "version": "3.0.1", "licenses": "B License"},
        {"name": "baz", "version": "2.7", "licenses": "C License"},
        {"name": "classifier", "version": "1.0", "licenses": "PDM TEST D"},
        {"name": "foo", "version": "0.1.0", "licenses": "A License"},
        {"name": "unknown", "version": "1.0", "licenses": "Apache Software License"},
    ]

    assert expected == json.loads(result.outputs)


@pytest.mark.usefixtures("fake_working_set")
def test_list_markdown_fields_licences(project, pdm):
    # Note that in "foo" the "License" metadata field ("License": "A License\n\nextra\ntext")
    # is ignored, in favour of the classifier and the LICENSE file.
    # This behaviour could be improved.
    result = pdm(["list", "--markdown", "--fields", "name,version,licenses"], obj=project)
    expected = (
        "# test-project licenses\n"
        "## bar\n\n"
        "| Name | bar |\n"
        "|----|----|\n"
        "| Version | 3.0.1 |\n"
        "| Licenses | B License |\n\n"
        "bar-3.0.1.dist-info/LICENSE\n\n\n"
        "````\n"
        "license text for bar here\n"
        "````\n\n\n"
        "## baz\n\n"
        "| Name | baz |\n"
        "|----|----|\n"
        "| Version | 2.7 |\n"
        "| Licenses | C License |\n\n"
        "bar-2.7.dist-info/LICENSE\n\n\n"
        "````\n"
        "license text for baz here\n"
        "````\n\n\n"
        "## classifier\n\n"
        "| Name | classifier |\n"
        "|----|----|\n"
        "| Version | 1.0 |\n"
        "| Licenses | PDM TEST D |\n\n"
        "classifier-1.0.dist-info/LICENCE\n\n\n"
        "````\n"
        "Problem finding license text: division by zero\n"
        "````\n\n\n"
        "## foo\n\n"
        "| Name | foo |\n"
        "|----|----|\n"
        "| Version | 0.1.0 |\n"
        "| Licenses | A License |\n\n"
        "foo-0.1.0.dist-info/LICENSE\n\n\n"
        "````\n"
        "license text for foo here\n"
        "````\n\n\n"
        "## unknown\n\n"
        "| Name | unknown |\n"
        "|----|----|\n"
        "| Version | 1.0 |\n"
        "| Licenses | Apache Software License |\n\n"
        "unknown-1.0.dist-info/COPYING\n\n\n"
        "````\n"
        "license text for UNKNOWN here\n"
        "````\n\n\n"
    )
    assert expected == result.output


@pytest.mark.usefixtures("working_set", "repository")
def test_list_csv_include_exclude_valid(project, pdm):
    project.environment.python_requires = PySpecSet(">=3.6")
    dep_path = FIXTURES.joinpath("projects/demo").as_posix()
    pdm(["add", "-de", f"{dep_path}[security]"], obj=project, strict=True)
    result = pdm(
        [
            "list",
            "--csv",
            "--fields",
            "name,version,groups",
            "--sort",
            "name",
            "--include",
            "notexisting",
        ],
        obj=project,
    )
    assert "[PdmUsageError]" in result.outputs
    assert "--include groups must be selected from" in result.outputs
    assert "dev" in result.outputs
    assert "default" in result.outputs
    assert ":sub" in result.outputs


@pytest.mark.usefixtures("local_finder")
def test_list_packages_in_given_venv(project, pdm):
    project.pyproject.metadata["requires-python"] = ">=3.7"
    project.pyproject.write()
    project.global_config["python.use_venv"] = True
    pdm(["venv", "create"], obj=project, strict=True)
    pdm(["venv", "create", "--name", "second"], obj=project, strict=True)
    project._saved_python = None
    pdm(["add", "first", "--no-self"], obj=project, strict=True)
    second_lockfile = str(project.root / "pdm.2.lock")
    pdm(
        ["add", "-G", "second", "--no-self", "-L", second_lockfile, "--venv", "second", "editables"],
        obj=project,
        strict=True,
    )
    project.environment = None
    result1 = pdm(["list", "--freeze"], obj=project, strict=True)
    result2 = pdm(["list", "--freeze", "--venv", "second"], obj=project, strict=True)
    assert result1.output.strip() == "first==2.0.2"
    assert result2.output.strip() == "editables==0.2"


@pytest.mark.usefixtures("working_set", "repository")
def test_list_csv_include_exclude(project, pdm):
    project.environment.python_requires = PySpecSet(">=3.6")
    dep_path = FIXTURES.joinpath("projects/demo").as_posix()
    pdm(["add", "-de", f"{dep_path}[security]"], obj=project, strict=True)

    # Show all groups.
    result = pdm(
        ["list", "--csv", "--fields", "name,version,groups", "--sort", "name"],
        obj=project,
    )
    expected = (
        "name,version,groups\n"
        "certifi,2018.11.17,:sub\n"
        "chardet,3.0.4,:sub\n"
        "demo,0.0.1,dev\n"
        "idna,2.7,:sub\n"
        "requests,2.19.1,:sub\n"
        "urllib3,1.22,:sub\n"
    )
    assert expected == result.output

    # Sub always included.
    result = pdm(
        [
            "list",
            "--csv",
            "--fields",
            "name,groups",
            "--sort",
            "name",
            "--include",
            "dev",
        ],
        obj=project,
    )
    expected = "name,groups\ncertifi,:sub\nchardet,:sub\ndemo,dev\nidna,:sub\nrequests,:sub\nurllib3,:sub\n"
    assert expected == result.output

    # Include all (default) except sub
    result = pdm(
        [
            "list",
            "--csv",
            "--fields",
            "name,groups",
            "--sort",
            "name",
            "--exclude",
            ":sub",
        ],
        obj=project,
    )
    expected = "name,groups\ndemo,dev\n"
    assert expected == result.output

    # Show just the dev group
    result = pdm(
        [
            "list",
            "--csv",
            "--fields",
            "name,version,groups",
            "--sort",
            "name",
            "--include",
            "dev",
            "--exclude",
            "*",
        ],
        obj=project,
    )
    expected = "name,version,groups\ndemo,0.0.1,dev\n"
    assert expected == result.output

    # Exclude the dev group.
    result = pdm(
        [
            "list",
            "--csv",
            "--fields",
            "name,version,groups",
            "--sort",
            "name",
            "--exclude",
            "dev",
        ],
        obj=project,
    )
    expected = "name,version,groups\n"
    assert expected == result.output


@pytest.mark.usefixtures("working_set", "repository")
@pytest.mark.parametrize(
    "args,expected",
    [
        (["--include", "Dev_Tools", "--exclude", ":sub"], "name,groups\ndemo,dev-tools\n"),
        (["--exclude", "Dev_Tools,:sub"], "name,groups\n"),
    ],
)
def test_list_include_exclude_non_normalized_group(project, pdm, args, expected):
    project.environment.python_requires = PySpecSet(">=3.6")
    dep_path = FIXTURES.joinpath("projects/demo").as_posix()
    pdm(["add", "-dG", "Dev_Tools", "-e", dep_path], obj=project, strict=True)

    result = pdm(["list", "--csv", "--fields", "name,groups", *args], obj=project, strict=True)
    assert result.output == expected


@pytest.mark.parametrize(
    "metadata,expected",
    [
        ({"License-Expression": "Apache-2.0 OR BSD-2-Clause"}, "Apache-2.0 OR BSD-2-Clause"),
        ({"License-Expression": "MIT", "License": "MIT\n\nPermission is hereby granted"}, "MIT"),
        (
            {"License-Expression": "Apache-2.0 OR BSD-2-Clause OR BSD-3-Clause OR MIT OR MPL-2.0"},
            "Apache-2.0 OR BSD-2-Clause OR BSD-3-Clause OR MIT OR MPL-2.0",
        ),
        ({"License": "A" * 51, "Classifier": "License :: OSI Approved :: MIT License"}, "MIT License"),
        ({"License": "BSD"}, "BSD"),
        ({"Classifier": "License :: OSI Approved :: MIT License"}, "MIT License"),
    ],
)
def test_listable_licenses(metadata, expected):
    assert Listable(Distribution("foo", "1.0", metadata=metadata), set()).licenses == expected


def test_listable_groups_are_sorted():
    groups = {"test", "docs", "default", "dev", ":sub"}
    assert Listable(Distribution("foo", "1.0"), groups).groups == "default|:sub|dev|docs|test"
