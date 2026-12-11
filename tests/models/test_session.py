from __future__ import annotations

import contextlib
import ssl
import warnings
from typing import TYPE_CHECKING

import certifi
import httpx2
import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

    from pdm.project.core import Project


def test_session_sources_all_proxy(project: Project, mocker, monkeypatch):
    for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "no_proxy", "NO_PROXY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("all_proxy", "http://localhost:8888")
    mock_get_transport = mocker.patch("pdm.models.session._get_transport")

    assert project.environment.session is not None
    transport_args = mock_get_transport.call_args
    assert transport_args is not None
    assert transport_args.kwargs["proxy"].url == "http://localhost:8888"

    monkeypatch.setenv("no_proxy", "pypi.org")
    mock_get_transport.reset_mock()
    del project.environment.session
    assert project.environment.session is not None
    transport_args = mock_get_transport.call_args
    assert transport_args is not None
    assert transport_args.kwargs["proxy"] is None


def test_session_marks_cached_responses(tmp_path, httpserver):
    from pdm._types import RepositoryConfig
    from pdm.models.session import PDMPyPIClient

    httpserver.expect_request("/simple/foo/").respond_with_data(
        "<html></html>", headers={"Cache-Control": "max-age=3600"}, content_type="text/html"
    )
    source = RepositoryConfig(config_prefix="pypi", name="extra", url=httpserver.url_for("/simple"))
    with PDMPyPIClient(sources=[source], cache_dir=tmp_path) as session:
        first = session.get(httpserver.url_for("/simple/foo/"))
        first.read()
        assert not getattr(first, "from_cache", False)

        second = session.get(httpserver.url_for("/simple/foo/"))
        assert second.from_cache is True


def test_session_cache_survives_a_new_client(tmp_path, httpserver):
    from pdm._types import RepositoryConfig
    from pdm.models.session import PDMPyPIClient

    httpserver.expect_request("/simple/foo/").respond_with_data(
        "<html></html>", headers={"Cache-Control": "max-age=3600"}, content_type="text/html"
    )
    source = RepositoryConfig(config_prefix="pypi", name="extra", url=httpserver.url_for("/simple"))
    tmp_path.joinpath("http-cache.db").write_text("hishel 1 cache")
    with PDMPyPIClient(sources=[source], cache_dir=tmp_path) as session:
        session.get(httpserver.url_for("/simple/foo/")).read()
    assert not tmp_path.joinpath("http-cache.db").exists()

    with PDMPyPIClient(sources=[source], cache_dir=tmp_path) as session:
        response = session.get(httpserver.url_for("/simple/foo/"))
        assert response.from_cache is True


def test_session_cache_cleanup_is_best_effort(tmp_path, mocker):
    from pathlib import Path

    from pdm._types import RepositoryConfig
    from pdm.models.session import PDMPyPIClient

    source = RepositoryConfig(config_prefix="pypi", name="extra", url="https://example.org/simple")
    tmp_path.joinpath("http-cache.db").write_text("held open by another process")
    tmp_path.joinpath("0a1b2c3d").write_text("hishel 0.x cache file")
    unlink = Path.unlink

    def locked_unlink(self, missing_ok=False):
        if self.name == "http-cache.db":
            raise PermissionError(13, "The process cannot access the file")
        return unlink(self, missing_ok=missing_ok)

    mocker.patch.object(Path, "unlink", locked_unlink)
    PDMPyPIClient(sources=[source], cache_dir=tmp_path).close()
    assert not tmp_path.joinpath("0a1b2c3d").exists()

    PDMPyPIClient(sources=[source], cache_dir=tmp_path / "missing").close()


@pytest.fixture
def ssl_env(monkeypatch):
    from pdm.models.session import _get_transport

    for key in ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        monkeypatch.delenv(key, raising=False)
    _get_transport.cache_clear()
    yield
    _get_transport.cache_clear()


@contextlib.contextmanager
def _assert_no_deprecation_warnings() -> Iterator[None]:
    with warnings.catch_warnings(record=True) as recorded:
        warnings.simplefilter("always", DeprecationWarning)
        yield
    deprecations = [w for w in recorded if issubclass(w.category, DeprecationWarning)]
    assert deprecations == []


