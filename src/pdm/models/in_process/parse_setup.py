from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from typing import Any


def _iter_lines(value: Any) -> Iterator[str]:
    """Yield the items of a string or a (nested) iterable of strings like setuptools does,
    which reads a string as one item per line and skips empty lines and comments.
    """
    if value is None:
        return
    if not isinstance(value, str):
        for item in value:
            yield from _iter_lines(item)
        return
    for line in value.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            yield line


def _iter_requirements(value: Any) -> Iterator[str]:
    for line in _iter_lines(value):
        yield line.partition(" #")[0].strip()


def _parse_entry_points(value: str) -> dict[str, list[str]]:
    """Parse the entry points given as the text of an ``entry_points.txt``"""
    result: dict[str, list[str]] = {}
    group = ""
    for line in _iter_lines(value):
        if line.startswith("[") and line.endswith("]"):
            group = line[1:-1].strip()
        else:
            result.setdefault(group, []).append(line)
    return result


def _parse_setup_cfg(path: str) -> dict[str, Any]:
    import configparser

    # Like setuptools, don't give `%` a special meaning
    setup_cfg = configparser.RawConfigParser()
    setup_cfg.read(path, encoding="utf-8")

    result: dict[str, Any] = {}
    if not setup_cfg.has_section("metadata"):
        return result

    metadata = setup_cfg["metadata"]

    if "name" in metadata:
        result["name"] = metadata["name"]

    if "version" in metadata and not metadata["version"].startswith(("attr:", "file:")):
        result["version"] = metadata["version"]

    if "description" in metadata:
        result["description"] = metadata["description"]

    if "license" in metadata:
        result["license"] = metadata["license"]

    if "author" in metadata:
        result["author"] = metadata["author"]

    if "author_email" in metadata:
        result["author_email"] = metadata["author_email"]

    if "maintainer" in metadata:
        result["maintainer"] = metadata["maintainer"]

    if "maintainer_email" in metadata:
        result["maintainer_email"] = metadata["maintainer_email"]

    if "keywords" in metadata:
        keywords = metadata["keywords"].strip().splitlines()
        result["keywords"] = keywords if len(keywords) > 1 else keywords[0]

    if "classifiers" in metadata:
        result["classifiers"] = list(_iter_lines(metadata["classifiers"]))

    if "url" in metadata:
        result["url"] = metadata["url"]

    if "download_url" in metadata:
        result["download_url"] = metadata["download_url"]

    if "project_urls" in metadata:
        result["project_urls"] = dict(
            [u.strip() for u in url.split("=", 1)] for url in _iter_lines(metadata["project_urls"])
        )

    if "long_description" in metadata:
        long_description = metadata["long_description"].strip()
        if long_description.startswith("file:"):
            result["readme"] = long_description[5:].strip()

    if setup_cfg.has_section("options"):
        options = setup_cfg["options"]

        if "python_requires" in options:
            result["python_requires"] = options["python_requires"]

        if "install_requires" in options:
            result["install_requires"] = list(_iter_lines(options["install_requires"]))

        if "package_dir" in options:
            result["package_dir"] = dict(
                [p.strip() for p in d.split("=", 1)] for d in _iter_lines(options["package_dir"])
            )

    if setup_cfg.has_section("options.extras_require"):
        result["extras_require"] = {
            feature: list(_iter_lines(dependencies))
            for feature, dependencies in setup_cfg["options.extras_require"].items()
        }

    if setup_cfg.has_section("options.entry_points"):
        result["entry_points"] = {
            entry_point: list(_iter_lines(definitions))
            for entry_point, definitions in setup_cfg["options.entry_points"].items()
        }

    return result


setup_kwargs = {}
SUPPORTED_ARGS = (
    "name",
    "version",
    "description",
    "license",
    "author",
    "author_email",
    "maintainer",
    "maintainer_email",
    "keywords",
    "classifiers",
    "url",
    "download_url",
    "project_urls",
    "python_requires",
    "install_requires",
    "extras_require",
    "entry_points",
    "package_dir",
)


