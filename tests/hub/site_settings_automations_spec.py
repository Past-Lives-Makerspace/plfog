"""The Automations page (#922, once a Site Settings tab): the scheduled-job dashboard (toggles + Run now).

Covers the run-now handler (gating, no --force, run recording, no 500), toggle persistence,
the money-job confirm guard, and the per-job render states (never-run / failed / paused / the
legacy-CMS OFF sentence). Every card sits inside the page's one form; toggles save with Save.
"""

from __future__ import annotations

import re
from unittest.mock import patch

import pytest
from django.test import Client
from django.urls import reverse

from core.factories import ScheduledTaskRunFactory
from core.models import ScheduledJobState, ScheduledTaskRun, SiteConfiguration
from core.scheduled_jobs import JOBS_BY_KEY, SCHEDULED_JOBS, Cadence, Trigger
from tests.hub.settings_posts import jobstate_formset_post

pytestmark = pytest.mark.django_db

URL = reverse("hub_admin_automations")


def _superuser(client: Client):
    from django.contrib.auth.models import User

    user = User.objects.create_superuser(username="autoadmin", email="autoadmin@x.com", password="p")
    client.login(username="autoadmin", password="p")
    return user


def _jobstate_post_data(disabled_keys: tuple[str, ...] = ()) -> dict[str, str]:
    """Build the jobstate formset POST from the current rows (ordered like the formset), each
    frequency as it stands. A key in ``disabled_keys`` omits its checkbox (unchecked = off)."""
    data = jobstate_formset_post()
    for key in disabled_keys:
        data.pop(f"jobstates-{_index_of(key)}-enabled")
    return data


def _index_of(key: str) -> int:
    """The formset row of ``key``: every registry job, in the database's ``task_key`` order, as the formset reads it."""
    ScheduledJobState.objects.sync_registry()
    rows = ScheduledJobState.objects.filter(task_key__in=list(JOBS_BY_KEY)).order_by("task_key")
    return list(rows.values_list("task_key", flat=True)).index(key)


def _settings_post(**overrides: str) -> dict[str, str]:
    """An Automations page Save, as the page posts it: the jobstate formset, plus the legacy CMS
    checkbox when it is on."""
    data = _jobstate_post_data(disabled_keys=tuple(overrides.pop("_disabled_keys", ())))
    data.update(overrides)
    return data


def describe_automations_access():
    def it_forbids_non_admins(client: Client):
        from django.contrib.auth.models import User

        User.objects.create_user(username="plain", email="plain@x.com", password="p")
        client.login(username="plain", password="p")
        assert client.get(URL).status_code == 403

    def it_lists_every_registry_job_for_an_admin(client: Client):
        from django.utils.html import escape

        _superuser(client)
        html = client.get(URL).content.decode()
        for job in SCHEDULED_JOBS:
            assert escape(job.name) in html


def describe_run_now():
    def it_dispatches_the_job_without_force_and_records_a_manual_run(client: Client):
        user = _superuser(client)
        with patch("django.core.management.call_command") as cc:
            response = client.post(URL, data={"run_job": "send_class_reminders"})
        cc.assert_called_once_with("send_class_reminders")
        run = ScheduledTaskRun.objects.get(task_key="send_class_reminders")
        assert run.trigger == Trigger.MANUAL
        assert run.actor == user
        assert run.succeeded
        assert response.status_code == 302
        assert response.url == URL

    def it_reports_success_in_a_message(client: Client):
        _superuser(client)
        with patch("django.core.management.call_command"):
            response = client.post(URL, data={"run_job": "send_class_reminders"}, follow=True)
        assert any("Ran Class reminder emails" in m.message for m in response.context["messages"])

    def describe_with_an_unknown_key():
        def it_errors_without_dispatching(client: Client):
            _superuser(client)
            with patch("django.core.management.call_command") as cc:
                response = client.post(URL, data={"run_job": "not_a_job"}, follow=True)
            cc.assert_not_called()
            assert not ScheduledTaskRun.objects.exists()
            assert any("Unknown automation" in m.message for m in response.context["messages"])

    def describe_when_the_command_raises():
        def it_records_a_failed_run_and_does_not_500(client: Client):
            _superuser(client)
            with patch("django.core.management.call_command", side_effect=RuntimeError("kaboom")):
                response = client.post(URL, data={"run_job": "send_class_reminders"}, follow=True)
            assert response.status_code == 200  # redirect followed, not a 500
            run = ScheduledTaskRun.objects.get(task_key="send_class_reminders")
            assert run.failed
            assert run.error == "kaboom"
            assert any("failed: kaboom" in m.message for m in response.context["messages"])


