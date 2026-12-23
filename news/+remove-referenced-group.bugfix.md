Keep a dependency group as an empty list when `pdm remove` removes its last package while other groups still refer to it, instead of leaving an invalid `pyproject.toml`.
