import os

import pytest


@pytest.mark.integration
@pytest.mark.skipif(
    not os.getenv("RUN_INTEGRATION_TESTS"),
    reason="Live hh.ru checks are opt-in",
)
def test_hhapi_live():
    import requests

    response = requests.get("https://api.hh.ru/", timeout=10)
    assert response.status_code == 200