def describe_money_job_guard():
    def it_dispatches_bill_tabs_with_no_force(client: Client):
        _superuser(client)
        with patch("django.core.management.call_command") as cc:
            client.post(URL, data={"run_job": "bill_tabs"})
        cc.assert_called_once_with("bill_tabs")

    def it_renders_a_confirm_modal_and_danger_button_for_bill_tabs(client: Client):
        _superuser(client)
        html = client.get(URL).content.decode()
        assert "open-confirm', 'run-bill_tabs'" in html
        assert "Run tab billing now?" in html  # the confirm modal include expanded
        assert "This attempts real card charges" in html
        assert 'name="run_job" value="bill_tabs"' in html  # carried as the modal's hidden field

    def it_renders_a_plain_primary_run_button_for_a_normal_job(client: Client):
        _superuser(client)
        html = client.get(URL).content.decode()
        assert 'name="run_job" value="send_class_reminders"' in html
        assert "Always on" in html  # bill_tabs shows the non-toggleable chip


def describe_confirm_before_run_guard():
    def it_renders_a_confirm_modal_and_danger_button_for_welcome_new_members(client: Client):
        _superuser(client)
        html = client.get(URL).content.decode()
        assert "open-confirm', 'run-welcome_new_members'" in html
        assert "Send welcome emails now?" in html  # the confirm modal include expanded
        assert "Emails cannot be recalled." in html
        assert 'name="run_job" value="welcome_new_members"' in html  # the modal's hidden field

    def it_never_renders_a_one_click_run_button_for_welcome_new_members(client: Client):
        # The whole point of the guard: a plain submit would mass-email members with no
        # confirmation, and the send cannot be recalled. The danger button must be the
        # only route, so the `data-run-now` submit branch must not render for this job.
        _superuser(client)
        html = client.get(URL).content.decode()
        assert 'value="welcome_new_members" data-run-now' not in html

    def it_badges_the_job_as_one_that_emails_members(client: Client):
        _superuser(client)
        html = client.get(URL).content.decode()
        assert "emails members" in html

    def it_leaves_the_job_toggleable_unlike_the_money_job(client: Client):
        # confirm_before_run guards the manual run; it must not pin the job the way
        # money_job does, because the feature itself is a switch admins turn on and off.
        _superuser(client)
        client.post(URL, data=_settings_post(_disabled_keys=("welcome_new_members",)))
        assert ScheduledJobState.objects.get(task_key="welcome_new_members").enabled is False


def describe_toggle_persistence():
    def it_saves_a_job_toggled_off(client: Client):
        _superuser(client)
        client.post(URL, data=_settings_post(_disabled_keys=("send_class_reminders",)))
        assert ScheduledJobState.objects.get(task_key="send_class_reminders").enabled is False

    def it_leaves_other_jobs_enabled(client: Client):
        _superuser(client)
        client.post(URL, data=_settings_post(_disabled_keys=("send_class_reminders",)))
        assert ScheduledJobState.objects.get(task_key="send_voting_reminders").enabled is True

    def it_saves_the_legacy_sub_toggle_onto_the_config(client: Client):
        _superuser(client)
        client.post(URL, data=_settings_post(legacy_cms_sync_enabled="on"))
        assert SiteConfiguration.load().legacy_cms_sync_enabled is True


