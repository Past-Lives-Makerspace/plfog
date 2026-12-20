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
`{"detail": "..."}` body. A refused write answers `400` with the reasons by field, for example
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

Two slugs are reserved: `/api/v1/classes/categories/` and `/api/v1/classes/instructors/` always answer those lists, so a class with either name as its slug cannot be read by it.

To draw a class's own page, read `/api/v1/classes/<slug>/` with the entry's `slug` and give each
of its `runs` a button to its `register_url`. The docs page has an example answer for every
operation, under **classes**.
