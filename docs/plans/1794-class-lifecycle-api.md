# Spec: admins move a class through its whole lifecycle through the API (#1794, classes API part 5 of 7, epic #1790)

### User story
As an admin managing classes from my own frontend, when a class is ready, I would like to submit, approve, publish, cancel, unpublish, archive, restore, duplicate or delete it through the API, with every email and sync the portal's buttons send. Currently, those are buttons on the class pages only.

### Summary
Admins move a class through its whole lifecycle through the API, and each step sends the same emails and syncs as the portal's buttons.

### Goal
Part 5 of the classes API epic. A class that cannot be published from the frontend leaves the CMS half done, and a publish that skips the instructor's email or the Eventbrite sync would quietly break things members rely on.

### Current behavior
- Transitions are `ClassOffering` methods: `submit_for_review` (`classes/models.py:2992`, raises `ClassNotReadyError` with `readiness` :5002), `approve` :3110, `publish` :3165, `cancel` :3243, `archive` :3687, `restore` :3719, `unpublish` :3739, `duplicate` :5374, `duplicate_as_new_run` :5501.
- Some work lives in the views, not the model: the approval email `send_class_review_decision` (`classes/views.py:5472`, :5647); delete (`admin_class_delete` :5910) refuses a class with registrations and ends the Eventbrite listing synchronously first.
- Eventbrite (`sync_eventbrite_listing`) runs inside publish, cancel, archive and unpublish; Google Calendar syncs on save; Discord class posts come from the `announce_new_classes` cron, not from publish.

### Expected behavior
With an admin token, `POST /api/v1/classes/manage/<id>/<action>/` for each of: `submit`, `approve`, `publish`, `cancel` (with a reason), `unpublish`, `archive`, `restore`, `duplicate`, `duplicate-as-new-run`; and `DELETE /api/v1/classes/manage/<id>/`. Each returns the class as it now stands. An action that is not allowed from the current state returns 409 with the reason the portal shows (for submit, the readiness list). Each appears in the docs, and the guide gets a "Publishing a class" section with the status diagram.

### Acceptance criteria
- [ ] Each action through the API leaves the class in the same state as the matching portal button, and sends the same emails (specs compare the outbox to the portal path).
- [ ] Approving through the API sends `send_class_review_decision` to the instructor, as the portal does.
- [ ] Submitting a class that is not ready returns 409 with the readiness items.
- [ ] Publish, cancel, archive and unpublish call the Eventbrite sync exactly as the portal does (spec asserts the call).
- [ ] Delete refuses a class with any registration (409, "archive it instead") and ends the Eventbrite listing before deleting.
- [ ] Cancel requires a reason and runs the same refunds and notices as the portal's cancel.
- [ ] A non-admin token gets 403 on every action.
- [ ] Specs cover: every action's happy path and its refused state, email parity, Eventbrite calls, role gates.

### Area
REST API for classes: lifecycle actions on the class viewset, shared domain code, the API guide.

### Constraints
- Writes use `IsFogAdmin`.
- Where a view does work the model does not (the approval email, delete's guards), move that work into one function both the view and the API call. Never copy it.
- Cancel touches money (refunds of registrations): it must reuse the portal's cancel path unchanged.
- No new email, notice or Discord post.

### Out of scope
- New lifecycle states.
- The token approval link reviewers get by email (`class_review`).
- Eventbrite fields beyond what publish already sends.

