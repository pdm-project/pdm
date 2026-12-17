Remove the deprecated `--no-lock` option. Use `--frozen-lockfile` instead. The `PDM_NO_LOCK` environment variable still works but now warns when used. Switch to `PDM_FROZEN_LOCKFILE`.

For `pdm lock`, replace `--static-urls` and `--no-static-urls` with `-S static_urls` and `-S no_static_urls`. Use lock targets instead of `--no-cross-platform` or the `cross_platform` and `no_cross_platform` strategies. PDM still reads older lock files.

Remove `pdm export --no-markers`. Requirements exports now retain environment markers. Installers evaluate them in the destination environment. Scripts that relied on filtering for the exporting machine and stripping markers will need to change.
