# plfog Standards

How code in this repo is built and tested, and the traps that have cost real time, for every contributor, human or agent. Templates and CSS: `FRONTEND.md`. Domain language: `CONTEXT.md`. Help Center guides: `docs/HELP_AUTHORING.md`. Issues and pull requests: `CONTRIBUTING.md`. Tool settings live in `pyproject.toml` and the pre-push hook enforces ruff and mypy; this file carries what no config says.

## 1. Principles

- **Fat models, skinny views.** Business logic lives in models and managers; views only parse the request, call a model method and respond.
- **Fail loudly.** Raise on unexpected values: `dict[key]`, not `dict.get(key, default)`. Silent fallbacks hide bugs for weeks.
- **Explicit over implicit.** Configuration comes from clearly named environment variables (`plfog/settings.py`), with no magic defaults.
- **Type everything.** Every function is fully annotated, including `-> None`.

## 2. Where Logic Lives

| Concern | Home |
|---|---|
| HTTP in and out | View: parse the request, call a model method, return a response |
| Input validation | Django form (DRF serializers only serialize) |
| One object's behaviour | Model method or property (`membership.renew()`, `membership.is_active`) |
| Filtering, aggregation across rows | Manager or queryset (`Membership.objects.active()`) |
| Orchestration across models | Service module (`services.py`) |

A view that reads `request.data`, checks dates, sets fields and sends mail is wrong; the same flow is a form's `clean_*`, a model's `renew()` and a three-line view. Prefer model methods to signals; use a signal only when the sender must not know about the receiver.

**After save side effects go on the durable task queue.** New work that runs after a save (a Discord post, an email fan out, a call to an external API) is a task enqueued once the transaction commits, never a new `core.deferred.defer` call: a `defer` thread dies with every redeploy, and a queued task waits for the worker instead. Arguments are JSON ids, never model instances, and a task must be safe to run twice. Existing `defer` callers move over one at a time. The rules are in `core/tasks.py`, the reasons in `docs/adr/0003-durable-task-queue.md`.

```python
from django.tasks import task

from core.tasks import enqueue_on_commit


@task
def announce_event(event_id: int) -> None:
    event = CommunityEvent.objects.get(pk=event_id)
    ...  # check what was already sent before sending


enqueue_on_commit(announce_event, event.pk)  # in the model method that saved it
```

A spec runs the task through `django_capture_on_commit_callbacks(execute=True)`; under pytest the immediate backend runs it at that point, with no worker.

## 3. Models

- `TextChoices` for every choice field, `help_text` on every field, `default=dict` (never `{}`), and a meaningful `__str__`.
- `UniqueConstraint`, not `unique_together`. Partial indexes (`condition=Q(...)`) for filtered queries. Index and constraint names are capped at 30 characters (`models.E034`).
- `@property` for cheap derived data; a method for anything expensive or with side effects.
- Avoid N+1 queries: `select_related` / `prefetch_related` wherever a loop touches a relation.
- Soft delete, where a model has it, is a `deleted_at` field with an `objects` manager that filters it out and an `all_objects` manager that does not.
- **Migrations:** one per logical change; hand-edit one only with its dependency graph in view. A data migration must include a real reverse function; `RunPython.noop` as the reverse needs explicit approval.
- **Migration specs:** a data migration's spec ships in the PR that adds the migration, and is deleted once the migration has run in production. After that it only proves history again on every run.

## 4. Errors

Re-raise `DoesNotExist` as a domain error in model and service code (`raise ValueError(f"No record for '{email}'")`), and as a 404 in views. Prefer a named domain exception (`class InsufficientStockError(Exception)`) to a generic one.

## 5. Permissions and Security

- **Every view checks who may use it, reads included.** Access is `Member.fog_role` (the tier) plus scoped `AdminCapability` grants read through `Member.has_admin_capability(...)`. Views enforce them with the decorators in `hub/view_as.py` (`fog_admin_required`, `classes_review_access_required`, `refund_authority_required` and siblings), the helpers in `membership/permissions.py`, or `classes/access.py` for a class. A spec proves who is refused.
- **Surfaces.** `SurfaceMiddleware` (`core/middleware.py`) sets `request.surface`: `members`, `public` (the classes host) or `tours`, and a member-only path 404s on the public host. A view meant for the public host gets a spec for what it shows there.
- **CSRF stays on.** `csrf_exempt` only for a request that authenticates itself: a signed webhook, or a token in the URL.
- **HTML a person typed** is cleaned by `core/html_sanitize.py` (`sanitize_rich_html`); never `|safe` or `mark_safe` on it raw.
- **Rate limits.** A public endpoint that sends email or creates rows counts attempts with `core/abuse_limits.py`; login codes use allauth's `ACCOUNT_RATE_LIMITS`.
- **The repo is public.** Secrets live in environment variables or the database, never in the repo, and no code, fixture, spec, migration, fragment or PR text carries a real member's name, email or production data.

## 6. Types and Docstrings

Annotation-only imports go under `if TYPE_CHECKING:`; a runtime import that would be circular goes inside the function. Anything non-obvious gets a Google-style docstring (`Args:`, `Returns:`, `Raises:`).

