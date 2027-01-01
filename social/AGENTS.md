# social: the Social Media tab

PLM's content library for its social accounts, under `/social-media/`. Members send in photos, videos and copy; Social Media Managers turn them into posts that publish themselves to Instagram, or share by hand. Specs: `tests/social/`.

## What it owns

- `models.py`: `Submission` (a post; soft deleted via `deleted_at`, `objects` hides deleted, `all_objects` does not), `Asset` (one file at its carousel `position`), `SubmissionChange` (a member's edit awaiting approval), `SocialSettings` (monthly boost budget, whether the portal posts to Instagram itself).
- `instagram_limits.py`: Instagram's limits. Change a limit here and nowhere else; messages tell members what to change.
- `uploads.py`: the private bucket. Presigned POST (size and type in the policy), `confirm` HEADs the object, `view_urls` (15 minute signed GET), `publish_url` (one hour, for Meta), `write_zip` (Download All, up to `MAX_ZIP_BYTES`).
- `autopost.py` + `meta.py`: auto posting. `class_post_rules.py`, `schedule.py`: the rules class posts answer to. `tasks.py`: retired no-op tasks only (#1946). `content_calendar.py`, `class_calendar.py`, `cards.py` (`PostCard`), `tabs.py`.
- Views: `views.py` (submit, `start`, `confirm`, `edit_mine`, `delete_mine`) and `team_views.py` (every other URL in `social/urls.py`).
- Commands: `publish_scheduled_posts` (a job in `core/scheduled_jobs.py`), `import_planned_posts`.

## Who sees what

Tabs (`social_tabs`, `{% tab_picker %}` in `templates/social/partials/_top.html`; one tab means no row): Submit a Post (active members, admins); Inbox, Settings (managers, admins); Content Calendar and Class Calendar (members read only, the team); Archive (the team, Archive Viewers). Gates in `hub.view_as`: `social_submit_access_required`, `social_manager_required`, `social_archive_access_required`, `social_calendar_access_required`, `social_post_access_required`, all passing admins by the actual role. Capabilities: `SOCIAL_MEDIA_MANAGER`, `SOCIAL_ARCHIVE_VIEWER`. An account with no member record gets a 403.

- **Boosts** (`boost_budget_cents`, `boost_starts_on`, `boost_ends_on`) are the team's alone: no member-facing page renders a boost field, value or badge (`describe_what_a_member_never_sees`).
- `social:download`: members for calendar posts, Archive Viewers for posted ones, the team for all; Inbox and Declined files stay the team's.

## Status and edits

`Submission.Status`: Inbox, Scheduled (the approved state), Posted, Declined. Each move is a model method that locks the row and checks the saved status (`SubmissionStatusError`). `mark_posted` needs an instagram.com link (`InstagramUrlError`). `Submission.start` checks every limit before writing, so a refused submission leaves no rows. Members' own edits (`edit_by_submitter`): Inbox applies at once; Declined applies and returns to the Inbox; Scheduled saves a pending `SubmissionChange`; Posted cannot be edited. Members' own deletes (`delete_by_submitter`, #1841) follow the same rule: at once in the Inbox or Declined, a pending `SubmissionChange` with `asks_delete` when Scheduled, never when Posted or for a catalog. Adding files to an existing submission is not offered.

## Auto posting

- **Scheduling is the approval.** `social.autopost.run` publishes each scheduled post at `Submission.due_at` (Portland time). A post over 2 hours late when a run first sees it is `missed`.
- `publish_status`: blank, `publishing`, `published`, `failed` (`publish_error`), `missed`. Moving a post clears a failed or missed attempt; that is the retry.
- **Never twice.** `claim_for_publishing` claims with a conditional update before any Meta call (10 minute hold in `publish_claimed_at`); `ig_child_ids`, `ig_container_id`, `ig_media_id` are saved as made and resumed from; every move refuses while claimed; a container already `PUBLISHED` is recorded, never republished. A portal-published post can't be unmarked; `posted_by` stays null.
- **One post never stops the rest.** A non-Meta error is logged with the token scrubbed and the post let go; still broken `BROKEN_GIVE_UP_AFTER` past its time, it fails with a readable reason.
- **`meta.py` is the only code that talks to Meta**; specs fake it. `META_SYSTEM_USER_TOKEN` goes only in the Authorization header, never a log. Blank token or `META_IG_USER_ID` turns auto posting off.
- A photo that is not a JPEG between 4:5 and 1.91:1 is cropped and converted once, stored beside the original as `<key>.ig.jpg` in the private bucket.

## Class posts

- **The portal draws no posts** (#1946): no slides, catalog, newsletter or Instagram image is drawn, and no save, signal, job or task files a post. Posts are made by hand and come in through Submit a Post. Class posts drawn before then stay as they were, and posted ones stay in the Archive.
- A class post's key names which of its class's runs it stands for (`class_post_rules.periods`): a series run monthly (`month:YYYY-MM`), single-day runs every 14 days (`every14:<post day>`). `class_record` + `plan_key` are unique among live posts (`social_sub_class_key`).
- **A deleted post remembers its runs.** `deleted_by_submitter` marks a member's own delete, and `deleted_run_ids` keeps the runs only that post stood for (`class_post_rules.runs_only_in`).
- **The @handle gate** (`class_post_rules.handle_problems`): `Submission.schedule` refuses a class post whose instructor has no Instagram handle on file or whose caption leaves one out, and an edit that drops a handle from a scheduled one is refused. Never weaken it.
- **A full class never auto posts** (`class_post_rules.full_post_ids`; card says why via `PostCard.not_posting`), nor one with no public run left on its dates (`no_public_run_ids`).
- Edit Layout saves a class's best square photo (`ClassRecord.set_square_photo`); nothing is redrawn from it.

## Traps

- **The social bucket is private and separate.** Never point social files at the public media bucket (`R2_BUCKET_NAME`) or its URL; read them through signed URLs only.
- **Dark until configured.** A blank `SOCIAL_R2_BUCKET_NAME` or `R2_*` key makes `uploads.py` raise `SocialStorageNotConfigured`; the page shows Submissions Open Soon and `start` answers 503.
- **Bucket CORS** must allow POST (upload) and GET (Share, `static/js/social_share.js`) from the portal's origin.
- **The browser's word is not proof.** Video length and declared size are claims; `confirm` checks size against the bucket. The counter's limits come from the page's json_script config, never `static/js/social_submit.js`.