def fake_setup(**kwargs):
    setup_kwargs.update((k, v) for k, v in kwargs.items() if k in SUPPORTED_ARGS and v is not None)


def clean_metadata(metadata: dict[str, Any]) -> None:
    author = {}
    if "author" in metadata:
        author["name"] = metadata.pop("author")
    if "author_email" in metadata:
        author["email"] = metadata.pop("author_email")
    if author:
        metadata["authors"] = [author]
    maintainer = {}
    if "maintainer" in metadata:
        maintainer["name"] = metadata.pop("maintainer")
    if "maintainer_email" in metadata:
        maintainer["email"] = metadata.pop("maintainer_email")
    if maintainer:
        metadata["maintainers"] = [maintainer]

    urls = {}
    if "url" in metadata:
        urls["Homepage"] = metadata.pop("url")
    if "download_url" in metadata:
        urls["Downloads"] = metadata.pop("download_url")
    if "project_urls" in metadata:
        urls.update(metadata.pop("project_urls"))
    if urls:
        metadata["urls"] = urls

    if "" in metadata.get("package_dir", {}):
        metadata["package_dir"] = metadata["package_dir"][""]

    if "keywords" in metadata:
        keywords = metadata["keywords"]
        if isinstance(keywords, str):
            keywords = [k.strip() for k in keywords.split(",")]
        metadata["keywords"] = keywords

    if "install_requires" in metadata:
        metadata["install_requires"] = list(_iter_requirements(metadata["install_requires"]))
    if "extras_require" in metadata:
        metadata["extras_require"] = {
            extra: list(_iter_requirements(requires)) for extra, requires in metadata["extras_require"].items()
        }

    if isinstance(metadata.get("entry_points"), str):
        metadata["entry_points"] = _parse_entry_points(metadata["entry_points"])
    if "entry_points" in metadata and isinstance(metadata["entry_points"], dict):
        entry_points = {}
        for entry_point, definitions in metadata["entry_points"].items():
            definitions = dict(sorted(d.replace(" ", "").split("=", 1) for d in _iter_lines(definitions)))

            entry_points[entry_point] = definitions
        if entry_points:
            metadata["entry_points"] = dict(sorted(entry_points.items()))


def parse_setup(path: str) -> dict[str, Any]:
    import tokenize

    parsed: dict[str, Any] = {}
    path = os.path.abspath(path)
    os.chdir(path)
    if os.path.exists("setup.cfg"):
        parsed.update(_parse_setup_cfg("setup.cfg"))

    setup_path = os.path.join(path, "setup.py")
    if os.path.exists(setup_path):
        try:
            import setuptools
        except ModuleNotFoundError:
            raise RuntimeError(
                "setuptools is required to convert setup.py, install it by `pdm add setuptools`"
            ) from None

        setuptools.setup = fake_setup

        # Execute setup.py and get the kwargs
        __file__ = sys.argv[0] = setup_path
        sys.path.insert(0, path)
        setup_kwargs.clear()

        with tokenize.open(setup_path) as f:
            code = f.read()
        exec(  # noqa: S102
            compile(code, __file__, "exec"),
            {"__name__": "__main__", "__file__": __file__, "setup_kwargs": setup_kwargs},
        )
        parsed.update(setup_kwargs)

    if "readme" not in parsed:
        for readme_file in ("README.md", "README.rst", "README.txt"):
            readme_path = os.path.join(path, readme_file)
            if os.path.exists(readme_path):
                parsed["readme"] = readme_file
                break
    clean_metadata(parsed)
    return parsed


def json_default(o):
    return "<unserializable object>"


if __name__ == "__main__":
    import json

    outfile = sys.argv[2]
    with open(outfile, "w") as f:
        json.dump(parse_setup(sys.argv[1]), f, default=json_default)
