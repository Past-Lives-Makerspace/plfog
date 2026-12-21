# Spec: deleting an answered registration question is refused, not a server error (#1808)

Issue #1808 is the spec; this file records the build choices.

### Behavior
- Delete Question on a question with answers leaves it in place and shows an error on the Registration Questions page: it has answers from past registrations, so it cannot be deleted; retire it by editing it and unchecking Active, which keeps its answers and stops asking it.
- A question with no answers deletes as today ("Registration question deleted.").
- The confirm dialog stops promising that answers are kept after a delete.

### Build
- `admin_registration_question_delete` catches `ProtectedError` (the same guard the API's destroy uses) and shows the message.
- The first sentence is shared with the API's 409 (`authoring_api.QUESTION_ANSWERED`), so both say the same thing; each ends with its own way to retire.
- No migration; `RegistrationAnswer.question` stays `PROTECT`.

### Specs
`tests/classes/registration_question_delete_spec.py`: answered refused with the message and still present, unanswered deleted, no 500.
