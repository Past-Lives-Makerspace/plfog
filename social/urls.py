"""The Social Media tab's URLs, all under ``/social-media/`` (#1457)."""

from __future__ import annotations

from django.urls import path

from social import views

app_name = "social"

urlpatterns = [
    path("", views.submit, name="submit"),
    path("submissions/", views.start, name="start"),
    path("files/<int:pk>/confirm/", views.confirm, name="confirm"),
]
