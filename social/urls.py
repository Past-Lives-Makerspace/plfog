"""The Social Media tab's URLs, all under ``/social-media/`` (#1457)."""

from __future__ import annotations

from django.urls import path

from social import team_views, views

app_name = "social"

urlpatterns = [
    path("", views.submit, name="submit"),
    path("submissions/", views.start, name="start"),
    path("files/<int:pk>/confirm/", views.confirm, name="confirm"),
    path("mine/<int:pk>/edit/", views.edit_mine, name="edit_mine"),
    path("mine/<int:pk>/delete/", views.delete_mine, name="delete_mine"),
    # The team's tabs (#1457, part 3).
    path("inbox/", team_views.inbox, name="inbox"),
    path("calendar/", team_views.content_calendar, name="calendar"),
    path("classes-calendar/", team_views.class_calendar, name="class_calendar"),
    path("archive/", team_views.archive, name="archive"),
    path("settings/", team_views.settings, name="settings"),
    path("newsletter/", team_views.newsletter, name="newsletter"),
    path("builds/<str:kind>/<int:year>/<int:month>/", team_views.build_month, name="build_month"),
    path("builds/<int:year>/<int:month>/status/", team_views.build_progress, name="build_progress"),
    path("newsletter/<int:pk>/test/", team_views.newsletter_test, name="newsletter_test"),
    path("newsletter/<int:pk>/send/", team_views.newsletter_send, name="newsletter_send"),
    path("newsletter/<int:pk>/check/", team_views.newsletter_check, name="newsletter_check"),
    path("posts/<int:pk>/", team_views.post, name="post"),
    path("posts/<int:pk>/download/", team_views.download_all, name="download_all"),
    path("posts/<int:pk>/schedule/", team_views.schedule, name="schedule"),
    path("posts/<int:pk>/boost/", team_views.boost, name="boost"),
    path("posts/<int:pk>/reschedule/", team_views.reschedule, name="reschedule"),
    path("posts/<int:pk>/unschedule/", team_views.unschedule, name="unschedule"),
    path("posts/<int:pk>/decline/", team_views.decline, name="decline"),
    path("posts/<int:pk>/reopen/", team_views.reopen, name="reopen"),
    path("posts/<int:pk>/caption/", team_views.edit_caption, name="caption"),
    path("posts/<int:pk>/layout/", team_views.layout, name="layout"),
    path("posts/<int:pk>/posted/", team_views.mark_posted, name="posted"),
    path("posts/<int:pk>/unposted/", team_views.unmark_posted, name="unposted"),
    path("posts/<int:pk>/time/", team_views.set_time, name="time"),
    path("changes/<int:pk>/approve/", team_views.approve_change, name="approve_change"),
    path("changes/<int:pk>/decline/", team_views.decline_change, name="decline_change"),
    path("files/<int:pk>/download/", team_views.download, name="download"),
]