## 7. Tests

- Specs use pytest-describe: `describe_*` blocks nesting `it_*` functions, in `*_spec.py` files under `tests/<app>/` (older ones sit in an app's `spec/` folder).
- **Only `describe_*` nests.** `context_*` is not a collected prefix, so an `it_*` inside a `context_*` block silently never runs. Use `describe_when_...` for conditions.
- factory-boy for all test data, `respx` for HTTP mocking. Mock only external services; specs run against real models and the database. Shared fixtures go in `conftest.py`, scoped ones in the describe block.
- Every change ships its specs; CI holds the changed lines to 98% covered, branches included. Mutation testing is off until a runner that works on Django code is proven (#931). A skip or a `pragma: no cover` / `no mutate` needs a maintainer's explicit approval.

## 8. Testing Traps

- **Judge a run by pytest's own result.** `pytest ... | tail` returns `tail`'s exit code, so a failing run reads as success. Redirect to a file and check `$?`, or read the `N passed, M failed` line, and commit only after that.
- **Changelog words in a page.** Until #1436 every page carried the whole changelog; now a page carries an empty container and the entries load from `changelog_pages` on open, so page HTML holds no changelog text. Other places still repeat a fragment's words (the Spotlight's latest update, What's New), so anchor assertions on markup (a class, an id, a URL) or on factory strings no changelog could contain. The New! badge (#1007) is the same trap from inside a label: a fragment in the window naming `guild.orientations` puts `<span class="pl-new">` inside the Orientations tab, so `>Orientations</button>` stops matching for a month. Anchor on the element's attribute (`@click="section = 'orientations'">Orientations`), or patch `plfog.version.CHANGELOG`. In a Playwright spec the badge joins the accessible name ("Orientations New!"), so `name="Orientations", exact=True` is the same trap; write `name=exact("Orientations")` from `tests/e2e/names.py`, which matches the whole name with or without the badge.
- **Coverage.** The CI gate is `fail_under = 98`. A full local run can pass every test and still exit 1 on the total (about 93%) because some markers are deselected locally; in CI the `affected` check holds the lines a PR changes to 98% (diff-cover, branches included) and the nightly full run holds the total, so locally read the table for the files you changed.
- **A spec that needs PostgreSQL is marked, never skipped inline.** SQLite writes no `FOR UPDATE` and has no `pg_*` functions, so a spec that asserts a row lock or provokes a real race carries `@pytest.mark.postgres_only`. The root `conftest.py` skips it, with the reason, on any other database, so the SQLite spec shards (`affected` and the nightly full suite) stay green, and CI's `postgres-only` job runs `pytest -m postgres_only` on PostgreSQL 18. Locally: `DATABASE_URL=postgres://... pytest -m postgres_only --no-cov --create-db`.
- **Browser-writing e2e specs flake on SQLite** (`database table is locked`). CI runs e2e on PostgreSQL (`.github/workflows/playwright.yml`); reproduce there before suspecting the product: `DATABASE_URL=postgres://... pytest -m e2e --no-cov -o addopts="" tests/e2e/<file>.py`.
- **A spec must pass on every day it runs.** Seed data anchored to this week's Monday (`today - timedelta(days=today.weekday())`), to "the next Saturday", or to a fixed month and day (`date(year, 12, 22)`) lands behind today on some days, so an assertion on what is upcoming passes Monday's CI and fails Wednesday's (#1337). Freeze the clock (`patch("django.utils.timezone.now", return_value=...)`) when the spec is about a particular day, or seed far enough ahead of `timezone.localdate()` that every seeded day stays ahead and open that week (My Hours takes `?week_offset=`). Never loosen the assertion to a count to get past it.
- **pytest does not run Django system checks; CI does.** Run `python manage.py check` after any model or migration change.

## 9. Pull Requests

- Issues and PRs follow `CONTRIBUTING.md`: a 160-character summary, the four-part description, at most 300 words, pictures for visible changes. Every PR adds one `changelog.d/` fragment or carries the `no-changelog` label (`changelog.d/README.md`).
- A PR in a conflicting state gets no CI runs for new pushes, and nothing says so. Resolve the conflict and the next push runs CI.
- After rebasing onto `main`, check migration numbering (`python manage.py makemigrations --check`); renumber past new arrivals and repoint `dependencies`.

## 10. Deploys

- Production runs on Render from `main`, and the Dockerfile `CMD` is the deploy: `migrate --noinput && seed_notification_templates --quiet && gunicorn`. Migrations apply while the previous release is still serving, so a migration must work with the old code: add before you remove, and prefer repairing data in a code path over a data migration that assumes the new code.
- **Dependencies are pinned.** Every build (Render, the Dockerfile, CI) installs `requirements.txt` or `requirements-dev.txt`, which hold exact `==` pins compiled from the ranges in `requirements.in` and `requirements-dev.in` (#1434). Edit only the `.in` files, run `make lock` (needs `uv`), and commit all four; the lint job recompiles and fails on any difference. Test and local-dev packages (Faker, respx, django-extensions) go in `requirements-dev.in` only, so production code must not import them. Dependabot opens the weekly upgrade PRs (`.github/dependabot.yml`).
- `render.yaml` is not linked to the Render service; a variable declared there never reaches production.
- **The task worker** (`core/tasks.py`) is a Render Background Worker on the same repo and Dockerfile as the web service, deploying from `main` like it, with the Docker command `python manage.py run_worker` in place of the `CMD` (`db_worker --no-reload` on the main thread plus Fog Bot's live Discord reaction listener on a daemon thread, `core/discord_gateway.py`, #1270); `--no-reload` because the reloader follows `DEBUG`, which is on whenever `DJANGO_DEBUG` is unset. It needs the same environment variables as the web service (`ENVIRONMENT` included); `render.yaml` carries it as a commented entry only. It runs no migrations; the web service does, so the worker can run new code on the old schema for a moment, and tasks enqueued by the previous release run on the new code: a task keeps accepting the arguments its last release enqueued. With no worker the web service still works and tasks wait in the table; the 15 minute `check_task_queue` job alerts the Webmasters when one has waited over 10 minutes past when it was due, or has run over an hour (it marks one running over 6 hours failed, and an automation run still RUNNING past its job's timeout). Locally, run `make worker` beside `make server`.
- Deploys do not run `seed_help_center` or `seed_example_guild`. Changes to `membership/help_content.py` or `membership/example_guild.py` reach production only when someone runs those commands against it.

## 11. Domain Traps

- **Class review is one gate.** `ClassOffering.submit_for_review` opens a single gate: the Guild Lead when the category's guild has a lead, otherwise Admin (#1183). Whoever holds it publishes the class by approving it; a guild lead's approval opens no admin gate, so a pending guilded class has a `GUILD_LEAD` `ClassApproval` row and no `ADMIN` row. An admin may still approve any pending class early, which adds an `ADMIN` row and closes the open lead gate as approved. Classes published under the old two step review still carry both rows, so read approvals by what decided the class, never by assuming one row per role.
- **Two push channels.** Web push (VAPID; `PushSubscription`, `core/push.py`) reaches browsers and PWAs but never the Android app, whose WebView has no Push API. The app uses FCM (`core/fcm.py`, `FcmDevice`, `static/js/native-push.js`). `PushAdapter` in `core/events/channels.py` fans out to both. The Capacitor plugin ships in the app binary, so plugin changes need an app release (`mobile/README.md`).
- **Discord differs from its docs** (each verified in production):
  - A modal (type 9) must go through the REST callback `POST /interactions/{id}/{token}/callback`; an inline one is discarded and the member sees "didn't respond in time" (`_route_modal`, `core/events/discord_commands.py`).
  - A Label (type 18) description is capped at 100 characters, not 200; over it the whole modal is rejected (`modal_label()`, `core/events/discord_interactions.py`).
  - Poll messages can never be edited (520003), and a type 6 ack on a poll makes follow-ups fail silently; ack poll-adjacent clicks with an ephemeral type 5.
  - Server admins bypass command-permission denials; test as a non-admin.
- **Demo and example content.** `display_demo_classes` hides `demo-` slugs through two gates, `ClassOfferingQuerySet.public()` and `ClassSessionQuerySet.upcoming_public()` (the Discord digest reads the second); new public surfaces must use one. Demo categories are prefixed `[DEMO]` because `Category.name` is unique. The example guild stays free of `CommunityEvent` rows, because those reach the public calendar and Discord regardless of `is_active` (`membership/example_guild.py`).

## 12. Building Features

**Parity means the same surfaces.** "Make X work like Y" means reuse Y's screens, components and data shape by name, not a new design in Y's vocabulary. Any deviation from Y is a question for the maintainers.

**A feature registers its guidance key; the PR declares the level.** A member-facing feature has one entry in `core/guidance.py` (its title, where it lives, its steps, and any tour), keyed `<area>.<slug>` under `core.help_registry.KEY_PATTERN`. The PR's fragment names that key as `feature` and a `guidance` level (`none`, `link`, `shots`, `tour`), and the PR body's `**Guidance:**` line says the same level; CI holds the two together, holds `tour` to what the registry has and HEADs every shot a `shots` or `tour` fragment lists on the media bucket. A diff that adds a button, field, tab or flow to a template ships at `shots`, with the pictures taken to the standard frame; a screen change remakes its shots in the same PR. Nothing changes a Help Center article, not even a copy fix; only a #1009 retirement part touches `membership/help_content.py` or `static/help/`. `docs/GUIDANCE.md` is the contract.

## 13. Writing for Members

Member-facing copy (help guides, changelog entries, notices, emails) is read by hobbyist makers, not engineers. Short sentences, plain words, no lead-ins; a short numbered list beats a paragraph. Keep every fact and permission caveat ("guild leads only") while cutting. Check every sentence against merged code before it ships: can an ordinary active member do this today, or is there a second condition (a flag, a role, data that must exist, an object someone has to make) the sentence leaves out? The Help Center is frozen and is not edited (`docs/HELP_AUTHORING.md`).
