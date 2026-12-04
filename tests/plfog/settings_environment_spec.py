"""BDD specs for the ENVIRONMENT settings branch."""

from __future__ import annotations

import pytest
from django.core.exceptions import ImproperlyConfigured

from tests.plfog.settings_spec import _reload_settings


@pytest.fixture(autouse=True)
def _restore_settings_module(monkeypatch):
    """Leave the settings module as the suite found it: development."""
    yield
    _reload_settings(monkeypatch, {"ENVIRONMENT": None, "DJANGO_DEBUG": "True"})


def describe_environment():
    def it_defaults_to_development_when_debug_is_on(monkeypatch):
        settings_module = _reload_settings(monkeypatch, {"ENVIRONMENT": None, "DJANGO_DEBUG": "True"})
        assert settings_module.ENVIRONMENT == "development"

    def it_defaults_to_production_when_debug_is_off(monkeypatch):
        settings_module = _reload_settings(monkeypatch, {"ENVIRONMENT": None, "DJANGO_DEBUG": "False"})
        assert settings_module.ENVIRONMENT == "production"

    def it_accepts_a_known_name_ignoring_case_and_whitespace(monkeypatch):
        settings_module = _reload_settings(monkeypatch, {"ENVIRONMENT": " Production ", "DJANGO_DEBUG": "False"})
        assert settings_module.ENVIRONMENT == "production"

    def it_refuses_an_unknown_name(monkeypatch):
        with pytest.raises(ImproperlyConfigured, match="ENVIRONMENT must be one of"):
            _reload_settings(monkeypatch, {"ENVIRONMENT": "qa", "DJANGO_DEBUG": "False"})
