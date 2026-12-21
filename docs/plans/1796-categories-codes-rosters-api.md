# Spec: admins manage categories, discount codes and sales, and read rosters through the API (#1796, classes API part 7 of 7, epic #1790)

### User story
As an admin managing classes from my own frontend, I would like to manage the guilds classes are listed under, the discount codes and a class's sale, and read each class's registrations and waitlist through the API. Currently, categories and discount codes are edited on admin screens, sales live only in the class sale modal, and rosters are read on the class pages.

### Summary
Admins manage class categories, discount codes and class sales, and read each class's registrations and waitlist, through the API.

### Goal
Part 7, the last of the classes API epic. It covers the rest of the classes CMS an admin uses, so a frontend can run classes without opening the portal except for checkout.

### Current behavior
- Categories (labelled "Guild" in the UI): `Category` (`classes/models.py`) with name, slug, sort order, hero image and crop, icon, guild; edited by `admin_category_create/edit/delete` (`classes/views.py`) through `CategoryForm` (`classes/forms.py`). `ClassOffering.category` is `PROTECT`, and the admin delete has no check for a category in use.
- Discount codes: `DiscountCode` (`classes/models.py`) with percent or fixed amount, validity, max uses, class or instructor scope, auto apply and an approval step (`approver_for`, `approve`); `DiscountCodeForm` (`classes/forms.py`).
- Sales: `ClassSaleForm` (`classes/forms.py`), used only by the class sale modal's view.
- Rosters: `Registration` (statuses pending, confirmed, waitlisted, cancelled, refunded) with answers to registration questions; read on `teach_class_registrations` and `admin_registrations` (`classes/views.py`) with a CSV export.

### Expected behavior
With an admin token, all under `/api/v1/classes/manage/`, beside part 4's `manage/questions/`:
- `manage/categories/`: list, create, edit, delete. `PUT`/`PATCH`/`DELETE manage/categories/<id>/hero/` uploads, crops and removes the category hero the way part 6 does for a class (`classes/class_images.py`, `core/images.py`). Deleting a category classes still use is refused with 409 naming how many classes use it.
- `manage/discount-codes/`: list, create, edit, delete, and `POST manage/discount-codes/<id>/approve/`, with `DiscountCodeForm`'s rules and `DiscountCode.approve`.
- `manage/<id>/sale/`: `PUT` starts or changes the class's sale and `DELETE` ends it, with `ClassSaleForm`'s rules and refusals.
- `GET manage/<id>/registrations/`: every registration with status, seat count, the registrant's name and email, answers to the class's questions, paid amount and created date; `?status=waitlisted` gives the waitlist in waitlist order.

Each route appears on `/api/v1/docs/`, and `docs/api/README.md` gets a section for each.

Decided: the routes live under `manage/` rather than the ticket's `/api/v1/classes/discount-codes/` and `categories/manage/`, because `/api/v1/classes/<slug>/` is the public class route and a top-level name would need another reserved slug; `manage/` already is one.

### Acceptance criteria
- [ ] Category create, edit and delete match the admin screens; deleting one in use returns 409, not a 500, and the admin screen's delete refuses it too instead of erroring.
- [ ] Discount code create, edit, approve and delete match the form's rules; a code an admin creates is approved the way the admin screen approves it.
- [ ] A sale started, changed and ended through the API matches the sale modal's result and refusals.
- [ ] The registrations list for a class returns the same rows as the admin registrations page filtered to that class, with question answers; `?status=waitlisted` is in waitlist order.
- [ ] Registration data is admin only: a member, instructor or anonymous call gets 401 or 403, and no registrant data appears in any public endpoint.
- [ ] No endpoint changes a registration, refunds or charges.
- [ ] Specs cover: each route, refusals, role gates, the waitlist order.

### Area
REST API for classes: category, discount code, sale and roster endpoints, the API guide.

### Constraints
- Writes and roster reads use `IsFogAdmin` (which refuses locked-out accounts).
- Discount codes and sales are money: reuse `DiscountCodeForm`, `ClassSaleForm` and `DiscountCode.approve`; no rule copied. Where a view does work the form does not, move it into a function both the view and the API call, as parts 4 to 6 did (`classes/composer_saves.py`, `classes/lifecycle_actions.py`, `classes/class_images.py`).
- Bodies are type-checked with write serializers before the form sees them (`classes/authoring_api.typed`), and ids are bounded by `MAX_ID`, as in parts 4 to 6.
- Registrant data is personal: never in logs, never in specs as real data.
- No migration expected.

### Out of scope
- Changing registrations: promote, move, mark paid, confirm, refund, remove (portal only, per the epic).
- The roster CSV export (the JSON list carries the same rows).
- Class settings (`ClassSettings`) and instructor resources.
