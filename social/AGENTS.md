# social: the Social Media tab (#1457)

PLM's content library for its social accounts. Any member sends in photos, videos and post copy;
the Social Media Managers turn them into posts, which a person shares to Instagram by hand for now.
The issue (#1457) is the full design; it ships in parts.

## Part 1 (this code)

- `instagram_limits.py`: every limit is Instagram's own (Meta's publishing docs, checked 2026-12-04):
  20 files a post, 2,200 caption characters, 30 hashtags, 20 @ tags (handles to tag count too),
  Reels of 3 seconds to 15 minutes and 300 MB in MP4 or MOV. Photos are the one exception: phones
  hand over HEIC and PNG, which the portal converts to Instagram's JPEG (part 2), so the raw photo
  cap is 50 MB. Change a limit here and nowhere else. Messages are for members: say what to change.
- `models.py`: `Submission` (the copy, handles to tag, an optional class or guild; Inbox or Library;
  soft deleted with `deleted_at`, `objects` hides deleted rows, `all_objects` does not) and `Asset`
  (one file at its carousel `position`, with a random `key` in the bucket). `Submission.start`
  checks every limit before it writes anything, so a refused submission leaves no rows.
- `uploads.py`: the browser posts each file straight to R2 with a presigned POST whose policy carries
  the size cap and type, so R2 refuses an oversized body whatever the browser claims. `confirm`
  HEADs the object and checks its size before the asset counts as uploaded.

## Part 2a: Submit Content

- The sidebar's **Social Media** entry (`hub.context_processors._social_nav`) and the page at
  `/social-media/` are for every active member, and admins by the actual role, through
  `hub.view_as.social_submit_access_required`. An account with no member record gets a 403.
- `views.py`: the page; `start` (JSON in, `SubmitContentForm` checks its shape, `Submission.start`
  checks Instagram's limits, answers one signed upload form per file); `confirm` (one file, only the
  submitter's, else 404; `Asset.confirm_upload`). The last confirmed file writes one
  `SiteActivity` row, `SOCIAL_SUBMITTED` (`Submission.log_if_complete`).
- `static/js/social_submit.js` (`plSocialSubmit`, loaded from `hub/base.html`'s head) reads video
  lengths, posts, uploads with XHR for progress and confirms. The counter's limits come from the
  page's json_script config, never from the script.
- While the bucket is blank the page shows Submissions Open Soon and `start` answers 503. The
  bucket needs a CORS rule allowing POST from the portal's origin before the browser can upload.

## Traps

- **The social bucket is private and separate.** The media bucket (`R2_BUCKET_NAME`) is served
  publicly; the social archive is for members with clearance. Never point social files at the media
  bucket or its public URL; read them through short-lived signed URLs.
- **Dark until configured.** Blank `SOCIAL_R2_BUCKET_NAME` (or any `R2_*` key) makes every call in
  `uploads.py` raise `SocialStorageNotConfigured`. Staging leaves it blank on purpose.
- **The browser's word is not proof.** A video's length comes from the browser, and the size is
  declared before upload; `confirm` checks the size against the bucket. Treat both as claims.
