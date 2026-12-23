#!/bin/bash

# Keep the most recent Home Assistant backups, on the Raspberry Pi and in Dropbox.
#
# Usage:
#   dropbox_sync.sh <dropbox_folder> <keep_last>
#   dropbox_sync.sh / 10
#
# Pre-requisite:
#   /config/shell/.dropbox_uploader, with the Dropbox app credentials:
#     OAUTH_APP_KEY=...
#     OAUTH_APP_SECRET=...
#     OAUTH_REFRESH_TOKEN=...
#
# Home Assistant stops shell commands after 60 seconds, which is too short for
# several uploads. The sync therefore runs in the background and writes to the
# Home Assistant Core log: look for "dropbox_sync".
#
# In Dropbox, only files named like a backup (1a2b3c4d.tar) are ever deleted.
# Old ones go first, to make room, and nothing is deleted if a list is missing.

set -uo pipefail
umask 077

config_file=/config/shell/.dropbox_uploader
api=https://api.dropboxapi.com
content=https://content.dropboxapi.com
chunk_mb=48

if [[ $# -lt 2 || ! $2 =~ ^[1-9][0-9]*$ ]]; then
    echo "Usage: $0 <dropbox_folder> <keep_last>" >&2
    exit 2
fi

folder=${1%/} # Dropbox calls its root folder ""
keep=$2

# Start again in the background, with the output in the Home Assistant Core log
if [[ ${3:-} != --foreground ]]; then
    output=/proc/1/fd/1
    [[ -w $output ]] || output=/dev/null
    bash "$0" "$1" "$2" --foreground < /dev/null > "$output" 2>&1 &
    echo "Dropbox sync started, see the Home Assistant Core log"
    exit 0
fi

function log
{
    echo "$(date '+%F %T') dropbox_sync: $*"
}

function die
{
    log "ERROR: $*"
    exit 1
}

# Call the Supervisor: <method> <path> [curl options]
# Its socket needs no token: https://www.home-assistant.io/more-info/supervisor-token/
function supervisor
{
    local method=$1 path=$2
    shift 2
    curl -fsS --retry 3 --connect-timeout 20 -X "$method" --unix-socket "$SUPERVISOR_SOCKET" "$@" "http://localhost$path"
}

# Call Dropbox: <url> [curl options]. The answer is saved in $work/answer
function dropbox
{
    local url=$1 status
    shift
    rm -f "$work/answer"
    status=$(curl -sS --retry 3 --retry-delay 5 --connect-timeout 20 --speed-limit 1000 --speed-time 120 \
        -X POST -H @"$work/auth" -o "$work/answer" -w '%{http_code}' "$@" "$url")
    [[ $status == 200 ]] && return 0

    log "ERROR: Dropbox ${url##*/2/} failed ($status):" \
        "$(jq -r '.error_summary' "$work/answer" 2> /dev/null || head -c 200 "$work/answer" 2> /dev/null)"
    return 1
}

# Get a short-lived Dropbox access token
function connect_dropbox
{
    local token
    [[ -r $config_file ]] || { log "ERROR: $config_file is missing"; return 1; }
    # shellcheck source=/dev/null
    source "$config_file"
    token=$(curl -sS --retry 3 --connect-timeout 20 "$api/oauth2/token" \
        -K <(printf 'user = "%s:%s"\n' "${OAUTH_APP_KEY:-}" "${OAUTH_APP_SECRET:-}") \
        -d grant_type=refresh_token \
        --data-urlencode refresh_token@<(printf '%s' "${OAUTH_REFRESH_TOKEN:-}") |
        jq -r '.access_token // empty')
    [[ -n $token ]] || { log "ERROR: could not log in to Dropbox"; return 1; }
    printf 'Authorization: Bearer %s' "$token" > "$work/auth"
}

# Fill on_dropbox (slug -> size) and dropbox_slugs (oldest first)
function list_dropbox
{
    local slug size
    : > "$work/entries"
    dropbox "$api/2/files/list_folder" --json "$(jq -nc --arg path "$folder" '{$path}')" || return 1
    while true; do
        jq -c '.entries[]' "$work/answer" >> "$work/entries" || return 1
        [[ $(jq -r '.has_more' "$work/answer") == true ]] || break
        dropbox "$api/2/files/list_folder/continue" --json "$(jq -c '{cursor}' "$work/answer")" || return 1
    done

    while read -r slug size; do
        on_dropbox[$slug]=$size
        dropbox_slugs+=("$slug")
    done < <(jq -rs 'map(select(.[".tag"] == "file" and (.name | test("^[0-9a-f]{8}\\.tar$"))))
        | sort_by(.server_modified)[] | "\(.name[:8]) \(.size)"' "$work/entries")
}

function delete_from_dropbox
{
    dropbox "$api/2/files/delete_v2" --json "$(jq -nc --arg path "$folder/$1.tar" '{$path}')" || return 1
    unset "on_dropbox[$1]"
    log "deleted $1 from Dropbox"
    deleted=$((deleted + 1))
}

# Delete the oldest Dropbox backups that are not wanted, until <count> are left
function make_room
{
    local count=$1 slug
    for slug in "${dropbox_slugs[@]}"; do
        [[ ${#on_dropbox[@]} -gt $count ]] || return 0
        [[ -n ${on_dropbox[$slug]:-} && -z ${wanted[$slug]:-} ]] || continue
        delete_from_dropbox "$slug" || return 1
    done
}

function upload_to_dropbox
{
    local slug=$1 size=$2 file="$work/$1.tar" offset=0 session
    local binary='Content-Type: application/octet-stream'

    if ! supervisor GET "/backups/$slug/download" -o "$file" || [[ $(stat -c %s "$file") != "$size" ]]; then
        log "ERROR: could not read backup $slug"
        return 1
    fi

    # Dropbox takes at most 150 MB at once, so send the file in parts
    dropbox "$content/2/files/upload_session/start" -H "$binary" -H 'Dropbox-API-Arg: {}' --data-binary '' || return 1
    session=$(jq -r '.session_id' "$work/answer")
    while [[ $offset -lt $size ]]; do
        dd if="$file" of="$work/part" bs=1M skip=$((offset / 1048576)) count=$chunk_mb 2> /dev/null
        dropbox "$content/2/files/upload_session/append_v2" -H "$binary" --data-binary @"$work/part" \
            -H "Dropbox-API-Arg: $(jq -nc --arg session_id "$session" --argjson offset "$offset" \
                '{cursor: {$session_id, $offset}}')" || return 1
        offset=$((offset + $(stat -c %s "$work/part")))
    done
    dropbox "$content/2/files/upload_session/finish" -H "$binary" --data-binary '' \
        -H "Dropbox-API-Arg: $(jq -nc --arg session_id "$session" --argjson offset "$offset" --arg path "$folder/$slug.tar" \
            '{cursor: {$session_id, $offset}, commit: {$path, mode: "overwrite", mute: true}}')" || return 1
    if [[ $(jq -r '.size' "$work/answer") != "$size" ]]; then
        log "ERROR: $slug is incomplete in Dropbox"
        return 1
    fi

    rm -f "$file" "$work/part"
    on_dropbox[$slug]=$size
    log "uploaded $slug to Dropbox"
    uploaded=$((uploaded + 1))
}

function sync_dropbox
{
    local slug
    connect_dropbox && list_dropbox && make_room "$keep" || return 1

    # Most recent first, replacing one old backup at a time
    for slug in "${pi_slugs[@]:0:keep}"; do
        [[ ${on_dropbox[$slug]:-} == "${on_pi[$slug]}" ]] && continue
        [[ -n ${on_dropbox[$slug]:-} ]] || make_room $((keep - 1)) || return 1
        upload_to_dropbox "$slug" "${on_pi[$slug]}" || return 1
    done
}

exec 9> /tmp/dropbox_sync.lock
flock -n 9 || die "another sync is still running"

rm -rf /tmp/dropbox_sync.work.*
work=$(mktemp -d /tmp/dropbox_sync.work.XXXXXX) || die "no temporary folder"
trap 'rm -rf "$work"' EXIT

[[ -n ${SUPERVISOR_SOCKET:-} ]] || die "no access to the Supervisor, SUPERVISOR_SOCKET is not set"

declare -A on_pi=() on_dropbox=() wanted=()
pi_slugs=()
dropbox_slugs=()
uploaded=0
deleted=0
removed=0
failed=0

# Local backups, most recent first
supervisor GET /backups -o "$work/backups" || die "could not list the local backups"
while read -r slug size; do
    on_pi[$slug]=$size
    pi_slugs+=("$slug")
done < <(jq -r '.data.backups | sort_by(.date) | reverse[] | "\(.slug) \(.size_bytes)"' "$work/backups")
[[ ${#pi_slugs[@]} -gt 0 ]] || die "no local backup found, nothing changed"
for slug in "${pi_slugs[@]:0:keep}"; do
    wanted[$slug]=1
done

sync_dropbox || failed=1

# Delete old local backups, even if Dropbox failed, so the disk does not fill up
for slug in "${pi_slugs[@]:keep}"; do
    if supervisor DELETE "/backups/$slug" -o /dev/null; then
        removed=$((removed + 1))
    else
        log "ERROR: could not delete local backup $slug"
        failed=1
    fi
done

summary="$uploaded uploaded, $deleted deleted from Dropbox, $removed deleted from the Raspberry Pi"
[[ $failed == 0 ]] || die "sync incomplete: $summary"
log "done: $summary, ${#on_dropbox[@]} backups in Dropbox"
