from __future__ import annotations

from typing import TYPE_CHECKING, cast

from unearth import Link

from pdm._types import SearchResult
from pdm.exceptions import CandidateInfoNotFound, CandidateNotFound
from pdm.models.candidates import Candidate
from pdm.models.repositories.base import BaseRepository, CandidateMetadata, cache_result
from pdm.models.requirements import Requirement, filter_requirements_with_extras
from pdm.utils import url_without_fragments

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from unearth import Package

    from pdm._types import RepositoryConfig, SearchResults
    from pdm.environments import BaseEnvironment
    from pdm.models.markers import EnvSpec


def _normalize_source_url(url: str) -> str:
    return url_without_fragments(Link(url).split_auth()[1]).rstrip("/")


def _comes_from_source(comes_from: str, source_url: str) -> bool:
    normalized_comes_from = _normalize_source_url(comes_from)
    normalized_source = _normalize_source_url(source_url)
    return normalized_comes_from == normalized_source or normalized_comes_from.startswith(f"{normalized_source}/")


class PyPIRepository(BaseRepository):
    """Get package and metadata from PyPI source."""

    SEARCH_API_URL = "https://pyoven.org/api/search"

    def __init__(
        self,
        sources: list[RepositoryConfig],
        environment: BaseEnvironment,
        *,
        env_spec: EnvSpec | None = None,
    ) -> None:
        super().__init__(sources, environment, env_spec=env_spec)
        self._found_packages: dict[tuple[str, bool, bool], Sequence[Package]] = {}

    def _get_json_api_prefixes(self, candidate: Candidate) -> list[str]:
        sources = self.get_filtered_sources(candidate.req)
        if candidate.link is not None:
            if candidate.link.is_file:
                return []
            if candidate.link.comes_from:
                comes_from = candidate.link.comes_from
                sources = [s for s in sources if s.url and _comes_from_source(comes_from, s.url)]
            elif any(
                s.type == "find_links"
                and s.url
                and _normalize_source_url(candidate.link.url) == _normalize_source_url(s.url)
                for s in sources
            ):
                return []
        return [
            proc_url[:-7]  # Strip "/simple".
            for source in sources
            if source.type != "find_links" and source.url
            if (proc_url := source.url.rstrip("/")).endswith("/simple")
        ]

    @cache_result
    def _get_dependencies_from_json(self, candidate: Candidate) -> CandidateMetadata:
        if not candidate.req.is_named or not candidate.name or not candidate.version:
            # Only look for json api for named requirements.
            raise CandidateInfoNotFound(candidate)
        url_prefixes = self._get_json_api_prefixes(candidate)
        session = self.environment.session
        for prefix in url_prefixes:
            json_url = f"{prefix}/pypi/{candidate.name}/{candidate.version}/json"
            resp = session.get(json_url)
            if resp.is_error:
                continue

            info = resp.json()["info"]

            requires_python = info["requires_python"] or ""
            summary = info["summary"] or ""
            try:
                requirement_lines = info["requires_dist"] or []
            except KeyError:
                requirement_lines = info["requires"] or []
            requirements = filter_requirements_with_extras(
                requirement_lines, candidate.req.extras or (), keep_extra_markers=True
            )
            return CandidateMetadata(requirements, requires_python, summary)
        raise CandidateInfoNotFound(candidate)

    def dependency_generators(self) -> Iterable[Callable[[Candidate], CandidateMetadata]]:
        yield self._get_dependencies_from_cache
        if self.environment.project.config["pypi.json_api"]:
            yield self._get_dependencies_from_json
        yield self._get_dependencies_from_metadata

    def _find_candidates(self, requirement: Requirement, minimal_version: bool) -> Iterable[Candidate]:
        from unearth.utils import LazySequence

        req_name = cast(str, requirement.project_name)
        # The resolver looks up the same package again whenever it tries another version of
        # its parents. Parsing the index page is expensive, so only do it once.
        cache_key = (req_name, requirement.is_pinned, minimal_version)
        packages = self._found_packages.get(cache_key)
        if packages is None:
            sources = self.get_filtered_sources(requirement)
            with self.environment.get_finder(
                sources, env_spec=self.env_spec, minimal_version=minimal_version
            ) as finder:
                packages = finder.find_all_packages(req_name, allow_yanked=requirement.is_pinned)
            if not packages:
                raise CandidateNotFound(
                    f"Unable to find candidates for {req_name}. There may "
                    "exist some issues with the package name or network condition."
                )
            self._found_packages[cache_key] = packages
        return LazySequence(Candidate.from_installation_candidate(p, requirement) for p in packages)

    def search(self, query: str) -> SearchResults:
        resp = self.environment.session.get(self.SEARCH_API_URL, params={"q": query})
        resp.raise_for_status()
        return [
            SearchResult(item["name"], item["latest_version"], item["description"]) for item in resp.json()["results"]
        ]
