#!/usr/bin/env bash
# Wrapper invoked by x310-record.timer every 15 min between 21:00 and 23:00.
#
# Per report/main.tex's recording guidelines:
#   1. only inside the [$WINDOW_START, $WINDOW_END) local-time window
#   2. senses whether the USRP is reachable via `uhd_find_devices`; if not,
#      exits silently and is sensed again at the next 15-min tick
#   3. once found, records (each recording is x310usrp_record.py's default: 5 min), with the profile of the day's
#      recording number (PROFILES below), alternating GPS L1 C/A (4 MS/s) + L5 (20 MS/s), 8-bit (RC0, RC2, RC4) and
#      GPS L1 C/A + L2C, both 4 MS/s, 16-bit (RC1, RC3, RC5)
#   4. at most $MAX_PER_DAY recordings per calendar day (one per profile)
#   5. each recording starts at least $MIN_GAP_SEC after the day's previous one
#   6. records to a local staging directory, then bundles the finished recording
#      straight into a .sigmf archive on the NAS (--out-dir), so the local disk
#      only ever holds one copy -- recording straight to the NAS (SMB) would stall
#      the receive loop for ~100 ms at a time, longer than the L5 receive buffer
#      lasts, so samples would drop; bundling happens after recording, when that
#      no longer matters. If the NAS is not mounted, the archive is built in
#      staging and moved by move_to_nas on a later run.
#   7. queues the recording in $PENDING_FILE for x310-process.sh (GNSS-SDR, report, push), and starts
#      x310-process.service after the day's last recording. GNSS-SDR takes ~20 min per recording, longer than the
#      15-min gap, so it never runs between recordings (no CPU or disk contention while recording). Days with fewer
#      recordings are processed by x310-process.timer at the end of the window.
#
# All of 1-5 are re-checked here regardless of the timer schedule, so a manual
# `systemctl start`, a Persistent=true catch-up run, or a future timer edit
# can never record outside the window, more than $MAX_PER_DAY times a day, or
# closer than $MIN_GAP_SEC apart.

set -euo pipefail

source "$(dirname "$(readlink -f "$0")")/x310-common.sh"

USRP_ARGS="addr=192.168.10.2"
WINDOW_START="21:00"
WINDOW_END="23:00"
RECORD_TIMEOUT="15m"  # hard limit for x310usrp_record.py (recording + packing), see the call below
# 14 min, not 15: the 21:15:00 tick follows a recording started at 21:00:04. A recording plus its bundling ends
# ~7.5 min after its start, well before the next tick
MIN_GAP_SEC=$((14 * 60))
# the larger profile (L1/L5 8-bit) is ~14.4 GB for 5 min: bundled on the NAS, staging only holds that one copy;
# bundled locally (NAS not mounted), it briefly holds it twice
MIN_FREE_GB_NAS=20
MIN_FREE_GB_LOCAL=35
# Recording profile per recording of the day (index = recordings already made today): x310usrp_record.py options,
# then the gnss-sdr config that processes it. Two profiles, alternating:
#   L1/L5: GPS L1 C/A + L5, 8-bit (ci8): the default --freq/--iq-rate (L1 4 MS/s, L5 20 MS/s), --int8-div 1 3 puts
#          the noise std at ~30 of 127 at 25 dB gain (RECOMMENDED_INT8_DIVS in x310usrp_record.py)
#   L1/L2: GPS L1 C/A + L2C (1227.60 MHz), both 4 MS/s, 16-bit (ci16_le, no --int8-div): small enough at 4 MS/s
#          (9.6 GB), and no divisor to tune
L1L5_ARGS="--freq 1575.42e6 1176.45e6 --gain 25 25 --int8-div 1 3"
L1L2_ARGS="--freq 1575.42e6 1227.6e6 --gain 25 25"
L1L5_CONF="l1ca8bits4msps_l5_8bits20msps.conf"
L1L2_CONF="l1ca16bits4msps_l2c16bits4msps.conf"
L1L5_NAME="GPS L1 C/A + L5, 8-bit"
L1L2_NAME="GPS L1 C/A + L2C, 16-bit"
PROFILES=("$L1L5_ARGS" "$L1L2_ARGS" "$L1L5_ARGS" "$L1L2_ARGS" "$L1L5_ARGS" "$L1L2_ARGS")
PROFILE_CONFS=("$L1L5_CONF" "$L1L2_CONF" "$L1L5_CONF" "$L1L2_CONF" "$L1L5_CONF" "$L1L2_CONF")
PROFILE_NAMES=("$L1L5_NAME" "$L1L2_NAME" "$L1L5_NAME" "$L1L2_NAME" "$L1L5_NAME" "$L1L2_NAME")
# a second gnss-sdr run of the same recording ("-" = none): the L1/L5 bands also hold Galileo E1/E5a, whose
# dual-frequency (Iono-Free-LC) position gnss-sdr computes itself; the L1/L2 config tracks Galileo E1 beside GPS in
# its single run
PROFILE_EXTRA_CONFS=("e1_8bits4msps_e5a_8bits20msps.conf" "-" "e1_8bits4msps_e5a_8bits20msps.conf" "-"
                     "e1_8bits4msps_e5a_8bits20msps.conf" "-")
