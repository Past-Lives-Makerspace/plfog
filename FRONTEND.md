# plfog Frontend Guide

Reference for building pages, forms, and components in plfog. Read this before creating any template.

## Tech Stack

| Layer | Technology |
|-------|-----------|
| Templates | Django templates with `{% include %}` components |
| Interactivity | Alpine.js 3.x (`x-data`, `x-show`, `@click`, `$dispatch`) |
| Server communication | HTMX (`hx-get`, `hx-post`, `hx-target`, `hx-swap`) |
| Styling | Custom CSS with `pl-` prefix, CSS variables, dark/light themes |
| Admin | django-unfold + custom overrides in `unfold-custom.css` |

No build step. No npm. No bundler. No utility framework. All JS is loaded via `<script>` tags. A move to Tailwind has been proposed and nothing from it has shipped; until something does, this document describes the only stack in the repo, so write custom CSS under the tokens below.

## Design System

### Colors (CSS Variables)

Dark mode is **"Obsidian"** (near-black charcoal); light mode is **"Slate"** (cool neutral gray). Surfaces form an **elevation ladder** — `bg` (deepest) → `surface` → `card-bg` → `elevated` — so layers read as depth instead of one flat tone. Both are anchored on the official PL blue **`#092e4b`**, which is used for *structure* (hero gradient, brand) while a brighter sibling (`--hub-blue`) handles *interactive* accents. Tokens are defined in `:root` (dark) and overridden under `[data-theme="light"]`.

| Token | Dark (Obsidian) | Light (Slate) | Usage |
|-------|------|-------|-------|
| `--hub-bg` | `#0a0b10` | `#eef0f3` | Page background (deepest layer) |
| `--hub-surface` | `#13151d` | `#e6e9ee` | Inset panels, tiles, table stripes |
| `--hub-card-bg` | `#181b24` | `#ffffff` | Card / modal background |
| `--hub-elevated` | `#20242f` | `#ffffff` | Dropdowns, popovers, raised pills |
| `--hub-text` | `#F4EFDD` | `#1D1E1E` | Primary text |
| `--hub-text-muted` | `#8b97a8` | `#5b6675` | Secondary text, labels, hints |
| `--hub-sidebar-bg` | `#0d0f15` | `#ffffff` | Sidebar background (**theme-aware** — follows light/dark) |
| `--hub-sidebar-text` | `#F4EFDD` | `#1D1E1E` | Sidebar text / brand |
| `--color-tuscan-yellow` | `#EEB44B` | `#EEB44B` | Primary accent — buttons, active nav, links |
| `--hub-border` | `rgba(255,255,255,0.08)` | `#e2e6ec` | Hairlines and dividers inside a card. Decorative only: on the light theme it is about 1:1 against `--hub-surface`, so it never carries an edge that must be seen |
| `--hub-border-strong` | `rgba(255,255,255,0.14)` | `#cfd5de` | The edge of a card or panel that sits on `--hub-surface` |
| `--hub-input-border` | `rgba(255,255,255,0.14)` | `#8a94a3` | A form field's edge (`.pl-form-group`, `.hub-form-group` and every input rule). The light value is 3.07:1 on white, the 3:1 WCAG 1.4.11 asks of a control's edge; never hard code a lighter grey for a field (#1493). Light focus is a `--hub-link` edge with a `rgba(238,180,75,0.45)` ring |
| `--hub-blue` | `#3d8bd4` | `#2f6fb0` | Secondary/structural accent — info, focus rings |
| `--color-navy` | `#092E4C` | `#092E4C` | Brand structural blue — hero gradient, button text |

> The sidebar uses dedicated `--hub-sidebar-*` tokens (not `--color-navy`) so it switches with the theme. Never paint the sidebar with `--color-navy` directly — it won't respond to light mode.

### Typography

- **Headings:** Lato (400, 700, 900)
- **Body:** Inter (300, 400, 500, 700)
- Loaded via Google Fonts CDN in base templates.

### Spacing

8px grid: `0.25rem`, `0.5rem`, `0.75rem`, `1rem`, `1.25rem`, `1.5rem`, `2rem`

Spacing is generous by default: nothing touches. Rule 26.

## Component Library

All components live in `templates/components/`. Include via `{% include "components/<name>.html" with param=value %}`.

### Modal (`components/modal.html`)

Reusable modal container. Content loaded via HTMX or passed as context.

**Parameters:**
- `modal_id` (required) — unique DOM id
- `modal_title` (required) — heading text
- `modal_size` — `sm` (400px), `md` (560px), `lg` (720px)
- `modal_class` — one more class on the `.pl-modal` box, for a page's own sheet styling (the Cubbies tab's `pl-cubby-sheet`, a bottom sheet on a phone)
- `modal_headless` — leaves out the title row; the title stays as the dialog's `aria-label` (top bar search, whose body is the whole design)
- `modal_backdrop_class` — one more class on the backdrop, to place the box (search sits near the top, `pl-search-backdrop`)

**Open a modal:**
```html
<button @click="$dispatch('open-modal', 'my-modal')">Open</button>
```

**Close a modal (from inside):**
```html
<button @click="$dispatch('close-modal', 'my-modal')">Done</button>
```

**Load content via HTMX:**
```html
<button
    @click="$dispatch('open-modal', 'edit-item')"
    hx-get="/items/42/edit-form/"
    hx-target="#edit-item-body"
    hx-swap="innerHTML">
    Edit
</button>
{% include "components/modal.html" with modal_id="edit-item" modal_title="Edit Item" %}
```

### Toast (`components/toast.html`)

Toast notifications. Already included in `hub/base.html` and `admin/base.html` — do not include again.

**Server-side (from views):**
```python
from hub.toast import trigger_toast

def my_view(request):
    # ... do work ...
    response = HttpResponse(status=204)
    trigger_toast(response, "Item saved!", "success")
    return response
```

**Client-side (from Alpine.js):**
```html
<button @click="$dispatch('show-toast', {message: 'Copied!', type: 'info'})">Copy</button>
```

**Types:** `success` (green), `error` (red), `info` (blue)

### Toggle (`components/toggle.html`)

Toggle switch for boolean fields. Automatically used by `form_field.html` for checkbox inputs.

**Parameters:**
- `field` (required) — Django BooleanField
- `toggle_label` — display label
- `toggle_description` — description text

```html
{% include "components/toggle.html" with field=form.is_active toggle_label="Active" toggle_description="Show this product to members" %}
```

### Form Field (`components/form_field.html`)

Standard field wrapper. Auto-detects checkboxes and renders as toggle.

**Parameters:**
- `field` (required) — Django form field
- `field_label` — label override
- `field_hint` — hint text override
- `field_tooltip` — plain text for a `?` help bubble (`.pl-help`) beside the label, outside it so the bubble never joins the field's accessible name

```html
{% include "components/form_field.html" with field=form.name %}
{% include "components/form_field.html" with field=form.email field_hint="We'll never share this" %}
{% include "components/form_field.html" with field=form.is_active %}  {# auto-renders as toggle #}
```

### Help tooltip (`.pl-help`)

The app-wide "?" hover bubble next to a title, label, or column header (e.g. the Community Calendar title, the notifications matrix Push column). It is **CSS-only** (`.pl-help` in `hub.css`) so it works on every page with no Alpine dependency. It is inline markup, **not** a `components/` include. Never use a native `title=` attribute or hand-roll your own bubble — use this.

```html
<span class="pl-help">
  <span class="pl-help__icon" tabindex="0" role="img" aria-label="Short label: full explanation.">?</span>
  <span class="pl-help__bubble">Full explanation shown on hover or keyboard focus.</span>
</span>
```

- Reveals on `:hover` and `:focus-within` — `tabindex="0"` on the icon makes it keyboard-reachable.
- Anchored bottom-left by default. If the icon lives in the narrow right-hand aside, add `pl-help--right` to the wrapper so the 320px bubble does not overflow the viewport.
- On phones the bubble auto-pins to the viewport gutters — do not re-position it.
- Visibility stays CSS-only. On desktop, `static/js/pl_help.js` (loaded once from `hub/base.html`) lifts the shown bubble out of any clipping ancestor by re-anchoring it to the viewport (`position: fixed`, clamped to the viewport gutters), so `.pl-help` is safe inside `.admin-table-wrap` and every `overflow: auto` table wrapper. Nothing to bind per page.

### Disclosure (`.pl-disclosure`)

The hub's `<details>` pattern: a bordered summary row with a title, an optional hint under it, and a chevron that points down when closed and up when open; the body continues the same card. Use it for anything a member opens and closes on a hub page (the Host a Class questions and hosting guide). It is inline markup in `hub.css`, **not** a `components/` include. Never hide the native marker without replacing it with the chevron: a summary with no open indicator reads as plain text and nobody clicks it.

```html
<details class="pl-disclosure">
  <summary class="pl-disclosure__summary">
    <span class="pl-disclosure__text">
      <span class="pl-disclosure__title">Read the Hosting Guide</span>
      <span class="pl-disclosure__hint">One line about what is inside. Tap to open.</span>
    </span>
    <span class="pl-disclosure__chevron" aria-hidden="true"></span>
  </summary>
  <div class="pl-disclosure__body">…</div>
</details>
```

- Drop `.pl-disclosure__text` and put `.pl-disclosure__title` straight in the summary when there is no hint; a leading badge or icon span (`.pl-teach-faq__badge`, `.pl-teach-guide__icon`) goes first.
- Add `open` to the first item of an accordion so the section never looks empty.

### Self serve tutorial (`hub/partials/_tutorial.html`)

