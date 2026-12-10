#!/usr/bin/env bash
# Surveyor clock-in / clock-out with curl, through Plane's public API (there is no assessment app yet).
#
#   export PLANE_API_KEY=...        # API token of a member of the Surveyor project; never stored in a file
#   plane-app/surveyor/survey.sh pick    SRV-12 surveyor@example.com   # add as assignee, In survey, start date, "Clocked in"
#   plane-app/surveyor/survey.sh submit  SRV-12                        # "Clocked out", Submitted (Plane stamps completed_at)
#   plane-app/surveyor/survey.sh release SRV-12                        # "Released", surveyor unassigned, back to Ready for survey
#   plane-app/surveyor/survey.sh show    SRV-12                        # state, surveyor, assignees, visits and their times
#
# PLANE_URL (default http://localhost) and PLANE_WORKSPACE (default axxion) choose the instance.
# A visit is one clock-in comment and its clock-out comment, with external_source "surveyor-clock" and
# external_id "<KEY>:in:<n>" / "<KEY>:out:<n>". Plane rejects a second comment with the same id (409),
# so a repeated call cannot record a time twice. The exact times are the comments' created_at, stamped by
# Plane when the call arrives: start and due dates hold a day only. States are found by group, not name
# (pick: first "started", submit: first "completed", release: the default "unstarted"), so renaming them is safe.
# The surveyor of a visit is the person mentioned in its clock-in comment, not the assignee: a job keeps the
# assignee it was created with (the Head of Claims, by the Workshop survey template's rule) and pick adds the
# surveyor next to them; release takes only the surveyor off again (not when they were assigned before the
# pick, which the clock-in comment then says: "Clocked in by @name (already assigned).").
set -euo pipefail

SOURCE="surveyor-clock"
PLANE_URL="${PLANE_URL:-http://localhost}"
WS="${PLANE_WORKSPACE:-axxion}"
BASE="${PLANE_URL%/}/api/v1/workspaces/$WS"

