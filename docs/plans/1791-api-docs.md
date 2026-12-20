# Spec: API docs foundation (#1791, classes API part 1 of 7, epic #1790)

### User story
As someone building a frontend for Past Lives classes, when I start, I would like one page that lists every API endpoint with its fields, auth and examples, plus a guide to building a frontend on it. Currently, the API at `/api/v1/` exists but nothing describes it; the only way to learn it is to read the Python.

### Summary
The portal's REST API gets a published OpenAPI schema, a docs page at /api/v1/docs/, and a written guide to building a frontend on it.

### Goal
Part 1 of the classes API epic. Every later part documents itself into what this part sets up, so the docs never trail the code. Without it, Morlock (or anyone) has to read `membership/api_views.py` to know what a field means.

### Current behavior
- `plfog/api_urls.py` registers eight viewsets on a `DefaultRouter`; DRF's browsable API (`tests/api/browsable_api_spec.py`) is the only description, and only for a logged-in session.
- No OpenAPI library is installed; `uritemplate` is present only as a Google client dependency (`requirements.txt:249`). No API guide exists under `docs/`.
- `REST_FRAMEWORK` in `plfog/settings.py` sets token and session auth, `IsAuthenticated` and 50 per page; it sets no `DEFAULT_SCHEMA_CLASS`.

### Expected behavior
- `GET /api/v1/schema/` returns an OpenAPI 3 document for the whole API; `GET /api/v1/docs/` renders it as a readable page (Swagger UI or Redoc). Both are public, so a frontend developer can read them before they have a token.
- Each endpoint in the schema has a one line description, its auth (none, any member's token, or an admin token), its fields with types, and its paging.
- `docs/api/README.md` is the frontend guide: how to get a token (filled in by part 3), how auth and paging work, how sign-up hands off to the portal's register page, and a worked example that fetches and renders data. Later parts each add their section.
- The docs page links to the guide on GitHub.

### Acceptance criteria
- [ ] `GET /api/v1/schema/` returns valid OpenAPI 3 (a spec validates it) for every route in `plfog/api_urls.py`, without a login.
- [ ] `GET /api/v1/docs/` returns 200 without a login and renders the schema.
- [ ] Every existing endpoint's schema entry names its permission: a spec walks the schema and fails on an operation with no description.
- [ ] Generating the schema raises no warnings (`manage.py spectacular --fail-on-warn` or equivalent runs in a spec).
- [ ] `docs/api/README.md` exists with sections for auth, tokens (placeholder until part 3), paging, the sign-up handoff, and a worked fetch example.
- [ ] The schema and docs routes expose no data: the schema describes shapes only.
- [ ] Specs cover: schema validity, both routes public, every operation described, no schema warnings.

### Area
REST API: settings, URL routes, schema annotations on the existing viewsets, a new docs folder.

### Constraints
- **Why a new requirement** (`requirements.in` is a protected surface): add `drf-spectacular`. DRF's own `rest_framework.schemas` OpenAPI generator is in maintenance and documents serializers poorly; a hand-written schema would drift from the code on the first change. drf-spectacular builds the schema from the serializers and viewsets themselves, so the docs move with the code. Pin it in `requirements.in` and recompile `requirements.txt`.
- Static assets for the docs page come from drf-spectacular's sidecar or the CDN its settings name; match whatever the CSP in `plfog/settings.py` already allows, and say which in the PR.
- No behavior change to any existing endpoint.

### Out of scope
- Any classes endpoint (parts 2 to 7).
- The token screen (part 3).
- Generated client libraries.

### Notes
Recommended: `drf_spectacular.openapi.AutoSchema` as `DEFAULT_SCHEMA_CLASS`, `@extend_schema` on the custom `@action`s, and `SPECTACULAR_SETTINGS` with the title "Past Lives Member Portal API" and a `TokenAuthentication` security scheme.

