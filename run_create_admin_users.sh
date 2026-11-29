#!/usr/bin/env bash
set -euo pipefail
# Usage: ./run_create_admin_users.sh --by <your admin email> <email>...
# --by names you in each "Granted Admin" activity row (#1361). It is required once any admin
# exists; on a fresh install with none, leave it out and name exactly one email, the first admin.
set -a; source .env; set +a
DATABASE_URL="$PROD_DATABASE_URL" \
DJANGO_DEBUG=false \
  .venv/bin/python manage.py create_admin_user "$@"
