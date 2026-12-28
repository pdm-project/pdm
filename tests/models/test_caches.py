import shutil
import zipfile

import pytest
from unearth import Link

from pdm.models.caches import CandidateInfoCache, PackageCache
from pdm.models.candidates import Candidate
from pdm.models.requirements import parse_requirement
from tests import FIXTURES


def test_candidate_info_cache_isolates_sources_and_artifacts(tmp_path):
    path = tmp_path / "metadata.json"
    url = "https://user:password@files.example/demo-1.0.tar.gz?token=secret"
    origin = "https://index.example/private-token/simple/demo/"
    req = parse_requirement("demo[a,b]")
    info = (["dependency"], ">=3.9", "Demo")
    cache = CandidateInfoCache(path)
    cache.set(Candidate(req, version="1.0", link=Link(url, origin)), info)
    contents = path.read_text()
    for secret in ("password", "secret", "private-token"):
        assert secret not in contents

    cache = CandidateInfoCache(path)
    same = Candidate(parse_requirement("demo[b,a]"), version="1.0", link=Link(url, origin))
    assert tuple(cache.get(same)) == info
    assert Candidate(parse_requirement("demo"), version="1.0", link=Link(url, origin)) not in cache
    for link in (
        Link(url, "https://other.example/simple/demo/"),
        Link(url.replace("files.example", "mirror.example"), origin),
        Link(url + "#sha256=abc", origin),
        Link(url, origin, hashes={"sha256": "abc"}),
        Link(url, origin, dist_info_metadata={"sha256": "abc"}),
    ):
        with pytest.raises(KeyError):
            cache.get(Candidate(req, version="1.0", link=link))


def test_candidate_info_cache_tracks_hash_changes_at_the_same_url(tmp_path):
    cache = CandidateInfoCache(tmp_path / "metadata.json")
    url = "https://files.example/demo-1.0.tar.gz"
    req = parse_requirement("demo")
    hashes = {"sha256": "a" * 64, "sha512": "b" * 128}
    cache.set(Candidate(req, version="1.0", link=Link(url, hashes=hashes)), ([], "", ""))
    reordered = dict(reversed(hashes.items()))
    assert Candidate(req, version="1.0", link=Link(url, hashes=reordered)) in cache
    changed = dict(hashes, sha256="c" * 64)
    assert Candidate(req, version="1.0", link=Link(url, hashes=changed)) not in cache


def test_candidate_info_cache_skips_candidates_without_a_link(tmp_path):
    cache = CandidateInfoCache(tmp_path / "metadata.json")
    pin = Candidate(parse_requirement("demo"), version="1.0")
    cache.set(pin, (["dependency"], "", ""))
    assert not cache.cache_file.exists()
    assert pin not in cache
    with pytest.raises(KeyError):
        cache.get(pin)


@pytest.mark.parametrize("failure", ["invalid-archive", "missing-file", "corrupt-member"])
def test_package_cache_can_retry_after_unpacking_failure(tmp_path, failure):
    wheel = tmp_path / "demo-0.0.1-py2.py3-none-any.whl"
    cache = PackageCache(tmp_path / "packages")
    destination = cache.root / f"{wheel.name}.cache"
    if failure == "invalid-archive":
        wheel.write_bytes(b"not a zip file")
    elif failure == "corrupt-member":
        with zipfile.ZipFile(wheel, "w", compression=zipfile.ZIP_STORED) as archive:
            archive.writestr("demo.py", "already extracted")
            archive.writestr("broken.py", "corrupt this payload")
        wheel.write_bytes(wheel.read_bytes().replace(b"corrupt this payload", b"changed this payload"))

    error = FileNotFoundError if failure == "missing-file" else zipfile.BadZipFile
    with pytest.raises(error):
        cache.cache_wheel(wheel)

    assert not destination.exists()

    shutil.copyfile(FIXTURES / "artifacts" / wheel.name, wheel)
    package = cache.cache_wheel(wheel)
    assert package.path == destination
    assert (package.path / "demo.py").is_file()
    assert package.dist_info.name == "demo-0.0.1.dist-info"
