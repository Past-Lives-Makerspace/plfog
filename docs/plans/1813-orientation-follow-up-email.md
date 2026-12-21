# #1813 Each orientation can have its own follow-up email

The issue is the spec: https://github.com/Past-Lives-Makerspace/plfog/issues/1813

## Steps
1. `OrientationType` gains `thankyou_subject` (CharField, blank) and `thankyou_body` (TextField, blank, rich text), both `db_default=""`; one migration.
2. `OrientationTypeForm` adds both; the body uses `RichTextEditorWidget` and `clean_rich_html`. `_orientation_type_fields.html` renders them under the booking note with the help text from the issue.
3. One resolver used by every send: subject and body each resolve orientation field, then guild Thank-you Email, then standard copy. The guild switch still gates the send.
4. Split the email part of `complete_orientation` into a function the Mark Oriented view (`orientation_toggle_completed`) also calls after `mark_completed()`, skipping bills. The `booking:<pk>:thankyou` period keeps a re-mark to one send.
5. Specs for every acceptance criterion; screenshot of the card in light and dark.
6. The closing PR deletes this plan.
