import shutil
import zipfile

import pytest

from pdm.models.caches import PackageCache
from tests import FIXTURES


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
