# social: the Social Media tab (#1457)

PLM's content library for its social accounts. Any member sends in photos, videos and post copy;
the Social Media Managers turn them into posts, which publish themselves to Instagram at their day
and time (#1545, below), or a person shares by hand.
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

## Part 3: the team's tabs, and members' own edits

- **Tabs** (`social/tabs.py`, `templates/social/partials/_top.html`, a `{% tab_picker %}` row): Submit a
  Post (every active member, admins), Inbox (Social Media Managers, admins), Content Calendar (every
  active member read only, and the team), Archive (the team and Social Archive Viewers). A viewer with
  one tab gets no row.
- **Permissions:** `AdminCapability.Capability.SOCIAL_MEDIA_MANAGER` and `SOCIAL_ARCHIVE_VIEWER`
  (DESCRIPTIONS, GUIDES linking the Inbox and Archive, `SetupPermission`, `hub.forms.MemberCapabilitiesForm`,
  membership 0306). No Get Set Up card, Discord role or notification yet. Gates in `hub.view_as`:
  `social_manager_required`, `social_archive_access_required`, `social_calendar_access_required`,
  `social_post_access_required`, all passing admins by the actual role.
- **Status** (`Submission.Status`): Inbox, Scheduled, Posted, Declined. Library was folded away: nothing
  ever set it, and Scheduled is the approved state now. Each move is a model method that locks the row
  and checks the saved status (`SubmissionStatusError`): `schedule`, `reschedule`, `unschedule`,
  `mark_posted` (needs an instagram.com link, `InstagramUrlError`), `decline` (soft), `reopen`,
  `edit_caption`, `set_boost` (`BoostError`). Schedule, mark posted and decline write `SiteActivity` rows.
- **Cards** (`social/cards.py`, `partials/_post_card.html`): the Submit preview drawn on the server, each
  file through `uploads.view_urls`, a 15 minute signed GET. Never a public URL.
- **Post page** (`team_views.post`): downloads through `social:download` (a redirect to a fresh signed
  link with an attachment name; members for calendar posts, Archive Viewers for posted ones, the team
  for all; Inbox and Declined files stay the team's), Download All (a zip built in the web process, up
  to `uploads.MAX_ZIP_BYTES`), Copy Caption (`Submission.caption_to_copy`), and Share
  (`static/js/social_share.js`, the Web Share API with files, so a phone can post it to the member's
  own Instagram). It fetches files through `social:download`, so **the bucket's CORS rule must allow
  GET from the portal's origin** as well as POST.
- **Boosts** (`boost_budget_cents`, `boost_starts_on`, `boost_ends_on`) are the team's alone: no
  member-facing page renders a boost field, value or badge (`team_views_spec::describe_what_a_member_never_sees`).
- **Members' own edits** (`views.edit_mine`, `Submission.edit_by_submitter`): caption, handles, order and
  removing files (a removed file's bucket object is kept). Inbox applies at once; Declined applies and
  goes back to the Inbox; Scheduled saves one pending `SubmissionChange` that a manager approves
  (applies it) or declines with a note on the post page; Posted cannot be edited. Adding files to an
  existing submission is not offered: send a new one.

## Auto posting (#1545)

- **Scheduling is the approval.** `publish_scheduled_posts` (an ALWAYS job in `core/scheduled_jobs.py`, run
  by `run_scheduled_tasks`; pause it on Automations) calls `social.autopost.run`, which publishes each
  scheduled post at `Submission.due_at`: its day at `post_at`, else the recommended time, Portland time.
  Unscheduling stops it. A post more than 2 hours past its time when a run first sees it is `missed`.
- **`publish_status`** (`Submission.PublishStatus`): blank, `publishing`, `published`, `failed` (Meta's reason
  in `publish_error`) or `missed`. `publish_note` is what the calendar and post page say. Moving a post
  (`reschedule`, `set_post_time`, `unschedule`) clears a failed or missed attempt; that is the retry. It
  keeps the old `ig_container_id`, which the next run checks on Instagram first: one Meta published after
  all is recorded, never posted again.
- **Never twice.** A run claims a post with a conditional update before any Meta call
  (`claim_for_publishing`, a 10 minute hold in `publish_claimed_at`), saves each Instagram id as it is made
  (`ig_child_ids`, `ig_container_id`, `ig_media_id`) and resumes from them; every move refuses while a run
  holds the post, and a container already `PUBLISHED` is recorded, never published again. A portal-published
  post can't be unmarked. The Archive says "the portal": `posted_by` stays null, no stand-in member.
- **One post never stops the rest.** Any error that is not Meta's (a missing file, blank R2 keys, a bug)
  is logged with the token scrubbed and the post let go; still breaking an hour after its time, it fails
  with a readable reason (`autopost.BROKEN_GIVE_UP_AFTER`). A let-go post can be moved or unscheduled.
- **`meta.py`** is the only code that talks to Meta (Graph v23.0), and the specs fake it. The token
  (`META_SYSTEM_USER_TOKEN`, with `META_IG_USER_ID`) goes only in the Authorization header; never log it.
  Either blank turns auto posting off, and the Content Calendar says so.
- **Files** reach Meta through `uploads.publish_url`, a one hour signed GET. A photo that isn't a JPEG
  between 4:5 and 1.91:1 (HEIC, PNG, WebP, every class post) is centre-cropped and converted once, stored
  beside the original as `<key>.ig.jpg` in the private bucket.

## Class posts: cadence and keys (#1551)

- **Which posts a class gets** (`class_posts.periods`): a series run (sessions on more than one day) is
  posted once a month, key `month:YYYY-MM`; single-day runs of one class are posted every 14 days while a
  date is ahead (`schedule.repeat_post_days`, counted from the class's first date ever so the days never
  drift), key `every14:<post day>`, each naming the dates after its day and boosted only until the next goes up.
- **Never a second copy.** A post's class and key (`Submission.class_record`, `plan_key`) are unique among
  live posts, declined ones included (`social_sub_class_key`). `class_posts.file_post` leaves a posted,
  declined or imported (no run) post alone. A post filed before keys is read by its run and month
  (`Submission.post_key`) and gets its key on its next redraw; a scheduled or declined one filed by month
  covers that month for a class now posted every 14 days.
- **A full class never auto posts.** `autopost` checks the seats of every run a class post advertises before
  it claims it (`class_posts.full_post_ids`); a card says "Not posting: the class is full" (`PostCard.not_posting`).
- **Redraws after publishing.** A failed, missed or let-go post queues `tasks.redraw_post`; the daily
  `refresh_class_posts` job refreshes every class with a date ahead and rolls the 14-day posts forward.
- **A class save redraws that class only** (#1647). The `tasks.refresh_class_posts` task files its posts, then
  queues `tasks.redraw_class_months` (every month with a public class ahead, every open catalog, each once)
  through `core.tasks.enqueue_unless_waiting`, so a day of saves queues one month redraw while one waits,
  not one per save: per save month redraws held the one task worker for hours on 2026-12-11.
- **The one-off refile:** `refile_class_posts` (dry run unless `--apply`; `social.refile`) keys every
  filed post, links the Dec 5 imports, takes down Inbox posts the cadence replaced, then refreshes.

## Traps

- **The social bucket is private and separate.** The media bucket (`R2_BUCKET_NAME`) is served
  publicly; the social archive is for members with clearance. Never point social files at the media
  bucket or its public URL; read them through short-lived signed URLs.
- **Dark until configured.** Blank `SOCIAL_R2_BUCKET_NAME` (or any `R2_*` key) makes every call in
  `uploads.py` raise `SocialStorageNotConfigured`. Staging leaves it blank on purpose.
- **The browser's word is not proof.** A video's length comes from the browser, and the size is
  declared before upload; `confirm` checks the size against the bucket. Treat both as claims.
