# Spec: admins upload and manage class photos through the API (#1795, classes API part 6 of 7, epic #1790)

### User story
As an admin managing classes from my own frontend, when I add a class, I would like to upload its hero photo and gallery and set their focus, alt text and order through the API. Currently, images are uploaded only through the composer.

### Summary
Admins upload and manage a class's hero photo and gallery through the API, with the same checks and crops as the composer.

### Goal
Part 6 of the classes API epic. A class without photos is not publishable in practice, and a frontend that cannot set them sends every author back to the portal.

### Current behavior
- Hero: `ClassOffering.image`, `hero_cropped`, the `hero_crop_*` box and `card_focus_x/y`. `_hero_upload` (`classes/views.py:6055`) checks the file with `image_upload_refusal` (`core/images.py:178`) and resets the crop; `cut_hero_crop` (`core/images.py:134`) cuts the cropped copy.
- Gallery: `ClassImage` (`classes/models.py:6152`) with `alt_text`, `sort_order` and `focus_x/y`; upload `_gallery_upload` :6071, reorder `_gallery_reorder` :6089, plus focus, alt text and delete routes beside them.
- Files go to R2 when configured; `core/files.py` cleans up replaced files.

### Expected behavior
With an admin token, multipart routes under a class:
- `PUT .../hero/` uploads the hero; `PATCH .../hero/` sets the crop box and card focus; `DELETE .../hero/` removes it.
- `POST .../images/` adds a gallery photo; `PATCH .../images/<id>/` sets alt text and focus; `POST .../images/reorder/` sets the order; `DELETE .../images/<id>/` removes one.
A file the composer refuses (wrong type, too big, not an image) gets 400 with the composer's message. Responses carry the absolute image URLs. The docs show a `curl` upload, and the guide gets an "Images" section.

### Acceptance criteria
- [ ] Uploading a hero through the API stores it, resets the crop, and the public class page shows it.
- [ ] Setting a crop box produces the same `hero_cropped` copy as the composer for the same box.
- [ ] Gallery add, alt text, focus, reorder and delete each match the composer's result.
- [ ] A non-image or oversized file gets 400 with `image_upload_refusal`'s message.
- [ ] Replacing or deleting an image cleans up the old file the same way the composer does.
- [ ] A non-admin token gets 403.
- [ ] Specs cover: each route, refusals, file cleanup, role gate.

### Area
REST API for classes: image routes, shared upload handling, the API guide.

### Constraints
- Writes use `IsFogAdmin`.
- Reuse `core/images.py` and `core/files.py`; move the view helpers' logic into functions the API shares rather than copying it.
- No migration expected.

### Out of scope
- Class message photos, instructor photos, category hero photos (category hero is part 7).

