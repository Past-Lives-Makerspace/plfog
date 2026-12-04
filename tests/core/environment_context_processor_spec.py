"""BDD specs for core.context_processors.environment (the deployment name)."""

from __future__ import annotations

from django.test import RequestFactory

from core.context_processors import environment


def describe_environment():
    def it_reads_the_deployment_name_from_settings_at_request_time(settings):
        settings.ENVIRONMENT = "production"
        assert environment(RequestFactory().get("/")) == {"ENVIRONMENT": "production"}
