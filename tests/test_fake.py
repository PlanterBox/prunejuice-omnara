"""The fake must reject what the real API would, or the other tests prove nothing."""

import httpx
import pytest

from conftest import PREFIX, TOKEN, FakeStore

BASE = f"https://api.omnara.com{PREFIX}"


@pytest.mark.parametrize(
    "method, url",
    [
        ("GET", "/mst_{wrong}/files"),
        ("GET", "/{id}/blob?path=a.md"),
        ("GET", "/{id}/file"),
        ("DELETE", "/{id}/file?path=a.md"),
        ("PATCH", "/{id}/file?path=a.md"),
        ("GET", "/{id}/files?recursive=1"),
        ("GET", "/{id}/files?limit=101"),
    ],
)
def test_fake_rejects_requests_outside_the_contract(method, url):
    fake = FakeStore()
    store_id = next(iter(fake.data))
    url = BASE + url.format(id=store_id, wrong="q" * 26)
    with pytest.raises(pytest.fail.Exception):
        fake(httpx.Request(method, url, headers={"Authorization": f"Bearer {TOKEN}"}))
    assert fake.violations
