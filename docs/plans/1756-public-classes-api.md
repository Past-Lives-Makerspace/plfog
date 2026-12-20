# Spec: public, read-only classes API (#1756, classes API part 2 of 7, epic #1790)

### User story
As the person who designs pastlives.space, when I build the website's Classes section, I would like to read every open class, its dates, price and photos from the member portal, so I can lay the pages out however I want while sign-up, payment and scheduling stay in the portal. Currently, the website's class cards are built by hand, and only the homepage carousel reads live data, from a feed that holds 24 classes and a few card fields.

### Summary
A public, read-only classes API, so pastlives.space can draw its own class pages from the portal's live data and send every sign-up to the portal.

### Goal
Today, putting classes on pastlives.space means either hand-copying them, which goes stale as soon as a class fills, moves or gets added, or linking out to the portal's own catalog, whose design the website can't control. Morlock wants full creative control of the public front end without rebuilding registration, payment, waitlists or Eventbrite sync, which the portal already does well. A read-only API splits it cleanly: the website owns the look, and the portal stays the one source of truth for what is on offer and the one place money changes hands.

### Current behavior
- `classes/feed.py` serves `GET /classes/feed/open.json`, built for the homepage carousel only (spec: plm-website `specs/classes-feed.md`). It is capped at 24 entries (`FEED_LIMIT`, line 23), returns one entry per class (its soonest open run, through `catalog_key`), and carries only `title`, `url`, `image`, `image_alt`, `image_position`, `starts_at`, `sessions`, `flexible` and `category` (`_entry`, lines 38-55). It has no description, price, spots left, session list, instructor, gallery or register link. CORS allows the three pastlives.space and Squarespace origins (`FEED_ORIGINS`, lines 27-33), with a 5 minute public cache.
- The token-authenticated REST API at `/api/v1/` (`plfog/api_urls.py`) has no classes endpoints, and its default permission is `IsAuthenticated` (`plfog/settings.py` `REST_FRAMEWORK`, lines 327-337), so a browser on pastlives.space can't use it.
- The public class page (`templates/classes/public/detail.html`, view `public_class_detail`) already shows, to anyone: title, subtitle, description, category and guild, hero photo and focus, every session, price (`price_cents`) and sale banner, spots remaining per run, registration cutoff, minimum sign-ups, instructor public names, prerequisites, materials included and to bring, safety requirements, a book-any-time note, and each run's register link (`register_path`). Everything the API needs is already public.
- `ClassOffering.objects.registration_open()` (`classes/models.py:993`) already holds the "open for sign-up" rule (published, public, not demo, first session still ahead and before its cutoff, a flexible window still open).
- Workaround: the website team copies class cards into Squarespace by hand (`plm-website/pages/classes.html`).

### Expected behavior
pastlives.space fetches classes from the portal in the visitor's browser and draws them in its own design. The API is read-only, needs no login or token, and returns only what the portal's public class pages already show. Every "Sign up" button on the website goes to the portal's existing register page for that run, so checkout, payment, waivers, the "How did you hear about us?" question, gift orders, waitlists and Eventbrite seat sync work exactly as they do today.

The API answers four questions:
1. **What can I sign up for?** Every class open for sign-up (no 24 cap), with card fields, filterable by category, and paged if long.
2. **Tell me everything about this class.** One class by its public slug: description, photos (hero and gallery with alt text and focus), category and guild, instructors' public names and profile links, prerequisites, materials, safety notes, and every open run with its sessions, price, sale price, spots left (or sold out, or waitlist open), registration cutoff and its absolute register URL.
3. **What categories are there?** Name, slug, guild, hero photo, and how many open classes each has.
4. **Who teaches?** Instructors' public names, bios and photos as the public instructor page already shows them, with their open classes.

