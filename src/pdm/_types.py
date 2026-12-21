from __future__ import annotations

import dataclasses as dc
import re
from typing import TYPE_CHECKING, Any, NamedTuple, TypeVar

from typing_extensions import Self

if TYPE_CHECKING:
    from typing import Protocol


def _normalize_pattern(pattern: str) -> str:
    return re.sub(r"[^A-Za-z0-9?*\[\]-]+", "-", pattern).lower()


def _source_urls_match(left: str, right: str) -> bool:
    from urllib.parse import quote, urlsplit

    if left == right:
        return True

    def normalize_escape(match: re.Match[str]) -> str:
        # Decode only unreserved characters. Encoded delimiters like %2F must
        # stay distinct from literal delimiters, even inside a query.
        char = chr(int(match[1], 16))
        return char if char.isascii() and (char.isalnum() or char in "-._~") else match[0].upper()

    def normalize_component(value: str) -> str:
        encoded = quote(value, safe="!$&'()*+,/:;=?@%")
        return re.sub(r"%([0-9a-fA-F]{2})", normalize_escape, encoded)

    def normalize(url: str) -> tuple[str, ...]:
        # Keep templates literal until environment variables have been expanded.
        if "{" in url or re.search(r"[\x00-\x1f]", url):
            return (url,)
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return (url,)
        authority = parts.netloc
        if authority.isascii() and "@" not in authority and "%" not in authority:
            authority = authority.lower()
            if parts.port == (443 if parts.scheme == "https" else 80):
                authority = authority.rsplit(":", 1)[0]
        return (
            parts.scheme,
            authority,
            normalize_component(parts.path.removesuffix("/")),
            normalize_component(parts.query),
            normalize_component(parts.fragment),
        )

    try:
        return normalize(left) == normalize(right)
    except ValueError:
        return False


@dc.dataclass
class RepositoryConfig:
    """Private dataclass to be subclassed"""

    config_prefix: str
    name: str

    url: str | None = None
    username: str | None = None
    password: str | None = dc.field(default=None, repr=False)
    verify_ssl: bool | None = None
    type: str | None = None
    ca_certs: str | None = None
    client_cert: str | None = None
    client_key: str | None = None
    include_packages: list[str] = dc.field(default_factory=list)
    exclude_packages: list[str] = dc.field(default_factory=list)

    _allow_keyring: bool = dc.field(default=True, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        self.include_packages = [_normalize_pattern(p) for p in self.include_packages]
        self.exclude_packages = [_normalize_pattern(p) for p in self.exclude_packages]

    def populate_keyring_auth(self) -> None:
        if self._allow_keyring and (self.username is None or self.password is None):
            from pdm.models.auth import keyring

            service = f"pdm-{self.config_prefix}-{self.name}"
            auth = keyring.get_auth_info(service, self.username)
            if auth is not None:
                self.username, self.password = auth

    def merge_global_source(self, other: RepositoryConfig | None) -> bool:
        """Merge global settings and return whether the URL permits stored credentials."""
        self._allow_keyring = False
        if other is None:
            return False
        if other.url and (self.url is None or _source_urls_match(self.url, other.url)):
            self._allow_keyring = True
        else:
            other = dc.replace(other, username=None, password=None, client_cert=None, client_key=None)
        self.passive_update(other)
        return self._allow_keyring

    def passive_update(self, other: RepositoryConfig | None = None, **kwargs: Any) -> None:
        """An update method that prefers the existing value over the new one."""
        if other is not None:
            for k in other.__dataclass_fields__:
                v = getattr(other, k)
                if getattr(self, k) is None and v is not None:
                    setattr(self, k, v)
        for k, v in kwargs.items():
            if getattr(self, k) is None and v is not None:
                setattr(self, k, v)

    def __rich__(self) -> str:
        config_prefix = f"{self.config_prefix}.{self.name}." if self.name else f"{self.config_prefix}."
        lines: list[str] = []
        self.populate_keyring_auth()
        if self.url:
            lines.append(f"[primary]{config_prefix}url[/] = {self.url}")
        if self.username:
            lines.append(f"[primary]{config_prefix}username[/] = {self.username}")
        if self.password:
            lines.append(f"[primary]{config_prefix}password[/] = [i]<hidden>[/]")
        if self.verify_ssl is not None:
            lines.append(f"[primary]{config_prefix}verify_ssl[/] = {self.verify_ssl}")
        if self.type:
            lines.append(f"[primary]{config_prefix}type[/] = {self.type}")
        if self.ca_certs:
            lines.append(f"[primary]{config_prefix}ca_certs[/] = {self.ca_certs}")
        return "\n".join(lines)

    @property
    def url_with_credentials(self) -> HiddenText:
        from urllib.parse import quote, urlsplit, urlunsplit

        from pdm.utils import expand_env_vars_in_auth, hide_url

        assert self.url is not None
        self.populate_keyring_auth()
        if not self.username or not self.password:
            return hide_url(expand_env_vars_in_auth(self.url))
        parsed = urlsplit(self.url)
        *_, netloc = parsed.netloc.rpartition("@")
        # username and password are raw values, not URL-encoded. Quote them so that
        # characters like "#", "/" or "%" reach the index unchanged.
        netloc = f"{quote(str(self.username), safe='')}:{quote(str(self.password), safe='')}@{netloc}"
        url = urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))
        return hide_url(url)


RequirementDict = str | dict[str, str | bool]
CandidateInfo = tuple[list[str], str, str]


class SearchResult(NamedTuple):
    name: str
    version: str
    summary: str


SearchResults = list[SearchResult]


if TYPE_CHECKING:
    from typing import Required, TypedDict

    class Comparable(Protocol):
        def __lt__(self, other: Any, /) -> bool: ...

    SpinnerT = TypeVar("SpinnerT", bound="Spinner")

    class Spinner(Protocol):
        def update(self, text: str) -> None: ...

        def __enter__(self) -> Self: ...

        def __exit__(self, *args: object) -> None: ...

    class RichProtocol(Protocol):
        def __rich__(self) -> str: ...

    class FileHash(TypedDict, total=False):
        url: str
        hash: Required[str]
        file: str


@dc.dataclass(frozen=True)
class HiddenText:
    secret: str
    redacted: str = dc.field(compare=False, hash=False)

    def __str__(self) -> str:
        return self.redacted

    def __repr__(self) -> str:
        return repr(str(self))