def describe_run_now_preserves_toggle_edits():
    def it_saves_the_toggle_that_rode_along_the_run_now_post(client: Client):
        _superuser(client)
        data = _settings_post(_disabled_keys=("send_voting_reminders",))
        data["run_job"] = "send_class_reminders"
        with patch("django.core.management.call_command"):
            client.post(URL, data=data)
        assert ScheduledJobState.objects.get(task_key="send_voting_reminders").enabled is False

    def it_saves_the_legacy_cms_toggle_that_rode_along_the_run_now_post(client: Client):
        _superuser(client)
        data = _settings_post(legacy_cms_sync_enabled="on")
        data["run_job"] = "send_class_reminders"
        with patch("django.core.management.call_command"):
            client.post(URL, data=data)
        assert SiteConfiguration.load().legacy_cms_sync_enabled is True

    def it_clears_the_legacy_cms_toggle_when_unchecked_on_the_run_now_post(client: Client):
        _superuser(client)
        config = SiteConfiguration.load()
        config.legacy_cms_sync_enabled = True
        config.save(update_fields=["legacy_cms_sync_enabled"])
        data = _settings_post()  # legacy_cms checkbox absent = unchecked
        data["run_job"] = "send_class_reminders"
        with patch("django.core.management.call_command"):
            client.post(URL, data=data)
        assert SiteConfiguration.load().legacy_cms_sync_enabled is False


def describe_run_now_never_writes_the_settings_singleton():
    def it_leaves_the_config_untouched_on_a_bill_tabs_confirm_only_post(client: Client):
        # The bill_tabs confirm modal posts only run_job + csrf — no management form and no
        # settings fields. The run_job path must not bind/save SiteSettingsForm, so an existing
        # config value the sparse POST omits (here legacy_cms_sync_enabled) must survive intact.
        _superuser(client)
        config = SiteConfiguration.load()
        config.legacy_cms_sync_enabled = True
        config.save(update_fields=["legacy_cms_sync_enabled"])
        with patch("django.core.management.call_command"):
            client.post(URL, data={"run_job": "bill_tabs"})
        assert SiteConfiguration.load().legacy_cms_sync_enabled is True


def describe_render_states():
    def it_shows_never_run_for_a_job_that_has_no_history(client: Client):
        _superuser(client)
        html = client.get(URL).content.decode()
        assert "Never run" in html

    def it_shows_a_failed_pill_and_the_error_title(client: Client):
        _superuser(client)
        ScheduledTaskRunFactory(
            task_key="send_class_reminders",
            status=ScheduledTaskRun.Status.FAILED,
            error="connection refused",
        )
        html = client.get(URL).content.decode()
        assert "hub-pill--danger" in html
        assert 'title="connection refused"' in html

    def it_shows_the_paused_note_for_a_disabled_job(client: Client):
        _superuser(client)
        ScheduledJobState.objects.sync_registry()
        ScheduledJobState.objects.set_enabled("send_class_reminders", False)
        html = client.get(URL).content.decode()
        assert "Paused. Won't run on schedule." in html

    def it_states_the_legacy_pull_is_off_when_the_flag_is_off(client: Client):
        _superuser(client)
        config = SiteConfiguration.load()
        config.legacy_cms_sync_enabled = False
        config.save()
        html = client.get(URL).content.decode()
        assert "is NOT running" in html

    def it_cross_links_from_manage_cms_to_automations(client: Client):
        _superuser(client)
        html = client.get(reverse("hub_admin_cms")).content.decode()
        assert f'href="{URL}" data-automations-link' in html

    def it_states_the_legacy_pull_is_running_when_the_flag_is_on(client: Client):
        _superuser(client)
        config = SiteConfiguration.load()
        config.legacy_cms_sync_enabled = True
        config.save()
        html = client.get(URL).content.decode()
        assert "is running." in html
        assert "is NOT running" not in html

    def it_posts_both_confirm_modals_to_this_page(client: Client):
        _superuser(client)
        html = client.get(URL).content.decode()
        assert html.count(f'action="{URL}"') == 2