A page that lets a member grant themself a permission (Give Tours #1278, Host a Class #1295) ends in this tutorial, never a second design: a tuple of `hub.tutorial.TutorialStep` (title, points) written from the permission's Guide wiki page, drawn in the page's bottom call to action card (`.pl-teach-apply`, `x-ref="tutorial"`) with the compose wizard's step pills and actions row. The page's own Alpine scope holds `tutorial`, `step` and `open(n)`, so its Start the Tutorial buttons open it; the confirm (a POST form, a Title Case label, a guidance target and a note) shows on the last step alone, after Back, and a holder sees a link instead. Its rules are `.pl-tutorial-*` in `hub.css`; on a phone the pills not open show their number alone. Hooks for specs: `data-tutorial`, `data-tutorial-step="<n>"`, `data-tutorial-back`, `data-tutorial-next`, `data-tutorial-confirm`, `data-tutorial-holder`.

### Back (`hub/base.html`, `hub/back_nav.py`)

Every hub page below a sidebar destination has one Back control, drawn by `hub/base.html` as the first thing in `<main>` ("‹ Back", `.pl-back` in `hub.css`, `data-pl-back`); a page never draws it, and never adds a top-of-page back link of its own (#1762, feedback request #79). A click goes back a page, exactly as the browser's Back would, when the entry behind this one is a page of this site in this tab (`static/js/back_nav.js`: the Navigation API's `navigation.currentEntry.index > 0`; head, once per document, delegated on `document` in the capture phase so htmx's boost never also fetches the link). Otherwise the link follows its `href`, the page's parent: a page opened from an email, a push, a bookmark or a fresh app launch still has a way up.

- **Where it shows.** Not on a sidebar destination (`hub.back_nav.TOP_LEVEL_URL_NAMES`: Home, each main-group entry, Help, Member Wiki, a guild's page, a guest's kiln page), and not on a framed preview, a `?public=1` view or a guest surface. A new sidebar entry adds its URL name there; `tests/hub/back_nav_spec.py` fails on a sidebar link the set does not name.
- **The parent.** By default the nearest destination above the path (a guild's settings go to the guild, a piece's Edit page to Sell Your Work), then the section's (`SECTION_PARENTS`: the admin pages under `/manage/` go to Admin Tools), then Home. A page whose real parent is somewhere else names it: `{% block back_url %}{% url 'hub_admin_locations' %}{% endblock %}`, with `{{ block.super }}` for the default in a branch. A page where Back makes no sense empties `{% block back_link %}{% endblock %}`.
- **Not this control:** a step wizard's Back, a tutorial's Back, a back row inside a modal or a tab row (the class tabs' "‹ Class Overview"), the kiosk, and the public classes and tours hosts.
- **The iOS app** also goes back on a swipe from the left edge (`SceneDelegate.swift` turns on `allowsBackForwardNavigationGestures`; from the next store build). Android's hardware Back already goes back a page (#1673).

### Tab row and section picker (`{% tab_picker %}`)

**Rule: every row of tabs or steps is a section picker on a phone.** Write a new row inside `{% tab_picker %}` from the start, or, for tabs nested under another row, through `{% class_sections %}`. Never add a bare `.pl-tabs` row, a tab or step bar of your own, or any tab row that scrolls sideways on a phone: nobody can tell it scrolls, so the tabs past the edge go unseen (#852). `tests/components/tab_rows_spec.py` fails a template with a row outside the tag.

A row of tabs is the shared `.pl-tabs` strip of `.vote-tab` links (`aria-current="page"` on the current one) or in-page Alpine buttons; a composer's step bar is `.pl-phase-tabs` of `.pl-phase-tab` buttons (the class composer and Email Members), wrapped the same way. On a phone a long row hid most of its tabs off the right edge, so every top level row is wrapped in `{% tab_picker "<eyebrow>" %}` (`core/templatetags/tab_picker.py`, `{% load tab_picker %}`): the row renders exactly as written for 640px and up, and below 640px it hides and `components/tab_picker.html` takes its place, one row naming the group (the eyebrow), the current section and "n of N" that opens a list of every section. The picker reads its sections out of the row it wraps, so the `{% if %}`s that decide who gets which tab stay on the row and the two can never disagree; a row with fewer than two tabs gets no picker.

```html
{% tab_picker "Guild Sections" %}
<nav role="tablist" class="pl-tabs">…</nav>
{% endtab_picker %}
```

- A row of links works with no script (`<details>`); a row of buttons is mirrored in the browser by `plTabPicker` (`static/js/tab_picker.js`), whose choices press the row's own button, so the pane switches as a desktop click would. A row of buttons may hold a link to a page of its own (Orientations' Discounts tab, #1856): it is mirrored too, and choosing it follows the link. Both close on Escape and on a tap outside. A link that swaps in place rather than navigates (`hx-get`, `hx-target`, `hx-swap`; What's New's tabs inside its modal) has those copied onto its picker item, so the phone does what the desktop row does.
- Keep a count in the label as "Label (3)" or in a child whose class names a count (`pl-kiln-count`); the picker shows it apart.
- Wrap only the row, not an `{% if %}` around it: the tag fails loudly when it wraps no `.pl-tabs` or `.pl-phase-tabs` row.
- A step's done tick and error dot are children with a `__mark` class (`pl-phase-tab__mark`) with `aria-invalid` on the step; the picker lists them beside each step, never in its label.
- A row nested under another (the per-class tabs under the Classes portal row) is not a picker: nested navigation must never look the same twice. The class screen's own tabs come from `{% class_sections %}` (`classes/_components/class_sections.html`), which on a phone shows a list of every other section with a one line hint on the Overview and a back row ("‹ Class Overview", where you are, "n of N") on every other tab.
- Filter chips are not tabs: `.pl-wp-chiprow` scrolls by itself and never borrows `.pl-tabs`.

### New! badge and What's New button (`{% new_badge %}`, `{% whats_new_button %}`)

Both come from `core/templatetags/guidance.py` (`{% load guidance %}`; #1007, part 3) and take a key from `core/guidance.py`: a feature (`guild.cubbies`) or an area with one under it (`guild` covers `guild.*`). Neither is a `components/` include, and nothing else marks a thing as new.

```html
<button class="vote-tab">Cubbies{% new_badge "guild.cubbies" %}</button>
{% whats_new_button "guild" %}
{% whats_new_button labelled=True %}
```

- **The badge goes right after the label** it belongs to (a tab, a card title, a Home quick link, a sidebar link; `_sidebar_feature_link.html` takes it as `new_key=`) and renders `<span class="pl-new" data-new-key="…">New!</span>` only while an entry for that key, in the viewer's audiences and dated within the last 30 days, is unseen. It renders nothing otherwise, so it is safe on every label. A key registered nowhere raises under `DEBUG` and logs in production; `tests/hub/guidance_keys_spec.py` holds every key a template writes to the registry.
- **The badge rides inside a tab label**, never beside the tab: `{% tab_picker %}` reads a `.pl-new` at any depth inside a tab as the tab's `new` key, keeps it out of the label, lists it after the picker item's label and dots the summary (`.pl-new-dot`) while a tab other than the current one has it. A button row's mirror (`plTabPicker`, `items[].new`) does the same in the browser and drops it when the badge leaves the row. No second tab component.
- **Every page a badge can lead to carries the button** (#1030): each feature in `core/guidance.py` names the page it lives on (`url_name`), and that page's header shows `{% whats_new_button %}` for the key or its area; `tests/hub/whats_new_on_feature_pages_spec.py` walks the registry and fails naming the page without one. The button goes in the header's action slot: a page on `components/page_header.html` passes `new_key="<key>"` (the button renders before the action, in `.hub-page-header__actions`); a page with its own header row places the tag beside its title (Calendar, Manage Members, Site Activity, Guild Settings, the Payments Dashboard); the classes admin and teach shells have a `portal_whats_new` block each tab fills; Admin Tools and Guild Tools have it right of the title (`.pl-tools-head`), the guild page left of the Join / Member button (`.pl-guild-statbar__actions`, the two wrap as one on a phone), Home beside the Door Code (`labelled=True`, no key: every entry), the Classes catalog in its hero's action row on the members host only. It opens What's New filtered to the key, renders only while an entry of any age names the key on one of the viewer's tabs (nothing otherwise, so a plain member gets no button for a feature whose entries are all For Instructors), and pulses only while an entry is there that no open of What's New has covered (`Member.whats_new_opened`, its own list, not the badges' seen list): one open quiets it until the next release. `hub/base.html` includes the `whats-new` modal once for every hub page (`components/modal.html`, `lg`), so a page never includes it itself; the button loads `hub_whats_new?feature=<key>` into its body. An area key is named by `core.guidance.AREA_TITLES` ("Admin Tools", "Guilds"), so the icon button reads "What's new in Admin Tools" (", something is new for you" while unseen, in the `aria-label` itself) and the modal "What's New · Admin Tools".
- **Clicking a badged element marks that key seen**: `static/js/guidance.js` (head, once per document, delegated on `document`) posts `hub_whats_new_seen` with the CSRF meta and removes every badge with that key in place, without blocking the navigation; opening What's New marks everything it listed seen and the open itself over everything it could show (listed or not), so a click on a What's New button settles it at once (no pulse, no dot, no "something is new" in its label) and it stays settled until a release adds an entry; the page's other badges stay until the next load, and a badge whose entry the member has neither read nor clicked stays after the open, since badges keep the seen list.
- **Animations are off under `prefers-reduced-motion`.** Otherwise the badge pops in once and sweeps its light once per 10 s; the button pulses and wiggles once per 10 s while unseen (`guidance.css`).
- Both read `core.whats_new.whats_new_for(request)`, one object per request, so a page costs one query however many badges it holds (`tests/core/guidance_tags_spec.py` pins it). Do not look up entries in a template or a view.
- **Specs that assert a label's markup** anchor on the element's attribute (`data-guild-tab="cubbies">Cubbies`), never on `>Cubbies</button>`: a badge lands inside any label whose key a fragment in the window names (STANDARDS.md §8).
- **What's New itself** (part 2) is the `whats-new` modal Home includes, its body loaded by htmx from `hub_whats_new` (`templates/hub/whats_new/_body.html`): the viewer's tabs of the four (For Members, For Instructors, For Guild Staff, For Admins; `WhatsNew.tabs`: For Members always, each other tab only to a viewer whose audiences roll up to it, all four to an admin) inside `{% tab_picker "What's New" %}`, and no row at all when For Members is the only one, as links carrying `hx-get` back into the modal body (the picker copies them onto its items, so a phone switches in place too), date groups, entries with a chip for a finer audience, Open <feature> only when the viewer may follow it (it names its destination from the registry's title, carries `?show=<target>` when the fragment names a control, and on the page the entry lives on becomes Show me, or no button at all; the control carries `data-guidance-target="<key>"`, held to every `target` by `tests/hub/guidance_targets_spec.py`, and `guidance.js` rings it through `pl_tour.js`'s one step mode, #1051), the shots stepper at level shots or tour (#1050, `_shots.html`: the 16:10 picture, Step N of M and the caption, Previous and Next, arrow keys and a swipe, the captions listed beside it with the current one marked, a lightbox kept inside the modal so its clicks never read as outside it), a per tab empty line, and every release 20 at a time: a Show older button (`_page.html`) that replaces itself with the next page. `hub/partials/_whats_new_button.html` is the button's one template, rendered by the tag for both variants. A feature mode body (`?feature=`) swaps "What's New · <title>" into the modal title out of band (`hx-swap-oob="innerHTML"` on the title's id).

### Conversation thread (`components/thread.html`, `components/thread_composer.html`)

Any two sided conversation (a feedback request, an orientation booking, an equipment reservation) is the shared thread, never a new design: `components/thread.html` with `thread_messages`, `viewer_is_staff`, `thread_key` and `thread_empty`, then `components/thread_composer.html` with `thread_form` (a `ThreadMessageForm`), `thread_action`, `thread_next`, `thread_body_label`, `thread_note` (who hears it) and `thread_button`. Its photos field is `components/thread_photos_field.html` (Rule 16's drop zone, the caps in a `?` bubble). Include `components/thread_script.html` and `components/busy_submit.html` once on the page. Mark the block to reopen after Send with `data-thread-open="<key>"`; the view redirects with `?messages=<key>`. Each message is `components/thread_message.html`; its author and admins get a "..." menu with Edit (the inline box `components/thread_message_edit.html`, an htmx swap of that one message) and Delete (a confirm `components/thread.html` renders after the list), #1140; kiln ticket messages (`kiln/partials/_reply.html`) use the same menu and box. A thread with no page of its own (an equipment reservation) opens in a Messages modal instead: `hub/partials/reservation_messages_modal.html` loads it on `?messages=res-<pk>`, and its summary line above the messages is `.pl-thread-summary`. The model side is `core/AGENTS.md`, Shared thread.

### Photo viewer (`components/photo_viewer.html`, `{% photo_viewer %}`)

A photo that opens full screen opens the one shared viewer, never a new tab and never a lightbox of its own (#1364, grown from the guild gallery's). `hub/base.html` includes it once for every hub page; any element that carries `{% load photo_viewer %}{% photo_viewer photos start %}` opens it on click: `photos` is one URL or objects with an `image` file (a kiln ticket's photos, a guild's gallery) in viewing order, always the full size file and never a tile, and `start` is a position or one of the photos (a ticket's cover). The viewer shows the photo on a dark backdrop with an X, Previous and Next and "n of N" for a set of more than one (below the photo on a phone), and the arrow keys; a tap on the backdrop or the photo, the X or Escape closes it and focus returns to the trigger. Mark the trigger with the magnifier, `components/photo_zoom.html` (`.pl-photo-zoom`): a decorative badge when the photo itself is the button, or, with `zoom_label` and `viewer` from `{% photo_viewer ... as viewer %}`, the button itself where a tap on the photo already does something else (a kiln tile's checkbox: a button inside a label never toggles it). Never put the trigger inside an `<a>`; give the photo its own button beside the link (a firing's rows). The class page's gallery keeps its own lightbox (`classes/_components/gallery.html`) on the public classes host. Driven end to end by `tests/e2e/kiln_photo_viewer_spec.py`.

### One window for every row (`hub/admin/memberships.html`)

A list whose rows each open a form (Manage Memberships, #1894) has one `components/modal.html` with `modal_dynamic_title`, and each menu item loads its form into it with `hx-get`, never a modal per row. Empty the body as it opens, so the last row's form is never on screen, and answer a saved post with 204 and `HX-Refresh`, which keeps the list's filters.

### Member Actions menu (`hub/partials/_member_actions_menu.html`)

Wherever a page lists members to a guild's lead, its staff or an admin, each one gets the standard Actions "..." (#1889), never an Edit button or a menu of its own: the Member Directory, Manage Members and the guild page's Members tab. `hub/member_actions.py` builds it as a `MemberMenu`, and its docstring says how to add an option.

- An option with an icon in front of its label adds `pl-row-menu__item--icon` and draws a `.pl-row-menu__icon` (18px, the sidebar's line style). The member Actions menu does this for every option through `hub/partials/_member_action_icon.html`.
- A page with many members passes `menu_src` (`hub_member_actions`) to `components/row_actions.html`, so a menu is fetched when it opens, with `menu_script_off=True` and one `components/row_actions_script.html` for the page.
- Such a page also includes `hub/partials/_member_guild_modal.html` once: an option that belongs to a guild asks which one when the viewer runs several.
- Show it only when `runs_member_actions(request)` is true; `actionable_members(request)` is who a viewer may open it for.

### Event card menu (`hub/partials/_event_menu.html`)

An event card the viewer may manage carries the "..." in its top right corner, never buttons under the event (#1953): the Calendar's Events tab, its scheduled events and a guild page's calendar list. Edit, then Delete, which opens the card's confirm; an event made in Google Calendar has Edit alone. A new option on an event card goes in this menu. A card with nothing to offer has no menu.

### Confirm Modal (`components/confirm_modal.html`)

For destructive actions (delete, void, deactivate).

**Parameters:**
- `confirm_id` (required) — unique DOM id
- `confirm_title` — heading (default: "Are you sure?")
- `confirm_message` — body text
- `confirm_action_url` — form POST target
- `confirm_button_text` — button label (default: "Confirm")
- `confirm_button_style` — `danger` (default) or `primary`
- `confirm_busy_label` — opt-in, plain-POST only: marks the form for `components/busy_submit.html` (include it on the page), so the first submit disables Confirm and shows this label ("Revoking...").

**Typed-confirmation (opt-in, plain-POST only):** for an especially destructive action, require the user to type an exact word before the Confirm button enables.
- `confirm_typed_value` — when set, a text input appears and Confirm stays disabled until the typed text matches this value exactly.
- `confirm_typed_placeholder` — the input's placeholder + label (default: "Type to confirm").
- `confirm_typed_field_name` — the POST field name the typed value is submitted under (default: "confirm").

Omit all three and the modal renders exactly as before.

```html
<button @click="$dispatch('open-confirm', 'void-charge')">Void</button>
{% include "components/confirm_modal.html" with confirm_id="void-charge" confirm_title="Void this charge?" confirm_message="This will remove the charge from the member's tab." confirm_action_url="/billing/void/42/" confirm_button_text="Void Charge" %}
```

### Actions in a Card or Section

How the buttons and links that end a card or section are drawn (#1142; the reference is Guild Settings' Email Your Members card).

- **One button family.** Use `pl-btn` and never mix it with `hub-btn` in one row. Default size in a card or section, `pl-btn--sm` in a table or list row.
- **One primary, first.** At most one `pl-btn--primary` per card, and it comes first.
- **At most two buttons.** Two peer creates (New Email and New Poll) are a `.pl-btn-pair`: the primary, then a `pl-btn--secondary`, equal width (`components.css`).
- **Going elsewhere is a link, not a button.** A `.pl-card-link` on its own line under the buttons, in Title Case, ending in "→" ("Drafts and Sent →"). Arrows go on links only, never on buttons.
- **Labels are a verb and a noun in Title Case**: "New Email", "Send Answers", never "Write an email →".
- **Delete is never in the row.** It lives in the thing's own menu or edit screen, behind a confirm (*Editable Lists & Destructive Actions*).
- **Below 640px** the pair stacks full width at 48px tall, and a card link gets a 48px tap area.

## Editable Lists & Destructive Actions

Mandatory for any page that edits a list of rows (a Django formset) or deletes something. These exist because getting them wrong has burned us repeatedly: blank rows blocking save, delete rendered as a toggle switch, buttons clashing with the field above.

### Anything a person can make, they can delete

Every new thing a person can create (a page, a post, a row, a file) ships with a real Delete that removes it, not only an Archive. Archive is an extra for when keeping the history matters; it never stands in for Delete. Delete sits in the thing's own "..." or More menu (the wiki page's Delete is the reference), confirms first with a plain `components/confirm_modal.html` (no typed word), is POST only and gated on the server like the other actions on it, and lands somewhere sensible with a message. Felix asked for this on 2026-11-17.

### Delete is a button, never a toggle

- A delete control is a **button**, never a checkbox/switch. Do **not** pass a formset's `DELETE` field through `form_field.html` — it auto-renders as a toggle (see Rule 3's exception). Render `{{ form.DELETE }}` hidden and drive it from a real button.
- Style: `pl-btn pl-btn--danger pl-btn--sm`. Never a raw full-size `<button>Delete</button>`.
- Always add `pl-btn--spaced` so it clears the field/toggle above it. The class is `margin-top: 0.75rem` in `components.css`; do not write that as an inline style. A delete button flush against the last field is a bug, not a detail to fix later.

### Deleting a saved row saves the whole page (no lost work)

For a row already in the DB (`form.instance.pk`), the Delete button flips the hidden `DELETE` field and submits the form, so every other edit on the page is preserved (the Help editor's FAQ rows in `templates/hub/org_info_edit.html`):

```html
{% if form.instance.pk %}
  <div style="display:none;">{{ form.DELETE }}</div>
  <button type="button" class="pl-btn pl-btn--danger pl-btn--sm pl-btn--spaced"
          onclick="document.getElementById('{{ form.DELETE.id_for_label }}').checked = true; this.form.requestSubmit();">
    Delete
  </button>
{% endif %}
```

### Adding/removing rows — `extra=0` + an explicit "+ Add" button

A formset with `extra=1` renders a perpetual blank row that can **block save** — a required field on the blank row (or a checkbox defaulting checked) makes it fail validation, and the user can't save work they've already done. Don't do that. Instead:

- Build the formset with **`extra=0`** so only real rows render.
- Add rows on demand with a **"+ Add …" button** that clones a hidden `<template>` of `formset.empty_form`, replaces `__prefix__` with the new index, and bumps `id_<prefix>-TOTAL_FORMS`.
- Cloned (un-saved) rows get a **"Remove" button** that just removes the DOM node — no save needed, and a half-filled row the user abandons never blocks the save.

Canonical implementations to copy: the Help editor's FAQ and Links rows in `templates/hub/org_info_edit.html`.

### A list that saves itself (the guild settings idiom)

On a page whose forms autosave (`templates/hub/guild_edit.html`, driven by `static/js/guild_autosave.js` and answered by `hub/autosave.py`) there is no submit at all: the form carries `data-autosave` (or `data-autosave="change"` to skip the typing pause), `data-formset="<prefix>"` and `data-formset-required="{{ formset.empty_form|required_fields }}"`; each row is `[data-formset-row]`, the rows live in `[data-formset-rows]`, the clone source is `<template data-formset-template>`, and the add and the per row Delete / Remove buttons are `data-formset-add` / `data-formset-remove` with no `onclick`. The script posts the whole form on every change, stamps each returned pk into the row's hidden `id`, renumbers the rows saved first, and on Delete flips the row's `DELETE` field (made on the fly for a row saved since the page loaded) and posts; a form with `data-autosave-confirm="<confirm_id>"` opens that confirm first, whose `confirm_js` dispatches `pl-guild-autosave-delete`. A half typed new row (a required field still blank) is posted as it rendered, so Django skips it while the rest of the form saves. A cloned row's inline scripts are swapped for fresh copies once it is in the page (`runInlineScripts`), so `components/image_field.html` works in a row added with "+ Add" (the Orientation Types photo, #502). A page may show one save pill per card instead of one per page (the Tours page's My Hours and Settings tabs, #1279, `tours/partials/_save_status.html`): each card, or the form itself, carries `data-autosave-key="<name>"`, the component holds the key of the save last posted in `savingKey` (the nearest key around the control that changed) and `refused` after a 422, and a card's pill shows only while `savingKey` is its own, reading "Not saved" beside a refused field. A long page wants this, since one pill in the header is off screen while the member edits a card below it. A 422 hands the pill to the card holding the first error, so a form spread over several cards says Not saved where the reason is. A 200 may also name `"gone": {"<prefix>": [index, ...]}`, rows deleted elsewhere since the page loaded, which the script removes like deleted ones (`hub.autosave.autosave_saved(gone=)`; the tours hours formset's `gone_rows`).

## Report Pages

A report page shows numbers for a period: the kiln Reports tab (#1234) first, the orientation discounts report (#1856) second, and every report page after them. Each one is built from the pieces below and styled by one stylesheet, `static/css/reports.css`, with its tooltip in `static/js/reports.js`; a page file adds only what is its own. The markup is the partials in `templates/components/report/` (`period_bar`, `head`, `tiles`, `split`, `rank_card`, `rank`, `steps`, `print_section`, `icons`, the page's own icons passed as `page_icons`), which take a `report_key` that names the ids and data attributes; their data is `core/reports.py` (`ReportPeriod`, `previous_window`, `delta`, `Tile`, `SplitPart`, `RankList`, `StepList`, `report_months`, `money`) and the period's form is `core.forms.ReportPeriodForm` (this month, or `opens_on_last_month`). Copy none of it. A new report page follows this section, and an old one that is reworked moves onto it. Reference: the kiln Reports tab (`templates/kiln/reports.html`, its print page `kiln/report_print.html`); with filters and a table of rows, the Discounts tab (`templates/hub/orientation_discounts.html`, `hub/orientation_discounts.py`).

### The Pieces, Top to Bottom

| Piece | Class | What it is |
|---|---|---|
| Wrapper | `.pl-report` | Holds the palette tokens. Everything below sits inside it. |
| Period bar | `.pl-report-period` | One card above everything it scopes. Left: `__modes`, two `.pl-equip-chip` buttons, Month and Dates. Month shows `‹ [October 2026 ▾] ›` (`__step` links either side of a `<select>` that submits on change; a step past the picker's months is `aria-disabled`, so › is disabled on the current month). Dates shows From and To (`__dates`, To inclusive) and Show. Right: `__actions`, a `.pl-btn-pair` of `pl-btn--secondary` Download CSV and Print / Save as PDF (Rule 24 attributes on both). A bad range is `__error` under the row. A page's own filters go between the two (`__filters`, passed as `filters_template`): a GET form of selects that submits on change and carries the period, while every period form, step and download link carries the filters (`carried_filters`, `filter_query`). |
| Heading | `.pl-report-head` | `__title` the period ("October 2026"; a range by its days), `__dates` the days and, when deltas show, "compared with September 2026". |
| Hero tiles | `.pl-report-tiles` > `.pl-report-tile.pl-report-tile--{slot}` | 2 to 4 tiles. Each: `__icon` (a 2.25rem chip tinted in its slot), `__label` (sentence case, no colon), `__value` (Lato 900, proportional figures, a unit in `__unit`), `__delta`, optional `__note` (one muted line, e.g. "2 tickets had no size"). No plot, so no tooltip. |
| Delta | `.pl-report-delta--up` / `--down` / `--same` / `--none` | ▲ or ▼ plus the change in bold, then "vs <previous period name>": "▲ 2 vs September". Counts under 100 show the change itself; larger values add the percent ("▲ 2,440 (+13%) vs September"). Equal: "Same as September". Nothing before: "Nothing in September to compare". Neutral ink by default; only a page that declares a direction good (`.pl-report-tiles--up-good` / `--down-good`) colours the bold part with `--pl-lifecycle-live` / `--pl-lifecycle-cancelled`. The arrow carries the direction, never colour alone. A month compares with the month before; a range compares with the same number of days just before it. The previous period comes from the same function as the current one, never a second calculation. |
| Split bar | `.pl-report-split` | Parts of one whole (bisque and glaze runs). `__bar` of `__seg--{slot}` segments sized by value, 14px tall, 2px surface gap, 4px rounded outer ends. `__legend` under it: swatch, name, value, share. At most 4 parts; past that, a ranked list. |
| Ranked list | `table.pl-report-rank` in a `.pl-report-card--{slot}` | The default for "who or what used how much". A real table (name, value, optional share), sorted descending. Under each name a 6px `__track` with a `__fill` whose width is value / largest value (the top row is full). Values are text ink, right aligned, `tabular-nums`; the bar never carries the number alone. `__share` (percent of total) only when the rows partition the total; drop it when one thing counts under several rows (glazes). Hover or focus on a row shows the tooltip; the row is the hit target. |
| Step list | `table.pl-report-rank.pl-report-steps` | For a flow somebody can leave part way (the class sign-up form, #1937): its steps in order, never sorted, with Reached and Left here. Built by `core.reports.steps` from how many reached each step. The bar is measured against everyone who took the first step: solid went on, striped (`__left`) left here, with a `__key` under the table. The step most people left carries the `__mark` "Most leave here"; the finish line is the foot. |
| Card | `.pl-report-card` | A `hub-card` with `__title` (Title Case h2, Rule 22) led by its slot swatch, and `__sub` (one muted line). |
| Grid | `.pl-report-grid` | Cards in two columns from 1100px (the long list left, the short ones stacked right in `__stack`), one column below. |
| Tooltip | `.pl-report-tip` | One per page, drawn by `static/js/reports.js` from an element's `data-tip-value`, `data-tip-name` and `data-tip-more`, filled with `textContent`. Value first and bold, then the name, then context ("16% of kiln use"). Same on keyboard focus (the element is a tab stop). Enhances only: every value is also in the row. |
| Empty | `.pl-report-empty` | Replaces tiles, split and lists when the period has nothing: an icon, "No firings were unloaded in October 2026." and a hint ("Try another month or a wider range of dates."). The period bar and actions stay. |

A bar's size is the one value a template writes inline, as a custom property (`style="--pl-w: 42.0%"` on a fill, `style="--pl-grow: 7"` on a split segment): it is data, and the stylesheet does the styling (Rule 9).

### Colour

All colours are tokens on `.pl-report`, from house hues (gold, `--hub-blue`, the live green, the admin violet, the developer rose, plus a clay for kiln), stepped per theme and validated as a set with the dataviz validator (adjacent pairs) against `--hub-card-bg`:

| Slot | Token | Dark (on `#181b24`) | Light (on `#ffffff`) |
|---|---|---|---|
| 1 clay | `--pl-report-1` | `#d0643f` | `#c4532f` |
| 2 blue | `--pl-report-2` | `#3d8bd4` | `#2f6fb0` |
| 3 green | `--pl-report-3` | `#3f9a63` | `#1f7a52` |
| 4 violet | `--pl-report-4` | `#9a7be0` | `#6d3fc0` |
| 5 gold | `--pl-report-5` | `#bf8820` | `#b07a12` |
| 6 rose | `--pl-report-6` | `#d55181` | `#a83a85` |
| accent | `--pl-report-accent` | `--color-tuscan-yellow` | `#b07a12` |

Validator result: every check passes in both themes; worst adjacent CVD ΔE 15.2 light / 12.0 dark (target 8), normal vision 16.4 / 18.9 (floor 15), every slot at least 3:1 on the card. Rules:

- **Slots in order, never cycled.** A two part split is slots 1 and 2. Six is the cap; more becomes "Other" or a ranked list.
- **A colour follows its thing across the page.** On Kiln Reports bisque and clay are slot 1 and glaze slot 2, in the split, the tiles and the lists alike.
- **One colour per ranked list.** Bars inside a list share their card's slot (never darker for bigger); a list with no thing of its own wears `--pl-report-accent`.
- **Text is never in a series colour.** Values, names and legends are `--hub-text` / `--hub-text-muted`; the colour rides the bar, swatch or icon chip beside them.
- **Tracks and tints** are `color-mix(in srgb, <slot> 16%, transparent)`; nothing else is mixed by hand.
- **Status is not a series.** Good and bad stay on the lifecycle tokens with an arrow or icon.

### Phone (Below 640px)

Tiles 2 by 2 (value 1.6rem). The period bar stacks: chips, then the month row full width (arrows 44px), or From and To side by side, then the action pair full width at 48px. The grid is one column. A ranked list stays a list, not `.pl-members-table` cards: name and value on one line, bar under, names wrap (`overflow-wrap: anywhere`), the share column hides (it is in the tooltip and the CSV). Nothing scrolls sideways.

### Print / Save as PDF

A standalone page (`.pl-report-sheet`, forced light like the flyers, `data-pl-new-window` on the link, registered in `tests/new_window_links_lint_spec.py`) on one Letter page: `@page { size: letter }`; the organisation and report name, the period and the printed date; tiles as four boxed figures with their deltas; the split bar; the lists in two columns. `print-color-adjust: exact` on bars and swatches; `break-inside: avoid` on tiles and rows; no buttons, tooltips or chips. Opens the print dialog on load. A report that also prints its rows may run past one page: a small print stylesheet moves the margin from the sheet to `@page` and repeats the table head (`orientation-discounts-print.css`).

### Dark and Light

Both themes come from the tokens above, never a second hard coded palette. Check both before the screenshot (Rule 7, Rule 26).

### Later Adopters

These predate the standard and are left as they are until each is reworked; when one is, it moves onto these pieces:

- **Growth**: swap `--pl-growth-*` for the report slots and move its tiles and range bar onto `.pl-report-tile` / `.pl-report-period`; its line and stacked charts stay page specific but read colours from `.pl-report`. Drop `tabular-nums` from the tile value.
- **Payments Dashboard**: its money tabs (Payments, Transactions, Reconciliation, Credits, Snapshots) use the period bar and `.pl-report-tile` since #1897, through `billing.dashboard.period_bar` and `MoneyTile` (a tile with no icon and no change against last period). Overview and the snapshot page still draw `.pl-stat`.

Settled by this standard: tile values are Lato 900, proportional, left aligned, in ink (not `tabular-nums` as on Growth, nor gold and centred as on Payments); slots are house hues, not the dataviz defaults; card titles are Title Case headings with a swatch, not uppercase eyebrows.

## Interaction Patterns

| Scenario | Pattern | Example |
|----------|---------|---------|
| Quick action (1-3 fields) | Modal + Toast | "Add to Tab", "Enter Your Own Price" |
| Data entry (4+ fields) | Inline form on page | Profile settings, billing settings |
| Destructive action | Confirm modal | Delete product, void charge |
| Success feedback (HTMX) | Toast notification | "Added to your tab!" |
| Success feedback (full page) | Django messages | Login, signup |
| Optional / secondary form on a page | Toggle button reveals it (`x-show`, closed by default) | The Spaces "Request this space" form (`hub/partials/_space_request_form.html`) |

**Rule of thumb:** If the action doesn't need the user to leave the page, use a modal + toast. If it's a full form with many fields, use an inline form or dedicated page.

### Inputs That Take Room Start Collapsed

When a new input takes a lot of space (a list of pills or checkboxes, a formset row, a block of fields), the page shows the chosen values and an **Edit** button, and the controls expand only when the member interacts with it. A page full of open controls buries everything around it; the values are what a returning manager came to read.

- **Collapsed is one line:** the row's label, its chosen values (read only pills, or a short summary such as "Mon, Wed · 9:00 AM to 5:00 PM"), and an Edit button on the right (`pl-btn pl-btn--secondary pl-btn--sm`, `aria-expanded`, reading "Edit" while closed and "Done" while open). Show an honest empty state ("Nothing ticked yet") rather than a blank line.
- **The fields stay in the DOM.** Hide the body with `x-show` (plus `x-cloak` when it starts closed), never `x-if`, so one Save still posts every row. Layout goes in a CSS class, never an inline `display` (Rule 12). Give the hidden body no `id`: on a boosted Save, htmx settles an element whose `id` was also on the old page by writing the server's `style` back after Alpine has already hidden it, so a saved row comes back open.
- **A new or errored row starts open.** A row just added with "+ Add", the empty `<template>` it is cloned from, and every row after a Save that failed on them render open, so the member sees what to fill in or fix. A saved row starts collapsed.
- **The summary follows the edit.** Build it from the row's own controls in the browser, with the same words the server writes, so it is right when the member presses Done without saving.
- Delete and Remove live inside the expanded body (*Editable Lists & Destructive Actions*).

References to copy: the Opening Hours row (`templates/hub/partials/_equipment_hours_row.html`, its `plEquipHoursRow` component in `templates/hub/equipment_manage.html`), the collapsed orientations (#744, `templates/hub/partials/_orientation_row_summary.html` with `static/js/orientation_row.js`), and the Ways to Qualify editor (`templates/hub/partials/_equipment_way.html`, `plEquipWays` in `static/js/equipment_ways.js`).

## HTMX Patterns

### Form submission returning a toast

```python
# views.py
from hub.toast import trigger_toast

def add_to_cart(request, pk):
    # ... validate and process ...
    response = HttpResponse(status=204)
    trigger_toast(response, "Added to cart!", "success")
    return response
```

```html
<!-- template -->
<form hx-post="{% url 'hub_cart_add' guild.pk %}" hx-swap="none">
    {% csrf_token %}
    <input type="hidden" name="product_pk" value="{{ product.pk }}">
    <button type="submit">Add to Tab</button>
</form>
```

### Loading a partial into a modal

```html
<button
    @click="$dispatch('open-modal', 'my-modal')"
    hx-get="{% url 'my_partial' %}"
    hx-target="#my-modal-body"
    hx-swap="innerHTML">
    Open Form
</button>
```

### Scripts under hx-boost

`hub/base.html` boosts the whole body (`hx-boost="true"` + the `head-support` extension), so an in-app navigation is an htmx **body swap**: `<head>` is merged tag by tag (a tag the next page also carries is kept, new ones are appended and run, missing ones are removed) and `<body>` is replaced, with every script tag in the new body duplicated and executed again. Where a script sits therefore decides how many times it runs.

| Script | Where | Why |
|--------|-------|-----|
| htmx, head-support, Alpine, `hub_boot.js`, `biometric-auth.js`, `pl_help.js` | `hub/base.html` `<head>`, `defer` | Run **once per document**. A second htmx replaces `window.onpopstate` and breaks Back; a second Alpine initialises the page before page scripts have registered their components. Never load either again from a page. |
| **Every** static file that registers an `Alpine.data(...)` component (`hero_placement.js`, `session_calendar.js`, `card_focus.js`, `space_map.js`, `guild_autosave.js`, `list_calendar.js`, `orientation_row.js`, `price_terms.js`, `equipment_ways.js`, `inquiry_member_picker.js`, `tab_picker.js`, `pl-rotator.js`, `pl-upcoming-queue.js`, `tour_dates.js`, `social_submit.js`, `social_share.js`), even one only a single page uses, and `guidance.js` (a delegated `document` listener, kept beside `tab_picker.js`), `pl_reorder.js` (the grip and arrow reorder of Slideshow rows, `window.plReorder`, shared by the Leadership Directory editor and Guild Settings > Staff) and `guild_staff.js` (the Staff tab's order saves, delegated on `document`, after `pl_reorder.js`) | `hub/base.html` `<head>`, `defer`, **before** `alpine.min.js` | Alpine initialises a swapped page a microtask after htmx inserts it, before any script the page itself loads could arrive, so the component has to be registered before the navigation starts. A body or `extra_head` copy is dead on every in-app arrival (`cardFocus is not defined`). Register defensively, on whichever side of `alpine:init` the script lands: `if (window.Alpine) register(); else document.addEventListener('alpine:init', register);` |
| An inline `<script>` in a page or partial that registers a component or defines a function `x-data` calls | In the body content, as today | htmx runs it synchronously as it inserts the page, before Alpine initialises anything. Use the same defensive registration (`hub/wiki_edit.html`); a plain `alpine:init` listener never fires on a boosted arrival. |
| Anything else in `<body>` (`_tour.html`, the toast and loading bar scripts, `hero_cropper.js`) | Body | Re-runs on **every** boosted arrival. Make it a guarded IIFE (`if (window.__x) return; window.__x = true;`) or delegate on `document`; per-page boot logic that needs the fresh DOM belongs here on purpose. |

head-support keys head tags by their exact `outerHTML`, and the static storage hashes filenames, so the first boosted arrival after a deploy re-appends and executes every head script whose hash changed: harmless for the component files (a second registration overwrites the first), but an htmx or Alpine upgrade recreates the second-instance state for that document until the next full page load. Never boost into another document either: the Django admin loads its own Alpine, so every anchor into `/admin/` from a hub page carries `hx-boost="false"`.

Never `document.body.addEventListener(...)` from a head script at parse time (there is no body yet); listen on `document`, htmx events bubble there. `tests/hub/base_scripts_spec.py` pins the head order, fails if htmx or Alpine ever lands back inside `<body>`, and fails if a `static/js` file that calls `Alpine.data(` is missing from the head; `tests/e2e/boosted_navigation_spec.py` drives the real boosted arrival at the composer.

**Two rules for a body script's own bookkeeping**, both learned from bugs that looked correct on a single visit (issues #382, #383):

- **A "has this run already" flag for something bound to `document` goes on `window`, never in the IIFE.** The whole file is re-executed in a fresh scope on every boosted arrival, so a `var bound = false` is rebuilt as `false` each time and guards nothing. `window.plRteSettleBound`, `window.plMapEditorDocumentBound`.
- **A "have I claimed this node" key is a property on the element, not a `data-` attribute.** `element.plThingReady = true`, not `element.dataset.thingReady = "1"`. See `readyOnce` in `rich-editor-init.js` and `space_map_editor.js`. An attribute is markup, and markup gets serialized, so a node can come back from somewhere already claimed and the init silently does nothing. A property lives on the element object and dies with the node. (`pl_tour.js` still keys its two guards on the `data-pl-init` and `data-pl-tour-init` attributes. They are safe **only** because the rule below removed the one thing that serialized them; if a snapshot ever returns, they break the same way.)

**A view that answers some requests with a fragment and can be reached by a GET must use `core.htmx.wants_fragment`**, not a hand-written header check. `HX-Request` alone is not enough (a boosted navigation carries it too), and excluding `HX-Boosted` is only half the answer: since Back is a refetch, a history restore is *precisely* a non-boosted `HX-Request`, so a check that only excludes boosted requests hands the member a bare fragment where their page used to be. That shipped once on the public class catalog: 341,276 bytes with a document, 339 without. A restore is a GET, so `@require_POST` views cannot be reached this way; the six that still hand-roll the check (`registration_send_payment_link`, `registration_mark_paid` and `registration_confirm_pending` in `classes/views.py`; `hub_equipment_orientation_hours_save`, `guild_orientation_hours_save` and `hub_wiki_verify` in `hub/`) are correct for that reason, not because the check is fine. Drop the decorator and they are wrong.

**An element a script decorates carries no `id`.** On a swap, htmx copies the outgoing page's `class`, `style`, `width` and `height` onto every incoming element whose `id` is on both pages, then puts the server's values back on a 20ms settle timer. A boosted Save that redirects to its own page matches every id, so a class a body script adds during the swap is overwritten at settle. The rich-text mount carried an id and lost Quill's `ql-container ql-snow` that way after every thank-you email Save. Key such an element on a `data-` attribute (`data-rte-for`), or initialise it on `htmx:afterSettle`.

The hub keeps **no htmx history cache** (`hub_boot.js` sets `htmx.config.historyCacheSize = 0`), because a snapshot of this body is a snapshot of Alpine's and Quill's output rather than of the markup the server sent: restoring it duplicated every `x-for` expansion in the class composer and brought back a rich-text editor that looked mounted and swallowed everything typed into it. Back is a refetch, so what a member returns to is server markup that Alpine initialises once. Do not add an `hx-history-elt` or otherwise reintroduce the snapshot.

### Updating another element after a form submit (OOB swap)

```python
# Return the updated element in the response body
response = render(request, "hub/partials/tab_pill.html", {"tab_balance": new_balance})
trigger_toast(response, "Items added to your tab!")
return response
```

```html
<!-- In the partial, use hx-swap-oob to update the tab pill -->
<a id="tab-balance-pill" hx-swap-oob="true" ...>${{ tab_balance }}</a>
```

## Email Templates

Emails live in `templates/**/emails/` (plus a few auth ones in `templates/account/email/`) and go out through the notification spine (`emit()`) or the helpers in `classes/emails.py` / `core/email.py`. Getting these right has burned us repeatedly — a "reminder" or "confirmation" that's a dead skeleton: the class name as plain text, one vague button, nothing that helps the reader actually do the next thing. The bar: **every email helps the recipient act, not just informs them.**

> Inline styles are the **exception to Rule 9 here.** Email clients strip `<style>` blocks and external CSS, so email templates style inline on purpose — match the existing shell, don't "fix" it into classes.

Mandatory for every transactional / notification email:

- **Link the subject noun.** The thing the email is about — class title, guild name, event name, the registration/order — is a **clickable link to its detail or management page**, never dead text. (The class reminder links `{{ offering.title }}` to the public class page; do the same for guild names → guild page, events → the calendar, receipts → billing.)
- **One obvious primary CTA, plus the helpful secondary links.** A reminder links to *Manage Registration* **and** *see full class details (what to bring, parking)*; a receipt links to billing history; a time-sensitive email offers add-to-calendar. Don't make the reader go hunting for the next step.
- **Surface the human content.** If a person wrote something relevant — an instructor's welcome/prep note, a guild lead's message — show it; don't send the bare scaffold. Guard it (`{% if offering.welcome_email_ready %}`) so it only appears when set.
- **Absolute URLs only.** Build links with the `_absolute_url()` helper (book-site base) or the spine's absolute-URL resolver — never a bare `/path`, which dead-ends in a mail client.
- **Branded shell, no "BETA".** Use the branded layout (`templates/membership/emails/_base.html`); the app is past beta — no stale BETA badge in the header.
- **Never ship a text-only email.** Every email has an HTML body in the branded shell — set `html_template` / `html_body` (a `.txt` fallback is fine, but `html_template=None` / a bare `Message(body=…)` ships unbranded plain text). For a flat-text body, wrap it with `_flat_text_email_html()`.
- **Copy-mode (spine) emails must be *styled* by the shell, not just wrapped by it.** The default copy in `core/events/copy.py` is bare `<p>`/`<a>` with no color — on the dark `#092E4C` card that renders black text and default-blue links (color doesn't inherit into `<a>`). `core/events/templates.py::_style_copy_fragment` + the `notification_shell.html` wrapper inject the cream/gold styling centrally; if you add a new spine event, verify its email renders cream-on-dark with gold links (not black-on-dark).
- **Subject and body agree on timezone** (project / Portland). A subject rendered in UTC over a body in local time is a bug.
- **Keep `.txt` and `.html` in sync.** Every email has both; change one, change the other.

Canonical example to copy: `templates/classes/emails/reminder.{html,txt}` and its builder `build_class_reminder_occurrence` in `classes/emails.py` — it adds `class_url` via `_absolute_url(reverse("classes:public_class_detail", …))`, links the title, surfaces the instructor note, and links to the full details.

## Rules for Claude / AI Agents

1. **Always use `components/form_field.html`** for form fields — never render raw `{{ field }}` with manual label/error HTML.
2. **Always use `components/modal.html`** for modals — never build one-off modal HTML with custom overlay/backdrop.
3. **Always use `components/toggle.html`** for boolean fields — never render checkboxes directly or build custom toggle HTML. **Exception:** a formset's `DELETE` field is not a user-facing boolean — render it hidden behind a real Delete button (see *Editable Lists & Destructive Actions*).
4. **Use the `pl-` CSS prefix** for all new component classes. Never add classes with other prefixes.
5. **Quick forms (1-3 fields) → modal.** Longer forms → inline or dedicated page.
6. **After mutating actions, return a toast** via `trigger_toast()`. Don't redirect with Django messages for HTMX requests.
7. **Test both dark and light themes** when adding new CSS.
8. **Card layout:** Wrap content sections in `<div class="hub-card">` for hub pages.
9. **No inline styles.** Add a CSS class instead; spacing modifiers such as `pl-btn--spaced` exist so a one-off margin never needs a `style=`. The one place inline styling is correct is an email template (Rule 15). A `<style>` block inside a template's `extra_head` fails the pre-push hook (`scripts/check_no_inline_style_in_extra_head.py`).
10. **Image placeholders:** When designing product cards or profile sections, leave space for future image support but don't build upload infrastructure.
11. **Editing a list of rows, or deleting something?** Follow *Editable Lists & Destructive Actions* — `extra=0` + a "+ Add" button, real Delete buttons (never toggles) that save the page, with `pl-btn--spaced` so they clear the field above.
12. **Never put `display` in an inline `style` on an `x-show` element.** Alpine's `x-show` *removes* the inline `display` property when it reveals the element, so inline `display:flex`/`grid` silently reverts to the default on first show (collapsing flex columns, etc.). Put the layout in a CSS class — Alpine only toggles `display:none` on/off and the class provides the real display.
13. **Never inline-style a form control (`<select>`/`<input>`/`<textarea>`) with `background`/`color`.** Give it a CSS class that uses the theme's input tokens, or scope it under an existing field wrapper — `.hub-form-group` on hub pages, `.reg-field` on public-classes pages, `.bk-field` on book-account pages — which already style any `input`/`select`/`textarea` inside them. (A bare, un-wrapped `<textarea>` on a hub page renders as a browser-default white box — wrap it in `.hub-form-group`.) Valid input tokens: `--hub-input-bg` / `--hub-input-border` / `--text` (hub + public-classes pages) and `--bk-input-bg` / `--bk-input-color` (book-account pages). **`--surface` is NOT a defined token** — `background:var(--surface,#fff)` silently falls back to white, so the control renders as a white box with near-invisible light text on the dark theme. Also style `select option { background; color }` — native option popups don't inherit the select's colors.
14. **Native `<input type="date">` / `<input type="time">` need dark-mode help.** The browser's picker icon (`::-webkit-calendar-picker-indicator`) is black by default — invisible on the dark theme. Invert it (`filter: invert(1)`) and reset it under `[data-theme="light"]` (`filter: none`). Let the whole field open the picker, not just the icon: `@click="(() => { try { $el.showPicker() } catch (e) {} })()"`. The arrow IIFE matters: an Alpine handler is an **expression**, so a bare `try { … }` statement is a SyntaxError on every render. `tests/alpine_expression_lint_spec.py` enforces that half.
15. **Building or editing an email?** Follow *Email Templates* above — link the subject noun (class/guild/event/order) to its page, give one clear CTA plus the obviously-helpful secondary links, surface any human-written note (guarded), use absolute URLs and the branded shell (no "BETA"), keep subject/body in one timezone, and keep `.txt` + `.html` in sync. Inline styles are expected in emails (clients strip external CSS) — the one place Rule 9 doesn't apply.
16. **Image-upload fields use the draggable upload component — never a bare `<input type="file">`.** Every image field gets the drag-and-drop drop zone: either `components/image_field.html` or the local `.cls-image-upload-zone` pattern (a hidden file input inside a `<label class="cls-image-upload-zone">` with `.cls-image-upload-label` / `.cls-image-upload-hint`, and a `.drag-hover` class toggled while dragging). Always pair it with a **recommended-size tooltip** via the `.pl-help` `?` bubble — e.g. signage slides: "1920×1080 (16:9), JPG or PNG. Up to ~2400px wide." A raw `{{ field }}` file input renders the browser-default control with no drag target and no guidance. **In a formset that clones rows client-side** (a "+ Add" button copies a `<template>`'s `innerHTML`), do NOT rely on `image_field.html`'s per-field inline `<script>` — cloned `innerHTML` never executes its scripts, so a freshly-added row's drag/preview would be dead. Drive every zone from a single **delegated** script bound to the rows container (`change`/`dragover`/`dragleave`/`drop`), like the Slideshow Slides editor in `templates/hub/admin/site_settings.html`, or have the "+ Add" code swap the cloned row's scripts for fresh copies after it inserts the row, as the Orientation Types editors do (`runInlineScripts` in `guild_autosave.js`). **Kiln exception:** kiln pages, used on a phone at the shelf and the kiln, use the take or choose camera control instead (the ticket form's photo tiles, and `kiln/partials/_photo_pick.html` for a crew message or unload note), with the size cap in the hint line ("up to 10 MB") rather than a `?` bubble.
17. **`{# … #}` comments are single-line only.** A `{# #}` that wraps to a second line renders as visible text on the page. Use `{% comment %} … {% endcomment %}` for anything longer. Enforced by `tests/template_comment_lint_spec.py`.
18. **Buttons never touch an adjacent section.** A submit/action button at the end of a card or form gets clear breathing room (≥ `1.5rem` margin) before the next section heading or card begins — a button visually butting against the following section's title reads as belonging to it. Check the rendered page, not the template.
19. **A "?" help tooltip is the `.pl-help` bubble — never a native `title=` attribute or a hand-rolled popover.** Wrap a `.pl-help__icon` and a `.pl-help__bubble` inside `.pl-help` (see *Help tooltip* in the Component Library). It is CSS-only, so unlike the Community Calendar's one-off inline Alpine popover it works even on pages without Alpine (e.g. the token email-prefs page). Add `pl-help--right` when the icon sits in a narrow right-hand column.
20. **Per-minute time pickers are DISCONTINUED. Never use `<input type="time">` for scheduling.** Nobody schedules a meeting at 6:07 — every time-of-day field is a plain `<select>` of half-hour increments (15-minute only where a real need exists), like the guild "Meeting time" dropdown. Use the shared half-hour choices for new time fields; don't invent a new list. Native time inputs also drag in the Rule 14 dark-mode picker fixes for no benefit. (Duration stays a dropdown of sensible lengths, as in the session scheduler.)
21. **The Save button is the LAST thing in a form, and it just says "Save".** Never place inputs, toggles, or other controls *below* a save/submit button — a Save with fields stranded underneath reads as broken and users miss the controls beneath it. When a tab mixes a batch-save form with immediate-effect controls (e.g. an action toggle), put the immediate controls FIRST and the save form LAST so its button sits at the very bottom with nothing under it. Label the primary submit button simply **"Save"** — not "Save member" / "Save capabilities" / "Save preferences"; the surrounding tab/heading already says what's being saved. The member-edit Permissions tab is the reference layout. **Exception: a save that sends something to members names it.** The event editor's button reads "Save and announce" or "Save and schedule" while saving would announce, and plain "Save" once the event is live; the propose page's "Publish event" and "Submit for review" do the same. The label is the promise, so take it from the same flag the view acts on (`CommunityEventForm.saves_announce`), never from a second guess in the template.
22. **Section and card headings use Title Case — Capitalize Every Word.** A heading like "How it goes out" reads as unfinished; write "How It Goes Out". This is a site-wide copy convention for `<h1>`/`<h2>`/`<h3>` section titles, card headers, button labels and the arrow links that close a card ("See Past Polls →", never "See past polls →"); NOT body copy, hints, or sentence-style descriptions. Small words (a, an, the, and, or, of, to, in, on, for, at, by, with, as, per, vs) stay lowercase unless first. The arrow links are enforced by `tests/more_links_title_case_spec.py`. Where a heading is generated or awkward to retitle string-by-string, enforce it with `text-transform: capitalize` on the heading's CSS class. Email Members' section titles (`.pl-compose-section__title` / `.pl-compose-channel__title`) do exactly this, rendered in the brand gold (`--color-tuscan-yellow`) at a larger size so section headers actually read as headers.
23. **Scripts on hub pages follow *Scripts under hx-boost*.** htmx and Alpine load once from `hub/base.html`; a static file that registers an Alpine component loads from that `<head>`, deferred, before Alpine, and registers on whichever side of `alpine:init` it lands; a body script re-runs on every boosted navigation. Enforced by `tests/hub/base_scripts_spec.py` (head order, nothing loads htmx or Alpine twice, every `Alpine.data` file is in the head) and driven end to end by `tests/e2e/boosted_navigation_spec.py`.
24. **A link to a download carries `hx-boost="false"`.** `hub/base.html` boosts every same-origin anchor and form under its body, so a link to an attachment (an `.ics`, a QR image, a CSV export, an uploaded document) is fetched over XHR and its raw text swapped into the page in place of a download, with the file's URL in the address bar. The `download` attribute alone changes nothing; htmx 2.0.4 does not look at it. The attribute is inert on a page that is not boosted, so every such link carries it and no template has to know its base. A link to one of **our own** attachments also carries `data-pl-download`: the Capacitor shells drop a download outright (no download handling on either platform yet), so `static/js/native-downloads.js` hides marked links inside the native app and does nothing in a browser. Links to uploaded documents are not marked, because they live on another host that the shells hand to the system. Enforced by `tests/download_links_lint_spec.py`, which registers every view that sets `Content-Disposition` (a new one fails the spec until it is listed) and holds every anchor or form that points at one, including through the Share & Print card, to both attributes; driven end to end by `tests/e2e/event_ics_download_spec.py` and `tests/e2e/native_download_links_spec.py`. A Django-client spec cannot see this, because the response itself is a correct attachment. **A same-host `target="_blank"` link to a standalone page carries `data-pl-new-window`.** Inside the native app `static/js/native-new-tab-links.js` opens a same-host new-tab link in place (the iOS shell would hand it to Safari, which has no session), so a page with no hub navigation (a flyer, a QR or sticker sheet, a print page) would strand the member, iOS builds before #1762 having no back swipe; the mark leaves it to the shell. Enforced by `tests/new_window_links_lint_spec.py`: a link to a URL in its `STANDALONE_URL_NAMES` must carry the mark and no other link may, and every template that is a whole document of its own must be listed there, so a new one fails until its URL is registered. A flyer address an admin types into a link field is not covered.
25. **An input that takes a lot of room starts collapsed.** Show its chosen values and an Edit button; expand the controls only when the member interacts with it, keep them in the DOM (`x-show`) so one Save posts them, and open a new or errored row. See *Inputs That Take Room Start Collapsed* under Interaction Patterns.
26. **Be generous with spacing: nothing touches.** Every block that follows a control, a heading or another block clears it by at least `0.75rem` inside a form or modal and `1.5rem` between sections, on the 8px grid, through a CSS class. A block carries its **own top margin**; never lean on the element above for the gap, because `.pl-form-group:last-child { margin-bottom: 0 }` (`components.css`) strips the bottom margin of the last group inside any wrapper (an `x-show` div, a modal body) and `hub.css`'s universal reset (`* { margin: 0 }`) zeroes paragraph margins, so a bare `<p>` after a field renders flush against it (the Re-assign modal's sentence, #764). A free-standing line in a form or modal (a live summary sentence, a note under a picker) is `.pl-form-note` (`margin: 1rem 0 1.5rem`). Rule 18 and `pl-btn--spaced` are instances of this rule, not the whole of it. Check the rendered page in both themes before taking the screenshot: two things touching is a bug, not polish.
27. **A wrapper that reloads itself disinherits the attributes it owns: `hx-disinherit="hx-select hx-swap"`.** htmx inherits `hx-select`, `hx-swap` and `hx-target` down the tree, and `hub/base.html` boosts every anchor and form under its body, so a boosted link inside a `<div hx-get hx-select="[data-x]" hx-swap="outerHTML">` selects `[data-x]` from the next page and swaps that into the body: an empty page when the next page has no such element (Manage Bookings' View all into the Orientations Bookings tab, #768), or the pane alone, without header, tabs or sidebar (the Bookings tabs' chips). Name the attributes: `hx-disinherit="*"` is not the same thing, because `hx-boost` travels the same walk, so `*` turns every link and form inside the wrapper into a full document load (htmx 2.0.4). The three bookings refresh wrappers carry it; `tests/e2e/bookings_boosted_links_spec.py` fails without it, and fails on `*` because its stamp on `window` does not survive a document load.
28. **Size an input to what it holds; never stretch it across the card.** A number or a short code (days, a count, a price, a PIN) is a few characters wide (`width: 6rem`); a one line text field (a title, a question, an answer) stops at a readable width (`max-width: 520px`); only a textarea or rich text editor takes the full column. A few fixed values are chips, not a box: the New Poll composer (`polls/partials/_poll_form.html`) offers Runs for as five radio chips, types each answer into a pill the width of the vote button it becomes, and runs as wide as the cards around it. On a phone the capped field is simply full width. A 1,000px box for a two digit number reads as unfinished, and Felix rejected #928 for exactly this.
29. **Every new thing a person can create gets a Delete, not only an Archive.** Archive is an extra, never the substitute; Delete confirms first. See *Anything a person can make, they can delete* (Felix, 2026-11-17).
30. **Building a page that shows numbers for a period?** Follow *Report Pages*: `static/css/reports.css`, its tokens and pieces, the delta against the previous period, and the print sheet. No page gets its own tile, bar or palette.
31. **The sidebar and the Tools page are alphabetical, computed, never hand ordered (#1286, Felix: "100% a requirement for everyone").** The sidebar is Home alone, a divider, the main group, a divider, the resources (Help, Knowledge Base, Member Wiki, in that order), then Guilds by name. The main group sorts by the label the viewer reads, ignoring case, for every role and View As preview (Teaching and Host a Class each sort by their own text): add an entry as a `SidebarEntry` in `hub.context_processors._sidebar_main_nav`, a switchable feature with its `feature` key or anything else with its own `template`, never as a line in `hub/base.html`. The Tools page's sections are Admin, Webmaster (admins holding the Webmaster capability only), the viewer's guild and Classes, in that order (#1291), tile names never start with "Manage", and each section shows its cards alphabetically by title: a new card is a `ToolCard` in `hub.views.ADMIN_TOOL_SECTIONS` and its branch in `hub/partials/_tool_card.html`, which prints the table's title. `tests/hub/sidebar_order_spec.py` reads the rendered order for each role and fails on an entry out of place.
32. **Never draw a back link at the top of a hub page.** The layout's Back is the only one (*Back*); a page with a different parent names it in `{% block back_url %}`. `tests/hub/back_nav_spec.py` fails a hub template that adds an `&larr;` or `&#8249;` link above its title.

## CSS Files

All under `static/css/`. The pattern in use: one stylesheet per surface, linked from that surface's base or page template; anything two surfaces share goes in `components.css`. Add a new page's styles to a page file, not to `hub.css`.

| File | Loaded by | What goes here |
|------|-----------|----------------|
| `components.css` | `hub/base.html`, `admin/base.html` | Every reusable `pl-` component: buttons, modal, toast, toggle, form fields, help bubble. Shared by hub and admin. |
| `hub.css` | `hub/base.html` and the class screens | Hub layout, sidebar, topbar, and the hub page styles that accumulated before per-page files existed. It is the monolith (over 300 KB); add nothing page-specific to it. |
| `style.css` | `base.html` | Public pages: login, signup, landing. |
| `guild-logos.css` | `hub/base.html`, `classes/base_public.html` | The thin white edge every color guild logo wears (`img` whose path has `/guild_logos/` and `_color`), so its dark outline reads on the dark theme and the navy sidebar. B/W logos are excluded. |
| `unfold-custom.css` | `plfog/settings.py` (Unfold config) | Django admin overrides only. |
| `cms-public.css` | `classes/base_public.html` | The public class catalog. |
| `classes-register.css` | `classes/public/register.html` | The public registration form. |
| `book-account.css` | `account/*.html` | Login code and signup screens. |
| `class-flyer.css`, `guild-flyer.css` | the two flyer pages, and the guild donate flyer (`hub/guild_donate_flyer.html`, extending the guild flyer, #1386) | Printable flyers. |
| `event-flyer.css` | `hub/partials/_event_flyer_sheet.html`, on `hub/event_flyer.html` | A Community Event's flyer: a Letter sheet sized in container units, so it reads the same at any width; forced light. |
| `event-flyer-page.css` | `hub/event_flyer.html` | The page around the event flyer: follows the theme on screen, prints the sheet alone on one Letter page. |
| `qr-sheet.css` | `hub/equipment_flyer.html`, `hub/orientation_type_flyer.html` | The equipment and orientation QR sheets (#631): printable one page Letter flyers, forced light like the other two. |
| `calendar.css`, `session-calendar.css` | community calendar, guild pages, the Orientations and Reservations pages, class composer | Calendar grids. |
| `hour-grid.css` | `tours/calendar.html`, `hours/my_hours.html` | The hour by hour week (#1332, `components/hour_grid_week.html`, laid out by `hub/hour_grid.py`): hours down the left, seven day columns, a person's hours as a rail with a tint, bookings as cards that link to the booking, a day nobody covers striped; on My Hours, blocks (open hours dashed with their bookings inside, busy time hatched, side by side where they overlap) and a day off striped; the now line, and below 640px one day at a time under a seven-day button strip. A page opts its calendar's Week into it with `cal.week_template`; the shell then draws no week list under it, and every other calendar keeps the shell's week cells and list. |
| `member-edit.css` | `hub/admin/member_edit.html` | One admin page. |
| `member-directory.css` | `hub/member_directory.html` | The Member Directory's additions since #650: a card's leadership badge pills and the line of Leadership Directory titles under the name (`.pl-directory-titles`). Its older card rules stay in `hub.css`; the pill itself (`.pl-leader-badge`) is in `components.css`. |
| `leadership.css` | `hub/leadership_directory.html`, `hub/admin/leadership.html` | The Leadership Directory cards and its admin page. |
| `voting-admin.css` | `hub/admin/voting_*.html` | Voting admin pages. |
| `announcement-compose.css` | `hub/announcement_compose.html`, `hub/announcement_sent.html`, `hub/announcement_refused.html` | The Email Members composer's own additions (the Discord preview card, the line about a resumed draft, and the Poll side of #1142: the Email \| Poll segmented choice `.pl-compose-kind`, both options always visible, the question cards numbered by a CSS counter, option rows capped at 520px, the reminder select, a question's write-in row, and a poll results draft's read-only totals card `.pl-compose-poll-results`); its older styles still live in `hub.css`. The composer also loads `polls.css` for the Runs for chips. The sent view loads it for the preview cards, and the refused Send page (#415) for `.pl-compose-subject`, its 520px Subject. |
| `orientations.css` | `hub/orientations.html` | The Orientations page cards: owner line, meta line, the next bookable times, the Completed fold and the empty state. The member state rules they share with the guild and equipment pages stay in `hub.css`. |
| `orientation-discounts.css`, `orientation-discounts-print.css` | `hub/orientation_discounts.html`; `hub/orientation_discounts_print.html` | The Discounts tab (#1856): the bookings and by month tables' money columns, the bookings stacked by their card's width (a tablet beside the open sidebar), and on the print page their print tables and a margin on every page. The rest is `reports.css`. |
| `payments-dashboard.css` | `billing/admin_dashboard.html`, `billing/transaction_detail.html`, `billing/transaction_print.html`, `billing/statement_detail.html`, `billing/statement_print.html`, `billing/reconciliation_snapshot_detail.html` | The Payments Dashboard. The money tabs (#1897) are `.pl-tx-*`: a pane (`.pl-tx-pane`) that refreshes in place, cards, the source chips, the search and selects (`.pl-tx-tools`), the chosen recipient's bar (`.pl-tx-filter`), and `.pl-tx-table`, a `.pl-members-table` with money right aligned that stacks into two across cards at 1100px, since the open sidebar leaves it too narrow sooner than 768px. A transaction's own page adds its heading (`.pl-tx-top`), the amounts (`.pl-tx-sum`), the log (`.pl-tx-log`) and the records (`.pl-tx-ids`). A guild's or person's statement is made of the same pieces. |
| `transaction-print.css` | `billing/transaction_print.html`, `billing/statement_print.html` | A transaction's and a statement's print sheets (#1897): the pieces of its page at the sheet's sizes, its plain payouts table, and a margin on every page. |
| `bookings-tab.css` | `hub/orientations.html`, `hub/equipment_index.html` | The Bookings tab both pages share (#626, #627): chips (and the Needs Approval chip's count, #748), the filter bar that folds into a Filters disclosure on phones, and the stacked `.pl-members-table` row with its "..." pinned to the first line. The staff view's Print QR Sheet menu (#631). |
| `equipment-manage.css` | `hub/equipment_manage.html`, `hub/equipment_add.html` | The equipment Manage page's additions since #731: the `.pl-equip-panel` card spacing, an Opening Hours row collapsed to its summary line, the Ways to Qualify editor both pages share (#747, `.pl-equip-ways`, `.pl-equip-way`), the Needs approval switch and Needs Approval card rows (#748), and the Pricing card with its Who gets paid select, warn and status lines, and an unpaid hold's Upcoming row (#749). Its older rules stay in `hub.css`. |
| `equipment-detail.css` | `hub/equipment_detail.html` | The equipment page's additions since #747: the requirements banner's ways, each a short list with an "or" between them and a Done mark. Its older rules stay in `hub.css`. |
| `equipment-session.css` | `hub/equipment_session.html` | The session page a machine's session QR opens (#1096): one centred card read on a phone, the booking line, full width Start Session and Stop Session, the running dot, the session times pill (`.pl-session-times`) and the credit line. The Sessions switch's QR card on the manage page is `.pl-equip-session-qr` in `equipment-manage.css`; the Bookings row's button spacing `.pl-bookings-session` in `bookings-tab.css`. |
| `equipment-agreement.css` | `hub/equipment_detail.html`, `hub/equipment_manage.html` | The usage agreement (#734): the agree prompt card, the modal's scrolling text box, link and actions, the banner's text line, and the Details tab note on how many members agreed. |
| `equipment-schedule.css` | `hub/equipment_detail.html`, `hub/equipment_checkout_return.html` | The equipment page's schedule additions since #748: a request awaiting approval drawn dashed on the day timeline, the Book a Time terms line, and a row's state line and badge on Your Reservations Here; the price chip row, the live Total, the confirm's summary line and the reservation checkout landing card (#749). Its older rules stay in `hub.css`. |
| `guild-staff.css` | `hub/guild_detail.html`, `hub/guild_edit.html` | The Guild Staff list (#1535): the guild page card's rows (a name and its one title badge wrapping on a phone), and Guild Settings > Staff's list of Slideshow rows (`.pl-staff-list`, `.pl-staff-row`), its controls taking their own row on a phone. |
| `guild-settings.css` | `hub/guild_edit.html` | Guild settings styles added since #502: the settings card and the Reservations tab's item list. The page's older rules stay in `hub.css`. |
| `guild-members.css` | `hub/guild_detail.html`, when the Members tab shows | The guild page's Members tab (#1723, `hub/partials/_guild_members_tab.html`), for the guild's lead, staff and admins: one card whose header carries the follower count and the All, Oriented and Not Oriented chips (buttons, filtering on the client), ruled off from a `.pl-members-table` (Member with photo or initials, name, an account status pill when not Active, pronouns and Discord handle; Joined with how; Discord as a pill; Oriented On as one green pill per type or an amber Not Oriented; the standard member Actions "..."), stacked into labelled cards on a phone with the "..." pinned top right. |
| `announcements.css` | `hub/announcements.html`, `hub/announcement_sent.html`, `hub/email_members_release.html` | The Email Members page (#920: Drafts, Sent and Mailing Lists tabs, the list on top of `.pl-members-table` stacking, the admin Release Update card `.pl-release-entry`), the sent view's facts list and the Mailing Lists tab's guild list (`.pl-mailing-lists`). |
| `notifications-catalogue.css`, `notifications-edit-copy.css`, `notifications-edit-discord.css` | `hub/admin/notifications/*.html` | Notification admin pages. |
| `guidance.css` | `hub/base.html` (every hub page) | Guidance (#1007), lifted from `mockups/1007-whats-new.html`: the New! badge (`.pl-new`, a tiny gold dot whose "New!" text is drawn at zero size so it stays the accessible name; the phone picker's `.pl-new-dot`), the What's New button (`.pl-whats-new-btn`, labelled on Home, `--icon` on feature pages, `--unseen` for the dot and the one pulse and wiggle per 10 s), and the inside of the What's New modal (`.pl-wn-*`: the tab row with the modal's tab fade, date eyebrows, entries, the audience chip, the shots stepper (#1050: `.pl-wn-shots`, the 16:10 frame whose track slides between steps, the step list with the current one marked in the New! gold, `.pl-wn-lightbox` in the class gallery's shape) and a frozen entry's How it works lines, the actions row and the empty line). Every animation is off under `prefers-reduced-motion`, and so is the stepper's slide. |
| `search.css` | `hub/base.html` (every hub page) | Top bar search (#1477), lifted from `mockups/1477-search.html`: the magnifier button left of the bell (`.pl-search-btn`, its label and key hint hidden on a phone) and the box `components/modal.html` draws headless as `modal_id="search"` (`.pl-search`: the field, the result list with `<mark>` on the matched letters, where each lives and its one line, the empty and no match states, the key hints); full width at the top on a phone. `static/js/search.js` fills it. |
| `spotlight.css` | `hub/base.html` (every hub page) | The Spotlight (#708, #709), a static version card since #935 (`hub/partials/_spotlight.html`): the version pill, "Updated X" and Details, joined to the logo above the sidebar's divider; the Details panel (`hub/partials/_spotlight_expanded.html`: the latest update, Have an idea, the version link and the changelog view); a Spotlight message's own rich text everywhere (`.pl-ann-body`, the Home ticker's and the admin rows'); and Admin Tools > Spotlight's card and the add and edit page's errors. The changelog pager's styles sit with the changelog's in `hub.css`, `style.css` and `unfold-custom.css`. |
| `polls.css` | `hub/home.html`, `hub/announcement_compose.html` (the Runs for chips), `polls/index.html`, `polls/admin.html`, `polls/admin_poll.html`, `polls/ask.html`, `polls/ask_bad_link.html`, `polls/mine.html`, and `hub/guild_detail.html` when it shows the Polls tab | Polls (#925): the poll card (`polls/partials/_poll_card.html`; on Home `--home` and on a guild's Open Poll `--guild` draw no box of their own; a guild poll's name pill `__guild` on Past Polls), its tally with the member's Your vote pill (`_poll_results.html`, the count dropping under the answer below 480px), Past Polls' list and pager, Admin Tools > Polls (`.pl-polls-admin`: the open poll and the Past Polls table), and the Runs for chips (`.pl-poll-compose__lengths`, the email poll composer's; the rest of the one-question composer's `.pl-poll-compose` went with `_poll_form.html` in #1764); and a guild's Polls tab (`.pl-guild-polls`, `_guild_polls.html`: every list as wide as the Ask the Guild bar (#1764), email poll rows from `_email_poll_row.html` with `.pl-ask-list__count`; a 1.5rem column of cards, Ask the Guild's title and New Poll link on one row); Home's admin New Poll (`.pl-poll-home__new`) and slim no-poll block (`.pl-poll-home__empty`); and written answers (#925 part 3): the card's write your own form under a divider (`.pl-poll-card__write-in`), the composer's dashed write in preview (`.pl-poll-compose__writein`) and the Written Answers list under the counts (`.pl-poll-written`, `_poll_written.html`); and email polls (#1142, `polls/ask.html`, `ask_bad_link.html`, `mine.html`): `.pl-ask` (one 720px column, question cards as fieldsets, option rows at least 3rem tall with the native input enlarged and the picked row gold, the Responses table scrolling in `.pl-ask__table-wrap`, written answers with names) and the Polls page list `.pl-ask-list`. |
| `door-code.css` | `hub/home.html` | Home's utility row (#1007, `hub/partials/_home_utility_row.html`: `.pl-home-utility`, What's New and Show Me Around (`_home_tour_link.html`, shown only until the member tour is taken or dismissed, as tall as the button) on the left, the Door Code chip on the right) and the greeting under it (`.pl-home-greeting`, the description on one line from 1200px); the Door Code itself (#813, `hub/partials/_door_code.html`): the one line chip (`.pl-door-code--chip`, from 1200px) and the card under the quick links (below 1200px); the masked value with Tap to reveal / Tap to hide, the card's Changed line and an admin's Change link. |
| `home-guilds.css` | `hub/home.html` | Home's Your Guilds card (#1318): the heading row with Edit on its right (`.pl-home-guilds__head`), and the Edit Your Guilds modal (`hub/partials/_home_guilds_edit.html`): its intro line and Done, full width at 48px on a phone. The switch rows are the Guild Updates rows (`hub/partials/_guild_toggle_rows.html`, `.pl-guild-toggle-*` in `hub.css`), shared with Settings. |
| `home-featured.css` | `hub/home.html` | Home's Upcoming queue (#937, `hub/partials/_home_upcoming.html`): the featured card (the picture above the text on a phone, left of it from 768px, every picture a 16:9 frame; a photo covers it, an item with none gets the date poster in its kind's color, sized in container units), the cluster of previous, pause and next beside the kind pill, and the list's rows sliding under it. One color per kind from existing tokens, shared by the list's pill and the poster: class gold, event blue, meeting green, studio hours violet, orientation rose. Borrows `rotator.css`'s control and time bar classes. |
| `rotator.css` | `hub/home.html` | The `.pl-rotator` block for `static/js/pl-rotator.js` (`hub/partials/_rotator_controls.html`), moved out of `home-featured.css` in #890 and loaded by Home alone since #935, when the sidebar Spotlight and the Home banner stopped rotating: slides stacked in one grid cell so the tallest sets the height, the 400ms fade, arrows over the picture (on hover or focus with a mouse, always on touch), the time bar along its foot, the dots and the pause button, and the `prefers-reduced-motion` rules. Home's Upcoming queue (#937, `pl-upcoming-queue.js`, `home-featured.css`) borrows its arrow, pause and time bar classes for its own component. A pause lasts until play or logging out (#890): the rotator root carries `data-rotator-name` (`home-upcoming`), and `pl-rotator.js` keeps the pause in localStorage as `pl-rotator-paused:<user pk>:<name>`, the pk from `<html data-pl-user>` (both base templates, empty when signed out, never an email). A submit to a `/logout/` URL clears every key, and on load the script drops every key but the signed in user's (all of them on a signed out page, which is why `base.html` loads it too). With storage blocked a pause lasts for the page. |
| `home-announcements.css` | `hub/home.html`, `hub/admin/spotlight.html`, `hub/admin/announcement_form.html` | The Spotlight messages on Home (#889, named announcements until #920): since #935 a ticker at the top of Home (`hub/partials/_home_announcements.html`), one slim muted line in a pill with a megaphone, the messages crawling right to left with a dot between them, and an X. The track holds the list twice (the copy `aria-hidden` and `inert`) and a CSS animation moves it by one list's width per loop; the pacing script (`hub/partials/_ticker_pace_script.html`, `window.plTicker.pace`) sets `--pl-ticker-duration` from the list's width and the ticker's `data-ticker-speed` (`SiteConfiguration.spotlight_crawl_speed`, 25px a second by default, #942) and `--pl-ticker-span` to the line's width, so a short list still loops cleanly. `:focus-within`, and `:hover` on a device with a pointer, pause it; under `prefers-reduced-motion` nothing moves, the copy is hidden and the messages wrap. A tap on a message, or on the fixed Read sign (`.pl-ticker__cue`), opens it in full in the line's place (`.pl-ticker.is-open`, `.pl-ticker__full`) with Show less (#1843); each message has a screen reader and keyboard button (`.pl-ticker__read`). The message's own rich text, `.pl-ann-body`, comes from `spotlight.css`. Also Admin Tools > Spotlight's Spotlight Messages rows (on top of hub.css's Slideshow reorder controls), its Crawl speed slider (`.pl-crawl-speed`) with a preview that is the same ticker track (`hub/partials/_ticker_track.html`, inert) crawling at the slider's speed, and the add and edit page with its "N / 160" count. |
| `tour-banner.css` | `hub/home.html` | The Take the tour banner on Home (#824, `hub/partials/_home_tour_banner.html`): the member tour's offer as the first card under the header, compass icon, line and summary, Take the tour stacking under the text on a phone. Its close button is the Get Started card's `.pl-onboarding__close` in `hub.css`. |
| `fines.css` | `hub/fines/form.html`, `hub/fines/detail.html`, `hub/fines/register.html` | Fines (#1676): the Fine a Member form's cards, inputs sized to what they hold and the member's past fines; the amount with its split lines; a fine's page with its callout, facts and photo; the violation register's table (`.pl-violations`). |
| `feedback.css` | `hub/beta_feedback.html`, `hub/admin/feedback_inbox.html`, `hub/admin/feedback_request.html` | The Feedback page's Your Requests rows, the admin Feedback inbox (its Member replied pill) and a request's admin page (#693), and the muted `#N` before every request's subject (`.pl-feedback-number`, #1305). The Backlog pill is the shared `hub-pill--info` (`--hub-blue`) in `hub.css`. The thread itself is `thread.css`. |
| `thread.css` | `hub/base.html` (every hub page) | The shared conversation thread (`components/thread.html`, drawn like the kiln ticket thread): messages with the viewer's side on the right, the author line and its tag, photo thumbnails, the empty line, the composer under it (`components/thread_composer.html`), a thread folded into a card (`.pl-thread-fold`, an orientation booking's Messages), a reservation's summary above its thread (`.pl-thread-summary`, with light theme pill overrides), the scroll margin for `?messages=`, and changing a message (#1140): the "..." at the end of the author line (taking no height of its own), the italic "edited" marker, and the inline edit box (photos with Remove buttons, dimmed and reading Keep while marked, a message widening to the thread while its box is open), which kiln ticket messages share. |
| `orientation-booking.css` | `hub/orientation_booking.html`, `hub/orientation_respond.html` | The member's page for one orientation booking (its card and Messages card) and the request page's Messages card. |
| `locations.css` | `hub/guild_detail.html`, `hub/admin/locations.html`, `hub/admin/location_edit.html` | The guild page's location lights: compact pills in one wrapping flex row, each sized to its words and capped at the row's width so a long message wraps inside its pill (#892). Three states since #512 part 4: green free (the light alone, Available on hover), yellow (`--open`) on now and open to others with the booking's note under it, red (`--closed`) on now and closed to others. Also the admin Locations page. |
| `space-open.css` | `hub/base.html` (every hub page), `classes/public/detail.html` | "Space still open to others" and its note (#512 part 4, `components/space_open_line.html`): the calendar list, the event, class and orientation booking pages, and an item's day schedule. The checkbox and note on every form that sets them are `components/space_open_fields.html` (the house toggle, the note shown only while it is on). |
| `guild-announcements.css` | `hub/guild_detail.html`, `hub/guild_announcements.html`, `hub/equipment_detail.html` | Guild announcements (#952, `hub/partials/_guild_announcement_card.html`): the one card on a guild page, its body text smaller than the page's, paragraphs and bulleted lists spaced inside it, a long body folded to about seven lines under a fade with Read More, the No current announcements line and the Past Announcements link; the same fold on an orientation card's long description on the guild and equipment pages (#1675); the Past Announcements page's title, list and pager. |
| `site-settings.css` | `hub/admin/site_settings.html`, `member_agreement.html`, `manage_features.html`, `manage_cms.html`, `automations.html` | Site Settings and the four pages split from it (#922): the themed form controls all five share (`.site-settings-form`), the Calendar tab's feed rows, the new pages' title, lead, form column and section headings (`.pl-settings-page__*`, `.pl-settings-section__*`), Manage CMS's match table, and the Run now spinner driven by `hub/admin/_run_now_script.html`. The job and feature cards (`.pl-automation-*`) stay in `hub.css`. |
| `guild-invite.css` | `hub/guild_detail.html`, when Share, Invite or Donate shows | Share and Invite on the guild page (#1137): the statbar actions wrapping right aligned, the Share menu's phone placement (`components/share_menu.html` spanning the row below 480px; its look is `share-menu.css`), the Invite panel inside the `guild-invite` modal (on `.pl-recipient-checklist`, the search capped at 520px) and the invite banner under the statbar (gold left rule, Join full width on a phone). |
| `share-menu.css` | `hub/guild_detail.html` when Share shows, `hub/wiki_page.html` unless archived | The Share button and its Copy / Text / Email menu (`components/share_menu.html`, #1137, #1223; the class page's `.cp-share` under shared names): the dropdown anchored to the button's right edge, its items in both themes, and the by-hand copy field. Each page places it: `guild-invite.css` spans the statbar on a phone, `hub.css` opens it upward across the wiki's phone action bar. |
| `new-guild.css` | `hub/guild_detail.html`, `guilds/directory.html`, `hub/admin/guilds.html` | New Guild (#1086): the gold badge (`.pl-newguild-badge`, a gold fill with navy text that reads on the hero's shade, a card photo and a light card; `--sm` in tables and on the directory card's picture), the hero's name and badge row and its explainer line, and Admin Tools > Guilds (`.pl-guilds-admin`: the table, one card per guild below 640px with each switch's label from its cell's `data-label`). The sidebar's New Guild mark is `.hub-sidebar__newguild-dot` in `hub.css`, a tiny gold dot beside Hidden. |
| `admin-tools.css` | `hub/admin_tools.html` | Admin Tools' sections (#912): Manage, Tools, Reports and Webmaster, each a `.hub-detail-label` heading over its own `.pl-tools-grid`, with the gaps between them. Guild Tools' guild section (#921) puts the guild's name and its picker in one `.pl-tools-section__head` row that wraps on a phone. The cards themselves stay in `hub.css`; the Email Members card's "Formerly called Announcements" pill (`.pl-tool-card__formerly`, #920) sits here. |
| `hq.css` | `hq/page.html`, `hq/volunteers.html`, `hq/vendors.html`, `hq/ledger.html`, `hq/ledger_receipts.html`, `hq/edit.html`, `hq/card_edit.html` | The Holiday Bizarre HQ (Track C): the navy hero band with its gold eyebrow, Playfair title and countdown figure, the goal chips with their `.pl-hq-meter` bars, the door cards on `.pl-tools-grid` (a placeholder is a greyed `<div>`, never a link), the edit line under each card, the volunteer sign-up, Vendor Tables and ledger pages in the look of Lee's sheets (`.pl-hq-vol`, `.pl-hq-vt`, `.pl-hq-lg`: band, meter, shift rows, roster, table requests and the ledger's sections), and the two edit pages (goal rows, shift rows, Move up and Move down). |
| `events-admin.css` | `hub/admin/events_list.html`, `hub/admin/event_detail.html` | Manage Events (#831): the list's Kind, Date(s) and Created by columns (the last hidden below 1100px), the status pills' light-theme contrast, and the per event screen's section spacing. The table itself is the Manage Classes styling in `hub.css`. |
| `event-page.css` | `hub/event_detail.html` | The public event page (#831, part 5) in the Holiday Bizarre HQ's look, its palette scoped on `.pl-event-page` with `hq.css`'s values: the hero (cropped photo under the navy shade, or the navy band) with its gold eyebrow and Playfair title, the going band with the big people count, the goal meter and the pitch, the Count Me In card, the white cards (description, gallery, video, location, Who's Going), the navy primary and ghost buttons, the Share menu and the footer line. `templates/404.html` keeps the four `.pl-event-detail` layout rules in `hub.css`. |
| `tours.css` | `tours/bookings.html`, `tours/settings.html`, `tours/give.html`, `hours/my_hours.html` | Facility tours (#947): the Tours page's Upcoming and Past tabs (#949: one `.pl-tours-booking` card per booking with its actions, the empty states, and the Reschedule modal's `.pl-tours-move` date strip, times and chosen time), the hours pieces My Hours builds on since #1300 (the admin's picker, rows folded to a summary with Edit, the Days Off list and the Add Day Off modal's fields and actions, and the Google Calendar card of #951, `.pl-tours-gcal`: the account line with Disconnect, the calendar picker and the broken notice with Reconnect) and its admin Settings tab (its cards and the closed message under the bookings switch); the page top shared by the tabs (`tours/partials/_page_top.html`: header and tab row); and Give Tours (#1278, `tours/give.html`; its tutorial's rules are the shared `.pl-tutorial-*` in `hub.css`). Number inputs `pl-tours-input--narrow` (6rem), text `pl-tours-input--text` (520px), and My Hours' Confirming Bookings option cards (#1408, `.pl-tours-confirm-mode`, the house `radio_group.html` capped at 520px). Not the guided tours' `.pl-tour-card`, which stays in `hub.css`. |
| `my-hours.css` | `hours/my_hours.html` | My Hours (#1300, part 3), lifted from `mockups/1300-my-hours.html` on top of `tours.css` and `calendar.css`: one colour per kind (`.pl-kind--tours` gold, then `--a` to `--d` in turn), the What You Offer legend over the week (`.pl-hours-offer`, the Open, Booked and Busy keys), the week's chips (`.pl-hours-chip--open` dashed, `--booked` solid with its kind's left rule, `--busy` hatched), a day off striped (`.pl-hours-day--off`), a set of hours' kind chips (`.pl-hours-set__kind`), and the week as a list of days below 640px. |
| `permission-setup.css` | `tours/bookings.html`, `hours/my_hours.html`, `tours/settings.html`, `tours/guide.html`, `hub/permission_guide.html` and each page that hosts a capability's card (`classes/admin/classes_list.html`, `hub/space_request_review_queue.html`, `hub/admin/events_list.html`, `hub/community_calendar.html`, `billing/admin_dashboard.html`, `hub/equipment_index.html`, `hub/user_settings.html`, `hub/admin_tools.html`, `hub/guild_edit.html`, `classes/teach/overview.html`) | Get Set Up (#1167, `hub/partials/_permission_setup.html`), lifted from `mockups/1163-permission-onboarding.html` on top of Home's `.pl-onboarding`: the eyebrow, the `<progress>` meter, the one open step (`.pl-perm-step`) with its actions and lists, a step row that does not link, the folded strip once done (`.pl-perm-done`: badge, tally, rule) and the Guide tab (`.pl-perm-guide`). Load it on every page that hosts a permission's card. |
| `tours-public.css` | `tours/public/base.html` | The visitor's tour pages on tours.pastlives.space (#948), on top of `cms-public.css` and `classes-register.css` (`.reg-field`): the date strip (`.pl-tourpub__days`, wrapping, never scrolling sideways), the time choices, the chosen time, the form's party size (8rem) and account toggle, a booking's facts and its Reschedule and Cancel actions. |
| `cubbies.css` | `hub/cubbies/manage.html`, `hub/cubbies/link.html`, `hub/guild_edit.html`, `hub/admin_tools.html`, and `hub/guild_detail.html` when it shows the Cubbies tab | Guild cubbies (#977), lifted from `mockups/guild-cubbies.html`: the `--pl-cubby-*` wood and shade tokens (color-mix of theme tokens), a shelf unit's frame, name plate and grid (`.pl-cubby-grid`, cells in row order, `--wide`, `--tall`, `--big` spans), a cubby in each state with an icon and a word (short word or icon only in a narrow cell, the state kept in its accessible name), the Grid and List switch, List rows, state chips, the cubby sheet (a bottom sheet below 640px) with the Pricing preview's amount chips, the manager's switch strip, unit cards with steppers, add squares, the edit panel, the Pricing card and its preview, Show Archived, and the Guild Tools card's counts. Part 2 added renting and Your Cubby; part 3 (#979) the staff Rentals tab (the tiles, wrapping filter chips, the table with right aligned amounts and its phone cards below 768px, the state chips including Comped and Ended), the Assign a Cubby modal (its member picker list, How They Pay and the 6rem amount), an assigned rental's line on Your Cubby, and Pricing's split bar (SVG segments sized by attribute, words on top). Part 4 (#980) the waitlist: the full and joined cards (`.pl-cubby-wait`, `--joined`, `.pl-cubby-place`) from mockup views full and full-joined, and the staff Waitlist chip's table and phone cards (`.pl-cubby-wtable`, the `.pl-cubby-wplace` pill). Link Existing Subscription (#1533, `mockups/1533-link-subscription.html`, `hub/cubbies/link.html`): the panel's `.pl-cubby-link-cta`, the page's `.pl-cubby-subs` card (count, chips and a 16rem search in its header, full width on a phone), the `.pl-members-table` `.pl-cubby-subs-table` with its "..." pinned top right on a phone card, the Stripe-did-not-answer card, and the modal's `.pl-cubby-link-facts`. |
| `kiln-tickets.css` | `kiln/*.html`, and `hub/guild_detail.html` when it shows the Kiln Tickets tab | Kiln tickets (#691): ticket rows, the tab's crew links, the ticket form, detail (maker and crew) with flags and the reply thread (a crew photo under its message, and the take or choose photo control of `kiln/partials/_photo_pick.html`, #1026), Load the Kiln's photo tiles, Unload's checklist, the Kiln Log (table on desktop, cards on a phone), a firing's page and the crew's lists, lifted from `mockups/kiln-tickets.html`. The Reports tab's look is `reports.css`. |
| `checkout-report.css` | `hub/admin/checkout.html`, `hub/admin/checkout_print.html` | The Checkout page (#1937, #1951): the sentence at the top, the tables of abandoned carts and classes, the week chart and the note under it all. |
| `checkout-report-print.css` | `hub/admin/checkout_print.html` | Its print sheet: the same at the sheet's sizes, running past one Letter page when there are many carts. |
| `reports.css` | `hub/admin/checkout.html`, `hub/admin/checkout_print.html`, `kiln/reports.html`, `kiln/report_print.html`, `hub/orientation_discounts.html`, `hub/orientation_discounts_print.html`, and the tiles of `classes/teach/class_eventbrite.html` | Report pages (see *Report Pages*): the `.pl-report` palette tokens, period bar, heading, hero tiles with deltas, split bar, ranked lists with a bar in each row, tooltip (`static/js/reports.js`), empty state, phone rules and the forced light Letter print sheet. Every report page uses it; a page file adds only what is its own. |
| `instructor-codes.css` | `classes/teach/classes_list.html`, `classes/teach/discount_codes.html`, `classes/teach/class_overview.html`, `classes/teach/discount_code_form.html`, `hub/user_settings.html` (API tab, admins only) | An instructor's discount codes (#1065): the personal code card (`classes/_components/personal_code_card.html`, on My Classes and the Discount Codes tab) with its code box, percent and Copy button, the Codes That Work on Your Classes list under it, the ask an admin line, and a class Overview's Discount Codes on This Class section. The New Code and Edit form (#1184, `.pl-code-form`): inputs sized to what they hold, the date pickers inverted on the dark theme, Save clear of the last field. |
| `api-token.css` | `hub/user_settings.html` (API tab, admins only) | Settings > API (#1792, `hub/partials/_api_token_settings.html`), lifted from `mockups/1792-settings-api.html`: the API Token card, the token row (`.pl-api-token`: "Token ending in" its last five, Created date, the "..." row menu with Replace Token and Revoke Token), and the once only key reusing `instructor-codes.css`'s `.pl-personal-code` box and Copy, as a wrapping `.pl-api-key` code block so all 40 characters fit on a phone. |
| `eventbrite-tab.css` | `classes/teach/class_eventbrite.html` | A live class's Eventbrite tab: Status, Sales on Eventbrite (#1438: the status, newest order and last check rows; its count tiles are `reports.css`), Eventbrite's Rules, Fees and Listing Settings split by dividers, the callouts for its notes, the two fee choice cards and the Turn Off row. |
| `registrations-admin.css` | `classes/admin/registrations.html` | Manage All Classes > Registrations (#911): the filter toolbar grid (one column on a phone, two from 640px, three from 1100px, the From and To pair always side by side), the bar under it with Apply, My Classes beside its ?, and Payment Report and Export CSV at the end, and the totals line. |
| `email-queue.css` | `hub/admin/activity.html` | The Email Queue tab under Manage > Site Activity (#894): 1.5rem between its cards, rows split by a divider, each row's meta and pill lines, one disclosure per person with its row filling the summary, and the pills' light theme contrast. |
| `site-activity.css` | `hub/admin/activity.html` | Manage > Site Activity's filter rows (#1112, the Email Log's Recipient, Type, Status, From and To; #1114, the Activity Feed's Category, Event, Person, From and To): `.hub-form-group` fields in one wrapping row, each full width on a phone with From and To side by side, the date picker icon inverted on the dark theme, and the count line above the list. Each feed row's text column (`.pl-activity-row__main`, `.pl-activity-row__text`) may shrink so long words wrap, and a note a person attached (`.pl-activity-note`) sits under the headline in muted type, clamped to two lines with a small ghost More button that opens the rest in place. The note is an unclamped paragraph inside `.pl-activity-note__clip` (two lines tall, overflow hidden), and More shows when the paragraph is taller than the clip. It is measured when Alpine starts and on the next tick (reading `offsetHeight` needs no frame), when `document.fonts.ready` resolves, and by a `ResizeObserver` on the paragraph for later reflows (width, a hidden tab shown). More is shown by a class (`.pl-activity-note__more--shown`), never `x-show`. Both rules come from frames: an observer's callbacks and Alpine's `x-show` both wait for a painted frame, and a busy browser can paint none for seconds after a load (#1122), which left More hidden in `tests/e2e/activity_feed_note_spec.py`. Observing the paragraph rather than a clamped box matters too, since a clamped box keeps its height through a reflow. A note that fits never gets More. #1115, New Members (`_activity_new_members.html`): a Can't Find Someone? `.pl-disclosure` (open after a search) whose answer is one line per outcome, a `hub-pill` in a fixed track then the sentence; then one card whose header carries the count, the 30, 60 or 90 day `.pl-equip-chip` links and the Never signed in switch (submits on change), ruled off from a `.pl-members-table` (Member, Added, Welcome Email as a pill, Signed In, and an Actions column whose `components/row_actions.html` menu holds See Their Emails and Send or Resend Sign In Link), stacked into labelled cards on a phone with the "..." pinned top right. |
| `admin-home.css` | `hub/home.html` on the Admin tab | Home's Admin tab (#1360): its card layout, permission and activity feed rows, System Health rows and New Members table; the tiles and period bar are `reports.css`. |
| `officer-home.css` | `hub/home.html` on the Guild Officers tab, `hub/council_notes.html`, `hub/council_reminders.html` | Home's Guild Officers tab (#1359): the next council meeting card (and its Reminders link, #1737), the Council Meeting Notes disclosure and its notes, and the officer shortcuts grid. Council Reminders (#1737): the empty line and the add and edit modal's two field row, hint and actions. |
| `growth.css` | `hub/admin/growth.html` | The admin Growth dashboard (#795): the date range bar, stat tiles and sparklines, the Trend chart's controls, the Classes and CMS charts, legend and table, and the series palette (`--pl-growth-*`). Each chart is drawn at a desktop and a phone width; `.pl-growth__svg--wide` and `--narrow` show the one that fits. |
| `usage.css` | `hub/admin/usage.html` | The admin Usage page (#1078). The page column's 1.5rem gap between cards, the chip rows (which wrap rather than scroll here, so every role shows at 390px), the notes, a page's readable name with its view name under it in small muted type, count columns sized to their numbers so three columns fit a phone, and Activity by Kind's scroll hint below 640px (Total sits beside Kind so it never scrolls away). The cards, chips and tables themselves are `hub.css` components. |
| `sell.css` | `sell/pieces.html`, `sell/piece_form.html`, `sell/piece_label.html`, `sell/public/label_sheet.html` | Sell Your Work (#1484): the list of a member's pieces (`.pl-sell-row`: cover, title, price and quantity left, the status pill read in words, then the "..." menu) and the New Piece and Edit page's inputs sized to what they hold (`.pl-sell-input--narrow` for price and quantity, `--text` for a line of text, full width on a phone). The shelf tag, and its print sheet on the public host (`.pl-sell-sheet`, forced light; #1585). |
| `signage.css` | `signage/base.html` | The lobby signage display. |
| `wiki-stickers.css` | `hub/wiki_sticker_sheet.html` | The QR sticker sheet. |
| `rich-editor.css` | `_components/rich_editor_assets.html` | Styling around the Quill editor. |
| `privacy.css` | `core/privacy_policy.html` | One page. |
| `quill.snow.css`, `driver.css` | rich editor assets, `hub/partials/_tour.html` | Vendor: the Quill theme and the driver.js tour. Do not edit. |