def _record_cert_chain_loads(monkeypatch) -> list[tuple[ssl.SSLContext, object, object]]:
    calls: list[tuple[ssl.SSLContext, object, object]] = []

    def fake_load_cert_chain(self, certfile, keyfile=None, password=None):
        calls.append((self, certfile, keyfile))

    monkeypatch.setattr(ssl.SSLContext, "load_cert_chain", fake_load_cert_chain)
    return calls


def _transport_ssl_context(client: httpx2.Client, url: str) -> ssl.SSLContext:
    transport = client._transport_for_url(httpx2.URL(url))
    return transport._pool._ssl_context  # type: ignore[attr-defined]


@pytest.mark.parametrize("client_key", ["client.key", None, ""])
def test_session_combines_ca_certs_and_client_cert(ssl_env, monkeypatch, mocker, client_key):
    from pdm._types import RepositoryConfig
    from pdm.models.session import PDMPyPIClient

    ca_bundle = certifi.where()
    calls = _record_cert_chain_loads(monkeypatch)
    spy_default_ctx = mocker.spy(ssl, "create_default_context")
    source = RepositoryConfig(
        config_prefix="pypi",
        name="private",
        url="https://private.example.com/simple",
        ca_certs=ca_bundle,
        client_cert="client.pem",
        client_key=client_key,
    )

    with _assert_no_deprecation_warnings(), PDMPyPIClient(sources=[source]) as client:
        ctx = _transport_ssl_context(client, "https://private.example.com/simple")

    assert isinstance(ctx, ssl.SSLContext)
    spy_default_ctx.assert_called_once_with(cafile=ca_bundle)
    assert calls == [(ctx, "client.pem", client_key or None)]


def test_session_combines_requests_ca_bundle_and_client_cert(ssl_env, monkeypatch, mocker):
    from pdm._types import RepositoryConfig
    from pdm.models.session import PDMPyPIClient

    ca_bundle = certifi.where()
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", ca_bundle)
    calls = _record_cert_chain_loads(monkeypatch)
    spy_default_ctx = mocker.spy(ssl, "create_default_context")
    source = RepositoryConfig(
        config_prefix="pypi",
        name="private",
        url="https://private.example.com/simple",
        client_cert="client.pem",
        client_key="client.key",
    )

    with _assert_no_deprecation_warnings(), PDMPyPIClient(sources=[source]) as client:
        ctx = _transport_ssl_context(client, "https://private.example.com/simple")

    assert isinstance(ctx, ssl.SSLContext)
    spy_default_ctx.assert_called_once_with(cafile=ca_bundle)
    assert calls == [(ctx, "client.pem", "client.key")]


@pytest.mark.parametrize("use_dir", [False, True])
def test_session_ca_certs_file_and_dir_without_client_cert(ssl_env, monkeypatch, mocker, tmp_path, use_dir):
    from pdm._types import RepositoryConfig
    from pdm.models.session import PDMPyPIClient

    ca_path = str(tmp_path) if use_dir else certifi.where()
    calls = _record_cert_chain_loads(monkeypatch)
    spy_default_ctx = mocker.spy(ssl, "create_default_context")
    source = RepositoryConfig(
        config_prefix="pypi",
        name="private",
        url="https://private.example.com/simple",
        ca_certs=ca_path,
    )

    with _assert_no_deprecation_warnings(), PDMPyPIClient(sources=[source]) as client:
        ctx = _transport_ssl_context(client, "https://private.example.com/simple")

    assert isinstance(ctx, ssl.SSLContext)
    expected_kw = {"capath": ca_path} if use_dir else {"cafile": ca_path}
    spy_default_ctx.assert_called_once_with(**expected_kw)
    assert calls == []


