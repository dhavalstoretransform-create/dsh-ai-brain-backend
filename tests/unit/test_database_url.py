"""DATABASE_URL translation for hosted providers (libpq-style sslmode/channel_binding)."""

import ssl

import pytest

from app.database.url import split_database_url

BASE = "postgresql+asyncpg://user:pw@db.example.com/app"


def test_plain_url_is_unchanged() -> None:
    url, connect_args = split_database_url(BASE)

    assert url.render_as_string(hide_password=False) == BASE
    assert connect_args == {}


def test_neon_style_parameters_become_ssl_argument() -> None:
    url, connect_args = split_database_url(f"{BASE}?sslmode=require&channel_binding=require")

    assert dict(url.query) == {}
    assert connect_args == {"ssl": "require"}


def test_verify_full_uses_system_trust_store_with_hostname_check() -> None:
    _, connect_args = split_database_url(f"{BASE}?sslmode=verify-full")

    context = connect_args["ssl"]
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode is ssl.CERT_REQUIRED
    assert context.check_hostname is True


def test_disable_turns_ssl_off_and_other_params_pass_through() -> None:
    url, connect_args = split_database_url(f"{BASE}?sslmode=disable&prepared_statement_cache_size=0")

    assert connect_args == {"ssl": False}
    assert dict(url.query) == {"prepared_statement_cache_size": "0"}


def test_unknown_sslmode_is_rejected() -> None:
    with pytest.raises(ValueError, match="sslmode"):
        split_database_url(f"{BASE}?sslmode=sometimes")
