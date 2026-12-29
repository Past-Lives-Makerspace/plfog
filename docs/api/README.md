# Building a frontend on the Past Lives API

The member portal has a REST API at `/api/v1/`. This guide is for anyone building their own
frontend on it: a website section, a kiosk, a script. The reference for every endpoint, with
its fields, types and auth, is the docs page:

- **Docs page:** `https://members.pastlives.space/api/v1/docs/` (Swagger UI, no login needed)
- **Schema:** `https://members.pastlives.space/api/v1/schema/` (OpenAPI 3, YAML; add `?format=json` for JSON)

Both are generated from the code, so they always match what the API does. Neither returns any
data, only the shapes.

## Auth

Every operation on the docs page opens its description with its auth, in one of three forms:

| Auth line | Who can call it |
|-----------|-----------------|
| `Auth: none.` | Anyone, with no token. |
| `Auth: any member's token.` | Any signed in member's token. |
| `Auth: an admin token.` | A token whose account has the admin role (or a superuser's). |

Send a token in the `Authorization` header, with the word `Token` and a space before it:

```
Authorization: Token 0123456789abcdef0123456789abcdef01234567
```

A call with no token, or a token that is not allowed, answers `401` or `403` with a
`{"detail": "..."}` body. A token whose account the portal locks out (a Former, Suspended or
Guest member) answers `403` on every token operation, reads included, whatever its role: the
API refuses it exactly as the portal refuses that account every members page. A refused write answers `400` with the reasons by field, for example
`{"title": ["This field is required."]}`.

A token is a password: anyone who reads it acts as its account. Keep it out of any page the
public can load. Call token operations from a server or a script. A public page uses the
operations whose auth is `none`: the classes read under [Reading classes](#reading-classes).

## Tokens

An admin makes their own token on **Settings > API** in the portal (admins only; the tab does not
show to anyone else, or to an admin previewing as a member):

1. Open **Settings** and pick the **API** tab.
2. Press **Create Token**. The full key shows once, with a **Copy** button. Copy it then: once you
   leave the page, the tab shows only the token's last five characters and the date it was made.
3. Use it in the `Authorization` header as shown under [Auth](#auth).

The token's "..." menu has **Replace Token** (a new key; the old one stops working at once) and
**Revoke Token** (deletes it; any app using it gets `401` from then on). Each person has one token
at a time. A key that may have leaked is revoked or replaced there, not kept.

## Paging

Every list is paged, 50 rows at a time. A list answers:

```json
{
  "count": 120,
  "next": "https://members.pastlives.space/api/v1/guilds/?page=2",
  "previous": null,
  "results": [ ... ]
}
```

Ask for a page with `?page=<n>`. To read everything, follow `next` until it is `null`.

## Sign-up hands off to the portal

The API never takes a registration or a payment. Sign-up, waivers, payment, waitlists and
refunds stay on the portal, so a frontend links each class run's **Sign up** button to that
run's register page on the portal:

```
https://classes.pastlives.space/classes/<class slug>/register/<run id>/
```

The person finishes there, and the portal sends their confirmation as it always does.

## A worked example

This Node script (Node 18 or later, which has `fetch` built in) reads every guild with
your admin token, page by page, and renders them as an HTML list in `guilds.html`. The token and
data shown are made up.

```js
// guilds.mjs: run with  PL_TOKEN=<your token> node guilds.mjs
import { writeFile } from "node:fs/promises";

const API = "https://members.pastlives.space/api/v1";

async function allPages(url) {
  const rows = [];
  while (url) {
    const response = await fetch(url, { headers: { Authorization: `Token ${process.env.PL_TOKEN}` } });
    if (!response.ok) throw new Error(`${response.status} from ${url}`);
    const page = await response.json();
    rows.push(...page.results);
    url = page.next;
  }
  return rows;
}

const escape = (text) =>
  text.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

const guilds = await allPages(`${API}/guilds/`);
const items = guilds.map((guild) => `  <li>${escape(guild.name)}</li>`).join("\n");
await writeFile("guilds.html", `<ul>\n${items}\n</ul>\n`);
console.log(`Wrote ${guilds.length} guilds to guilds.html`);
```

Token operations are not readable from a browser page on another site: the API sends no
cross origin headers for them. Anything with a token runs on a server or in a script like this
one. A browser page reads the public classes instead, below.

An answer might look like this, with some fields left out here:

```json
{
  "count": 2,
  "next": null,
  "previous": null,
  "results": [
    { "id": 1, "name": "Example Woodshop Guild", "slug": "example-woodshop-guild", "is_active": true },
    { "id": 2, "name": "Example Ceramics Guild", "slug": "example-ceramics-guild", "is_active": true }
  ]
}
```

The exact fields of a guild are on the docs page under **guilds**. Escape text from the API
before it goes into HTML, as `escape` does above, so nothing in a name can run as markup.

## Reading classes

Four operations need no token and no login, so a page on pastlives.space can call them straight
from the visitor's browser:

| Operation | What it answers |
|-----------|-----------------|
| `GET /api/v1/classes/` | Every class open for sign up, one entry per class at its soonest open date: dated classes soonest first, then book-any-time ones. `?category=<slug>` keeps one Class Type's classes. |
| `GET /api/v1/classes/<slug>/` | One class: its description (sanitized HTML), photos, Class Type and guild, instructors, prerequisites, materials, safety notes, and `runs`, every date open for sign up with its sessions, price, sale price, seats left and `register_url`. A class with no open date has an empty `runs`; a draft, private or retired class is a `404`. |
| `GET /api/v1/classes/categories/` | Every Class Type, with its guild, photo and `open_classes`, how many classes are open in it. |
| `GET /api/v1/classes/instructors/` | Every instructor with a public page who teaches an open class: public name, photo, teaching bio and their open classes. |

They are lists paged like every other, return only what the portal's own public class pages
show (never an email, a contact link or who signed up), and answer only `GET` and `HEAD`. They
send `Access-Control-Allow-Origin` for `https://pastlives.space`, `https://www.pastlives.space`
and the Squarespace editor preview, and `Cache-Control: public, max-age=300`, so a class that
fills or closes leaves the website within five minutes. Times are ISO 8601 in Portland time
with the offset (`2027-01-16T10:00:00-08:00`), and prices are whole cents.

Every **Sign up** button goes to the run's `register_url`, the portal's register page for that
date (its waitlist when the date is full; `null` while the portal has sign up switched off). The
portal records pastlives.space as where the visitor came from, and keeps any `utm_*` and
`pl_*` tags the website adds to the link.

This page script lists the open woodworking classes. The data shown is made up.

```html
<ul id="classes"></ul>
<script>
  const API = "https://classes.pastlives.space/api/v1";

  const escape = (text) =>
    text.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const dollars = (cents) => `$${(cents / 100).toFixed(cents % 100 ? 2 : 0)}`;

  async function showClasses() {
    const response = await fetch(`${API}/classes/?category=woodworking`);
    if (!response.ok) throw new Error(`${response.status} from the classes API`);
    const page = await response.json();
    document.getElementById("classes").innerHTML = page.results
      .map((cls) => {
        const when = cls.flexible ? "Book any time" : new Date(cls.starts_at).toLocaleDateString();
        const price = dollars(cls.sale_price_cents);
        return `<li><a href="${escape(cls.url)}">${escape(cls.title)}</a>, ${when}, ${price}</li>`;
      })
      .join("");
  }

  showClasses();
</script>
```

An entry in that list looks like this:

```json
{
  "slug": "intro-to-woodturning",
  "title": "Intro to Woodturning",
  "subtitle": "Turn your first bowl",
  "url": "https://classes.pastlives.space/classes/intro-to-woodturning/",
  "image": { "url": "https://media.example.com/classes/bowl.jpg", "alt": "Intro to Woodturning", "position": "50% 40%" },
  "category": { "name": "Woodworking", "slug": "woodworking" },
  "instructors": ["Sam Example"],
  "price_cents": 9500,
  "sale_price_cents": 9500,
  "flexible": false,
  "flexible_window": "",
  "starts_at": "2027-01-16T10:00:00-08:00",
  "ends_at": "2027-01-16T13:00:00-08:00",
  "sessions": 1,
  "spots_left": 4,
  "sold_out": false,
  "open_runs": 2
}
```

Three slugs are reserved: `/api/v1/classes/categories/` and `/api/v1/classes/instructors/` always answer those lists, and `/api/v1/classes/manage/` is the admins' authoring list (below), so a class with any of those names as its slug cannot be read by it.

To draw a class's own page, read `/api/v1/classes/<slug>/` with the entry's `slug` and give each
of its `runs` a button to its `register_url`. The docs page has an example answer for every
operation, under **classes**.

## Authoring a class

An admin token writes classes under `/api/v1/classes/manage/`: the classes in every status, their
dates, their FAQ, and the registration questions every sign-up asks. Get the token from
**Settings > API** (see [Tokens](#tokens)) and call these from a server or a script, never a
public page: they answer only an admin token (`401` with none, `403` for any other), and send no
cross origin headers. Bodies are JSON, except the two photo uploads, which are multipart.

| Operation | What it does |
|-----------|--------------|
| `GET /api/v1/classes/manage/` | Every class in every status, newest first. `?status=draft` (or `pending`, `published`, `cancelled`, `archived`) and `?category=<slug>` narrow it. |
| `POST /api/v1/classes/manage/` | Creates a draft class. |
| `GET` or `PATCH /api/v1/classes/manage/<id>/` | Reads or changes one class. Fields you leave out keep their saved value. |
| `POST /api/v1/classes/manage/<id>/sessions/` | Adds a date: `starts_at` and `ends_at`. |
| `PATCH` or `DELETE /api/v1/classes/manage/<id>/sessions/<session id>/` | Moves or removes a date. |
| `POST /api/v1/classes/manage/<id>/faqs/` | Adds a question and answer at the end of the class's FAQ. |
| `PATCH` or `DELETE /api/v1/classes/manage/<id>/faqs/<faq id>/` | Changes or removes an FAQ row. |
| `POST /api/v1/classes/manage/<id>/faqs/reorder/` | Puts the FAQ in a new order: `{"ids": [...]}`, every row once. |
| `POST /api/v1/classes/manage/<id>/<step>/`, `DELETE /api/v1/classes/manage/<id>/` | Moves a class through its life: see [Publishing a class](#publishing-a-class). |
| `/api/v1/classes/manage/questions/` | The registration questions: `GET`, `POST`, and `GET`, `PATCH` or `DELETE` on `<id>/`, plus `POST reorder/`. |
| `PUT`, `PATCH` or `DELETE /api/v1/classes/manage/<id>/hero/` | Uploads, frames or removes the hero photo: see [Images](#images). |
| `POST /api/v1/classes/manage/<id>/images/`, `PATCH` or `DELETE .../images/<image id>/`, `POST .../images/reorder/` | Adds, describes, removes or orders gallery photos: see [Images](#images). |
| `PUT`, `GET` or `DELETE /api/v1/classes/manage/<id>/sale/` | Starts or changes, reads or ends the class's sale: see [Sales](#sales). |
| `GET /api/v1/classes/manage/<id>/registrations/` | The class's registrations and waitlist, read only: see [Registrations](#registrations). |
| `/api/v1/classes/manage/categories/` | The Class Types and their photos: see [Class Types](#class-types). |
| `/api/v1/classes/manage/discount-codes/` | The discount codes: see [Discount codes](#discount-codes). |

Every write is checked and saved exactly as the portal's admin class composer saves, so what the
composer refuses comes back as a `400` naming the field with the composer's own words, for example
`{"price_cents": ["Classes cost at least $1.00."]}` or, for a date that ends before it starts,
`{"non_field_errors": ["Session end time must be after start time."]}`. A field the class
cannot take, or a value of the wrong JSON type (a number where a date goes, one id where a list
goes), is a `400` too, and nothing is saved. The description takes the composer's HTML, cleaned the same way
(a `<script>` is dropped), or plain text kept as typed.

A few names differ from the portal's boxes: `category` and `also_listed_under` take Class Type
slugs (from `/api/v1/classes/categories/`), `instructors` takes member ids in order, `area` a
location id, `price_cents` whole cents, and `registration_cutoff_hours: null` turns the cutoff
off. Times are ISO 8601; a time sent with no UTC offset (`2027-01-16T10:00:00`) is read as
Pacific time, the space's own. A create needs `title`, `category`, `instructors` and `price_cents`, as the composer does;
the rest start where the composer starts them.

What the API does not do: a new class is a draft until it is submitted and published (see
[Publishing a class](#publishing-a-class)), and it is never put on Eventbrite. Answers for a class,
a date or an FAQ row are the whole class as saved, its `hero` and `images` included; a delete
answers `204`.

A registration question someone has already answered cannot be deleted: that `DELETE` answers
`409`. Send `{"is_active": false}` instead, which keeps its answers and stops Register asking it.

### Editing a live class

An admin token changes a published class exactly as the admin composer does, with no extra
guards, so a change reaches the people already signed up:

- Every field above can change, title, price, capacity and Class Type included. A live, public
  class renamed or redescribed is updated on the Public Google Calendar.
- Dates can be added, moved or removed, past ones and ones people hold seats on included. When
  the dates change, everyone holding a seat is emailed the new dates and the guild lead (the class
  administrators when the guild has none) is told,
  as the page does, and the people signed up before the change may cancel for a full refund.
- A second date added to a live single class nobody holds a seat in yet becomes its own run of
  the class, with its own seats; the class keeps its first date. Once someone holds a seat, the
  date is added to the class itself.
- Switching it to `flexible` removes its dates, as the composer does.
- Once its registration has closed, `minimum_signups` is locked: sending a different value is a
  `400`. A change that would close registration now while the class is under its minimum is
  refused too.
- Its Eventbrite listing is managed in the portal, on the class's Eventbrite tab.

This script, run from a server, makes a draft and gives it a date. The data shown is made up.

```js
const API = "https://members.pastlives.space/api/v1/classes/manage";
const headers = { Authorization: `Token ${process.env.PL_API_TOKEN}`, "Content-Type": "application/json" };

async function call(method, path, body) {
  const response = await fetch(`${API}${path}`, { method, headers, body: JSON.stringify(body) });
  const answer = response.status === 204 ? null : await response.json();
  if (!response.ok) throw new Error(`${response.status}: ${JSON.stringify(answer)}`);
  return answer;
}

const draft = await call("POST", "/", {
  title: "Intro to Woodturning",
  category: "woodworking",
  instructors: [42],
  price_cents: 9500,
  description: "<p>Learn the lathe from mounting a blank to the last cut.</p>",
});
await call("POST", `/${draft.id}/sessions/`, {
  starts_at: "2027-01-16T10:00:00-08:00",
  ends_at: "2027-01-16T13:00:00-08:00",
});
```

The same create with curl:

```
curl -X POST https://members.pastlives.space/api/v1/classes/manage/ \
  -H "Authorization: Token <key>" -H "Content-Type: application/json" \
  -d '{"title": "Intro to Woodturning", "category": "woodworking", "instructors": [42], "price_cents": 9500}'
```

It answers `201` with the class:

```json
{
  "id": 101,
  "status": "draft",
  "slug": "intro-to-woodturning-2026-12-20",
  "title": "Intro to Woodturning",
  "category": "woodworking",
  "also_listed_under": [],
  "instructors": [42],
  "price_cents": 9500,
  "capacity": 6,
  "minimum_signups": 1,
  "registration_cutoff_hours": 48,
  "sessions": [],
  "faqs": [],
  "...": "every other field the docs page lists"
}
```

### Images

A class has one hero photo, which the class page's banner and the catalog cards show, and a
gallery of up to 10 more. The routes run the class composer's own photo code, so a photo is
checked, stored and cleaned up as the portal's are:

| Operation | What it does |
|-----------|--------------|
| `PUT .../<id>/hero/` | Uploads the hero, replacing the one the class had. Multipart, the file in `image`. It starts with no crop box. |
| `PATCH .../<id>/hero/` | Sets the crop box, `hero_crop: {"x", "y", "w", "h"}` in the uploaded photo's pixels, and the catalog card's focal point, `card_focus: {"x", "y"}` in percent (null follows the banner). JSON. |
| `DELETE .../<id>/hero/` | Removes the hero; the cards fall back to the Class Type's photo. |
| `POST .../<id>/images/` | Adds a gallery photo at the end. Multipart, the file in `image`. Answers `201` with the photo. |
| `PATCH .../<id>/images/<image id>/` | Sets `alt_text` and `focus`, `{"x": 0 to 100, "y": 0 to 100}` or `{"x": null, "y": null}` for the centre. JSON. |
| `POST .../<id>/images/reorder/` | Puts the gallery in order, `{"ids": [...]}` with every photo once; the first is the cover. |
| `DELETE .../<id>/images/<image id>/` | Removes a gallery photo. |

The hero routes answer the hero, the gallery routes the photo (or the gallery, for a reorder),
with absolute addresses:

```json
{
  "image": "https://media.pastlives.space/classes/images/bowl.jpg",
  "cropped": "https://media.pastlives.space/classes/hero-crops/bowl-crop.jpg",
  "hero_crop": {"x": 0, "y": 120, "w": 1920, "h": 1080},
  "card_focus": {"x": 50, "y": 40}
}
```

`cropped` is the copy cut to the box, which the class page and the cards show; with no box they
show `image` whole. Uploads are shrunk to the portal's size and turned upright as they are stored,
and a replaced or removed photo's file is deleted, unless a copied class still shows it. A file
the composer refuses is a `400` under `image` with its words: none sent, too big
(for example `{"image": ["Image must be 10 MB or smaller."]}`) or not an image. An 11th gallery photo is a
`400` under `non_field_errors`. On a class listed on Eventbrite, a gallery change syncs the
listing's photos again.

```
curl -X PUT https://members.pastlives.space/api/v1/classes/manage/101/hero/ \
  -H "Authorization: Token <key>" -F "image=@bowl.jpg"

curl -X PATCH https://members.pastlives.space/api/v1/classes/manage/101/hero/ \
  -H "Authorization: Token <key>" -H "Content-Type: application/json" \
  -d '{"hero_crop": {"x": 0, "y": 120, "w": 1920, "h": 1080}}'

curl -X POST https://members.pastlives.space/api/v1/classes/manage/101/images/ \
  -H "Authorization: Token <key>" -F "image=@lathe.jpg"
```

## Publishing a class

An admin token moves a class from draft to live and on to its end with
`POST /api/v1/classes/manage/<id>/<step>/`. Each step runs the code the portal's button runs, so
it sends the same emails and makes the same Eventbrite sync, and answers with the class as it now
stands.

```
          submit               approve
  draft ──────────▶ pending ───────────▶ published ── cancel ──▶ cancelled
   │ ▲                                    ▲     │
   │ └─────────────── unpublish ──────────┼─────┘
   └──────────── publish (no review) ─────┘

  any status ── archive ──▶ archived ── restore ──▶ draft
```

| Step | From | What happens |
|------|------|--------------|
| `submit` | draft | Goes to its one reviewer: the guild lead when its Class Type's guild has one, else the admins, who are emailed. |
| `approve` | pending | An admin's approval: the class goes live, an open guild lead review closes, every instructor is emailed that the class is live. |
| `publish` | draft | Live with no review, as the admin composer's Publish. Nobody is emailed. |
| `cancel` | published, not yet happened | Everyone registered is emailed the `reason`, and paid site signups are refunded when asked (see below); every member gets the notice. |
| `unpublish` | published | Back to draft, quietly: registrations stand and nobody is emailed. Needs review again to go live. |
| `archive` | any | Out of every list and the catalog; nobody is told, registrations stay. |
| `restore` | archived | Back to draft, needing review again. |
| `duplicate` | any | A separate new draft class titled "(copy)", with the instructors, photos and FAQ and no dates. Answers `201` with the copy. |
| `duplicate-as-new-run` | any | A new draft run of the same class (same title and class card) with no dates. Answers `201` with the run. |
| `DELETE /api/v1/classes/manage/<id>/` | never registered | Deletes the class for good. Answers `204`. |

`publish`, `approve`, `cancel`, `unpublish` and `archive` also bring the class's Eventbrite listing
in line, as the portal does; a deleted class has its listing ended first. A new class is not on
Eventbrite; an admin puts it there on the class's Eventbrite tab. Members hear about a newly live
class from the portal's regular #classes post, not from the step itself.

A class must be ready before `submit`, `publish` or `approve`: a hero photo, a gallery photo, a
real description, a date ahead (or an open flexible window) and a capacity. Photos are added in the
portal. A class that is not ready answers `409` with each item it still owes:

```json
{
  "detail": "Not ready to submit: Add one gallery photo. Add at least one date.",
  "readiness": [
    {"label": "Gallery photo", "hint": "Add one gallery photo."},
    {"label": "Dates", "hint": "Add at least one date."}
  ]
}
```

Any other step its status does not allow answers `409` with the portal's words, for example
`{"detail": "Only published classes can be cancelled; got draft."}`.

`cancel` takes a body: `reason` (required, at most 300 characters, emailed to everyone registered)
and `refund_paid` (required; there is no default, so a cancel always says which):

- `true` is the Cancel class box's Refund all: every site signup paid by card or credit is
  refunded in full. An Eventbrite ticket, or money paid by hand, is not refunded by the cancel;
  it is left to the people who issue refunds.
- `false` refunds nothing; every paid signup is left to the people who issue refunds, to handle
  one by one from the roster.

Either way the people who issue refunds are told how many paid signups are left to them, and the
answer is the class with a `refunds` object saying what happened:
`"refunds": {"refunded": 4, "left_for_refunders": 1}`. A signup paid partly by card and partly
by hand can count in both numbers: its card part is refunded, its hand-paid part is left.

`refund_paid: true` needs refund authority, as on the page: an admin whose membership is active,
a superuser, a holder of the Refunds permission, or the class's instructor. An admin whose
membership is still invited is not locked out, so its token reaches `cancel`, but it has no
refund authority: `refund_paid: true` is a `403` and nothing is cancelled, while
`refund_paid: false` cancels. A Former, Suspended or Guest account is refused before that,
like every token operation (see [Auth](#auth)), superusers included. A blank reason is a `400`,
`{"reason": ["Please tell people why."]}`, and a cancel without `refund_paid` is a `400`,
`{"refund_paid": ["This field is required."]}`; neither cancels anything.

```
curl -X POST https://members.pastlives.space/api/v1/classes/manage/101/cancel/ \
  -H "Authorization: Token <key>" -H "Content-Type: application/json" \
  -d '{"reason": "The instructor is unwell and we could not find a date.", "refund_paid": true}'
```

`DELETE` refuses a class that has ever had a registration, cancelled ones included:
`409` with `{"detail": "Can't delete — this class has registrations. Archive it instead."}`. When
Eventbrite will not end its listing, the class is kept and the `409` says why.

## Class Types

A Class Type is what the class pages call a "Guild": Woodworking, Ceramics. Every class is filed
under one. An admin token writes them under `/api/v1/classes/manage/categories/`, saved exactly as
the admin Class Types screen saves them:

| Operation | What it does |
|-----------|--------------|
| `GET .../categories/` | Every Class Type in the order the catalog shows them, with `classes`, how many classes are filed under each. |
| `POST .../categories/` | Adds one: `name` and `slug` are required, `sort_order` (lower shows first) starts at 0. Answers `201`. |
| `GET` or `PATCH .../categories/<id>/` | Reads or changes one. Fields you leave out keep their saved value. |
| `DELETE .../categories/<id>/` | Deletes one no class is filed under. Answers `204`. |
| `PUT .../categories/<id>/hero/` | Uploads its photo, replacing the one it had. Multipart, the file in `image`. It starts with no crop box. |
| `PATCH .../categories/<id>/hero/` | Sets the crop box, `hero_crop: {"x", "y", "w", "h"}` in the uploaded photo's pixels; its pages centre the photo on it. The box must fit inside the photo, and a Class Type with no photo takes none. JSON. |
| `DELETE .../categories/<id>/hero/` | Removes the photo and its box. |

What the screen refuses is a `400` naming the field with its words, for example a name or slug
another Class Type has. A photo is checked, stored and cleaned up as a class's hero is (see
[Images](#images)), and a box is checked the same way. The guild a Class Type belongs to is read
here, as `guild`, and set in the portal.

A Class Type classes are filed under cannot be deleted: that `DELETE` answers `409` saying how many,
`{"detail": "3 classes are filed under this Class Type, so it cannot be deleted. Move them to another Class Type first."}`.
Move them with `PATCH /api/v1/classes/manage/<id>/` and `category`, then delete it. A class only also
listed under it stays, without that listing.

```
curl -X POST https://members.pastlives.space/api/v1/classes/manage/categories/ \
  -H "Authorization: Token <key>" -H "Content-Type: application/json" \
  -d '{"name": "Glass", "slug": "glass", "sort_order": 4}'
```

## Discount codes

An admin token writes discount codes under `/api/v1/classes/manage/discount-codes/`, saved exactly
as the admin Discount Codes screen saves them:

| Operation | What it does |
|-----------|--------------|
| `GET .../discount-codes/` | Every code, by code: unapproved, switched off and used up ones included. |
| `POST .../discount-codes/` | Makes a code. Answers `201`. |
| `GET` or `PATCH .../discount-codes/<id>/` | Reads or changes one. Fields you leave out keep their saved value. |
| `POST .../discount-codes/<id>/approve/` | Approves it, so checkout takes it. No body. |
| `DELETE .../discount-codes/<id>/` | Deletes it. Registrations that used it keep what they paid, but lose the record of which code they used; `is_active: false` stops a code and keeps that record. |

A code needs `code` (stored in capitals) and one discount: `discount_pct`, 1 to 100, or
`discount_fixed_cents`, whole cents, never both, since checkout would read only the percent. A
`PATCH` sending one kind alone switches the code to it: `{"discount_fixed_cents": 5000}` on a
percent code clears the percent and makes it $50 off. Sending both, each with a value, is a `400`,
`{"non_field_errors": ["Pick a percent or a dollar amount off, not both."]}`. `valid_from` and `valid_until` are dates, `max_uses` null is
unlimited, `is_active: false` stops a code without deleting it, and `members_only` takes it only
from a signed in member whose membership is active. What the screen refuses is a `400` with its
words, for example `{"code": ["That code is already taken. Pick another."]}` or, with neither a
percent nor an amount, `{"non_field_errors": ["Set either a percent OR a fixed-cents discount."]}`.

A new code starts unapproved, as an admin's code does on the screen, and checkout refuses it until
it is approved. `approve/` needs approval authority, as the screen's Approve does: an admin whose
membership is still invited gets a `403` and the code stays unapproved.

A code works everywhere unless `class_offering`, a class id sent when it is made, puts it on that one
class. A class id that names no class is a `400`, never a code that works everywhere. Where a code
works is set when it is made: moving it, or aiming it at an instructor's classes, is the screen's
Re-assign. Each answer's `scope` says where it works.

```
curl -X POST https://members.pastlives.space/api/v1/classes/manage/discount-codes/ \
  -H "Authorization: Token <key>" -H "Content-Type: application/json" \
  -d '{"code": "SPRING20", "discount_pct": 20, "valid_until": "2027-03-31", "max_uses": 50}'

curl -X POST https://members.pastlives.space/api/v1/classes/manage/discount-codes/21/approve/ \
  -H "Authorization: Token <key>"
```

## Sales

A class's sale is under `/api/v1/classes/manage/<id>/sale/`, saved exactly as the Put This Class On
Sale modal saves it:

| Operation | What it does |
|-----------|--------------|
| `PUT .../<id>/sale/` | Starts the sale, or changes the one running. Fields you leave out keep their saved value. |
| `GET .../<id>/sale/` | Reads it. |
| `DELETE .../<id>/sale/` | Ends it: the class sells at its full price again. Answers `204`. |

A percent sale sends `sale_kind: "percent"` and `sale_percent`, 1 to 99; a fixed one sends
`sale_kind: "fixed"` and `sale_amount_cents`, whole cents less than the price. `sale_banner_text`
blank shows the standard sale banner, and `sale_allow_discount_codes` lets a code apply on top.
What the modal refuses is a `400` with its words, for example
`{"sale_amount_cents": ["The amount off must be less than the price."]}`, a sale that would leave
less than the $0.50 Stripe can charge, or, for a class with no price,
`{"non_field_errors": ["Set a price before putting this class on sale."]}`.

The answer is the sale: `on_sale`, the amounts, `price_cents`, `sale_price_cents` (what the class
sells for now) and `savings` ("20% off"). An ended sale keeps its amounts, so a `PUT` with an empty
body starts it again as it was. A class listed on Eventbrite has its listing updated either way.

```
curl -X PUT https://members.pastlives.space/api/v1/classes/manage/101/sale/ \
  -H "Authorization: Token <key>" -H "Content-Type: application/json" \
  -d '{"sale_kind": "percent", "sale_percent": 20, "sale_banner_text": "Spring sale"}'
```

## Registrations

`GET /api/v1/classes/manage/<id>/registrations/` lists a class's registrations, every status, the
rows the admin Registrations page lists for that class, in sign-up order (oldest first), 50 to a
page. `?status=waitlisted` is the waitlist, in the order it is offered seats; `pending`,
`confirmed`, `cancelled` and `refunded` narrow it the same way.

```json
{
  "id": 640,
  "order_number": "PL-7Q4K-2M",
  "status": "confirmed",
  "holds_seat": true,
  "first_name": "Robin",
  "last_name": "Example",
  "email": "robin@example.com",
  "member": null,
  "paid_cents": 9500,
  "answers": [{"question": 9, "prompt": "How did you hear about us?", "answer": "A friend"}],
  "registered_at": "2026-12-20T09:00:00-08:00"
}
```

Each registration is one seat; `holds_seat` is true while it takes that seat out of the class's
capacity (pending or confirmed). `paid_cents` is what it paid and kept, refunds taken off, as the
Registrations page shows it. `answers` are its answers to the registration questions.

This is people's names and email addresses: keep it on a server, never in a public page. It is read
only. Moving, confirming, refunding or cancelling a registration is done in the portal.

## Feature access

An admin token reads and sets what Manage Features sets: each feature's state and, for the
**Admins and chosen people** state, the members chosen for it. Every write is saved through the
same code as the page, and records the token's account as the admin who made the change. They
answer only an admin token (`401` with none, `403` for any other).

| Operation | What it does |
|-----------|--------------|
| `GET /api/v1/features/` | Every feature in Manage Features' order: `key`, `name`, `state`, `message` and `people`. |
| `GET /api/v1/features/<key>/` | One feature. A key that names no feature is a `404`. |
| `PATCH /api/v1/features/<key>/` | Sets `state`: `on`, `soon` (Coming soon), `hidden` or `chosen` (Admins and chosen people). `message`, the Coming soon hover text, is optional. Any other state is a `400`. |
| `POST /api/v1/features/<key>/people/` | Adds a chosen person: `{"member": <member id>}`, an active member. `201` with the feature, `200` when they were already chosen, `400` for a member the Manage Features search would not offer. |
| `DELETE /api/v1/features/<key>/people/<member id>/` | Removes a chosen person: `204`. They lose the feature on their next request. A member not chosen for it is a `404`. |

Each of `people` is `{"member": <id>, "name": "...", "added_at": "..."}`. The list is kept in
every state, so switching a feature back to `chosen` brings the same people back; it counts only
while the state is `chosen`.

```
curl -X PATCH https://members.pastlives.space/api/v1/features/spaces/ \
  -H "Authorization: Token <key>" -H "Content-Type: application/json" \
  -d '{"state": "chosen"}'
curl -X POST https://members.pastlives.space/api/v1/features/spaces/people/ \
  -H "Authorization: Token <key>" -H "Content-Type: application/json" \
  -d '{"member": 42}'
```

## Portal actions

The operations above cover part of the portal. Everything else a page or a button does, a named
admin's token does too: send the request the button would send, to the button's own address, with the
token. The same permission checks, validation, emails and Discord posts run, as that person, and the
answer is JSON. This section is for an agent working that way.

It works for an account whose user id is in the `PORTAL_TOKEN_USER_IDS` environment variable and that
is an admin at the time of the call. Any other token gets a `403`, on these pages and on the list.
No cookie and no CSRF token are needed.

### 1. Search the list

`GET /api/v1/actions/` lists every portal page and button. `?q=` keeps the rows with every one of its
words in the name, the path or the description, in any case. It is paged like every other list.

```
curl "https://members.pastlives.space/api/v1/actions/?q=staff+add" -H "Authorization: Token <key>"
```

```json
{
  "name": "hub_guild_staff_add",
  "surfaces": ["members"],
  "path": "/guilds/<int:pk>/staff/add/",
  "parameters": [{ "name": "pk", "type": "int" }],
  "methods": ["POST"],
  "description": "POST-only — a lead/admin/staff member assigns another member a guild staff role.",
  "fields": [
    { "name": "custom_title", "where": "form" },
    { "name": "member", "where": "form" }
  ],
  "fields_complete": true,
  "refused": null
}
```

(Two of its fields are left out here.)

- `surfaces` says which hosts serve it: `members` is `members.pastlives.space`, `public` is
  `classes.pastlives.space`, `tours` is `tours.pastlives.space` and `signage` is
  `slideshow.pastlives.space`.
- `methods` is what the view declares, or what its code shows when it declares none.
- `fields` are the names the view's code reads, and `where` is how each is sent: `form`, `file`,
  `query` (in the address) or `json`. They are found by reading the code, so `fields_complete` says
  whether that is all of them. When it is `false`, step 2 has the rest. A listed field may not apply
  to every row or every person.
- `refused` is null when a token may write there. Otherwise `when` is `always` or `sometimes`, with
  the reason.

### 2. Read the page

`GET` the page a person would press the button on. The answer's `page` has its `title`, `text`,
`links` and `controls`: each form and button with its address, its method and its fields, with their
labels, types, choices and current values. Take ids and choices from there.

```
curl "https://members.pastlives.space/guilds/7/edit/?tab=staff" -H "Authorization: Token <key>"
```

A form that is already filled in is saved whole: send every field it has with its current value, and
change only yours. A field left out can be saved as empty.

### 3. Submit

Send the control's fields to its address with its method. A body is form encoded, as a browser sends
it, unless `where` says `json`:

```
curl -X POST https://members.pastlives.space/guilds/7/staff/add/ -H "Authorization: Token <key>" \
  --data-urlencode "member=42" --data-urlencode "role=orienter" --data-urlencode "custom_title="
```

A file goes in a multipart body, under the name whose `where` is `file`:

```
curl -X POST https://members.pastlives.space/events/12/images/upload/ -H "Authorization: Token <key>" \
  -F "image=@bench.jpg"
```

### 4. Read `ok`, then check

```json
{
  "ok": true,
  "status": 200,
  "messages": [{ "level": "success", "text": "Example Member is now Orientor of Example Woodshop Guild." }],
  "errors": {},
  "redirect": "/guilds/7/edit/?tab=staff"
}
```

| `ok` | What it means | What to do |
|------|---------------|------------|
| `true` | The portal confirmed it. | Go on. |
| `false` | The portal refused it, a `4xx` or `5xx`. `errors` has the reasons by field. | Fix the reason, then send it again. After a `5xx`, check first. |
| `null` | It ran, and the portal did not say how it went. | Read `messages`, `redirect` and `page.text`, then `GET` the page and look. Never send it again before that: it may have charged a card or sent an email. |

A view that answers with JSON or a file of its own passes through as it is, so its status is the
answer. Some buttons hand off to Stripe: `redirect` is then the address where a person pays.

### What a token is always refused

These answer `403` to every token, and a person does them in the portal:

- `/accounts/` (sign in), `/admin/` (Django admin), `/auth/` (handing a sign in to another of our
  hosts) and `/o/` (single sign-on). They are not in the list.
- Setting or removing a password, for any account, and deleting the token's own account.
- Changing the sign in emails of an account that is an admin. An ordinary member's can be changed.
- Making, replacing or revoking an API token on Settings.

### The call log

Every call to a portal page by a known account is kept: whose token, the view's name (`name` in the
list), the method, the address without its query string, the status and when. The row is written before
the view runs, so it is there even when the view fails. Refused calls are kept too. No submitted value
and no token is stored. Admins read it in Django admin, under **Portal token calls**. Calls to
`/api/v1/` are not in it.

### The emergency stop

If a key may have leaked or an agent goes wrong, do both of these:

1. Revoke the token on **Settings > API**. It stops working at once, everywhere.
2. Take the account's user id out of `PORTAL_TOKEN_USER_IDS` on the server. Empty means nobody.

Then read the call log for what it did.
