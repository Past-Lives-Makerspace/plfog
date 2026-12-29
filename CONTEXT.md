# Past Lives Makerspace (plfog)

Membership, guild, and class management for Past Lives Makerspace (Portland, OR). Two surfaces share one codebase: the **FOG hub** (member hub) and the **book CMS** (public class catalog + booking).

## Language

**Member**:
A person with a Past Lives Makerspace membership and a hub account. The canonical person-record (`membership.Member`).
_Avoid_: user (that's the Django auth record behind a Member), customer, account.

**Instructor**:
A Member who has been granted the **instructor role** by an admin. The role permits creating classes and gives the Member a public instructor page. Not a separate record — it is a facet of a Member (`is_instructor` ⇔ the member holds the instructor role / has an `instructor_slug`).
_Avoid_: instructor account, instructor profile (as a separate table/entity), teacher.

**Member bio**:
The short blurb a Member writes about themselves, shown in the member directory (`about_me`). Edited on member settings.
_Avoid_: about me (ambiguous — say which bio), profile bio.

**Instructor bio**:
A *separate* teaching-focused bio shown on the public instructor page and in the instructor card on every public class page, distinct from the Member bio, which never appears on a public page. Edited on the instructor settings page and the teach portal's Instructor Profile tab, labeled "About me as an instructor". A Member who instructs maintains both bios independently.
_Avoid_: about me, instructor about.

**Onboarding**:
The home "Get started" checklist a new Member works through (`Member.onboarding` / `OnboardingChecklist`) — finish your profile, join a guild, etc. It is a checklist of **links**, not a questionnaire. (An older book-CMS 3-step question wizard that collected signup answers was retired; "onboarding" no longer refers to that.)
_Avoid_: onboarding wizard, onboarding questions, onboarding form.

**Class**:
One class across every date it runs (`classes.ClassRecord`, #1260): one permanent address under `/classes/`, its title and its Class Type. Run it again and splitting dates add a run to the same class; Duplicate starts a new one, which joins the class it copied when its first publish leaves it the same class (same Class Type, instructors and description, #1617). Editing a run's title or Class Type edits the class and every run of it.
_Avoid_: "class record" in member-facing copy (it is the class); "course".

**Class offering**:
One scheduled instance of a class (`classes.ClassOffering`), called a "run": its own date(s), capacity, price, registrations and payouts, belonging to one **Class**. Its slug stays unique; the class's address replaces it as the public page (ADR 0005).
_Avoid_: using bare "class" for a single dated run; a run is an offering. Never "workshop" in user-facing copy: everything a member hosts or books is a class ("Host a Class", not "Host a Workshop").

**Price option**:
One of several prices a class sells at (`classes.ClassPriceOption`, #1842): a name, a price, how many people it covers and what it includes. The class's own price is always the first. A sign-up keeps its option as it was bought.
_Avoid_: tier, ticket type, package.

**Place**:
One person's room in a class. A sign-up takes one, or with a **Price option** one for each person it covers; capacity, spots left and the minimum count places. Buyers read "spot".

**Contact**:
A labeled contact method on a Member — `{label, value}` (e.g. "Booking email" → an address) with per-surface placement toggles (show in the member directory and/or on the instructor page). One list per Member; absorbs the old fixed website/social/other-contact fields. `phone` and `discord` remain first-class fields, not Contacts.
_Avoid_: contact field, social link, other contact info.

**Member event** / **Public event**:
The only two words for who a dated happening on the Community Calendar is *for*, stored in `CommunityEvent.google_calendar_target` (`member` / `public`). Every member-facing surface badges that answer; the public is the default. **It says nothing about who can see the event.** Both Google calendars are open subscription feeds, so a member event is visible to anyone, posts to Discord and keeps an open event page exactly like a public one; a stranger finding one is how people discover the makerspace. The choice only picks which of the two calendars it lands on, and the members one is for guild meetings, council meetings, studio hours and the occasional members only meeting. Choosing it is a guild-staff and admin permission: the web composer asks "Who is the audience?" only of them, and a plain member's event goes on the public calendar either way.
_Avoid_: community event, makerspace event, "which calendar"; and never call a member event private, hidden or restricted.

**Community event** (the model, not the words):
The record behind all of the above (`membership.CommunityEvent`) — guild meetings, guild events, makerspace-wide events, the Guild Lead Meeting, and studio-hours rows. The class keeps its name; nobody says it out loud. Its `event_type` is plumbing, not a label: it routes the launch announcement and scopes a guild's own meetings, and is never shown to a member (`community`, the general value, reads simply "Event" in the Django admin). Published events mirror one-way to downstream calendars (Google; Discord Scheduled Events). Not a class: a bookable class run is a **Class offering** on the book CMS.
_Avoid_: saying "community event" to a member — say member event or public event; event (unqualified, when it could mean a class session or a notification-spine event key).

**Studio hours**:
A guild's ambient standing weekly hours — a special `CommunityEvent` type (`STUDIO_HOURS`). They render on in-app calendars/cards and the public Google calendar, but are never *announced* and never become Discord Scheduled Events (ambient hours are not happenings; scarce surfaces show happenings only).
_Avoid_: open hours, shop hours (as distinct concepts — they're all studio hours).

**Discord event mirror** vs **channel announcement**:
Two deliberately distinct Discord surfaces for the same community event: the *mirror* is its standing entry in the server's native Events UI (a Scheduled Event, one-way pushed like Google); the *announcement* is the one-shot "new event" embed posted to a channel when it publishes. Both appearing for one event is intended, not a duplicate bug. (A third surface — a weekly classes digest — is designed but paused pending marketing.)
_Avoid_: treating the pair as duplicates; "Discord event" unqualified.

**Guild** (hub):
A member-run interest group within the makerspace (woodshop, blacksmithing, etc.), with leads, staff, and a public page. The real `membership.Guild`.
_Avoid_: using bare "guild" for a class catalog category — that is a **Class Type** (see below).

**Guild officer**:
A member who leads a guild or holds any staff role on one (Co-Lead, Secretary, Treasurer, Orientor). A status derived from those rows (`Member.is_guild_lead`, `is_guild_staff`, `staffed_guilds`), never a role anyone is given; the Discord "Guild Officers" role follows the same rows. Their authority is their own guild: own guild = leadership, every guild = admin (ADR 0004). The `guild_officer` FOG role that edited every guild was retired by migration `membership 0275`.
_Avoid_: "Guild Officer" as a FOG role or a View As choice; "officer" for an admin.

**Needs attention**:
Something a guild's lead and staff should have in order and do not. The daily check (`check_needs_attention`, #953) runs every active guild against one list of rules (`membership.needs_attention.RULES`); the first is a guild with **nothing coming up**. Something coming up is anything the guild staff is coordinating: its meeting marked TBA, its cadence or override, any published event of its own (studio hours and potlucks included), or a Google calendar event with the guild's name in its title. The same sources fill the guild page's Next Meeting card. A guild that breaks a rule gets each of its leads and staff one inbox item (bell only), one reminder 30 days later while it stays broken, and the items mark themselves read once it is fixed. Admins hear nothing for a guild they do not run. The phrase also heads the review lists on Guild Settings, which list things waiting on staff rather than check rules.
_Avoid_: nudge, alert, health check.

**Location**:
A named area of the building (`membership.Location`, e.g. Hot Glass Room), optionally a guild's, that a class, event, orientation type or piece of equipment can be set to; the guild page lights each of its locations free, starting soon or in use, counting locations that share space. In code the field is `area`; not a `Space` (an Airtable rental lease record).
_Avoid_: area, room or space in member-facing copy for this concept.

**Way to qualify**:
One set of orientations that, all completed, lets a member reserve a piece of equipment (#747). An item lists zero or more ways and finishing any one is enough: the CNC Machine's are its one 6 hour orientation, or both of its 3 hour sessions. Stored as the `way` number on `EquipmentUnlockingOrientation`; a row with none is a way of its own.
_Avoid_: path, route, requirement set, option.

**Discounted time**:
An orientation time that costs less than the orientation's regular price (#1856): a sliding scale, or a percent off. The discount belongs to the time, so completing one counts as the regular orientation. In code, the price terms (`HoldsPriceTerms`) on the hours, the open window and the slot; staff set them under Price for these times.
_Avoid_: coupon, promo, discounted orientation as a separate orientation.

**First orientation discount**:
A percent off an orientation's fixed price for a member who is new (#1856), set on the orientation: new to this guild (nothing completed and nothing booked with the guild or its equipment) or new to Past Lives. It applies by itself at regular and custom times and never adds to a discounted time.
_Avoid_: new member discount, welcome discount, coupon.

**Discount given**:
One orientation booking that cost its member less than the regular price recorded with it (#1856): a discounted time, a first orientation discount, or a bill sent below the regular price. It counts once the money is in hand and not refunded in full, or once $0 on a sliding scale is confirmed. A seat staff give by hand is not one. The Discounts tab on Orientations reports them.
_Avoid_: savings, comp, write-off.

**Sliding scale**:
The member chooses what they pay, from a minimum (which may be $0) with an optional suggestion. An orientation can be sliding scale at every time (`OrientationType.is_donation`, "Donation based" until #1856), or one time of a priced orientation can. Equipment still says Donation based.
_Avoid_: donation, for an orientation.

**Private guild** (removed concept):
There is no such thing — every active Guild is visible everywhere members look (hub, Discord); guild pages are members only (#1616). The `is_public` flag was stripped in v22 as unused (0 of 15 guilds ever set it); "hide a guild" is `is_active` off, which removes it everywhere.
_Avoid_: private guild, hidden guild, gating anything on guild visibility.

**Class Type**:
The catalog category a class belongs to (the `classes.Category` model). User-facing copy calls it a "Class Type" — not "category" or bare "Guild". A Class Type may link to a hub Guild to route a submitted class's approval to that Guild's Lead, but a Class Type (catalog category) and a Guild (member group) are distinct.
_Avoid_: category (in user-facing copy), Guild Type (the name until October 2026), bare "guild".

**Email Members**:
The one tool that sends a message to a class's registrants, a guild's mailing list, the guild leads, all instructors or everyone: by email, as an app notification (bell and push) and, for a guild or everyone, as a Discord post (#920). A guild send also posts on the guild page. Opened from Guild Tools (a guild's group, and Classes for an instructor), the guild page's Email Members button, a class page's Send Email button and the Email Members tab of Guild Settings. One send is an "email" in its copy ("New email", "Send email"). In code it is still `AnnouncementDraft`, the `hub_announcements` and `hub_compose*` URL names and the `/announcements/` path, kept so links already sent still land; its Release Update page (`/announcements/release/`, #922) sends the sectioned what's new email. A guild's **mailing list** (Your Mailing List, `GuildMailingListEmail`) is who a guild send reaches beyond its members, opened from the Mailing Lists tab of Email Members (also the Mailing Lists card in a guild's group on Guild Tools).
_Avoid_: Announcements, announcement composer (its name until October 2026).

**Admin Tools** / **Guild Tools**:
One page, `/tools/` (`hub_admin_tools`), under two names that follow the viewer (#921). Its cards sit in four groups, each A to Z (#1291): Admin (admins; a Billing or Calendar Administrator gets only their own cards), Webmaster (only an admin holding the Webmaster permission; the pages keep their own gates), one guild the viewer runs, and Classes (instructors). An admin sees Admin Tools. A guild lead or staff member who is not an admin sees Guild Tools: the guild's group (Cubbies, Email Members, Events, Guild Settings, Mailing Lists, Orientation Bookings, Orientations, Reservations, and Registrations while it has a class; a picker when they run more). Instructors and Billing or Calendar Administrators who run no guild keep Admin Tools. A viewer sees every group they qualify for. The sidebar entry and the Home quick link carry the same name as the page; a member with none of these roles sees neither.
_Avoid_: staff tools, leader tools, a separate Guild Tools page or URL.

**Spotlight message**:
A short notice an admin posts for every member, crawling across the top of Home on one line with the other live ones, like a news ticker (`core.Announcement`, #889; a ticker since #935; written in Admin Tools > Spotlight). The **Spotlight** itself is the version card at the top left of the hub: the version, the latest update and Details, with no messages since #935. Named Announcements until #920.
_Avoid_: announcement for this, now that the word belongs to neither tool.

**Guild announcement**:
A news post on a guild page (`membership.GuildAnnouncement`): what an Email Members send to a guild leaves behind. Members read these as their guild's announcements (the guild page section, Home's Latest From Your Guilds), and that reading stays. Members no longer suggest them (#1157).
_Avoid_: calling the tool that makes them "Announcements".

**Facility tour**:
A visit to the building for someone curious about Past Lives, given by a **Tour Guide** at a time from their weekly tour hours and booked on tours.pastlives.space (`tours` app, #947, replacing the outside booking service used before). A Tour Guide is a member holding the Tour Guide permission (`AdminCapability.Capability.TOUR_GUIDE`); admins always have it. In code and URLs it is a tour or a facility tour (`/facility-tours/`). A visitor **checks in** at the front desk kiosk (cairn) when they arrive (#950), which is not the same as the guide marking the tour **attended**.
_Avoid_: guided tour, Show me around, member tour (those are the in-app walkthroughs in `core/tours.py`), appointment.

**Shelf Unit**:
One set of shelves a guild rents cubbies on, drawn in the portal as a grid of rows and squares across (`membership.ShelfUnit`, #977), with a name such as Glaze Wall. Archived, never deleted.
_Avoid_: rack, bookcase, shelf (alone) in code; members read the mockup's "shelf", which is fine in copy.

**Cubby**:
One rentable spot on a guild's Shelf Unit (`membership.Cubby`, #977), placed by its top left square and the squares it takes up (1 Spot, Wide, Tall, Big), with a label unique in the guild, a size, a photo, a note and a monthly price: its own minimum and suggested amount, or the guild's. Open or Out of Service until renting arrives (#978). Not the 27 Past Lives house cubbies, which are Airtable spaces requested through the space map.
_Avoid_: locker, slot, storage space; never call a house cubby a guild cubby.

**Waitlist (cubbies)**:
The line of members waiting for any cubby in a guild whose cubbies are all taken (`membership.CubbyWaitlistEntry`, #980). Each cubby that opens tells the member first in line and takes them off it; it is a heads up, never a hold, so whoever rents first gets the cubby.
_Avoid_: queue, reservation, hold.

**What's New**:
The modal at `/whats-new/` (#1007) that lists what shipped, by role: up to four tabs, For Members, For Instructors, For Guild Staff and For Admins, each shown only to a viewer it is for (an admin sees all four; a plain member sees For Members alone, with no tab row), every entry newest first with Open it when it has a feature the viewer may reach. Opened from a button in Home's header, or filtered to one feature by that feature's own button. Its entries are the changelog fragments and `changelog/history.json`, nothing else; the older changelog modal and the Spotlight version card stay as they are.
_Avoid_: release notes, announcements, changelog (for the modal itself), a Release model.

**New! badge**:
The tiny gold dot after a label (a tab, a card, a quick link, a sidebar link) saying that thing shipped something in the last 30 days the viewer has not looked at. `{% new_badge "<feature key>" %}`.
_Avoid_: new pill, notification dot (that is the bell's), unread.

**Guidance**:
How much teaching a change ships, declared once in the fragment (`guidance`) and once in the PR body (`**Guidance:**`): `none`, `link` (a What's New entry with Open it), `shots` (plus the shots), `tour` (plus a Guided Tour and the shots). The registry of what never changes between releases is `core/guidance.py`; `docs/GUIDANCE.md` is the contract.
_Avoid_: tutorial level, onboarding, help level, documentation.

**Feature key**:
A feature's name in the registry, `<area>.<slug>` under `core.help_registry.KEY_PATTERN` (`guild.cubbies`, `admin.email-members`). A fragment's `feature` names one; a badge or button names one or an area (`guild` covers `guild.*`).
_Avoid_: feature slug, feature id, module.

**Audience**:
Who a changelog entry is for: `members`, `guild-staff` or `admins`, the three What's New tabs, or a finer key that rolls up to one (`guild-leads`, `orientors`, `treasurers`, `class-reviewers`, `equipment-managers` to Guild Staff; `instructors` to Members). A fragment's `audience` lists them. `internal` is not an audience: it is no entry at all.
_Avoid_: role (for the entry; a member has roles, an entry has audiences), target, recipients.

**Shots**:
The captioned screenshots a What's New entry walks through, listed as `[[shots]]` on its fragment (#1050), each taken to the standard frame and kept at `guidance/<slug>/step-N.png` on the media bucket. The entry shows them in a stepper at level `shots` or `tour`; one shot is a step.
_Avoid_: clip, video, screencast, gallery, tutorial.

**Tour**:
In this context, a Guided Tour from `core/tours.py`: the in-app driven walkthrough a feature key may register, shipped at guidance level `tour`. Not a facility tour.
_Avoid_: walkthrough, onboarding flow, Show me around (the button, not the thing).

**Seen**:
A member has looked at a What's New entry: they opened What's New while it was listed, or clicked the badge or button for its feature. Kept per member as a list of entry slugs, pruned to the 30 day window.
_Avoid_: read (that is a notification), dismissed, acknowledged.

**Kiln ticket**:
One piece, or a set of identical pieces, a maker puts on the Ceramics Guild's shelf to be fired (`kiln.KilnTicket`, #691): photos with one cover, the guild's questions, and its status (Draft, In the queue, In the kiln, Ready for pickup). The **kiln crew** is the Ceramics Guild's lead and staff; a **flag** asks the crew to double check a ticket and never blocks it.
_Avoid_: slip (the paper form it replaces), order, job.

**Credit**:
Spendable value a member holds, one line at a time in one ledger (`billing.Credit`, #1490): **dollars** (good anywhere money is taken; bought and spent from #1490's later parts) or **hours** on one piece of equipment (#787: given by a manager, unused time, ended early). Every line has a unit and a balance never mixes them. Not the $50 tour and referral **credits** of #1311, which are payouts owed to a member, never a balance to spend.
_Avoid_: store credit, gift balance, points; EquipmentCredit (the old hours only model, dropped in #1490 part 1).

**Tour credit, referral credit**:
$50 owed to a member when someone joins Past Lives for the first time (`billing.TourCredit`, #1311): a **tour credit** to the guide of their newest attended tour, and a **referral credit** to the one active member the tour's "Referred by" answer names. One of each per new member, ever; never for someone who was a member before, and never taken back. Money owed (a `Payout` from no payment) that waits in Owed now until an admin picks **Send through Stripe** (from the platform's balance), **Paid by hand** or **Paid by credit** (#1896), never a balance to spend (that is **Credit**).
_Avoid_: bonus, reward, commission.

**Fine**:
What a member owes for breaking a rule or damaging equipment, under the Fines & Remediation Charges Policy (`billing.Fine`, #1676): a **tier**, an **incident** (same member, guild and day), a **notice** by email that starts a 48 hour window to **contest**, and a **decision** (upheld, reduced, voided) by the Guild Executor. One that stands is paid by card from an emailed **invoice**, never from the tab or credit. Its source of authority may let the member do a **repair** or other work instead, all or part, which puts it **on hold** until that work is marked. A fine whose notice was never sent does not stand.
_Avoid_: late fee (the late cancellation fee, a different charge), penalty, violation (the register lists fines).

**Source of authority (SOA)**:
Whose call a fine is: an officer of the guild, or an admin. May or may not be who wrote it.

**Gift certificate**:
Dollar credit anyone can buy for someone, signed in or not (`billing.GiftCertificate`, #1490 part 2): an amount, the recipient, a message and, once paid, a **code** like `PL-7KQM-3VXA` that holds the amount as a dollar line in the credit ledger until it is redeemed. It never expires and carries no fees.
_Avoid_: gift card, voucher, coupon (a discount code is something else).

**Gift (a gifted class)**:
A class seat one person buys for another, ticked This is a gift on a Someone else row of Who's Coming? (`classes.RegistrationGift` with `kind = gift`, #1490 part 6, #1671). The **recipient** is the registration's own name and email: they hold the seat, get every class email and sign their own waiver from the gift email. The **buyer** is the gift row: they pay, get the order's receipt, any payment link and any refund. `Registration.payer_email` and `payer_member` answer who pays, for a gift or not.
_Avoid_: gift certificate (dollar credit with a code, something else), sponsor, payer seat.

**Group order (booked seat)**:
Several seats in one class bought in one Stripe Checkout on Register's Who's Coming? (#1671), behind the Manage Features switch Book several seats in one checkout. Each row is Me (the buyer's own registration) or Someone else, whose registration carries the buyer on a `RegistrationGift` with `kind = group_seat`, or `gift` when ticked. Every seat is its own registration, refunded alone to the buyer; the seats share one `stripe_session_id`. A booked seat's person signs their own waiver from their confirmation.
_Avoid_: cart (part 2 of #1671, several classes), group booking, party.

**Piece**:
One item a Member sells from a shelf by its QR code (`sell.Piece`, #1484): photos with one cover, a title, a short description, a price of at least $1, how many are left, and its artists (the Member who listed it and any co-artists), each with a **share**: a whole percent of the artists' portion of a sale, the shares totalling 100. Its status is Listed, Hidden or Sold (none left). Hide takes it off sale until it is relisted; Delete removes it for good.
_Avoid_: item, product, listing, artwork.

**Shopper**:
The person who scans a Piece's QR code and buys it. Not a Member, and needs no account.
_Avoid_: customer, buyer, user.

**Sale**:
One copy of a Piece a Shopper paid for (`sell.Sale`, #1484). Recorded only once the card is charged, with the price paid, the Past Lives percent and each artist's share as they stood then. Its money is split net of Stripe's fee once the fee is known. A held card released because the last copy went to someone else is not a Sale.
_Avoid_: order, purchase, transaction.
