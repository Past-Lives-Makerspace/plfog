# Spec: admins create and edit classes, dates, FAQs and questions through the API (#1793, classes API part 4 of 7, epic #1790)

### User story
As an admin building a classes frontend, when I write or fix a class, I would like to create and edit it, its sessions, its FAQs and its registration questions through the API. Currently, every class edit happens in the portal's composer (`classes/views.py:2955 teach_class_create`, :3001 `teach_class_edit`).

### Summary
Admins create and edit classes, their dates, FAQs and sign-up questions through the API, with the same checks as the portal's class composer.

### Goal
Part 4 of the classes API epic: the core of an alternative CMS. Without it, a frontend can show classes but cannot author them.

### Current behavior
- `ClassOffering` (`classes/models.py:1638`) holds the class: title, subtitle, description, category and `also_listed_under`, instructors (`ClassInstructor` through table), area (`membership.Location`), prerequisites, materials, safety, age rules, price and sale fields, capacity, `minimum_signups`, `registration_cutoff_hours`, scheduling model and flexible window, privacy, `video_url`.
- Children: `ClassSession` (:6453), `ClassFaq` (:6348), `RegistrationQuestion` (:9246).
- Validation lives in `ClassOfferingForm` (`classes/forms.py:1286`), `TeachClassOfferingForm` (:1400), `ClassSessionForm` (:1633), `ClassFaqForm` (:1723) and `RegistrationQuestionForm` (:2430). Description HTML is sanitized (`core/html_sanitize.py`).
- `ClassOffering.save` and `ClassSession.save` queue the Google Calendar sync on commit; publishing a class with several dates splits it into runs.
- No classes endpoint exists under `/api/v1/`.

### Expected behavior
With an admin token:
- `POST /api/v1/classes/manage/` creates a draft class; `GET` lists all classes in every status, filterable by status and category; `GET/PATCH /api/v1/classes/manage/<id>/` reads and edits one.
- Nested routes under a class create, edit, reorder and delete its sessions, FAQs and registration questions.
- Instructors are set by member id; area by location id; category and `also_listed_under` by category slug.
- Every field the composer refuses (a session ending before it starts, a sale with no end, a price below zero, unsafe HTML) is refused with a 400 naming the field and the same message the composer shows.
- Editing a published class follows the same rules as the composer for published classes (`TeachPublishedClassForm`): what the portal locks after publishing, the API locks too.
Each endpoint appears in `/api/v1/docs/` and the guide gets an "Authoring a class" section.

### Acceptance criteria
- [ ] An admin token can create a draft class with every composer field, then read it back with the same values.
- [ ] A member, instructor or guild lead token gets 403 on every write, and on the all-statuses list.
- [ ] Sessions: create, edit, reorder, delete; a session ending before it starts gets 400 with the composer's message.
- [ ] FAQs and registration questions: create, edit, reorder, delete.
- [ ] Description HTML with a `<script>` comes back sanitized, matching the composer.
- [ ] A field the composer locks on a published class gets 400 through the API.
- [ ] Saving through the API queues the same Google Calendar sync task as the composer (spec asserts the enqueue).
- [ ] Every new operation has a description and example in the schema; the guide has an "Authoring a class" section.
- [ ] Specs cover: create and edit round trips, each refusal, role gates, sanitizing, the calendar enqueue.

### Area
REST API for classes: serializers and viewsets in the classes app, routes, schema annotations, the API guide.

### Constraints
- Writes use `IsFogAdmin`. No instructor path.
- Validation is the forms' (call the form, or move its rule into a model `clean` both use); no rule is copied into a serializer.
- Creating through the API does not submit, approve or publish; that is part 5.
- No migration expected.

### Out of scope
- Status changes (part 5), images (part 6), categories and discount codes (part 7).
- Eventbrite listing fields; those follow publish in part 5.