def describe_a_retired_job_key():
    """``send_pending_funding_results`` left the registry in October 2026; its history stays.

    ``ScheduledTaskRun.task_key`` and ``ScheduledJobState.task_key`` are free strings, so the
    rows a retired job wrote survive it. The page, the toggles and Run now all walk the
    registry, so those rows must neither break the page nor come back as a job.
    """

    _RETIRED = "send_pending_funding_results"

    def _leave_retired_rows() -> None:
        ScheduledTaskRunFactory(task_key=_RETIRED, status=ScheduledTaskRun.Status.FAILED, error="old")
        ScheduledJobState.objects.create(task_key=_RETIRED, enabled=True)

    def it_renders_the_page_without_listing_the_retired_job(client: Client):
        _superuser(client)
        _leave_retired_rows()
        response = client.get(URL)
        assert response.status_code == 200
        html = response.content.decode()
        assert _RETIRED not in html
        assert f'name="jobstates-TOTAL_FORMS" value="{len(SCHEDULED_JOBS)}"' in html

    def it_saves_the_toggles_with_the_retired_state_row_present(client: Client):
        _superuser(client)
        _leave_retired_rows()
        response = client.post(URL, data=_settings_post(_disabled_keys=("send_class_reminders",)))
        assert response.status_code == 302
        assert ScheduledJobState.objects.get(task_key="send_class_reminders").enabled is False
        assert ScheduledJobState.objects.get(task_key=_RETIRED).enabled is True

    def it_will_not_run_the_retired_job_by_hand(client: Client):
        _superuser(client)
        _leave_retired_rows()
        with patch("django.core.management.call_command") as cc:
            response = client.post(URL, data={"run_job": _RETIRED}, follow=True)
        cc.assert_not_called()
        assert any("Unknown automation" in m.message for m in response.context["messages"])
        assert ScheduledTaskRun.objects.filter(task_key=_RETIRED).count() == 1


def describe_saving_the_page():
    def it_says_so_and_comes_back_here(client: Client):
        _superuser(client)
        response = client.post(URL, data=_settings_post(), follow=True)
        assert response.redirect_chain == [(URL, 302)]
        assert any(m.message == "Automations saved." for m in response.context["messages"])

    def it_writes_no_setting_but_the_legacy_pull(client: Client):
        # The page's form is AutomationsForm alone, so a Save cannot reach another page's field.
        _superuser(client)
        config = SiteConfiguration.load()
        config.member_agreement_version = "7.0"
        config.instructor_discount_codes_enabled = True
        config.kiln_tickets_open = True
        config.save()
        response = client.post(URL, data=_settings_post(legacy_cms_sync_enabled="on"))
        assert response.url == URL
        config.refresh_from_db()
        assert config.legacy_cms_sync_enabled is True
        assert config.member_agreement_version == "7.0"
        assert config.instructor_discount_codes_enabled is True
        assert config.kiln_tickets_open is True

    def describe_when_the_management_form_is_missing():
        def it_saves_nothing_and_shows_the_error(client: Client):
            _superuser(client)
            response = client.post(URL, data={"legacy_cms_sync_enabled": "on"})
            assert response.status_code == 200
            assert "pl-settings-page__errors" in response.content.decode()
            assert SiteConfiguration.load().legacy_cms_sync_enabled is False


def describe_sync_now_from_the_nightly_sync_card():
    def it_pulls_and_comes_back_to_this_page(client: Client):
        _superuser(client)
        with patch("classes.import_service.sync_legacy_cms", return_value=4) as sync:
            response = client.post(URL, data={"action": "sync_now"}, follow=True)
        sync.assert_called_once_with()
        assert response.redirect_chain == [(URL, 302)]
        assert any("Synced 4 offering(s)" in m.message for m in response.context["messages"])

    def it_runs_before_the_save_so_no_job_switch_is_written(client: Client):
        _superuser(client)
        data = _settings_post(_disabled_keys=("send_class_reminders",), action="sync_now")
        with patch("classes.import_service.sync_legacy_cms", return_value=0):
            client.post(URL, data=data)
        assert ScheduledJobState.objects.get(task_key="send_class_reminders").enabled is True


