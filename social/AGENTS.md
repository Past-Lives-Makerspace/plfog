# social: the Social Media tab

PLM's content library for its social accounts, under `/social-media/`. Members send in photos, videos and copy; Social Media Managers turn them into posts that publish themselves to Instagram, or share by hand. Specs: `tests/social/`.

## What it owns

- `models.py`: `Submission` (a post; soft deleted via `deleted_at`, `objects` hides deleted, `all_objects` does not), `Asset` (one file at its carousel `position`), `SubmissionChange` (a member's edit awaiting approval), `SocialSettings` (monthly boost budget), `Newsletter` (a month's class newsletter), `MonthBuild` (the last build of a month's newsletter or catalog).
- `instagram_limits.py`: Instagram's limits. Change a limit here and nowhere else; messages tell members what to change.
- `uploads.py`: the private bucket. Presigned POST (size and type in the policy), `confirm` HEADs the object, `view_urls` (15 minute signed GET), `publish_url` (one hour, for Meta), `write_zip` (Download All, up to `MAX_ZIP_BYTES`).
- `autopost.py` + `meta.py`: auto posting. `class_posts.py`, `schedule.py`, `signals.py`, `tasks.py`: class posts. `render/`: slides, catalog and newsletter pictures. `newsletter.py`, `month_builds.py`, `content_calendar.py`, `class_calendar.py`, `cards.py` (`PostCard`), `tabs.py`.
- Views: `views.py` (submit, `start`, `confirm`, `edit_mine`, `delete_mine`) and `team_views.py` (every other URL in `social/urls.py`).
- Commands: `publish_scheduled_posts` and `refresh_class_posts` (jobs in `core/scheduled_jobs.py`), `refile_class_posts` (dry run unless `--apply`), `import_planned_posts`.

## Who sees what

Tabs (`social_tabs`, `{% tab_picker %}` in `templates/social/partials/_top.html`; one tab means no row): Submit a Post (active members, admins); Inbox, Newsletter, Settings (managers, admins); Content Calendar and Class Calendar (members read only, the team); Archive (the team, Archive Viewers). Gates in `hub.view_as`: `social_submit_access_required`, `social_manager_required`, `social_archive_access_required`, `social_calendar_access_required`, `social_post_access_required`, all passing admins by the actual role. Capabilities: `SOCIAL_MEDIA_MANAGER`, `SOCIAL_ARCHIVE_VIEWER`. An account with no member record gets a 403.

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

- `class_posts.periods`: a series run is posted monthly (key `month:YYYY-MM`); single-day runs every 14 days while a date is ahead (`schedule.repeat_post_days`, from the class's first date ever), key `every14:<post day>`.
- **Never a second copy.** `class_record` + `plan_key` are unique among live posts, declined included (`social_sub_class_key`). `file_post` leaves a posted, declined or imported post alone.
- **A deleted post stays deleted.** `deleted_by_submitter` marks a member's own delete; `_deleted_by_instructor` keeps `file_post` from filing it again even when the class's dates give it a new key (`deleted_run_ids`, the runs only that post stood for). The portal's own take downs leave the mark off, so those come back with the class.
- **An edited caption stays** (#1866). `caption_edited` is set when a person changes the caption (`Submission._save_copy`), and a redraw then leaves the words alone, catalogs included. The @handle gate holds without the rewrite: an edit that drops a handle from a scheduled class post is refused, and one left short by a new instructor goes back to the Inbox.
- **A full class never auto posts** (`class_posts.full_post_ids`; card says why via `PostCard.not_posting`).
- A failed, missed or let-go post queues `tasks.redraw_post`. The daily `refresh_class_posts` job queues `tasks.refresh_all_class_posts`, which rolls 14-day posts forward; it draws on the task worker, never in the cron, and fails with a summary when a class broke (#1865).
- A class save redraws that class's posts only (`tasks.refresh_class_posts`), never a newsletter or catalog.
- **A guild can opt out** (#1868): with `Guild.makes_class_posts` off (Guild Settings, Basic Information), `file_post` files no new post for a class under its own Class Types. Posts already filed, the catalog and the newsletter are unaffected.

## Newsletter and catalog builds (#1865)

- Built only when someone presses Build on the Newsletter tab, a catalog's Inbox card or its post page: `MonthBuild.request` queues `tasks.build_month`, one month and one kind each. Never draw a month in a web request (a full one outlasts gunicorn's 30 seconds), on a save or in the cron.
- `month_builds.build` saves how it went (`built_at`, `error`) and still raises, so the Webmasters are alerted. A build unfinished after `MonthBuild.LOST_AFTER` counts as lost and can be asked for again.
- `MonthClasses.fingerprint` hashes what the pictures print about the month's classes; pages compare it to say classes changed. Something new printed on a newsletter or catalog goes in the fingerprint too.
- The page warns about a stale one and never blocks posting or sending it. A test or a send is refused only while the newsletter is being rebuilt.

## The newsletter

- **The list gets one copy** (#1867). `newsletter.send` marks it Sending under a row lock before Mailchimp is asked for anything. Without a clear yes it reads the campaign's status there: out means Sent, a refusal still in draft means Draft, anything else stays Sending until Check with Mailchimp (`newsletter.check`) settles it. A new campaign is made only when Mailchimp says the old one was deleted; no answer is never read as "not sent".

## Traps

- **The social bucket is private and separate.** Never point social files at the public media bucket (`R2_BUCKET_NAME`) or its URL; read them through signed URLs only.
- **Dark until configured.** A blank `SOCIAL_R2_BUCKET_NAME` or `R2_*` key makes `uploads.py` raise `SocialStorageNotConfigured`; the page shows Submissions Open Soon and `start` answers 503.
- **Bucket CORS** must allow POST (upload) and GET (Share, `static/js/social_share.js`) from the portal's origin.
- **The browser's word is not proof.** Video length and declared size are claims; `confirm` checks size against the bucket. The counter's limits come from the page's json_script config, never `static/js/social_submit.js`.
