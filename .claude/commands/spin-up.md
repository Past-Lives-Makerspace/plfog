Spin up plfog locally the ONE canonical way, so we never do the improvise-and-fail dance again. Optionally previews a branch.

Usage: `/spin-up` (the primary checkout as it is) or `/spin-up feat/some-branch` (serve that branch from a worktree).

## Rules — do NOT deviate

- There is ONE stack: compose project **`plfog`**, on the persistent `plfog_pgdata` volume. Every `docker compose` call below names it with `-p plfog --project-directory "$DIR"`. A worktree stack under any other project name gets an empty DB (no members, invite-only), so login breaks and no code emails send. That is the exact failure to avoid.
- Never `cd`, `git stash` or `git checkout` in the primary checkout: it holds other sessions' work, and the stash is shared by every worktree. A branch preview gets its own worktree; the stack then mounts that worktree instead.
- Serve at **http://pastlives.test:8000** (it is in `/etc/hosts` → 127.0.0.1). Do NOT add a `localhost` override or edit `.env` — `DJANGO_ALLOWED_HOSTS` deliberately omits localhost.
- Use the persistent **`plfog_pgdata`** volume (real data, ~273 users / 613 members). Never `docker compose down -v` — that wipes it. `make db-pull-prod` refreshes from prod (heavy — only if Jo asks).
- `DEBUG` is True by default (`DJANGO_DEBUG` unset). Do not set it.

## Steps

1. Pick the directory to serve. `MAIN` is the primary checkout, found from any worktree:
   ```
   MAIN=$(dirname "$(git rev-parse --path-format=absolute --git-common-dir)")
   ```
   No branch given: `DIR=$MAIN`. A branch given: use the worktree that already has it (`git -C "$MAIN" worktree list`), or make one beside the others, and give it the primary checkout's env and local compose override with the web mount pointed at itself:
   ```
   DIR="$MAIN-wt/preview-<branch, slashes made dashes>"
   git -C "$MAIN" fetch origin
   git -C "$MAIN" worktree add "$DIR" <branch>
   ln -s "$MAIN/.env" "$DIR/.env"
   sed "s#$MAIN:/app#$DIR:/app#" "$MAIN/docker-compose.override.yml" > "$DIR/docker-compose.override.yml"   # only if MAIN has one; it is gitignored
   ```
   The override keeps the primary's Postgres host port; a stray `$MAIN:/app` mount in it would serve the wrong tree, so read the copy before going on.
2. Bring up the canonical stack (db + mailpit + web; web bind-mounts `$DIR`). Under project `plfog` this replaces a running web container and keeps the data:
   ```
   docker compose -p plfog --project-directory "$DIR" up -d
   ```
3. Wait for the dev server, then migrate the persistent DB:
   ```
   timeout 120 zsh -c "until docker compose -p plfog --project-directory '$DIR' logs web 2>/dev/null | grep -q 'Watching for file changes\|Starting development server'; do sleep 2; done"
   docker compose -p plfog --project-directory "$DIR" exec -T web python manage.py migrate --noinput
   ```
4. VERIFY before claiming it is up — all three must pass, or fix and re-check:
   ```
   curl -s -o /dev/null -w "web %{http_code}\n" http://pastlives.test:8000/                                  # 200
   docker compose -p plfog --project-directory "$DIR" exec -T web python manage.py shell -c "from django.conf import settings; print('DEBUG', settings.DEBUG)"   # True
   curl -s -o /dev/null -w "mailpit %{http_code}\n" http://localhost:8025/                                    # 200
   ```
   If previewing a specific page, also render-check it for the logged-in member (force_login + `SERVER_NAME="pastlives.test"`) so you confirm the actual change shows, not just that the server booted.

5. Report the login steps to Jo:
   - Open **http://pastlives.test:8000/**
   - Sign in as a real member: Felix's own member account (his login email)
   - Grab the login code from **http://localhost:8025** (mailpit)
   - Then open the page in question, e.g. `http://pastlives.test:8000/settings/?tab=notifications`

## Teardown

`docker compose -p plfog --project-directory "$DIR" down` (keeps the data volume). Never add `-v`. Remove a preview worktree with `git -C "$MAIN" worktree remove "$DIR"` once its branch is done.
