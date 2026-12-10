#!/usr/bin/env bash
# Create (or repair) the system bot user of a workspace and its API key, which org-api uses for
# everything nobody clicked: the next task in a chain, recurring tasks, escalation, intake from
# another system. Idempotent. The seed runs the same code for the mock workspace.
#
#   plane-app/org/setup-system.sh <workspace-slug> [PROJECT_IDENTIFIER ...]     (default project: TSK)
#
# Run it from plane-selfhost/, after the Tasks project exists (the Admin page creates it).
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
app="$(dirname "$here")"
slug="${1:?usage: setup-system.sh <workspace-slug> [PROJECT_IDENTIFIER ...]}"
shift || true
projects="${*:-TSK}"
docker compose -f "$app/docker-compose.yaml" --env-file "$app/plane.env" exec -T \
  -e SYS_SLUG="$slug" -e SYS_PROJECTS="${projects// /,}" api python manage.py shell < "$here/bootstrap_system.py" \
  | grep -v "objects imported automatically"
