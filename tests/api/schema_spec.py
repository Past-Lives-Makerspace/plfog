"""BDD specs for the API's OpenAPI schema and docs page (#1791).

``/api/v1/schema/`` and ``/api/v1/docs/`` are public, describe every route the router
registers, and give every operation a summary and its auth.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from django.conf import settings
from django.core.management import call_command
from drf_spectacular.drainage import reset_generator_stats
from drf_spectacular.validation import validate_schema
from rest_framework.test import APIClient

from api.schema import AUTH_LEVELS
from plfog.api_urls import router
from tests.membership.factories import GuildFactory

pytestmark = pytest.mark.django_db

SCHEMA_URL = "/api/v1/schema/"
DOCS_URL = "/api/v1/docs/"
HTTP_METHODS = {"get", "post", "put", "patch", "delete"}


def _schema(client: APIClient) -> dict[str, Any]:
    response = client.get(SCHEMA_URL, {"format": "json"})
    assert response.status_code == 200
    return response.json()


def _operations(schema: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    return [
        (method.upper(), path, operation)
        for path, item in schema["paths"].items()
        for method, operation in item.items()
        if method in HTTP_METHODS
    ]


def describe_schema_route():
    def it_answers_openapi_3_to_a_visitor_with_no_login():
        schema = _schema(APIClient())

        assert schema["openapi"].startswith("3.")
        assert schema["info"]["title"] == "Past Lives Member Portal API"

    def it_validates_against_the_openapi_3_specification():
        validate_schema(_schema(APIClient()))

    def it_describes_every_route_the_router_registers():
        paths = _schema(APIClient())["paths"]

        for prefix, _viewset, _basename in router.registry:
            assert any(path.startswith(f"/api/v1/{prefix}/") for path in paths), prefix

    def it_names_the_token_header_as_a_security_scheme():
        scheme = _schema(APIClient())["components"]["securitySchemes"]["tokenAuth"]

        assert scheme == {**scheme, "type": "apiKey", "in": "header", "name": "Authorization"}

    def it_links_the_frontend_guide():
        schema = _schema(APIClient())

        assert schema["externalDocs"]["url"] == settings.API_GUIDE_URL
        assert settings.API_GUIDE_URL in schema["info"]["description"]

    def it_describes_shapes_only_never_rows():
        GuildFactory(name="Zanzibar Glassblowers Nine")

        response = APIClient().get(SCHEMA_URL, {"format": "json"})

        assert b"Zanzibar Glassblowers Nine" not in response.content


def describe_docs_route():
    def it_renders_the_schema_for_a_visitor_with_no_login():
        response = APIClient().get(DOCS_URL)

        assert response.status_code == 200
        body = response.content.decode()
        assert "swagger-ui" in body
        assert SCHEMA_URL in body

    def it_serves_swagger_ui_from_our_own_static_files_never_a_cdn():
        body = APIClient().get(DOCS_URL).content.decode()

        assert "cdn.jsdelivr.net" not in body
        assert f"{settings.STATIC_URL}drf_spectacular_sidecar/swagger-ui-dist/swagger-ui-bundle.js" in body

    def it_lets_try_it_out_send_reads_only():
        script = APIClient().get(DOCS_URL, {"script": ""}).content.decode()
        swagger_settings = script.split("const swaggerSettings = ", 1)[1].split(";\n", 1)[0]

        assert json.loads(swagger_settings)["supportedSubmitMethods"] == ["get"]

    @pytest.mark.parametrize("url", [DOCS_URL, SCHEMA_URL])
    @pytest.mark.parametrize("method", ["options", "post"])
    def it_refuses_any_method_but_a_read_with_405(url: str, method: str):
        response = getattr(APIClient(), method)(url)

        assert response.status_code == 405


def describe_operations():
    def it_gives_every_operation_a_summary_and_its_auth():
        missing = [
            f"{method} {path}"
            for method, path, operation in _operations(_schema(APIClient()))
            if not operation.get("summary")
            or not any(operation.get("description", "").startswith(f"Auth: {level}") for level in AUTH_LEVELS)
        ]

        assert missing == []

    def it_documents_a_custom_action_with_its_own_request_shape():
        paths = _schema(APIClient())["paths"]

        set_role = paths["/api/v1/members/{id}/set-role/"]["post"]
        assert set_role["requestBody"]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/MemberSetRoleRequest"
        }
        assert "requestBody" not in paths["/api/v1/events/{id}/sync/"]["post"]
        assert list(paths["/api/v1/wiki/{id}/image/"]["post"]["requestBody"]["content"]) == ["multipart/form-data"]


def describe_generation():
    def it_raises_no_warnings(tmp_path: Path):
        reset_generator_stats()
        out = tmp_path / "schema.yml"

        call_command("spectacular", "--fail-on-warn", "--validate", "--file", str(out))

        assert yaml.safe_load(out.read_text())["paths"]
