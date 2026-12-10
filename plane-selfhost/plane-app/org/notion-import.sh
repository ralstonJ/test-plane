#!/usr/bin/env bash
# The Notion "Tasks tracker" in Plane, project "Notion Tasks" (NOTION). See notion.py.
#
#   plane-app/org/notion-import.sh <workspace-slug>                                   the project and its template only
#   plane-app/org/notion-import.sh <workspace-slug> <Notion database link or id> [--update]
#
# With a database it also links it to the project (the Notion webhook keeps its pages in step from
# then on, see notion-webhook.sh) and copies every page there is now. Safe to run again: pages
# already in Plane are skipped, or rewritten from Notion with --update.
#
# Run it from plane-selfhost/. A database needs NOTION_TOKEN in plane-app/plane.env and org-api
# recreated. About one minute per 50 tasks: Plane accepts 60 calls a minute per API key.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
app="$(dirname "$here")"
slug="${1:?usage: notion-import.sh <workspace-slug> [<Notion database link or id>] [--update]}"
shift
"$here/setup-system.sh" "$slug" NOTION          # the system user, who writes the work items
docker compose -f "$app/docker-compose.yaml" --env-file "$app/plane.env" exec -T org-api \
  python -u /app/notion.py "$slug" "$@"