def test_session_client_cert_isolates_sources_from_shared_truststore(ssl_env, monkeypatch):
    from pdm._types import RepositoryConfig
    from pdm.models import session as session_module

    calls = _record_cert_chain_loads(monkeypatch)
    pypi = RepositoryConfig(config_prefix="pypi", name="pypi", url="https://pypi.org/simple")
    private1 = RepositoryConfig(
        config_prefix="pypi",
        name="private1",
        url="https://private1.example.com/simple",
        client_cert="a.pem",
        client_key="a.key",
    )
    private2 = RepositoryConfig(
        config_prefix="pypi",
        name="private2",
        url="https://private2.example.com/simple",
        client_cert="b.pem",
    )

    with _assert_no_deprecation_warnings(), session_module.PDMPyPIClient(sources=[pypi, private1, private2]) as client:
        pypi_ctx = _transport_ssl_context(client, "https://pypi.org/simple")
        priv1_ctx = _transport_ssl_context(client, "https://private1.example.com/simple")
        priv2_ctx = _transport_ssl_context(client, "https://private2.example.com/simple")

    assert pypi_ctx is session_module._ssl_context
    assert priv1_ctx is not session_module._ssl_context
    assert priv2_ctx is not session_module._ssl_context
    assert priv1_ctx is not priv2_ctx

    shared_raw_ctx = getattr(session_module._ssl_context, "_ctx", session_module._ssl_context)
    priv1_raw_ctx = getattr(priv1_ctx, "_ctx", priv1_ctx)
    priv2_raw_ctx = getattr(priv2_ctx, "_ctx", priv2_ctx)
    assert all(ctx is not shared_raw_ctx for ctx, _, _ in calls)
    assert calls == [
        (priv1_raw_ctx, "a.pem", "a.key"),
        (priv2_raw_ctx, "b.pem", None),
    ]


@pytest.mark.parametrize("with_client_cert", [True, False])
def test_session_verify_ssl_false_with_and_without_client_cert(ssl_env, monkeypatch, with_client_cert):
    from pdm._types import RepositoryConfig
    from pdm.models.session import PDMPyPIClient

    calls = _record_cert_chain_loads(monkeypatch)
    source = RepositoryConfig(
        config_prefix="pypi",
        name="insecure",
        url="https://insecure.example.com/simple",
        verify_ssl=False,
        client_cert="client.pem" if with_client_cert else None,
        client_key="client.key" if with_client_cert else None,
    )

    with _assert_no_deprecation_warnings(), PDMPyPIClient(sources=[source]) as client:
        ctx = _transport_ssl_context(client, "https://insecure.example.com/simple")

    assert ctx.check_hostname is False
    assert ctx.verify_mode == ssl.CERT_NONE
    if with_client_cert:
        assert calls == [(ctx, "client.pem", "client.key")]
    else:
        assert calls == []


@pytest.mark.parametrize("patch_target", ["_ssl_context", "_create_truststore_ssl_context"])
def test_session_client_cert_fallback_without_truststore(ssl_env, monkeypatch, mocker, patch_target):
    from pdm._types import RepositoryConfig
    from pdm.models import session as session_module

    calls = _record_cert_chain_loads(monkeypatch)
    if patch_target == "_ssl_context":
        monkeypatch.setattr(session_module, "_ssl_context", None)
    else:
        if session_module._ssl_context is None:
            monkeypatch.setattr(session_module, "_ssl_context", object())
        monkeypatch.setattr(session_module, "_create_truststore_ssl_context", lambda: None)

    spy_default_ctx = mocker.spy(ssl, "create_default_context")
    source = RepositoryConfig(
        config_prefix="pypi",
        name="private",
        url="https://private.example.com/simple",
        client_cert="client.pem",
    )

    with _assert_no_deprecation_warnings(), session_module.PDMPyPIClient(sources=[source]) as client:
        ctx = _transport_ssl_context(client, "https://private.example.com/simple")

    assert isinstance(ctx, ssl.SSLContext)
    spy_default_ctx.assert_called_once_with()
    assert calls == [(ctx, "client.pem", None)]


def test_get_transport_accepts_custom_ssl_context(ssl_env, monkeypatch):
    from pdm.models.session import _get_transport

    calls = _record_cert_chain_loads(monkeypatch)
    custom_ctx = ssl.create_default_context()

    with _assert_no_deprecation_warnings():
        t_plain = _get_transport(verify=custom_ctx, cert=None)
        t_cert = _get_transport(verify=custom_ctx, cert=("c.pem", "c.key"))

    assert t_plain._pool._ssl_context is custom_ctx  # type: ignore[attr-defined]
    assert t_cert._pool._ssl_context is custom_ctx  # type: ignore[attr-defined]
    assert calls == [(custom_ctx, "c.pem", "c.key")]
