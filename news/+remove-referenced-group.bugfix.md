Keep a dependency group as an empty list when `pdm remove` removes its last package or `pdm add -e` replaces it with an editable, instead of removing the group from `pyproject.toml`.