PROFILE_EXTRA_TAGS=("galileo" "-" "galileo" "-" "galileo" "-")
MAX_PER_DAY=${#PROFILES[@]}  # one recording per profile; keep RECORDINGS_PER_DAY in report_lib.py equal to it

mkdir -p "$STATE_DIR"

# Refuse to overlap with another run of this script (manual trigger racing the timer, etc).
exec 9>"$STATE_DIR/.lock"
# flock locks a file so only one process can hold it at a time — a mutex, using the filesystem instead of memory. The script opens .lock and calls flock -n 9 on it; if another instance already holds it, that call fails immediately instead of waiting, and the script exits instead of running a second recording in parallel. The lock is automatically released when the process that holds it exits, crash or not — no manual unlock needed.
flock -n 9 || { echo "another run is already in progress; skipping"; exit 0; }

now_hm=$(date +%H:%M)
if [[ "$now_hm" < "$WINDOW_START" || "$now_hm" > "$WINDOW_END" ]]; then
    echo "now=$now_hm is outside the allowed [$WINDOW_START, $WINDOW_END) window; skipping"
    exit 0
fi

# One line per completed recording today, each the epoch second it started.
day_log="$STATE_DIR/day-$(date +%F).log" # NOTE: %F is shorthand for %Y-%m-%d — date +%F prints today's date as 2026-10-08.
touch "$day_log"
mapfile -t today_runs < "$day_log" # NOTE: mapfile -t reads the file line by line into a bash array — here, today_runs gets one element per line of day_log, each being an epoch-second timestamp from a past recording today. -t strips the trailing newline from each line so the array holds clean values instead of "1696789200\n".

# If $MAX_PER_DAY recordings have already been done today, skip this run.
count=${#today_runs[@]} # number of recordings already done today
if (( count >= MAX_PER_DAY )); then
    echo "already recorded $count time(s) today, limit is $MAX_PER_DAY; skipping"
    exit 0
fi

now_epoch=$(date +%s) # date +%s prints the number of seconds since 1970-01-01 UTC, i.e. "now" as a single integer instead of a formatted date string.
if (( count >= 1 )); then
    gap_sec=$((now_epoch - today_runs[count - 1])) # seconds since today's previous recording started
    if (( gap_sec < MIN_GAP_SEC )); then
        echo "only ${gap_sec}s since today's previous recording, need, at minimum, ${MIN_GAP_SEC}s; skipping"
        exit 0
    fi
fi

# sense and skip if the USRP is not reachable
if ! uhd_find_devices --args="$USRP_ARGS" >/dev/null 2>&1; then
    echo "USRP not detected at $USRP_ARGS; will sense again in ~15 min"
    exit 0
fi

# where to bundle the archive: straight onto the NAS if it is mounted, otherwise locally
if mountpoint -q "$NAS_MOUNT"; then
    archive_args=(--out-dir "$NAS_DIR")
    MIN_FREE_GB=$MIN_FREE_GB_NAS
else
    echo "warning: NAS not mounted at $NAS_MOUNT; the archive will be built in $STAGING_DIR"
    archive_args=()
    MIN_FREE_GB=$MIN_FREE_GB_LOCAL
fi

# skip (instead of failing mid-recording) if the local disk can't hold a recording
mkdir -p "$STAGING_DIR"
free_gb=$(( $(df --output=avail -k "$STAGING_DIR" | tail -1) / 1024 / 1024 ))
if (( free_gb < MIN_FREE_GB )); then
    echo "only ${free_gb} GB free in $STAGING_DIR, need ${MIN_FREE_GB} GB; skipping"
    move_to_nas  # maybe frees space for the next tick
    exit 0
fi

# Record during 5 min, with today's profile
cd "$REPO_DIR"
name="x310_$(date -u +%Y%m%dT%H%M%SZ)" # builds a UTC timestamp string and prefixes it with x310_, e.g. x310_20261008T161530Z (year, month, day, literal T, hour, minute, second, literal Z (for Zulu/UTC), via -u to force UTC regardless of the system's local timezone).
read -ra profile_args <<< "${PROFILES[count]}"
echo "USRP detected; recording ($((count + 1))/$MAX_PER_DAY today, ${PROFILE_NAMES[count]}) as '$name' ..."
# x310usrp_record.py aborts by itself when the USRP stops streaming (its no-samples watchdog); timeout is the last
# resort if it still hangs (a 5-min recording plus packing takes far less than RECORD_TIMEOUT). Either way the script
# stops here (set -e), the recording is not counted, and the next 15-min tick tries again
timeout --kill-after=30s "$RECORD_TIMEOUT" \
    "$UV_BIN" run x310usrp_record.py --name "$name" --args "$USRP_ARGS" --staging-dir "$STAGING_DIR" \
    "${profile_args[@]}" "${archive_args[@]}"

# append the timestamp of this recording to the per-day log
echo "$now_epoch" >> "$day_log"
# Clean up old per-day logs, so the state directory doesn't grow unbounded.
find "$STATE_DIR" -maxdepth 1 -name 'day-*.log' -mtime +30 -delete

# archives built locally on earlier runs (NAS down at the time) are moved over now
move_to_nas

# 7. queue it for x310-process.sh, which runs after the day's last recording
echo "$name ${PROFILE_CONFS[count]} ${PROFILE_EXTRA_CONFS[count]} ${PROFILE_EXTRA_TAGS[count]}" >> "$PENDING_FILE"
echo "queued $name for processing"
if (( count + 1 == MAX_PER_DAY )); then
    systemctl --user start --no-block x310-process.service \
        && echo "day's last recording: x310-process.service started" \
        || echo "warning: could not start x310-process.service; x310-process.timer will process the queue"
fi
