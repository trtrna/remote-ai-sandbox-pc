"""M0：パッケージの器が読み込めることを確かめる。"""

import importlib

import pytest


@pytest.mark.parametrize("name", ["sbx", "sbx.common", "sbx.pi", "sbx.linux"])
def test_package_can_be_imported(name: str) -> None:
    assert importlib.import_module(name) is not None


def test_package_has_version() -> None:
    import sbx

    assert sbx.__version__ == "0.0.0"


async def _noop() -> int:
    return 1


@pytest.mark.asyncio
async def test_pytest_asyncio_runs_coroutines() -> None:
    assert await _noop() == 1