### Acceptance criteria
- [ ] `GET` on the open-classes list returns every class open for sign-up per `registration_open()`, one entry per class as the catalog groups it, dated classes soonest first and book-any-time classes after, with no 24-entry cap; `?category=<slug>` filters it; it pages past 50.
- [ ] `GET` on a class by its public slug returns the fields named under Expected behavior, including every open run with its sessions (ISO 8601 with Pacific offset), price and sale price in cents, spots left, sold out or waitlist state, registration cutoff and an absolute register URL; a class with no open run still returns its details with an empty run list; an unpublished, private or demo class returns 404.
- [ ] `GET` on categories and on instructors return the fields under Expected behavior; an instructor with no public profile is left out.
- [ ] No field appears that the public class, category or instructor pages do not already show: no email, phone, Instagram handle or other contact, no sign-up names, no counts beyond spots left, no draft or admin-only text. A spec asserts the exact key set of each response.
- [ ] Every endpoint works with no login and no token, allows only GET and HEAD, sends `Access-Control-Allow-Origin` for the pastlives.space origins and the Squarespace editor preview, varies on Origin, and is publicly cached for 5 minutes like the existing feed.
- [ ] Register URLs keep the visitor's source: a register link opened from pastlives.space records the website as the source on the registration (`came_from_site` / `came_from_*`), as a link from the portal's own pages does today.
- [ ] The existing `/classes/feed/open.json` keeps answering the homepage carousel unchanged (it can be served from the same code).
- [ ] A short page in the repo's docs says what each endpoint returns, with one example response each, so the website can be built from it without reading the code.
- [ ] Specs cover: the open, closed, private, demo and flexible cases; the category filter; paging; 404s; the key set; CORS for an allowed and a foreign origin; the read-only methods.

### Area
Classes: the public catalog and class pages, instructor and category pages, the existing open-classes feed, cross-site (CORS) responses and caching, and registration source attribution.

### Constraints
- Read-only and public: no writes, no token, no login. Purchase, seats and scheduling stay on the portal's existing register pages; the API never takes an order.
- Serves the public classes surface only (`request.surface`, STANDARDS.md §5), like the existing feed.
- Built on `registration_open()` and `catalog_key` so "what is open" has one definition across the catalog, the feed, the homepage and the API.
- No migration expected: every field already exists.
- Silent: no email, no Discord, no notifications.
- Public data only, as the existing feed's docstring says (`classes/feed.py` lines 3-5). Instructor contact details never appear (a class post's Instagram handle is for captions, not this API).

### Out of scope
- Buying, reserving or joining a waitlist through the API, or an embedded checkout on pastlives.space. Sign-up stays on the portal's register page. An embedded checkout widget, like #1212 does for tours, is a possible follow-up.
- Redesigning the portal's own catalog pages.
- Building the pastlives.space pages themselves. That is website work (plm-website), done once this ships.
- Past classes, a class archive, or reviews.
- Tours, memberships, events or orientations; this is classes only.

### Notes
- Related: #1602 (one page per class with all its dates; the detail endpoint should follow the same grouping), #1212 (tours through an embedded widget on pastlives.space), #1260 (one permanent page per class), the journey-tracking work in #1692 (source attribution on register links).
- Implementation, recommended: plain Django JSON views in `classes/` beside `classes/feed.py`, sharing its CORS and cache helpers, rather than DRF viewsets under `/api/v1/`. That API's default is token-only, and these are anonymous, cross-origin, cache-friendly reads. Paths like `/classes/api/v1/classes/`, `/classes/api/v1/classes/<slug>/`, `/classes/api/v1/categories/`, `/classes/api/v1/instructors/`, versioned so the website can rely on them.
- A `Cache-Control` of 5 minutes keeps a busy website to one query per visitor per 5 minutes per endpoint, matching `FEED_MAX_AGE`.

| Relevant file | Why |
|---|---|
| `classes/feed.py` | The existing public feed: CORS origins, caching, card fields |
| `classes/urls.py:45` | Where the feed is routed; new routes go beside it |
| `classes/models.py:993` | `registration_open()`, the one open-for-sign-up rule |
| `classes/grouping.py` | `catalog_key`, one entry per class |
| `templates/classes/public/detail.html` | What a class page shows publicly, so what the API may show |
| `classes/marketing.py` | How a registration's source is named (`came_from_*`) |


## Decision from the epic (comment on #1756)
This is now part 2 of 7 of the classes API epic #1790. One decision for the build: the public routes live under the one documented API at `/api/v1/classes/...` (no token needed, CORS for the same origins `classes/feed.py` allows), rather than a separate `/classes/api/v1/`, so the docs page from #1791 covers everything in one place. The feed at `/classes/feed/open.json` stays as it is.

