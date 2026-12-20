"""Unit tests for OCPI public base URL resolution (R-03 / G-26)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from ocpi.main import _base_url  # noqa: E402


def test_ocpi_base_url_prefers_public_base_url(monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://test.example.com/")
    monkeypatch.delenv("OCPI_BASE_URL", raising=False)
    assert _base_url() == "https://test.example.com"
    assert "localhost" not in _base_url()


def test_ocpi_base_url_falls_back_to_primary_domain(monkeypatch):
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("OCPI_BASE_URL", raising=False)
    monkeypatch.setenv("PRIMARY_DOMAIN", "fleet.example.com")
    monkeypatch.setenv("PUBLIC_SCHEME", "https")
    assert _base_url() == "https://fleet.example.com"