def describe_a_row_that_no_longer_exists():
    def it_saves_nothing_and_says_so_above_the_cards(client: Client):
        _superuser(client)
        data = _settings_post(_disabled_keys=("send_class_reminders",))
        data["jobstates-0-id"] = "999999"
        response = client.post(URL, data)
        assert response.status_code == 200
        html = response.content.decode()
        assert "data-unmatched-row-errors" in html
        assert "Select a valid choice" in html
        assert ScheduledJobState.objects.get(task_key="send_class_reminders").enabled is True

    def it_shows_no_row_error_on_a_clean_load(client: Client):
        _superuser(client)
        html = client.get(URL).content.decode()
        assert "data-row-errors" not in html
        assert "data-unmatched-row-errors" not in html


def describe_frequency_picker():
    def _options(html: str, key: str) -> list[tuple[str, bool]]:
        """The (value, selected) options of ``key``'s frequency dropdown."""
        select = re.search(rf'<select name="jobstates-{_index_of(key)}-cadence"[^>]*>(.*?)</select>', html, re.S)
        assert select is not None, f"no frequency dropdown for {key}"
        return [(value, bool(sel)) for value, sel in re.findall(r'<option value="([^"]*)"( selected)?>', select[1])]

    def it_offers_every_job_its_frequencies_starting_at_its_own(client: Client):
        _superuser(client)
        html = client.get(URL).content.decode()
        for job in SCHEDULED_JOBS:
            if job.cadence == Cadence.EXTERNAL:
                continue
            options = _options(html, job.key)
            assert [value for value, _sel in options] == list(job.cadence_choices), job.key
            assert [value for value, sel in options if sel] == [job.cadence], job.key

    def it_labels_the_five_frequencies_as_the_ticket_names_them(client: Client):
        _superuser(client)
        html = client.get(URL).content.decode()
        for label in (
            "Every 15 minutes",
            "Hourly",
            "Daily (~6 AM PT)",
            "Weekly (Mon ~6 AM PT)",
            "Monthly (1st, ~6 AM PT)",
        ):
            assert f">{label}</option>" in html

    def it_gives_the_always_on_jobs_a_dropdown_but_no_switch(client: Client):
        _superuser(client)
        html = client.get(URL).content.decode()
        index = _index_of("bill_tabs")
        assert f'name="jobstates-{index}-cadence"' in html
        assert f'name="jobstates-{index}-enabled"' not in html

    def it_keeps_the_airtable_pull_on_its_own_schedule_with_no_dropdown(client: Client):
        _superuser(client)
        html = client.get(URL).content.decode()
        assert f'name="jobstates-{_index_of("airtable_pull")}-cadence"' not in html
        assert '<span class="pl-automation-schedule" data-schedule="airtable_pull">Nightly ~3 AM</span>' in html

    def it_saves_the_admins_pick(client: Client):
        _superuser(client)
        client.post(URL, data=_settings_post(**{f"jobstates-{_index_of('process_discord_removals')}-cadence": "daily"}))
        assert ScheduledJobState.objects.get(task_key="process_discord_removals").cadence == "daily"

    def it_saves_a_pick_for_an_always_on_job_without_pausing_it(client: Client):
        _superuser(client)
        response = client.post(URL, data=_settings_post(**{f"jobstates-{_index_of('bill_tabs')}-cadence": "hourly"}))
        assert response.status_code == 302
        row = ScheduledJobState.objects.get(task_key="bill_tabs")
        assert (row.cadence, row.enabled) == ("hourly", True)

    def it_saves_the_jobs_own_frequency_as_blank(client: Client):
        ScheduledJobState.objects.sync_registry()
        ScheduledJobState.objects.filter(task_key="sync_discord_guild_roles").update(cadence="hourly")
        _superuser(client)
        key = f"jobstates-{_index_of('sync_discord_guild_roles')}-cadence"
        client.post(URL, data=_settings_post(**{key: "always"}))
        assert ScheduledJobState.objects.get(task_key="sync_discord_guild_roles").cadence == ""

    def it_leaves_every_default_unchanged_on_a_plain_save(client: Client):
        _superuser(client)
        client.post(URL, data=_settings_post())
        assert ScheduledJobState.objects.cadences() == {}

    def it_carries_the_existing_removals_pick_through_the_page(client: Client):
        ScheduledJobState.objects.sync_registry()
        ScheduledJobState.objects.filter(task_key="process_discord_removals").update(cadence="daily")
        _superuser(client)
        html = client.get(URL).content.decode()
        assert ("daily", True) in _options(html, "process_discord_removals")
        client.post(URL, data=_settings_post())
        assert ScheduledJobState.objects.get(task_key="process_discord_removals").cadence == "daily"

    @pytest.mark.parametrize("pick", ["yearly", "external", "<script>"])
    def it_refuses_a_frequency_the_job_does_not_offer(client: Client, pick: str):
        _superuser(client)
        key = f"jobstates-{_index_of('process_discord_removals')}-cadence"
        response = client.post(URL, data=_settings_post(**{key: pick}))
        assert response.status_code == 200
        assert "Select a valid choice" in response.content.decode()
        assert ScheduledJobState.objects.get(task_key="process_discord_removals").cadence == ""

    def it_refuses_a_save_that_leaves_the_frequency_out_and_keeps_the_pick(client: Client):
        ScheduledJobState.objects.sync_registry()
        ScheduledJobState.objects.filter(task_key="sync_discord_guild_roles").update(cadence="hourly")
        _superuser(client)
        data = _settings_post()
        del data[f"jobstates-{_index_of('sync_discord_guild_roles')}-cadence"]
        response = client.post(URL, data=data)
        assert response.status_code == 200
        assert "data-row-errors" in response.content.decode()
        assert ScheduledJobState.objects.get(task_key="sync_discord_guild_roles").cadence == "hourly"

    def it_refuses_a_frequency_the_job_excludes(client: Client):
        _superuser(client)
        key = f"jobstates-{_index_of('send_class_reminders')}-cadence"
        response = client.post(URL, data=_settings_post(**{key: "hourly"}))
        assert response.status_code == 200
        assert ScheduledJobState.objects.get(task_key="send_class_reminders").cadence == ""

    def it_refuses_a_non_admin_pick(client: Client):
        from django.contrib.auth.models import User

        User.objects.create_user(username="plain", email="plain@x.com", password="p")
        client.login(username="plain", password="p")
        data = jobstate_formset_post()
        data[f"jobstates-{_index_of('sync_discord_guild_roles')}-cadence"] = "hourly"
        response = client.post(URL, data=data)
        assert response.status_code == 403
        assert ScheduledJobState.objects.get(task_key="sync_discord_guild_roles").cadence == ""

    def describe_the_schedule_label():
        def it_keeps_a_text_label_only_where_there_is_no_menu(client: Client):
            _superuser(client)
            html = client.get(URL).content.decode()
            assert re.findall(r'data-schedule="([^"]+)"', html) == ["airtable_pull"]

        def it_follows_the_chosen_frequency_in_the_menu(client: Client):
            _superuser(client)
            key = f"jobstates-{_index_of('sync_discord_guild_roles')}-cadence"
            client.post(URL, data=_settings_post(**{key: "hourly"}))
            html = client.get(URL).content.decode()
            assert [value for value, sel in _options(html, "sync_discord_guild_roles") if sel] == ["hourly"]
