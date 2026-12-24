# Settings and helpers shared by x310-record.sh and x310-process.sh (sourced, not run).

REPO_DIR="/home/tapyu/git/usrp-x310"
UV_BIN="/home/tapyu/.local/bin/uv"
STATE_DIR="${STATE_DIRECTORY:-/var/lib/x310-recorder}"
# recordings made but not processed yet, one per line: "<name> <conf> <extra conf or -> <extra tag or ->", appended by
# x310-record.sh and consumed by x310-process.sh
PENDING_FILE="$STATE_DIR/pending.txt"
# Record to the local disk first (fast, steady writes), then bundle the archive straight onto the NAS.
STAGING_DIR="$REPO_DIR/staging"
NAS_MOUNT="/mnt/nas"
NAS_DIR="$NAS_MOUNT/tapyu/recordings_usrp_x310_sjc"  # what $REPO_DIR/recordings links to

# Move every finished archive from staging to the NAS. rsync writes each file under a hidden
# temporary name and renames it only once complete (so the NAS never shows a truncated .sigmf),
# checksums the transfer, and deletes the local copy only after it succeeded. -rt rather than -a:
# the SMB share sets its own owner/permissions, so only files + timestamps are copied.
# Never fatal: whatever is left in staging is retried on the next run.
move_to_nas() {
    if ! mountpoint -q "$NAS_MOUNT"; then
        echo "warning: NAS not mounted at $NAS_MOUNT; keeping archives in $STAGING_DIR for now"
        return 0
    fi
    local files=("$STAGING_DIR"/*.sigmf)
    [[ -e "${files[0]}" ]] || return 0
    if rsync -rt --remove-source-files "${files[@]}" "$NAS_DIR/"; then
        echo "moved ${#files[@]} archive(s) to $NAS_DIR"
    else
        echo "warning: rsync to $NAS_DIR failed; whatever it didn't move stays in $STAGING_DIR"
    fi
}
