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
public can load. Call token operations from a server or a script. A public page will use the
operations whose auth is `none`: coming in #1756, the public classes read.

## Tokens

Coming in #1792: an admin will make, see and revoke their own token on **Settings > API** in
the portal. This section will say how once it ships.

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
cross origin headers for them. Coming in #1756: public operations a browser frontend can
read with no token. Anything with a token runs on a server or in a script like this one.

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
