"""plfog/urls.py serves uploaded files from MEDIA_ROOT on a DEBUG machine only (Morlock, 2026-12-05).

Local dev keeps uploads on disk with no R2 bucket, and nothing served them, so class photos showed broken
(Edit Layout crops one in the browser). Production runs with DEBUG off and must get no media route.
"""

from __future__ import annotations

import importlib
from collections.abc import Iterator

import pytest
from django.test import override_settings
from django.urls import clear_url_caches

import plfog.urls


def _serves_media() -> bool:
    return any(str(pattern.pattern).startswith("^media/") for pattern in plfog.urls.urlpatterns)


@pytest.fixture(autouse=True)
def _restore() -> Iterator[None]:
    yield
    importlib.reload(plfog.urls)
    clear_url_caches()


def describe_media_route():
    def it_serves_uploads_only_when_debug_is_on():
        with override_settings(DEBUG=True):
            importlib.reload(plfog.urls)
            assert _serves_media()
        with override_settings(DEBUG=False):
            importlib.reload(plfog.urls)
            assert not _serves_media()