die() { echo "survey.sh: $*" >&2; exit 1; }
usage() { sed -n '4,8p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }

command -v curl >/dev/null || die "curl is not installed"
command -v jq >/dev/null || die "jq is not installed"

tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT

# api METHOD PATH [JSON]: sets CODE and BODY. The key reaches curl through a config on a pipe, so it is
# never on a command line (where ps would show it).
api() {
  local method=$1 path=$2 data=${3:-}
  local args=(-sS -X "$method" -H "Accept: application/json" -o "$tmp" -w '%{http_code}')
  [[ -n $data ]] && args+=(-H "Content-Type: application/json" --data-binary "$data")
  CODE=$(curl -K <(printf 'header = "X-Api-Key: %s"\n' "$PLANE_API_KEY") "${args[@]}" "$BASE$path") \
    || die "cannot reach $PLANE_URL"
  BODY=$(cat "$tmp")
}

# need MESSAGE: stop with Plane's own reason unless the last call succeeded.
need() {
  [[ $CODE == 2* ]] && return 0
  local why
  why=$(jq -r 'if type == "object" then (.error // .detail // (to_entries | map("\(.key): \(.value | tostring)") | join("; "))) else tostring end' \
        <<<"$BODY" 2>/dev/null || true)
  [[ $CODE == 401 || $CODE == 403 ]] && why="${why:-not allowed}. Check PLANE_API_KEY and that its account is a member of the project"
  [[ $CODE == 429 ]] && why="rate limit reached (60 calls a minute per key); wait a minute"
  die "$1: HTTP $CODE${why:+: $why}"
}

# load_task KEY: sets KEY, TASK (json), TASK_ID, PID, STATE_ID, STATES (json), GROUP, STATE_NAME, VISITS (json)
load_task() {
  KEY=$(tr '[:lower:]' '[:upper:]' <<<"$1")
  [[ $KEY =~ ^[A-Z0-9]+-[0-9]+$ ]] || die "'$1' is not a work item key such as SRV-12"
  api GET "/work-items/$KEY/"
  [[ $CODE == 404 ]] && die "$KEY was not found in workspace $WS"
  need "could not read $KEY"
  TASK=$BODY
  TASK_ID=$(jq -r .id <<<"$TASK"); PID=$(jq -r .project <<<"$TASK"); STATE_ID=$(jq -r .state <<<"$TASK")
  api GET "/projects/$PID/states/"
  need "could not read the states of $KEY's project"
  STATES=$(jq -c '[(if type == "array" then . else .results end)[] | {id, name, group, default, sequence}] | sort_by(.sequence)' <<<"$BODY")
  GROUP=$(jq -r --arg id "$STATE_ID" '.[] | select(.id == $id) | .group' <<<"$STATES")
  STATE_NAME=$(jq -r --arg id "$STATE_ID" '.[] | select(.id == $id) | .name' <<<"$STATES")
  api GET "/projects/$PID/work-items/$TASK_ID/comments/?per_page=1000"
  need "could not read the comments of $KEY"
  # one entry per visit number: {n, in, out, who (mentioned surveyor), released}
  VISITS=$(jq -c --arg src "$SOURCE" --arg key "$KEY" '
      [(if type == "array" then . else .results end)[] | select(.external_source == $src and ((.external_id // "") | startswith($key + ":")))
       | (.external_id | split(":")) as $p
       | {kind: $p[1], n: ($p[2] | tonumber), at: .created_at,
          who: ((.comment_html // "") | capture("entity_identifier=\"(?<u>[0-9a-fA-F-]{36})\"").u? // null),
          released: ((.comment_html // "") | test("Released")),
          kept: ((.comment_html // "") | test("already assigned"))}]
      | group_by(.n)
      | map({n: .[0].n,
             in: (map(select(.kind == "in")) | .[0].at),
             out: (map(select(.kind == "out")) | .[0].at),
             who: (map(select(.kind == "in")) | .[0].who),
             released: (map(select(.kind == "out")) | .[0].released // false),
             kept: (map(select(.kind == "in")) | .[0].kept // false)})' <<<"$BODY")
}

state_of_group() {  # GROUP [default]: id of the first state in that group (the project's default one if asked)
  jq -r --arg g "$1" --arg d "${2:-}" \
    '[.[] | select(.group == $g)] | (if $d != "" then (map(select(.default)) + .) else . end) | .[0].id // empty' <<<"$STATES"
}
state_name() { jq -r --arg id "$1" '.[] | select(.id == $id) | .name' <<<"$STATES"; }

open_visit() { jq -r '[.[] | select(.in != null and .out == null)] | .[0].n // empty' <<<"$VISITS"; }
next_visit() { jq -r '([.[].n] | max // 0) + 1' <<<"$VISITS"; }
assignee_ids() { jq -c '.assignees // []' <<<"$TASK"; }

members() {
  [[ -n ${MEMBERS:-} ]] && return 0
  api GET "/members/"
  need "could not read the members of workspace $WS"
  MEMBERS=$(jq -c '[(if type == "array" then . else .results end)[] | {id, email,
      name: ((((.first_name // "") + " " + (.last_name // "")) | gsub("^ +| +$"; "")) as $f
             | if $f != "" then $f elif (.display_name // "") != "" then .display_name else .email end)}]' <<<"$BODY")
}
name_of() { members; jq -r --arg id "$1" '[.[] | select(.id == $id) | .name][0] // "someone"' <<<"$MEMBERS"; }

new_uuid() { { uuidgen 2>/dev/null || cat /proc/sys/kernel/random/uuid; } | tr '[:upper:]' '[:lower:]'; }

# comment KIND N SURVEYOR_ID BEFORE AFTER: post "<BEFORE> @surveyor<AFTER>" as the visit comment. The surveyor is
# a Plane mention (the node Plane's editor writes), so the comment reads "@name" in Plane and the attendance
# view can tell whose visit it is even after the task changes hands. 409 means the comment is already there.
comment() {
  local kind=$1 n=$2 sid=$3 before=$4 after=$5 body
  body=$(jq -nc --arg b "$before" --arg a "$after" --arg s "$sid" --arg m "$(new_uuid)" \
             --arg id "$KEY:$kind:$n" --arg src "$SOURCE" \
         '{comment_html: ("<p>" + ($b | @html) + " <mention-component entity_identifier=\"" + $s
                          + "\" entity_name=\"user_mention\" id=\"" + $m + "\"></mention-component>" + ($a | @html) + "</p>"),
           external_id: $id, external_source: $src}')
  api POST "/projects/$PID/work-items/$TASK_ID/comments/" "$body"
  if [[ $CODE == 409 ]]; then echo "$KEY: visit $n $kind was already recorded"; return 0; fi
  need "could not record the $kind comment on $KEY"
  echo "$KEY: $before $(name_of "$sid")$after (at $(local_time "$(jq -r .created_at <<<"$BODY")"))"
}

# visit_surveyor N: the surveyor mentioned in visit N's clock-in comment, else the assignee when there is
# exactly one (a comment written by hand without a mention).
visit_surveyor() {
  local id; id=$(jq -r --argjson n "$1" '.[] | select(.n == $n) | .who // empty' <<<"$VISITS")
  [[ -n $id ]] && { echo "$id"; return 0; }
  jq -r 'if length == 1 then .[0] else empty end' <<<"$(assignee_ids)"
}
last_surveyor() {  # the surveyor of the latest visit, if any
  local n; n=$(jq -r '[.[].n] | max // empty' <<<"$VISITS")
  [[ -n $n ]] && visit_surveyor "$n" || true
}
names_of() {  # JSON array of user ids -> "Leon, Wasim"
  local id out=""
  for id in $(jq -r '.[]' <<<"$1"); do out+="${out:+, }$(name_of "$id")"; done
  echo "${out:-nobody}"
}

patch_task() {  # JSON
  api PATCH "/projects/$PID/work-items/$TASK_ID/" "$1"
  need "could not update $KEY"
}

epoch() { jq -rn --arg t "$1" '$t | sub("\\.[0-9]+"; "") | sub("\\+00:00$"; "Z") | fromdateiso8601'; }
local_time() {  # ISO time -> local "YYYY-MM-DD HH:MM"
  [[ -z $1 || $1 == null ]] && { echo "-"; return; }
  date -r "$(epoch "$1")" '+%Y-%m-%d %H:%M' 2>/dev/null || date -d "@$(epoch "$1")" '+%Y-%m-%d %H:%M'
}
minutes_between() { echo $(( ( $(epoch "$2") - $(epoch "$1") ) / 60 )); }
hm() { printf '%dh %02dm' $(( $1 / 60 )) $(( $1 % 60 )); }

cmd_pick() {
  [[ $# -eq 2 ]] || usage
  load_task "$1"
  local email; email=$(tr '[:upper:]' '[:lower:]' <<<"$2")
  members
  local sid; sid=$(jq -r --arg e "$email" '[.[] | select((.email // "" | ascii_downcase) == $e) | .id][0] // empty' <<<"$MEMBERS")
  [[ -n $sid ]] || die "no member of workspace $WS has the email $2"
  local who; who=$(name_of "$sid")
  case "$GROUP" in
    completed|cancelled) die "$KEY is $STATE_NAME, so it cannot be picked" ;;
  esac
  local current; current=$(assignee_ids)
  local open; open=$(open_visit)
  if [[ -n $open ]]; then
    local holder; holder=$(visit_surveyor "$open")
    [[ $holder == "$sid" ]] && { echo "$KEY: $who is already clocked in (visit $open)"; return 0; }
    die "$KEY is already taken: $(name_of "$holder") is clocked in (visit $open)"
  fi
  # Ready for survey: anyone may pick it, whoever it is assigned to (the Head of Claims stays assigned).
  # Picked before (In survey, no open visit): only the same surveyor, for another visit. Anything else only
  # by somebody assigned to it by hand.
  local assigned; assigned=$(jq -r --arg s "$sid" 'index($s) != null' <<<"$current")
  if [[ $GROUP != unstarted ]]; then
    local last; last=$(last_surveyor)
    if [[ $GROUP == started && -n $last && $last != "$sid" ]]; then die "$KEY is already taken by $(name_of "$last")"; fi
    if [[ $assigned != true && ( $GROUP != started || -z $last ) ]]; then
      die "$KEY is $STATE_NAME, not ready for survey: move it to $(state_name "$(state_of_group unstarted default)") first"
    fi
  fi
  local started; started=$(state_of_group started)
  [[ -n $started ]] || die "$KEY's project has no state in the started group"
  # assign first (Plane refuses someone who is not a member of the project), then record the clock-in;
  # whoever is assigned already stays assigned
  patch_task "$(jq -nc --arg s "$sid" --arg st "$started" --arg d "$(date +%F)" --argjson cur "$current" \
                '{assignees: ($cur + [$s] | unique), state: $st, start_date: $d}')"
  comment in "$(next_visit)" "$sid" "Clocked in by" "$([[ $assigned == true ]] && echo " (already assigned)." || echo ".")"
}

cmd_submit() {
  [[ $# -eq 1 ]] || usage
  load_task "$1"
  local open; open=$(open_visit)
  [[ -n $open ]] || die "$KEY has no open visit: pick it first"
  local sid; sid=$(visit_surveyor "$open")
  [[ -n $sid ]] || die "cannot tell whose visit $open on $KEY is (no mention and no assignee)"
  comment out "$open" "$sid" "Clocked out by" ", assessment submitted."
  local done_id; done_id=$(state_of_group completed)
  [[ -n $done_id ]] || die "$KEY's project has no state in the completed group"
  patch_task "$(jq -nc --arg st "$done_id" '{state: $st}')"
  load_task "$KEY"
  local v; v=$(jq -c --argjson n "$open" '.[] | select(.n == $n)' <<<"$VISITS")
  echo "$KEY: $(state_name "$done_id"); visit $open lasted $(hm "$(minutes_between "$(jq -r .in <<<"$v")" "$(jq -r .out <<<"$v")")")"
}

cmd_release() {
  [[ $# -eq 1 ]] || usage
  load_task "$1"
  local open; open=$(open_visit)
  [[ -n $open ]] || die "$KEY has no open visit to release"
  local sid; sid=$(visit_surveyor "$open")
  [[ -n $sid ]] || die "cannot tell whose visit $open on $KEY is (no mention and no assignee)"
  comment out "$open" "$sid" "Released by" ", back to the queue."
  local ready; ready=$(state_of_group unstarted default)
  # only the surveyor comes off (the Head of Claims, or whoever else is assigned, stays), and not when they
  # were assigned before they picked it
  local kept; kept=$(jq -r --argjson n "$open" '.[] | select(.n == $n) | .kept' <<<"$VISITS")
  local rest; rest=$(assignee_ids)
  [[ $kept == true ]] || rest=$(jq -c --arg s "$sid" 'map(select(. != $s))' <<<"$rest")
  patch_task "$(jq -nc --arg st "$ready" --argjson rest "$rest" '{assignees: $rest, state: $st}')"
  echo "$KEY: back to $(state_name "$ready"), $([[ $kept == true ]] && echo "$(name_of "$sid") stays assigned (assigned before the pick)" || echo "$(name_of "$sid") unassigned"); assigned: $(names_of "$rest")"
}

cmd_show() {
  [[ $# -eq 1 ]] || usage
  load_task "$1"
  local who="-" last; last=$(last_surveyor)
  [[ -n $last ]] && who=$(name_of "$last")
  echo "$KEY  $(jq -r .name <<<"$TASK")"
  echo "state: $STATE_NAME   surveyor: $who   assignees: $(names_of "$(assignee_ids)")   start: $(jq -r '.start_date // "-"' <<<"$TASK")   due: $(jq -r '.target_date // "-"' <<<"$TASK")   completed: $(local_time "$(jq -r '.completed_at // ""' <<<"$TASK")")"
  [[ $(jq length <<<"$VISITS") -gt 0 ]] || { echo "no visits yet"; return 0; }
  local total=0 n in out released who mins note
  while IFS=$'\t' read -r n in out released who; do
    mins="" note=""
    if [[ $out != null ]]; then mins=$(minutes_between "$in" "$out"); total=$(( total + mins )); fi
    [[ $released == true ]] && note=" (released)"
    printf 'visit %s  %s  in %s  out %s  %s%s\n' "$n" "$([[ $who != null ]] && name_of "$who" || echo "?")" \
      "$(local_time "$in")" "$(local_time "$out")" "$([[ -n $mins ]] && hm "$mins" || echo open)" "$note"
  done < <(jq -r '.[] | [.n, .in, (.out // "null"), .released, (.who // "null")] | @tsv' <<<"$VISITS")
  echo "on survey: $(hm "$total")"
}

[[ $# -ge 1 ]] || usage
action=$1; shift
case "$action" in -h|--help|help) usage ;; esac
[[ -n ${PLANE_API_KEY:-} ]] || die "set PLANE_API_KEY to an API token (Plane: Profile settings, API tokens)"
case "$action" in
  pick) cmd_pick "$@" ;;
  submit) cmd_submit "$@" ;;
  release) cmd_release "$@" ;;
  show) cmd_show "$@" ;;
  *) die "unknown action '$action' (pick, submit, release, show)" ;;
esac
