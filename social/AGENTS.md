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

## Traps

- **The social bucket is private and separate.** The media bucket (`R2_BUCKET_NAME`) is served
  publicly; the social archive is for members with clearance. Never point social files at the media
  bucket or its public URL; read them through short-lived signed URLs.
- **Dark until configured.** Blank `SOCIAL_R2_BUCKET_NAME` (or any `R2_*` key) makes every call in
  `uploads.py` raise `SocialStorageNotConfigured`. Staging leaves it blank on purpose.
- **The browser's word is not proof.** A video's length comes from the browser, and the size is
  declared before upload; `confirm` checks the size against the bucket. Treat both as claims.
