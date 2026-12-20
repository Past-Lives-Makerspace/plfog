# Spec: admins make and revoke their own API token on Settings (#1792, classes API part 3 of 7, epic #1790)

### User story
As an admin building on the API, when I need a token, I would like to make, see and revoke my own on my Settings page. Currently, a token exists only if someone ran `create_api_bot_user` or added one in Django admin.

### Summary
Admins create, view and revoke their own API token on a new API tab of the Settings page.

### Goal
Part 3 of the classes API epic. Every write in parts 4 to 7 needs an admin token; asking Felix to mint one in Django admin for each person does not scale and leaves no way to revoke one quickly if it leaks.

### Current behavior
- `rest_framework.authtoken` is installed; production holds 2 tokens, made by hand.
- Settings (`hub/views.py:3910 user_settings`, `templates/hub/user_settings.html`) has Guilds, Notifications, Profile, Account and Payouts tabs. None mentions the API.

### Expected behavior
An **API** tab on Settings, shown only to admins: fog role admin or superuser, the same rule as `IsFogAdmin` (`api/permissions.py`). It shows:
- Whether they have a token, and when it was created.
- **Create token**: makes one and shows it once in full, with a copy button and a line saying it will not be shown again.
- **Revoke**: deletes it after a confirm; any app using it stops working at once.
- **Replace**: revoke and create in one step.
- A link to `/api/v1/docs/` and the guide.

A non-admin never sees the tab, and a crafted POST from one is refused.

### Acceptance criteria
- [ ] On Settings, an admin sees an API tab; a member, instructor or guild lead does not, and `?tab=api` shows them their default tab.
- [ ] Create token shows the full key once; reloading the tab shows only that a token exists, its created date and its last four characters.
- [ ] Revoke deletes the token; a request with the old key then gets 401.
- [ ] Replace issues a new key and the old key gets 401.
- [ ] A non-admin's POST to create, revoke or replace gets 403 or 404 and makes no token.
- [ ] Creating, revoking and replacing each write a `SiteActivity` row naming the admin (never the key).
- [ ] `docs/api/README.md` "Getting a token" section points at Settings > API.
- [ ] Specs cover: tab visibility per role, the show once rule, revoke and replace killing the old key, crafted non-admin POSTs.
- [ ] The PR shows a screenshot of the API tab before and after creating a token, desktop and phone.

### Area
Settings page: a new tab, its view handling, template and specs; the API guide.

### Constraints
- The gate is the `IsFogAdmin` rule through the existing view helpers (`hub/view_as.py`), and it honours View As: an admin viewing as a member sees no API tab.
- Tabs follow FRONTEND.md (the Settings page's existing tab row); no new tab pattern.
- Keys never land in logs, activity rows, emails or specs' printed output.
- One token per person (DRF's `Token` is one per user); no new model.

### Out of scope
- Tokens for non-admins, scoped tokens, expiry dates.
- An admin making a token for someone else.
- Revoking the fog-bot token from this screen (it belongs to the bot user).


## Approved design (Felix, 2026-12-20)
Design approved by Felix 2026-12-20. The mockup is `mockups/1792-settings-api.html` (views: empty, created, active, menu, revoke). Two details: the full key shows in a wrapping code block (not an input) so all 40 characters fit on a phone, and Replace and Revoke live in the token row's "..." menu, not as buttons.

![empty](https://pub-10991d66419645cd89916024ee6bb62c.r2.dev/pr-screenshots/2026-12-20/1792-empty-dark-1280.png)
![created](https://pub-10991d66419645cd89916024ee6bb62c.r2.dev/pr-screenshots/2026-12-20/1792-created-dark-1280.png)
![created phone](https://pub-10991d66419645cd89916024ee6bb62c.r2.dev/pr-screenshots/2026-12-20/1792-created-dark-390.png)
![active](https://pub-10991d66419645cd89916024ee6bb62c.r2.dev/pr-screenshots/2026-12-20/1792-active-dark-1280.png)
![menu](https://pub-10991d66419645cd89916024ee6bb62c.r2.dev/pr-screenshots/2026-12-20/1792-menu-light-1280.png)
![revoke](https://pub-10991d66419645cd89916024ee6bb62c.r2.dev/pr-screenshots/2026-12-20/1792-revoke-dark-1280.png)

