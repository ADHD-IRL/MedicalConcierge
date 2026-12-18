#!/bin/sh
# Copies every beta tester's encrypted backups off this server.
#
# Each tester's copy of Conductor takes its own encrypted backup once a day
# (BACKUP_KEY, newest 30 kept) inside its volume. A backup on the same server
# is lost with the server, so this copies them to storage somewhere else.
# They are already encrypted, so the storage never sees health data, but keep
# it in a different account or region from the server all the same.
#
# Uses rclone in a container, so nothing is installed on the server.
#
# One-time setup: make an rclone remote (S3, Backblaze B2, ...) named
# "offsite". This writes its settings to /root/.config/rclone:
#
#     docker run --rm -it -v /root/.config/rclone:/config/rclone rclone/rclone config
#
# Then run it nightly from root's crontab (crontab -e):
#
#     15 3 * * * /opt/conductor/deploy/beta/offsite-backup.sh >> /var/log/conductor-offsite.log 2>&1
#
# Settings, all optional:
#   RCLONE_REMOTE      where to copy to (default offsite:conductor-beta);
#                      each tester gets a folder under it, named by their id
#   RCLONE_CONFIG_DIR  the rclone settings folder (default /root/.config/rclone)
#   RCLONE_IMAGE       the rclone image (default rclone/rclone:latest)
#
# Exits non-zero if any tester's copy failed, so cron mail or a monitor can
# tell. Never deletes anything at the far end: when a tester leaves, delete
# their folder there yourself (deploy/beta/README.md, Removing a tester).

set -u

here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../.." && pwd)
remote=${RCLONE_REMOTE:-offsite:conductor-beta}
config=${RCLONE_CONFIG_DIR:-/root/.config/rclone}
image=${RCLONE_IMAGE:-rclone/rclone:latest}

stamp() { date -u +%Y-%m-%dT%H:%M:%SZ; }

status=0
found=0
for dir in "$root"/testers/*/; do
	[ -f "${dir}env" ] || continue
	id=$(basename "$dir")
	found=$((found + 1))
	# Compose names a project's volume <project>_<volume>: t-<id>_data.
	volume="t-${id}_data"
	if ! docker volume inspect "$volume" >/dev/null 2>&1; then
		echo "$(stamp) $id: no volume $volume (copy never started?), skipped"
		continue
	fi
	if docker run --rm \
		-v "$volume:/data:ro" \
		-v "$config:/config/rclone" \
		"$image" copy /data/backups "$remote/$id" --log-level NOTICE; then
		echo "$(stamp) $id: copied"
	else
		echo "$(stamp) $id: FAILED"
		status=1
	fi
done

echo "$(stamp) done: $found tester(s), status $status"
exit "$status"
