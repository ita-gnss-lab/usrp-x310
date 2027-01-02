#!/usr/bin/env bash
# Process the queued recordings ($PENDING_FILE, appended by x310-record.sh) in one go. Started by x310-record.sh
# after the day's last recording, or by x310-process.timer at the end of the recording window (days with fewer
# recordings, or a start that failed).
#   1. processes every queued recording with GNSS-SDR (run_gnss_sdr.sh --report, with the profile's config, plus a
#      second Galileo E1 + E5a run for the L1/L5 profile), turns every receiver stage's outputs into figures/tables
#      in report/gnss_sdr/<name>/ (gnss_sdr_out2tex.py), plus each run's S4 / sigma_phi curves and scintillation
#      severity class (scintillation_lib.py)
#   2. adds all of them to report/main.tex and recompiles the PDF once (update_report.py with every archive). The
#      report's temporary part is a KEPT_RECORDING_DAYS rolling window: the archives of the days leaving it are
#      moved to $NAS_DIR/scint_corrupted (moderate or strong scintillation) or DELETED from the NAS (no
#      scintillation, or unknown class) -- report_lib.roll_temporary_window
#   3. commits the report (report/main.tex, main.pdf, report/gnss_sdr/) and pushes it to GitHub once (push_report)
#   The queue is emptied only after step 2 succeeds, so an interrupted run is redone whole on the next trigger.
#   A GNSS-SDR or figure failure is only logged: the recording still enters the report, without those results.

set -euo pipefail

source "$(dirname "$(readlink -f "$0")")/x310-common.sh"

REPORT_DIR="$REPO_DIR/report/gnss_sdr"
# pushed over SSH with ~/.ssh/id_ed25519 (registered on GitHub, no passphrase): origin is HTTPS, whose credential
# helper (Git Credential Manager, gpg store) needs a terminal to unlock the token, which a systemd service lacks
GIT_PUSH_URL="git@github.com:ita-gnss-lab/usrp-x310.git"
REPORT_PATHS=(report/main.tex report/main.pdf report/gnss_sdr)

# Process recording $1 (archive path) with gnss-sdr config $2, write its report figures/tables, and drop the bulky
# per-stage dumps afterwards (tracking/telemetry dumps are ~1 GB per run; the figures keep what they showed).
# Optional $3 (tag): a further run of the same recording, to gnss_sdr_output/<name>_<tag>/ and
# report/gnss_sdr/<name>/results_<tag>.tex, with gnss-sdr's own PVT as configured (no --l1-pvt).
process_recording() {
    local archive=$1 conf=$2 tag=${3:-} name run log
    local -a run_args=(--l1-pvt) tex_args=()
    name=$(basename "$archive" .sigmf)
    run=$name
    if [[ -n "$tag" ]]; then
        run=${name}_$tag
        run_args=(--out-suffix "_$tag")
        tex_args=(--tag "$tag")
    fi
    log="$STATE_DIR/gnss-sdr-$run.log"
    echo "processing $name with GNSS-SDR ($conf) ..."
    "$REPO_DIR/run_gnss_sdr.sh" --conf "$REPO_DIR/$conf" --report "${run_args[@]}" "$archive" > "$log" 2>&1 \
        || { echo "warning: GNSS-SDR processing of $name ($conf) failed; see $log"; return 0; }
    "$UV_BIN" run gnss_sdr_out2tex.py "$REPO_DIR/gnss_sdr_output/$run" --recording "$archive" \
        --out "$REPORT_DIR/$name" --tex-root "$REPO_DIR/report" "${tex_args[@]}" \
        || { echo "warning: report figures of $run failed"; return 0; }
    # before the tracking dumps it needs are deleted below
    "$UV_BIN" run scintillation_lib.py "$REPO_DIR/gnss_sdr_output/$run" --recording "$archive" \
        --out "$REPORT_DIR/$name" --tex-root "$REPO_DIR/report" "${tex_args[@]}" \
        || echo "warning: scintillation indices of $run failed"
    find "$REPO_DIR/gnss_sdr_output/$run" -maxdepth 1 \( -name 'trk_*' -o -name 'tlm_*' -o -name 'acq_*.mat' \
        -o -name '*.dat' \) -delete
    echo "GNSS-SDR results of $run in $REPORT_DIR/$name"
}

