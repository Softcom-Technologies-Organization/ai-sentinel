from unittest.mock import patch

import psycopg2
import pytest

from pii_detector.infrastructure.adapter.out.database_config_adapter import DatabaseConfigAdapter


@pytest.mark.parametrize("fetch", [DatabaseConfigAdapter.fetch_config, DatabaseConfigAdapter.fetch_pii_type_configs])
@pytest.mark.parametrize("error_type", [psycopg2.OperationalError, psycopg2.Error, RuntimeError])
def test_Should_LogExceptionAndAllowFallback_When_ConfigReadFails(fetch, error_type, caplog):
    adapter = DatabaseConfigAdapter()
    error = error_type("Database unavailable")
    with patch.object(adapter, "_get_connection", side_effect=error):
        assert fetch(adapter) is None

    assert caplog.records[-1].exc_info[1] is error
