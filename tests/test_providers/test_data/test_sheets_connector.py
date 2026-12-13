"""Tests for GoogleSheetsConnector."""

import pytest

from genesis.providers.data.sheets_connector import GoogleSheetsConnector


@pytest.fixture
def nonexistent_creds_path(tmp_path):
    return tmp_path / "nonexistent.json"


@pytest.fixture
def existing_creds_path(tmp_path):
    creds = tmp_path / "creds.json"
    creds.write_text("{}")
    return creds


@pytest.fixture
def configured_connector(existing_creds_path):
    return GoogleSheetsConnector(credentials_path=existing_creds_path)


@pytest.fixture
def unconfigured_connector():
    return GoogleSheetsConnector(credentials_path=None)


@pytest.mark.asyncio
async def test_check_health_unconfigured_no_path(unconfigured_connector):
    assert await unconfigured_connector.check_health() is False


@pytest.mark.asyncio
async def test_check_health_unconfigured_nonexistent_path(
    nonexistent_creds_path,
):
    connector = GoogleSheetsConnector(credentials_path=nonexistent_creds_path)
    assert await connector.check_health() is False


@pytest.mark.asyncio
async def test_check_health_configured(existing_creds_path, configured_connector):
    assert await configured_connector.check_health() is True


@pytest.mark.asyncio
async def test_read_rows_unconfigured_raises(unconfigured_connector):
    with pytest.raises(NotImplementedError, match="requires valid credentials"):
        await unconfigured_connector.read_rows("source")


@pytest.mark.asyncio
async def test_write_rows_unconfigured_raises(unconfigured_connector):
    with pytest.raises(NotImplementedError, match="requires valid credentials"):
        await unconfigured_connector.write_rows("source", [])


@pytest.mark.asyncio
async def test_update_rows_unconfigured_raises(unconfigured_connector):
    with pytest.raises(NotImplementedError, match="requires valid credentials"):
        await unconfigured_connector.update_rows("source", [])


@pytest.mark.asyncio
async def test_list_sources_unconfigured_raises(unconfigured_connector):
    with pytest.raises(NotImplementedError, match="requires valid credentials"):
        await unconfigured_connector.list_sources()


@pytest.mark.asyncio
async def test_read_rows_configured_raises_stub(configured_connector):
    # A configured connector passes the credential guard and reaches the stub
    # raise instead — pinning the message keeps the guard tests above honest:
    # without it, deleting ``_require_configured()`` would still pass them,
    # since both raises are ``NotImplementedError``.
    with pytest.raises(NotImplementedError, match="not yet implemented"):
        await configured_connector.read_rows("source")
