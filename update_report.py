"""Add recordings to the LaTeX report and recompile it once, after the day's recordings and their GNSS-SDR processing.

Called by systemd/x310-process.sh with every archive it processed. For the given <name>.sigmf archives it:
  1. appends the recording to report/main.tex's "Temporary GNSS data" part: a \\section{Records on dd/mm/yyyy
     (N with scintillation)} (N in bold, refreshed at every run)
     when it is the day's first recording, then a \\subsection{RC<n> (<bands>[, scintillation: <SVIDs>])} (RC0 to RC5) with its metadata table, a
     \\subsubsection{Scintillation Indices} and, when gnss_sdr_out2tex.py has written them, one
     \\subsubsection{RC<n>-sol<k>} per PVT solution with its GNSS-SDR results (report/gnss_sdr/<name>/results*.tex);
  2. empties that part in blocks of KEPT_RECORDING_DAYS (5) recording days (a hopping window, so the PDF stays
     small enough for WhatsApp): once it holds more than 5 days, the oldest leave it and only the newest
     (n - 1) % 5 + 1 of its n days stay, so it is emptied every 5 days. Each recording of a leaving day leaves it by its scintillation class
     (report_lib.roll_temporary_window): moderate or strong, its archive moves to <--recordings-dir>/scint_corrupted
     and its metadata + scintillation indices to the "Permanent scintillating data" part; no scintillation or
     unknown (no scintillation result), its archive is DELETED from --recordings-dir, with its report results.
     Nothing is rolled while --recordings-dir is missing (NAS not mounted);
  3. refreshes, after that roll, the temporary recording calendar (opening that part) with the recording days left
     in the window, and the permanent recording calendar (opening the "Permanent scintillating data" part)
     with the recordings moved to that part, both read from the report itself (report_lib.report_recordings);
  4. compiles the report (pdflatex, biber, pdflatex) into report/main.pdf.
Each archive is appended in start-time order. A recording already in the report is not added twice (step 1 is skipped, steps 2-4 still run). The periodic
WhatsApp message (send_whatsapp_msg.py) then only sends the compiled PDF.

--missing adds, oldest first, every recording of --recordings-dir within the last KEPT_RECORDING_DAYS recording days that is not in
the report yet: a backfill for
recordings made before this script ran after each recording (until 22/10/2026 the report was only extended every
15 days), or while it failed.

--rebuild rewrites the block of every recording already in the report (step 1) from its current metadata and
GNSS-SDR result files, e.g. after a change of the block's layout; it adds or removes no recording.

Examples:
  uv run update_report.py recordings/x310_20261021T193000Z.sigmf recordings/x310_20261021T194500Z.sigmf
  uv run update_report.py --missing
  uv run update_report.py --rebuild
"""

import argparse
from pathlib import Path

from report_lib import (KEPT_RECORDING_DAYS, PERMANENT_CALENDAR_CAPTION, PERMANENT_CALENDAR_LABEL,
                        TEMPORARY_CALENDAR_CAPTION, TEMPORARY_CALENDAR_LABEL, append_to_report, compile_report_pdf,
                        load_sessions, rebuild_recordings, refresh_day_headings, report_recordings, roll_temporary_window, tex_escape,
                        update_calendar_table)


def parse_args():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("archives", type=Path, nargs="*", help="the recordings' .sigmf archives")
    p.add_argument("--missing", action="store_true",
                   help="instead of archives, add every recording of --recordings-dir not in the report yet")
    p.add_argument("--rebuild", action="store_true",
                   help="instead of archives, rewrite the block of every recording already in the report")
    p.add_argument("--recordings-dir", type=Path, default=Path("recordings"),
                   help="directory holding every recording (for the day's First/Second numbering and the calendar)")
    p.add_argument("--tex-path", type=Path, default=Path("report/main.tex"), help="the LaTeX report")
    return p.parse_args()


def in_report(tex_path, name):
    return f"Metadata for recording \\texttt{{{tex_escape(name)}}}" in tex_path.read_text()


def main():
    args = parse_args()
    if bool(args.archives) + args.missing + args.rebuild != 1:
        raise SystemExit("error: give archives, --missing or --rebuild")
    sessions = load_sessions(args.recordings_dir)
    if args.rebuild:
        rebuild_recordings(args.tex_path, sessions)
        new = []
    elif args.missing:
        # load_sessions sorts them by date; older days would only be rolled out again by roll_temporary_window
        recent_days = sorted({s["datetime"].date() for s in sessions})[-KEPT_RECORDING_DAYS:]
        new = [s for s in sessions if s["datetime"].date() in recent_days and not in_report(args.tex_path, s["name"])]
    else:
        names = [archive.name.removesuffix(".sigmf") for archive in args.archives]
        for archive in args.archives:
            if not any(s["name"] == archive.name.removesuffix(".sigmf") for s in sessions):
                # e.g. left in staging because the NAS was not mounted: still part of the report
                sessions = sorted(sessions + load_sessions(archive.parent), key=lambda s: s["datetime"])
                sessions = list({s["name"]: s for s in sessions}.values())
        new = []
        for archive, name in zip(args.archives, names):
            if not any(s["name"] == name for s in sessions):
                print(f"warning: {archive} is not a readable recording; skipped")
            elif in_report(args.tex_path, name):
                print(f"{name} is already in {args.tex_path}")
            else:
                new.append(next(s for s in sessions if s["name"] == name))
        new.sort(key=lambda s: s["datetime"])
    for session in new:  # one at a time: each may start a new day section
        append_to_report([session], args.tex_path, sessions)
    roll_temporary_window(args.tex_path, args.recordings_dir)
    refresh_day_headings(args.tex_path)  # "(N with scintillation)" of each day, in both parts
    # after the roll: the temporary calendar shows the days left in the window, the permanent one the
    # recordings moved to the permanent part (each read from the report itself)
    temporary, permanent = report_recordings(args.tex_path)
    update_calendar_table(args.tex_path, temporary, TEMPORARY_CALENDAR_CAPTION, TEMPORARY_CALENDAR_LABEL)
    update_calendar_table(args.tex_path, permanent, PERMANENT_CALENDAR_CAPTION, PERMANENT_CALENDAR_LABEL)
    print(f"compiled {compile_report_pdf(args.tex_path)}")


if __name__ == "__main__":
    main()
