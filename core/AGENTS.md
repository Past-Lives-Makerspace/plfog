# core app

Site configuration, auth plumbing, notifications and push, scheduled jobs and the task queue, feedback requests, shared threads, guidance and search, usage logging.

## Models (`core/models.py`, selected)

| Model | Notes |
|-------|-------|
| `SiteConfiguration` | Singleton; `SiteConfiguration.load()` reads once per request (`SiteConfigurationScopeMiddleware`, first in `MIDDLEWARE`), every call outside a request. `save()` and queryset `update()` forget the cached copy. `door_code*` is set only through `set_door_code`; the repo is public, so no real code in code, migrations or tests |
| `Invite` | `Invite.create_and_send(email, invited_by)` makes an INVITED `Member` placeholder and sends the email. Signup gating on `registration_mode` (OPEN / INVITE_ONLY) is in `plfog/adapters.py` |
| `PushSubscription`, `FcmDevice`, `BiometricCredential` | Web Push, native push, app biometric sign in |
| `Notification`, `NotificationPreference`, `NotificationTemplate`, `EventDelivery` | In-app bell and delivery ledger |
| `ScheduledTaskRun`, `ScheduledJobState`, `AutomationAction` | Job runs; what a job did to one person, via `AutomationAction.record(key, ...)` (attaches the open run through `core.scheduled_jobs.current_run`). Shown at `hub.views.admin_automation_history` |
| `Announcement` | Home ticker (Spotlight). `body` sanitized by `sanitize_announcement_html`, at most `ANNOUNCEMENT_MAX_CHARS` visible characters. `Announcement.objects.live(now)`; `reorder(pks)` uses `bulk_update` so `updated_at` (and a member's closed ticker) holds. Shown, never sent. API: `SpotlightViewSet` at `/api/v1/spotlight/`, fog admins, through `hub.spotlight_forms.SpotlightApiForm` |
| `QueuedDiscordMessage`, `DiscordChannelCursor` | Discord @everyone or guild role pings awaiting review (job `queue_discord_pings`). Never live until approved; a discarded row stays so the message never returns. `approve` builds the `Announcement` and `GuildAnnouncement` rows directly so `notify_members` never runs. A row no longer waiting raises `QueuedMessageHandledError` |
| `PageView`, `PageViewWeek` | Usage log (below) |
| `PortalTokenCall` | One call to a portal page made with an API token (below) |
| `FeedbackRequest`, `FeedbackComment`, `FeedbackRequestPhoto` | Feedback inbox (below) |
| `MailchimpSeriesEntry` | A contact entered a Mailchimp series; unique on email and series |
| `FeatureSwitch`, `FeatureAccess` | A registry feature's state (`core/features.py`) and, for Admins and chosen people (#1815), its chosen members. Write both only through `core/feature_access.py` (`set_state`, `grant`, `revoke`), which Manage Features shares with the admin API (`FeatureViewSet` at `/api/v1/features/`, fog admins: `PATCH` a state, `POST people/` and `DELETE people/<member>/`). `features_for(request)` is the per visitor answer (`visitor_has`); `is_on` stays site wide for billing and the kiosk. `hub/feature_gate.py` refuses a chosen people feature's `Feature.pages` to everyone else |

## Feedback requests

- The sender is a `User`, not a `Member`. Comments are a shared thread; `is_from_staff` is derived.
- `add_comment` always tells the other side (`feedback.comment_added` to the sender, `feedback.member_replied` to Webmasters and the assignee, minus the author).
- `assign(assignee, actor)` is the one assignment rule (#1678), for the request page and the API: the same person again is a no-op, yourself saves silently, anyone else gets `feedback.request_assigned`. The assignee may open that request's page and comment (`hub.feedback_views._admin_or_assignee`); the inbox and every admin action stay admin only.
- `apply_admin_update` / `mark_live` emit `feedback.request_updated` once per move to a notifying status (Received never notifies). A move to Not planned or Not a bug needs a comment. General feedback is only Received or Closed; Backlog is for bug reports and feature requests.
- `CLOSED_STATUSES` and `is_closed` are the one closing rule. `FeedbackRequestQuerySet.open()` includes a closed request with an unseen member reply.
- `announce_live` (job `announce_live_requests`) tells senders of requests a shipped fragment lists in `requests`, once `/health/` reports that version; `live_notified_at` stops repeats.
- API `/api/v1/feedback/` (`core/api_views.py`, fog admins): `PATCH` through `apply_admin_update` and `assign` (`assignee`: a user id, or null), `POST <pk>/comment/` through `add_comment`. Reading does not mark seen.

## Shared thread (`core/threads.py`)

One conversation model for feedback requests, orientation bookings and equipment reservations. Each domain keeps concrete tables on the abstract `ThreadMessage` and `ThreadPhoto`, never a generic foreign key. A concrete model fills in `member_user_ids`, `member_side_name`, `staff_signature`, `_tell_member_side`, `_tell_staff_side`, `told_sentence`, optionally `after_write` / `after_remove`, and names its `THREAD_KIND` (resolved by `thread_message_model`).

- `post()` saves and tells the other side in one transaction, every time. `write()` saves and tells nobody (for a message riding on another action's notice).
- `edit()` and `remove()` tell nobody, lock the row first, and refuse an empty result (`EmptyMessageError`). Photo files leave storage after commit (`core.files.delete_files_after_commit`). `rewrite_notices` updates only bell rows stamped with the message's `NOTICE_PERIOD`.
- Who may edit or delete: `membership.permissions.can_change_message` (author or actual admin).
- Template `components/thread.html`; templates and CSS: `hub/AGENTS.md`, Conversation threads.

## Member lockout (`core/member_lockout.py`)

`lockout_reason(user)` returns `former`, `guest` or `suspended` (staff included), else None. It reads `Member.status`, never `User.is_active`. Three gates:

- `AdminRedirectAccountAdapter.pre_login` refuses sign in on the members surface only (book still works). A guest may sign in while `kiln_tickets_open` is on.
- `biometric_unlock` always refuses and revokes the credentials.
- `MemberLockoutMiddleware` never logs out (the cookie is shared with book). Members surface: everything redirects to `account_locked` except it, logout, `/static/` and `/health/`; a guest also gets `/kiln/` while `kiln_tickets_open`, `/hq/`, and `GUEST_EVENT_URL_NAMES`. A guest or former member also gets `hub_orientation_action`, the signed link in an orientation email (#1893). Book: only `settings.LOCKED_OUT_BOOK_PATH_PREFIXES`, because `MEMBER_ONLY_PATH_PREFIXES` is a blocklist.

## Login length (`core/login_sessions.py`)

A login lasts `settings.LOGIN_SESSION_AGE` (90 days) from the last visit (#1845). Django's `user_logged_in` signal starts it and `LoginSessionMiddleware` renews it at most once a day. Signed out visitors keep `SESSION_COOKIE_AGE` (two weeks). A login given any other length with `set_expiry` keeps it. The daily `clearsessions` job deletes expired rows.

## API tokens on portal pages (`core/portal_token.py`)

`Authorization: Token <key>` on any address outside `/api/` runs that page's own view as the token's person and answers in JSON (#1899). A new view or button needs nothing to be covered.

- Who: a user id in `PORTAL_TOKEN_USER_IDS` (environment variable, comma separated, blank means nobody) that also passes `IsFogAdmin` at the call. Else 403; an unknown token is 401. `/api/v1/` never reads the list.
- `PortalTokenMiddleware` sits directly inside `SessionMiddleware`. It takes the key off the request, drops every cookie, uses a session that is never saved, and sets the CSRF skip only after the token, list and admin rule passed. Every other middleware then runs as for a click. No answer sets a cookie, so what a view keeps in the session is gone at the next call.
- A token never becomes a login. A 403 for every token: `REFUSED_AREAS` (`/accounts/`, `/admin/`, `/auth/`, `/o/`), the token forms on Settings, and any write to `REFUSED_WRITES` (every password view, and deleting the account). `ADMIN_EMAIL_WRITES` (the sign in emails on Manage Members and Users) are refused when the account is an admin of any status or a superuser, and open for everyone else. A new route named for a password or an email fails `tests/core/portal_token_spec.py` until it is refused here or listed there as harmless; a page that signs someone in under another name must be added by hand.
- What a leaked token can still do: anything else its admin can, role changes included. It can make a member an admin, or take the role from an admin, change their sign in email and give it back; `/api/v1/members/<pk>/set-role/` changes roles too. The emergency stop is both of these: revoke the token on Settings > API, and clear the account from `PORTAL_TOKEN_USER_IDS`. Then read `PortalTokenCall` for what it did.
- Answers (`core/portal_answer.py`): `ok`, `status`, `messages`, `errors` by field, `redirect`, `page`. JSON, files and streams pass through.
- `ok` for a write, defined here and decided in `_was_done`:
  - `true`: the portal confirmed it. A success message with no warning beside it, or an empty 2xx answer with no message.
  - `false`, a 400: the portal refused it. An error message or toast; or a refused form or an error element on the page, with no success or warning message.
  - `null`, a 200: the portal did not say. A warning, an info message, a redirect without a message, or a page drawn again. Read `messages`, `redirect` and `page.text`, and check before sending it again.
  A 4xx or 5xx is always `false`. JSON a view sends itself passes through, so its status is the answer. A view that wants a token to know it worked leaves a success message.
- `core/form_refusals.py` wraps `full_clean` of forms and formsets, once, to know which were refused; it records only during a token request, and rows marked for deletion are skipped.
- `core/page_data.py` reads a page's title, text, links and controls with `html.parser`. An address set by Alpine (`:action`) is null.
- `GET /api/v1/actions/?q=` (`core/portal_actions.py`) lists every route a token can use, from the running URLconf, once per process. `IsPortalTokenAccount` and `refused` read the middleware's own rules (`refused_account`, `refused_area`, `refused_write_rule`); a new refusal goes there, never in the list. The guide for agents is `docs/api/README.md` (Portal actions).
- `core/action_fields.py` finds a view's field names by reading its source and its forms, never by running them. `fields_complete` is false wherever it cannot follow the request (a formset, a name built from a row's id). `require_POST` and a docstring make a view's row better; nothing else is needed.
- `PortalTokenCall` is the log, read only in Django admin: the row is written before the view runs and its status after. No values, token or query string; without the row nothing runs.

## Background work

- **Task queue (`core/tasks.py`)**: new after save work is a `@task` enqueued with `enqueue_on_commit(task, *ids)` (STANDARDS.md §2, `docs/adr/0003-durable-task-queue.md`). Arguments must be JSON; a failed enqueue alerts Webmasters and never fails the save. The worker is `run_worker` (`db_worker` plus the Discord reaction listener in `core/discord_gateway.py`). A failed task alerts through `alert_task_failed`. There are no retries: a task must be safe to run twice. Jobs `check_task_queue` (abandons tasks running over `ABANDONED_AFTER`, alerts failures, fails a `ScheduledTaskRun` still RUNNING past its job's `ScheduledJob.timeout` (`fail_overdue_runs`), and alerts when a ready task has waited over `LATE_AFTER`, 10 minutes) and `prune_task_results`. `enqueue_unless_waiting(task)` queues a no argument task only when no READY row of it waits, for work that covers everything at once. Under pytest it is `ImmediateBackend`.
- **`core/deferred.py`**: `defer(task, name=...)` runs on a thread after commit. Existing callers only; never add one. Each needs a database stamp and a cron backstop. Root `conftest.py` swaps in `run_inline`.
- **`core/healthchecks.py`**: `report_to_healthchecks()` wraps each Render cron command and pings `HEALTHCHECKS_PING_URL` (secret, blank pings nothing); `run.fail(...)` marks a caught failure. A failed ping never changes the run.

## Owed column drops

These fields left their models in state only (`SeparateDatabaseAndState`), because the release still serving during a deploy selects them (STANDARDS 10). Their columns stay until that release is gone; #1660 drops them:

- `membership_member`: the 19 `teaching_*` columns (membership `0319`)
- `core_siteconfiguration.general_calendar_url`, `core_userprofile.tour_status_checked_at` (core `0165`)
- `sell_sale.fee_wait_alerted_at` (sell `0006`)

Drop them the way classes `0127`, core `0165` and membership `0319` drop theirs: a `RunPython` that drops each column only where it exists, with a reverse that adds it back (SQLite has no `DROP COLUMN IF EXISTS`, and a test database may have lost it already). Until then, add a new field to one of these tables with plain `ADD COLUMN` SQL, as membership `0317` did, or a SQLite table rebuild drops the leftover columns.

## Usage log

`core.middleware.PageViewMiddleware` (last in `MIDDLEWARE`) writes one `PageView` per signed in full page 200 HTML GET (never htmx partials, static, `api/`, `/health/`, the kiosk or anonymous). It stores the view name only, never the path, ids or query string. A write failure is logged and swallowed. `rollup_page_views` folds finished weeks into `PageViewWeek`, then prunes raw rows after 90 days. Read by `hub/usage_views.py`, counts only.

## Mailchimp series tags (`core/mailchimp_tags.py`)

Six tags: `first-time-student` and `start-tour-series` start a series; `second-time-student`, `has-booked-tour`, `member`, `former-member` exclude. `ContactHistory.load(email)` reads bookings, valid tours (`TourBooking.COUNTS_AS_TOUR`) and member status; `sync_contact` writes all six in one tags-only POST (`update_member_tags`) that never creates or resubscribes anyone (404 is `NOT_IN_AUDIENCE`). A start tag goes out once per contact ever (`MailchimpSeriesEntry`), only for a class or tour after `launched_at()`, within `CATCH_UP_DAYS`. Migration `core.0152_mailchimp_tour_series_launch` has no operations and is the deploy marker: a squash must keep it. Task `sync_mailchimp_tags` is enqueued on commit by `Registration.save`, `TourBooking.save`, `Member.save` (`sync_member_mailchimp_tags`), `ClassOffering.cancel` and subscribes. Job `start_mailchimp_series` daily; `backfill_mailchimp_tags` (`--dry-run`) by hand, exclusion tags only. Every other tag is left alone.

## Report pages (`core/reports.py`)

What every report page shares (FRONTEND.md, Report Pages): `ReportPeriod` and `previous_window`, `delta`, the `Tile`, `SplitPart`, `RankRow` and `RankList` data, `steps` and `StepList` for a flow people leave part way, `report_months` for the month picker, and `core.forms.ReportPeriodForm`. Drawn by `templates/components/report/`. Used by `kiln/reports.py` and `hub/orientation_discounts.py`; each report sums its own figures.

## Guidance and search

- `core/guidance.py`: registry of feature keys (`docs/GUIDANCE.md`), import light for CI scripts. `registered(key)`, `title_for(key)`.
- `core/whats_new.py`: `whats_new_for(request)` is the one `WhatsNew` per request (`has_entries`, `shows_feature`, `mark_seen`, `show_payload`).
- `core/templatetags/guidance.py`: `{% new_badge "<key>" %}`, `{% whats_new_button "<key>" %}`. An unregistered key raises under `DEBUG`; `tests/hub/guidance_keys_spec.py` checks every template key.
- `core/search.py`: `index_for(request)` builds the viewer's index from guidance features, help keys (`core.help_registry.HELP_KEYS` with a `HelpPage`, else in `NO_PAGE`) and Admin Tools cards (`tool_entries` reads `hub.views.tools_page`). A permission gated page names its predicate in `requires` (`GATES`), which alone decides. `ring_payload` rings only what the viewer may see. Matching runs in `static/js/search.js`, served by `hub_search_index`.
- `core/settings_search.py`: every admin setting field of the models in `MODELS` (else `NOT_MODELS`), unless internal or in `NOT_INDEXED`; `EDITORS` maps portal forms. Admin role only.
- `tests/core/search_coverage_spec.py` fails missing keywords, unplaced help keys, unindexed settings and tool cards with no entry.

## Entry points

- URLs: `core/urls.py` is the source. Notable names: `home`, `health_check`, `restart_login`, `account_locked`, `find_account`, `webpush_subscribe`, `fcm_register`, `biometric_unlock`, `notification_list`, `manage_activity`, `signage_player` (registered last).
- Admin views in `plfog/admin_views.py`: `invite_member` (`admin_invite_member`) and the member alias views.
- Management commands: `core/management/commands/`, scheduled through `core/scheduled_jobs.py` and `run_scheduled_tasks`.

## Specs

`tests/core/` and `core/spec/`.