# Commit the report files the processing changed (only REPORT_PATHS: whatever else is modified or staged in the
# working tree, e.g. code being edited, stays out of the commit) and push the checked-out branch to GitHub.
push_report() {
    local message=$1
    git -C "$REPO_DIR" add -A -- "${REPORT_PATHS[@]}" || { echo "warning: git add of the report failed"; return 0; }
    if git -C "$REPO_DIR" diff --cached --quiet -- "${REPORT_PATHS[@]}"; then
        echo "report unchanged; nothing to commit"
        return 0
    fi
    git -C "$REPO_DIR" commit --quiet -m "$message" -- "${REPORT_PATHS[@]}" \
        || { echo "warning: committing the report failed"; return 0; }
    GIT_TERMINAL_PROMPT=0 GIT_SSH_COMMAND="ssh -o BatchMode=yes" \
        git -C "$REPO_DIR" push --quiet "$GIT_PUSH_URL" HEAD \
        || { echo "warning: pushing the report failed (committed locally; push by hand)"; return 0; }
    echo "report committed and pushed ($(git -C "$REPO_DIR" rev-parse --abbrev-ref HEAD))"
}

# Whether recording $1's run (optional tag $2) already has its report results, from an earlier run that was stopped
# before the report step (e.g. by the timeout): its figures/tables and scintillation indices, the last files written
is_processed() {
    local suffix=${2:+_$2}
    [[ -f "$REPORT_DIR/$1/results$suffix.tex" && -f "$REPORT_DIR/$1/scintillation$suffix.json" ]]
}

mkdir -p "$STATE_DIR"
# its own lock: never two processing runs at once (the recorder's .lock is independent)
exec 8>"$STATE_DIR/.process.lock"
flock -n 8 || { echo "another processing run is already in progress; skipping"; exit 0; }

# Temporary copies that run_gnss_sdr.sh unpacks from the NAS into staging/ (gnss_sdr_<name>.XXXXXX, ~10-25 GB each).
# run_gnss_sdr.sh deletes its own copy when it ends, but not when it is killed outright (SIGKILL), and staging/ is
# also where the next night's recordings are written. The recorder's own files (x310_*) are never touched here
remove_staging_copies() {
    local copies=("$STAGING_DIR"/gnss_sdr_*)
    [[ -e "${copies[0]}" ]] || return 0
    rm -rf "${copies[@]}" && echo "removed ${#copies[@]} temporary GNSS-SDR copy(ies) from $STAGING_DIR"
}
current_stage="start"
# systemd's timeout (TimeoutStartSec) and `systemctl stop` send SIGTERM: log where the run stopped, then clean staging/
trap 'echo "stopped by signal during: $current_stage"; remove_staging_copies; exit 143' TERM INT
remove_staging_copies  # leftovers of a run killed before its trap could run

[[ -s "$PENDING_FILE" ]] || { echo "no recording queued; nothing to process"; exit 0; }
mapfile -t queued < "$PENDING_FILE"
cd "$REPO_DIR"
move_to_nas  # archives left in staging (NAS down while recording) are processed from the NAS when possible

# 1. GNSS-SDR, figures and scintillation indices of every queued recording
archives=() names=()
for line in "${queued[@]}"; do
    read -r name conf extra_conf extra_tag <<< "$line"
    [[ -n "${name:-}" ]] || continue
    archive="$NAS_DIR/$name.sigmf"
    [[ -f "$archive" ]] || archive="$STAGING_DIR/$name.sigmf"
    if [[ ! -f "$archive" ]]; then
        echo "warning: archive of $name not found; dropped from the queue"
        continue
    fi
    current_stage="GNSS-SDR of $name ($conf)"
    if is_processed "$name"; then
        echo "$name ($conf) already processed by an earlier run; skipped"
    else
        process_recording "$archive" "$conf"
    fi
    if [[ -n "${extra_conf:-}" && "$extra_conf" != "-" ]]; then
        current_stage="GNSS-SDR of $name ($extra_conf)"
        if is_processed "$name" "$extra_tag"; then
            echo "$name ($extra_conf) already processed by an earlier run; skipped"
        else
            process_recording "$archive" "$extra_conf" "$extra_tag"
        fi
    fi
    archives+=("$archive")
    names+=("$name")
done

# 2. add them all to the report and compile it once
if (( ${#archives[@]} )); then
    current_stage="report update of ${names[*]}"
    "$UV_BIN" run update_report.py "${archives[@]}" --recordings-dir "$NAS_DIR" \
        --tex-path "$REPO_DIR/report/main.tex" \
        || { echo "error: adding ${names[*]} to the report failed; the queue is kept for the next run"; exit 1; }
fi

# empty the queue of what was read above (lines appended meanwhile stay)
remaining=$(tail -n +$(( ${#queued[@]} + 1 )) "$PENDING_FILE")
printf '%s' "${remaining:+$remaining$'\n'}" > "$PENDING_FILE"

# 3. one commit and push for all of them
if (( ${#names[@]} )); then
    current_stage="commit and push of the report"
    push_report "report: add recordings ${names[*]}"
fi
