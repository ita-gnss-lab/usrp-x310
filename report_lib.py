"""LaTeX side of the report (report/main.tex): read the recordings' metadata, append each recording to the
"Temporary GNSS data" part (up to KEPT_RECORDING_DAYS recording days, emptied in blocks when full: the leaving
recordings move to the permanent storage and part when they show moderate or strong scintillation, and are deleted otherwise, see roll_temporary_window), refresh the
temporary and permanent recording calendars, and compile the PDF.

Each recording of a day is a \\subsection "RC<n> (<bands>[, scintillation: <SVIDs>])" (n = 0 for the day's first recording, up to RECORDINGS_PER_DAY - 1) holding its
metadata table, a \\subsubsection "Scintillation Indices" (the S4 / sigma_phi figures and severity class that
scintillation_lib.py wrote, see scintillation_tex) and one \\subsubsection "RC<n>-sol<k>" per PVT solution derived from
it (see session_subsection_tex), each \\input-ing the GNSS-SDR results that gnss_sdr_out2tex.py wrote for that
solution, whose receiver stages are numbered \\paragraphs (X.Y.Z.W).

Used by update_report.py (after the day's recordings, from systemd/x310-process.sh), by gnss_sdr_out2tex.py
(tex_escape) and by send_whatsapp_msg.py (load_sessions, compile_report_pdf for the periodic WhatsApp message).
"""

import glob
import json
import re
import shutil
import subprocess
import tarfile
import tempfile
from collections import defaultdict
from datetime import datetime
from pathlib import Path

# the "Temporary GNSS data" part keeps only this many most recent recording days (days with at least one recording), so
# the PDF stays under WhatsApp's ~18 MB document limit (~0.4 MB per recording); older days stay in git
KEPT_RECORDING_DAYS = 5
# recordings made per day: MAX_PER_DAY in systemd/x310-record.sh (one per profile), keep both equal. Sets the calendar's
# colour gradient (the darkest shade is a full day)
RECORDINGS_PER_DAY = 6
# the "Temporary GNSS data" part (day sections, appended and pruned here) ends where the permanent-data part starts
PERMANENT_PART_MARKER = r"\part{Permanent scintillating data}"
TEMPORARY_CALENDAR_CAPTION = "Temporary recording calendar."
TEMPORARY_CALENDAR_LABEL = "tab:temporary-calendar"
PERMANENT_CALENDAR_CAPTION = "Permanent recording calendar."
PERMANENT_CALENDAR_LABEL = "tab:permanent-calendar"
BAND_NAMES = {1575.42: "L1/E1", 1227.60: "L2", 1176.45: "L5/E5a"}  # carrier [MHz] -> GPS/Galileo band name
# scintillation_lib.SEVERITY_CLASSES' names, weakest first; a recording of one of PERMANENT_CLASSES is moved to the
# permanent storage when it leaves the temporary window, any other (UNKNOWN_CLASS included) is deleted
SEVERITY_CLASSES = ("no scintillation", "moderate", "strong")
PERMANENT_CLASSES = ("moderate", "strong")
UNKNOWN_CLASS = "unknown"
PERMANENT_SUBDIR = "scint_corrupted"  # the permanent storage, inside the recordings directory
NO_PERMANENT_RECORDING = "No recording has been classified and stored permanently yet."


def freq_cell(freq_hz):
    """'1575.420 MHz (L1/E1)': the centre frequency, plus the GPS/Galileo band name when it is one."""
    mhz = freq_hz / 1e6
    band = BAND_NAMES.get(round(mhz, 2))
    return f"{mhz:.3f} MHz" + (f" ({band})" if band else "")


def _channel_num(meta_name):
    """'<name>_ch<k>' -> k, from a SigMF Recording's base name (no extension)."""
    m = re.search(r"_ch(\d+)$", meta_name)
    return int(m.group(1)) if m else 0


def load_sessions(out_dir):
    """Read every <name>.sigmf archive in out_dir (one SigMF Archive per recording session,
    bundling a Collection + each channel's Recording) directly from the tar -- no extraction
    needed, including for the (potentially huge) .sigmf-data members, whose size comes
    straight from the tar header -- into one entry per session, channels sorted."""
    sessions = []
    for archive_path in sorted(out_dir.glob("*.sigmf")):
        try:
            with tarfile.open(archive_path) as tar:
                tar.getmembers()
        except (tarfile.TarError, OSError) as e:  # e.g. truncated by a full disk while it was being bundled
            print(f"warning: skipping unreadable archive {archive_path}: {e}")
            continue
        with tarfile.open(archive_path) as tar:
            data_sizes = {m.name: m.size for m in tar.getmembers() if m.name.endswith(".sigmf-data")}
            channels = []
            for member in tar.getmembers():
                if not member.name.endswith(".sigmf-meta"):
                    continue
                meta = json.loads(tar.extractfile(member).read())
                base = Path(member.name).name.removesuffix(".sigmf-meta")
                size = data_sizes.get(f"{Path(member.name).parent}/{base}.sigmf-data", 0)
                channels.append((_channel_num(base), meta, size))
        channels.sort()
        dt = datetime.fromisoformat(channels[0][1]["captures"][0]["core:datetime"].replace("Z", "+00:00"))
        sessions.append({
            "name": archive_path.stem,
            "datetime": dt,
            "channels": channels,
            "dropped": sum(meta["global"]["x310:lost_samples"] for _, meta, _ in channels),
            "bytes": sum(size for _, _, size in channels),
        })
    return sorted(sessions, key=lambda s: s["datetime"])


_TEX_SPECIAL = str.maketrans({
    "\\": r"\textbackslash{}", "&": r"\&", "%": r"\%", "$": r"\$", "#": r"\#",
    "_": r"\_", "{": r"\{", "}": r"\}", "~": r"\textasciitilde{}", "^": r"\textasciicircum{}",
})


def tex_escape(text):
    """Escape LaTeX special characters in a value pulled from recording metadata."""
    return str(text).translate(_TEX_SPECIAL)


def result_files(results_dir):
    """The GNSS-SDR result files gnss_sdr_out2tex.py wrote for one recording, one per PVT solution, in solution order:
    the first run's results.tex (stages + GNSS-SDR's own PVT) and results_spp.tex (gnss_spp_lib.py's PVT of that
    run), then the same pair of each further run, results_<tag>.tex and results_<tag>_spp.tex, e.g. Galileo."""
    def order(f):
        run = f.stem.removeprefix("results").removesuffix("_spp").lstrip("_")
        return run != "", run, f.stem.endswith("_spp")
    return sorted(results_dir.glob("results*.tex"), key=order)


# GNSS-SDR signal code -> (name, recording channel: 0 for the L1/E1 band, 1 for the second band)
SIGNAL_NAMES = {"1C": ("GPS L1 C/A", 0), "1B": ("Galileo E1 (B/C)", 0), "2S": ("GPS L2C (M)", 1),
                "L5": ("GPS L5", 1), "5X": ("Galileo E5a", 1)}
IONO_MODELS = {"Iono-Free-LC": "the dual-frequency ionosphere-free combination",
               "Broadcast": "the broadcast ionosphere model (single frequency)"}
TROPO_MODELS = {"Saastamoinen": "the Saastamoinen troposphere model"}
REPO_DIR = Path(__file__).resolve().parent


def _conf_settings(conf_path):
    """{key: value} of a GNSS-SDR configuration file (comments skipped), {} when it is missing."""
    if not conf_path.is_file():
        return {}
    settings = {}
    for line in conf_path.read_text().splitlines():
        line = line.split(";", 1)[0].strip()
        if "=" in line:
            key, value = line.split("=", 1)
            settings[key.strip()] = value.strip()
    return settings


def _signals_sentence(signal_codes, session):
    """'Signals: GPS L1 C/A from channel 0 (1575.42 MHz), and GPS L5 from channel 1 (1176.45 MHz).'"""
    by_channel = {}
    for code in signal_codes:
        name, channel = SIGNAL_NAMES.get(code, (code, 0))
        by_channel.setdefault(channel, []).append(name)
    parts = []
    for channel in sorted(by_channel):
        mhz = (session["channels"][channel][1]["captures"][0]["core:frequency"] / 1e6
               if channel < len(session["channels"]) else None)
        where = f"channel {channel}" + (f" ({mhz:.2f} MHz)" if mhz else "")
        parts.append(f"{' and '.join(by_channel[channel])} from {where}")
    return "\\textbf{Signals:} " + ", and ".join(parts) + "."


def solution_description(result_file, session, label, k):
    """The sentences opening a '\\subsubsection{RC<n>-sol<k>}': the signals and recording channels the solution uses,
    and its approach (GNSS-SDR's RTKLIB PVT from the run's configuration, or gnss_spp_lib.py's ionosphere-free
    solution from the same run's observables)."""
    run_tag = result_file.stem.removeprefix("results").removesuffix("_spp").lstrip("_")
    conf_name_file = result_file.parent / (f"gnss_sdr_conf_{run_tag}.txt" if run_tag else "gnss_sdr_conf.txt")
    conf = _conf_settings(REPO_DIR / conf_name_file.read_text().strip()) if conf_name_file.is_file() else {}
    signal_codes = [key.removeprefix("Channels_").removesuffix(".count") for key, value in conf.items()
                    if key.startswith("Channels_") and key.endswith(".count") and value.isdigit() and int(value) > 0]
    if result_file.stem.endswith("_spp"):
        second = [code for code in signal_codes if code in ("L5", "2S")]
        return [_signals_sentence(["1C"] + second[:1], session),
                f"\\textbf{{Approach:}} \\texttt{{gnss\\_spp\\_lib.py}} computes this solution from the observables and the "
                f"decoded GPS ephemeris of the same GNSS-SDR run as {label}-sol{k - 1}. The receiver stages (signal "
                f"source to observables) are shown there. It is a GPS-only single point positioning with the "
                f"dual-frequency ionosphere-free combination, pseudoranges carrier-smoothed over 100~s, "
                f"the Saastamoinen troposphere model and weighted least squares above 10$^\\circ$ elevation."]
    lines = [_signals_sentence(signal_codes, session)] if signal_codes else []
    iono = IONO_MODELS.get(conf.get("PVT.iono_model"), "no ionosphere correction")
    tropo = TROPO_MODELS.get(conf.get("PVT.trop_model"))
    approach = (f"\\textbf{{Approach:}} GNSS-SDR's RTKLIB PVT, single point positioning with {iono}"
                + (f" and {tropo}" if tropo else "") + ".")
    if conf.get("PVT.iono_model") == "Broadcast" and "2S" in signal_codes:
        approach += (" The GPS L2C pseudoranges are tracked but not used, since GNSS-SDR v0.0.20 drops them when "
                     "GPS L1 is tracked too.")
    if run_tag:
        approach += f" This is a further GNSS-SDR run of the same recording. Its signal source is shown in {label}-sol0."
    return lines + [approach]


def session_subsection_tex(session, record_number, tex_dir=Path("report")):
    """Build one recording's '\\subsection{RC<n>}' (n = record_number - 1) with its metadata table, its
    '\\subsubsection{Scintillation Indices}' and one '\\subsubsection{RC<n>-sol<k>}' per PVT solution with its GNSS-SDR results (result_files, written by
    gnss_sdr_out2tex.py after the recording was processed) when tex_dir has them."""
    g0 = session["channels"][0][1]["global"]
    cap0 = session["channels"][0][1]["captures"][0]
    start_str = session["datetime"].strftime("%Y-%m-%d %H:%M:%S UTC")
    sample_type = tex_escape(g0["core:sample_type_desc"])

    channel_cols = " & ".join(f"\\textbf{{Channel {ch}}}" for ch, _, _ in session["channels"])
    freq_row = " & ".join(freq_cell(meta["captures"][0]["core:frequency"]) for _, meta, _ in session["channels"])
    gain_row = " & ".join(f"{meta['global']['x310:gain_db']:.1f} dB" for _, meta, _ in session["channels"])
    antenna_row = " & ".join(tex_escape(meta["global"]["x310:antenna"]) for _, meta, _ in session["channels"])
    daughterboard_row = " & ".join(tex_escape(meta["global"]["x310:daughterboard"])
                                    for _, meta, _ in session["channels"])
    lost_samp_row = " & ".join(str(meta["global"]["x310:lost_samples"]) for _, meta, _ in session["channels"])
    size_row = " & ".join(f"{size / 1e6:.1f} MB" for _, _, size in session["channels"])
    written_row = " & ".join(f"{meta['global']['x310:written_samples']:,}" for _, meta, _ in session["channels"])
    # each channel has its own sample rate (e.g. L1 at 4 MS/s, L5 at 20 MS/s), so rate and
    # duration are per channel too -- duration from each channel's own file size and rate
    rate_row = " & ".join(f"{meta['global']['core:sample_rate'] / 1e6:.3f} MS/s" for _, meta, _ in session["channels"])
    duration_row = " & ".join(
        f"{size / meta['global']['core:bytes_per_sample'] / meta['global']['core:sample_rate']:.1f} s"
        if meta["global"]["core:sample_rate"] else "0.0 s"
        for _, meta, size in session["channels"])

    n_channels = len(session["channels"])
    # centered across the channel columns, wrapped onto more lines beyond 7 cm (e.g. the long sample-type text)
    span = f"\\multicolumn{{{n_channels}}}{{>{{\\centering\\arraybackslash}}p{{7cm}}|}}"
    col_spec = "|l|" + "l|" * n_channels  # vertical lines between every column

    def merged(cells):
        """A per-channel row's cells, as one centered cell across the channel columns when every channel has the
        same value (e.g. both channels at 2 MS/s)."""
        values = cells.split(" & ")
        return f"{span}{{{values[0]}}}" if len(set(values)) == 1 and n_channels > 1 else cells

    rows = [
        f"Start time & {span}{{{start_str}}} \\\\",
        f"Frequency & {freq_row} \\\\",
        f"Duration & {merged(duration_row)} \\\\",
        f"Sample rate & {merged(rate_row)} \\\\",
        f"Sample type & {span}{{{sample_type}}} \\\\",
        f"Gain & {gain_row} \\\\",
        f"Antenna & {antenna_row} \\\\",
        f"File size & {size_row} \\\\",
        f"Samples written & {written_row} \\\\",
        f"Lost samples & {lost_samp_row} \\\\",
        f"Clock source & {span}{{{tex_escape(g0['x310:clock_source'])}}} \\\\",
        f"Time source & {span}{{{tex_escape(g0['x310:time_source'])}}} \\\\",
        f"Motherboard & {span}{{{tex_escape(g0['core:motherboard'])}}} \\\\",
        f"Daughterboard & {daughterboard_row} \\\\",
        f"Recorder & {span}{{{tex_escape(g0['core:recorder'])}}} \\\\",
    ]
    # written by gnss_sdr_out2tex.py: gnss_sdr_conf.txt for the first run, gnss_sdr_conf_<tag>.txt for further runs
    conf_files = sorted((tex_dir / "gnss_sdr" / session["name"]).glob("gnss_sdr_conf*.txt"))
    if conf_files:
        confs = ", ".join(f"\\texttt{{{tex_escape(f.read_text().strip())}}}" for f in conf_files)
        rows.append(f"GNSS-SDR configuration & {span}{{{confs}}} \\\\")

    lines = [
        record_heading(session, record_number, tex_dir / "gnss_sdr" / session["name"]),
        r"\begin{table}[H]",
        r"  \centering",
        f"  \\begin{{tabular}}{{{col_spec}}}",
        r"    \hline",
        f"    \\textbf{{Parameter}} & {channel_cols} \\\\",
        r"    \hline",
    ]
    for row in rows:
        lines.append(f"    {row}")
        lines.append(r"    \hline")  # full grid: a line after every row, not just header/end
    lines += [
        r"  \end{tabular}",
        f"  \\caption{{Metadata for recording \\texttt{{{tex_escape(session['name'])}}}, "
        f"captured starting {cap0['core:datetime']}.}}",
        r"\end{table}",
    ]
    lines += ["", *scintillation_tex(tex_dir / "gnss_sdr" / session["name"], tex_dir)]
    results = result_files(tex_dir / "gnss_sdr" / session["name"])
    if not results:
        lines += ["", r"\textit{GNSS-SDR processing of this recording is not available.}"]
    label = record_label(record_number)
    for k, f in enumerate(results):
        lines += ["", f"\\subsubsection{{{label}-sol{k}}}", " ".join(solution_description(f, session, label, k))]
        lines.append(f"\\input{{{f.relative_to(tex_dir).as_posix()}}}")
    return "\n".join(lines)


def scintillation_files(results_dir):
    """scintillation_lib.py's per-run outputs of one recording, the first run's first: [(tex, json)]."""
    tex_files = sorted(results_dir.glob("scintillation*.tex"), key=lambda f: (f.stem != "scintillation", f.stem))
    return [(f, f.with_suffix(".json")) for f in tex_files]


def recording_class(results_dir):
    """A recording's scintillation severity class: the highest of its runs' (scintillation*.json), "unknown" when no
    run could be classified (no scintillation_lib.py output, or no satellite above its masks)."""
    run_classes = [json.loads(j.read_text()).get("class") if j.exists() else None
                   for _, j in scintillation_files(results_dir)]
    known = [c for c in run_classes if c in SEVERITY_CLASSES]
    return max(known, key=SEVERITY_CLASSES.index) if known else UNKNOWN_CLASS


def scintillation_tex(results_dir, tex_dir):
    """The '\\subsubsection{Scintillation Indices}' of a recording's RCx subsection: the recording's severity class
    (the highest of its runs, unknown when no run could be classified) and each run's S4 / sigma_phi figure."""
    lines = [r"\subsubsection{Scintillation Indices}"]
    files = scintillation_files(results_dir)
    if not files:
        return lines + [r"\textit{Scintillation indices of this recording are not available: scintillation\_lib.py "
                        r"needs the GNSS-SDR tracking dumps, which were not kept for this recording.}"]
    lines.append(f"Severity class of the recording (the highest of its runs, Table~\\ref{{tab:scintillation-classes}}): "
                 f"\\textbf{{{recording_class(results_dir)}}}.")
    lines += [f"\\input{{{tex.relative_to(tex_dir).as_posix()}}}" for tex, _ in files]
    return lines


def band_code(session):
    """'L1/E1+L5/E5a': the recording's channel bands, joined by '+' (a channel off the GPS/Galileo bands by its
    centre frequency in MHz)."""
    codes = []
    for _, meta, _ in session["channels"]:
        mhz = meta["captures"][0]["core:frequency"] / 1e6
        codes.append(BAND_NAMES.get(round(mhz, 2), f"{mhz:.2f} MHz"))
    return "+".join(codes)


def scintillating_satellites(results_dir):
    """Sorted SVIDs (e.g. ['E07', 'G09']) of the satellites classified moderate or strong in any band of any run of a
    recording (scintillation*.json), each once; empty when it has no scintillation output."""
    satellites = set()
    for _, json_path in scintillation_files(results_dir):
        if json_path.exists():
            satellites |= {sat["satellite"] for sat in json.loads(json_path.read_text()).get("satellites", [])
                           if sat.get("class") in PERMANENT_CLASSES}
    return sorted(satellites)


def record_heading(session, record_number, results_dir):
    """'\\subsection{RC<n> (L1/E1+L5/E5a)}', with ', scintillation: E07, G09' in the parentheses when some of its
    satellites scintillate (scintillating_satellites)."""
    details = band_code(session)
    svids = scintillating_satellites(results_dir)
    if svids:
        details += f", scintillation: {', '.join(svids)}"
    return f"\\subsection{{{record_label(record_number)} ({details})}}"


def record_label(record_number):
    """The day's 1st recording -> 'RC0', the 2nd -> 'RC1', ..."""
    return f"RC{record_number - 1}"


# with -file-line-error, errors are logged as "./main.tex:185: <message>" instead of "! <message>"
_LATEX_ERROR_RE = re.compile(r"^! |^\S+\.tex:\d+: |LaTeX Error:|Emergency stop|Fatal error occurred", re.MULTILINE)
LATEX_FLAGS = ["-shell-escape", "-interaction=nonstopmode", "-file-line-error"]  # as report/Makefile


def find_pdflatex():
    """pdflatex from PATH, else from a TeX Live install under /usr/local/texlive (not on a systemd service's PATH)."""
    found = shutil.which("pdflatex")
    if found:
        return found
    installs = sorted(glob.glob("/usr/local/texlive/*/bin/*/pdflatex"))
    if installs:
        return installs[-1]  # newest year
    raise SystemExit("error: pdflatex not found (neither on PATH nor under /usr/local/texlive)")


def compile_report_pdf(tex_path):
    """Compile tex_path with pdflatex (twice, so cross-references resolve) into a private temporary directory, and
    only then replace <tex_path>.pdf with the result. Building elsewhere matters: an editor that rebuilds the
    report on every change (LaTeX Workshop runs report/Makefile in report/) would otherwise write the same
    main.aux/main.log at the same time, and one of the two builds fails ("I can't find file main.aux"). biber runs
    between the two passes (the scintillation part cites refs.bib); makeglossaries is skipped: no printed glossary.
    pdflatex's nonstopmode still writes a PDF after real LaTeX errors, so the log is checked for them too; on any
    error the existing PDF is left untouched and SystemExit is raised."""
    pdflatex = find_pdflatex()
    biber = Path(pdflatex).with_name("biber")  # from the same TeX Live install
    pdf_path = tex_path.with_suffix(".pdf")
    with tempfile.TemporaryDirectory(prefix="report-build-") as build:
        for latex_pass in range(2):
            result = subprocess.run([pdflatex, *LATEX_FLAGS, f"-output-directory={build}", tex_path.name],
                                    cwd=tex_path.parent, capture_output=True, text=True, errors="replace")
            if latex_pass == 0:
                # cwd: refs.bib is found next to main.tex; main.bcf/main.bbl live in the build directory
                bib = subprocess.run([biber if biber.exists() else "biber", f"--output-directory={build}",
                                      str(Path(build) / tex_path.stem)],
                                     cwd=tex_path.parent, capture_output=True, text=True, errors="replace")
                if bib.returncode != 0:
                    print(f"warning: biber failed, citations will show as [?]:\n{bib.stdout[-1000:]}")
        built_pdf = Path(build) / pdf_path.name
        log = (Path(build) / tex_path.with_suffix(".log").name)
        log_text = log.read_text(errors="replace") if log.exists() else ""
        log_errors = _LATEX_ERROR_RE.findall(log_text)
        if log_errors or not built_pdf.exists():
            tail = (log_text or result.stdout + result.stderr)[-2000:]
            raise SystemExit(f"error: compiling {tex_path} failed ({len(log_errors)} LaTeX error(s)); "
                             f"{pdf_path} left unchanged:\n{tail}")
        partial = pdf_path.with_name(f".{pdf_path.name}.partial")
        shutil.copyfile(built_pdf, partial)
        partial.replace(pdf_path)  # atomic: a viewer never sees a half-written PDF
    return pdf_path


def _day_ordinal(session, all_sessions):
    """Which recording of the day this session is (1st, 2nd, ...), counted across every
    session on disk for that day -- not just the batch being appended this run. Needed
    because update_report.py may run more than once per day (not just once per digest), so
    a same-day counter reset per invocation would mislabel every run after the first."""
    day = session["datetime"].date()
    same_day_up_to_now = [s for s in all_sessions
                           if s["datetime"].date() == day and s["datetime"] <= session["datetime"]]
    return len(same_day_up_to_now)


def append_to_report(sessions, tex_path, all_sessions):
    """Append one \\section per day (each holding a \\subsection per recording that
    day) to tex_path's "Temporary GNSS data" \\part, just before PERMANENT_PART_MARKER. all_sessions (every session
    on disk, not just the ones being appended) is what makes the RC0/RC1/... numbering
    correct across several update_report.py runs on the same day.

    New sessions always arrive in non-decreasing date order (sessions is sorted by
    datetime), so only the LAST "Records on ..." section heading already in the
    document is ever relevant: if it's the same day as the next new session, that
    session's subsection is appended under it with no new heading; otherwise a new
    day section is started. This avoids ever splitting one day's recordings across
    two separate \\section blocks just because update_report.py runs once per recording
    instead of once per day."""
    if not sessions:
        return
    if not tex_path.exists():
        print(f"warning: {tex_path} not found, skipping LaTeX report update")
        return

    text = tex_path.read_text()
    marker = PERMANENT_PART_MARKER
    if marker not in text:
        print(f"warning: no {marker!r} found in {tex_path}, skipping LaTeX report update")
        return
    existing_days = _DAY_SECTION_RE.findall(text, 0, text.index(marker))
    current_day = existing_days[-1] if existing_days else None

    blocks = []
    for s in sessions:
        date_str = s["datetime"].strftime("%d/%m/%Y")
        if date_str != current_day:
            blocks.append(day_heading(date_str))
            current_day = date_str
        blocks.append(session_subsection_tex(s, _day_ordinal(s, all_sessions), tex_path.parent))

    insertion = "\n" + "\n\n".join(blocks) + "\n\n"
    text = text.replace(marker, insertion + marker, 1)
    tex_path.write_text(text)
    print(f"appended {len(sessions)} recording(s) to {tex_path}")


# a day's heading, with or without the count of scintillating recordings that refresh_day_headings appends
_DAY_SECTION_RE = re.compile(r"^\\section\{Records on (\d{2}/\d{2}/\d{4})(?:\}| \\texorpdfstring.*\})$", re.MULTILINE)


def day_heading(date_str, n_scintillating=None):
    """'\\section{Records on dd/mm/yyyy}', with ' (N with scintillation)' in bold when n_scintillating is given (the
    plain text version for the PDF bookmarks)."""
    if n_scintillating is None:
        return f"\\section{{Records on {date_str}}}"
    count = f"({n_scintillating} with scintillation)"
    return f"\\section{{Records on {date_str} \\texorpdfstring{{\\textbf{{{count}}}}}{{{count}}}}}"


def refresh_day_headings(tex_path):
    """Rewrite every day heading of tex_path's "Temporary GNSS data" and "Permanent scintillating data" parts with
    that day's number of recordings classified with moderate or strong scintillation (recording_class), e.g. after a
    recording or its scintillation indices were added, or a day was moved to the permanent part."""
    text = tex_path.read_text()
    permanent_start = text.find(PERMANENT_PART_MARKER)
    if permanent_start < 0:
        parts = [(0, len(text))]
    else:
        permanent_end = text.rfind(r"\printbibliography")
        permanent_end = permanent_end if permanent_end > permanent_start else text.rfind(r"\end{document}")
        parts = [(0, permanent_start), (permanent_start, permanent_end)]
    for part_start, part_end in reversed(parts):  # from the end, so the earlier headings' offsets stay valid
        days = list(_DAY_SECTION_RE.finditer(text, part_start, part_end))
        for k in reversed(range(len(days))):
            day = days[k]
            day_end = days[k + 1].start() if k + 1 < len(days) else part_end
            names = [name for _, name in _record_blocks(text, day.end(), day_end)]
            n_scintillating = sum(recording_class(tex_path.parent / "gnss_sdr" / name) in PERMANENT_CLASSES
                                  for name in names)
            text = text[:day.start()] + day_heading(day.group(1), n_scintillating) + text[day.end():]
    tex_path.write_text(text)


# a recording's block in the "Temporary GNSS data" part starts at its \subsection{RC<n>} (or, before the RC<n>
# naming, \subsection{First record}, ...) and runs up to the next recording, day section or the permanent part
_RECORD_HEADING_RE = re.compile(r"^\\subsection\{(?:RC\d+(?: \(.*\))?|\w+ record)\}$", re.MULTILINE)
_RECORD_NAME_RE = re.compile(r"Metadata for recording \\texttt\{([^}]+)\}")


def rebuild_recordings(tex_path, all_sessions):
    """Rebuild, in place, the block of every recording already in tex_path's "Temporary GNSS data" part from its
    metadata and current GNSS-SDR result files (session_subsection_tex), e.g. after a change of the block's layout or
    of gnss_sdr_out2tex.py's outputs. Recordings are not added or removed. Returns the rebuilt recordings' names."""
    text = tex_path.read_text()
    temporary_end = text.find(PERMANENT_PART_MARKER)
    temporary_end = temporary_end if temporary_end >= 0 else len(text)
    by_name = {s["name"]: s for s in all_sessions}
    heads = list(_RECORD_HEADING_RE.finditer(text, 0, temporary_end))
    rebuilt = []
    for head in reversed(heads):  # from the end, so the earlier blocks' offsets stay valid
        nxt = [m.start() for m in (_RECORD_HEADING_RE.search(text, head.end(), temporary_end),
                                   _DAY_SECTION_RE.search(text, head.end(), temporary_end)) if m]
        end = min(nxt, default=temporary_end)
        name = _RECORD_NAME_RE.search(text, head.end(), end)
        session = by_name.get(name.group(1).replace(r"\_", "_")) if name else None
        if session is None:
            print(f"warning: {head.group(0)} at offset {head.start()}: recording not found, left as it is")
            continue
        block = session_subsection_tex(session, _day_ordinal(session, all_sessions), tex_path.parent)
        text = text[:head.start()] + block + "\n\n" + text[end:]
        rebuilt.append(session["name"])
    tex_path.write_text(text)
    print(f"rebuilt {len(rebuilt)} recording(s) in {tex_path}")
    return rebuilt[::-1]


def _record_blocks(text, start, end):
    """[(record block text, recording name)] of the recordings (\\subsection{RC<n>} ... ) within text[start:end]."""
    heads = list(_RECORD_HEADING_RE.finditer(text, start, end))
    blocks = []
    for k, head in enumerate(heads):
        stop = heads[k + 1].start() if k + 1 < len(heads) else end
        day = _DAY_SECTION_RE.search(text, head.end(), stop)
        stop = day.start() if day else stop
        name = _RECORD_NAME_RE.search(text, head.end(), stop)
        if name:
            blocks.append((text[head.start():stop].rstrip() + "\n", name.group(1).replace(r"\_", "_")))
    return blocks


def _permanent_block(record_block):
    """A recording's block for the permanent part: its metadata table and scintillation indices only (the full
    GNSS-SDR outputs stay in the repository history)."""
    cut = re.search(r"^(?:\\subsubsection\{RC\d+-sol\d+\}|\\textit\{GNSS-SDR processing of this recording)",
                    record_block, re.MULTILINE)
    return (record_block[:cut.start()] if cut else record_block).rstrip() + "\n"


def roll_temporary_window(tex_path, recordings_dir, keep_days=KEPT_RECORDING_DAYS):
    """Empty tex_path's "Temporary GNSS data" part in blocks of keep_days "Records on dd/mm/yyyy" \\sections (a
    hopping window): once it holds more than keep_days recording days, the oldest days leave it, keeping only the
    newest (n - 1) % keep_days + 1 of its n days. With one new day per update, the part is emptied every keep_days
    days (day keep_days + 1 starts a new block); a backlog of pending days makes it hop by keep_days or more. Each
    recording of a leaving day is handled according to its scintillation class (recording_class):
      - moderate or strong: its archive moves from recordings_dir to recordings_dir/PERMANENT_SUBDIR, and its block
        (metadata + scintillation indices, its day section) to the end of the permanent part, keeping only its
        scintillation outputs in gnss_sdr/<name>/;
      - no scintillation or unknown: its archive (recordings_dir/<name>.sigmf) is deleted, with gnss_sdr/<name>/.
    Nothing is done while recordings_dir is missing (e.g. the NAS is not mounted): the days are rolled on a later
    run. Returns {name: "moved" | "deleted"}."""
    if not tex_path.exists():
        return {}
    text = tex_path.read_text()
    temporary_end = text.find(PERMANENT_PART_MARKER)
    if temporary_end < 0:
        print(f"warning: no {PERMANENT_PART_MARKER!r} in {tex_path}; temporary window not rolled")
        return {}
    starts = list(_DAY_SECTION_RE.finditer(text, 0, temporary_end))
    if len(starts) <= keep_days:
        return {}
    if not recordings_dir.is_dir():
        print(f"warning: {recordings_dir} not found (NAS not mounted?); temporary window not rolled this time")
        return {}
    kept_count = (len(starts) - 1) % keep_days + 1
    leaving_days = starts[:len(starts) - kept_count]
    permanent_dir = recordings_dir / PERMANENT_SUBDIR
    outcome, permanent_sections = {}, []
    for k, day in enumerate(leaving_days):
        day_end = starts[k + 1].start()
        moved_blocks = []
        for block, name in _record_blocks(text, day.end(), day_end):
            archive = recordings_dir / f"{name}.sigmf"
            results_dir = tex_path.parent / "gnss_sdr" / name
            severity = recording_class(results_dir)
            if severity in PERMANENT_CLASSES:
                permanent_dir.mkdir(exist_ok=True)
                if archive.exists():
                    shutil.move(archive, permanent_dir / archive.name)
                else:
                    print(f"warning: {archive} not found; only its report block goes to the permanent part")
                for path in results_dir.glob("*"):  # only the scintillation outputs are shown there
                    if not path.name.startswith(("scintillation", "galileo_scintillation")) and path.is_file():
                        path.unlink()
                moved_blocks.append(_permanent_block(block))
                outcome[name] = "moved"
            else:
                archive.unlink(missing_ok=True)
                shutil.rmtree(results_dir, ignore_errors=True)
                outcome[name] = "deleted"
            print(f"{name} ({severity}): {outcome[name]}")
        if moved_blocks:
            permanent_sections.append("\n".join([day_heading(day.group(1)), ""] + moved_blocks))
    cut_from, cut_to = starts[0].start(), starts[len(leaving_days)].start()
    text = text[:cut_from] + text[cut_to:]
    if permanent_sections:
        text = text.replace(NO_PERMANENT_RECORDING + "\n", "", 1)
        end = text.rfind(r"\printbibliography")
        end = end if end > text.find(PERMANENT_PART_MARKER) else text.rfind(r"\end{document}")
        text = text[:end] + "\n\n".join(permanent_sections) + "\n" + text[end:]
    tex_path.write_text(text)
    days = [m.group(1) for m in leaving_days]
    print(f"temporary part full (more than {keep_days} recording days): rolled {len(days)} day(s) out of {tex_path}, "
          f"{kept_count} left: {', '.join(days)}")
    return outcome


# lightest and darkest calendar shade [% of the colour, the rest white], for 1 and RECORDINGS_PER_DAY recordings
LIGHTEST_SHADE, DARKEST_SHADE = 15, 65


def shade(count):
    """Shade [%] of a day with count recordings, in equal steps from LIGHTEST_SHADE (1) to DARKEST_SHADE
    (RECORDINGS_PER_DAY or more)."""
    count = min(max(count, 1), RECORDINGS_PER_DAY)
    step = (DARKEST_SHADE - LIGHTEST_SHADE) / max(RECORDINGS_PER_DAY - 1, 1)
    return round(LIGHTEST_SHADE + (count - 1) * step)


# a calendar day's fill, by its recordings: (scintillating recordings, recordings) -> TikZ/xcolor colour, a red shade
# by the number of scintillating recordings, else a green shade by the number of recordings; see CALENDAR_LEGEND
def day_color(n_scintillating, n_recordings):
    if n_scintillating >= 1:
        return f"red!{shade(n_scintillating)}"
    return f"green!{shade(n_recordings)}"


def _legend_swatches(color):
    return " ".join(f"\\colorbox{{{color}!{shade(count)}}}{{{count}}}" for count in range(1, RECORDINGS_PER_DAY + 1))


CALENDAR_LEGEND = (r"Days without scintillation are green, shaded by the number of recordings: " + _legend_swatches("green")
                   + r". Days with moderate or strong scintillation (Section~\ref{sec:scintillation-classes}) are red, "
                   r"shaded by the number of scintillating recordings: " + _legend_swatches("red")
                   + r". No color, no recording.")


def calendar_tikz_block(year, month, day_colors):
    """Build one calendar-month \\tikzpicture, matching the hand-written original's style: each day of day_colors
    ({date: colour}, only entries for this (year, month) are used) filled with its colour, the others left
    uncolored."""
    month_str = f"{year:04d}-{month:02d}"
    highlighted = sorted(d for d in day_colors if d.year == year and d.month == month)

    fill_lines, anchor_lines = [], []
    for day in highlighted:
        color = day_colors[day]
        fill_lines.append(
            f"          \\ifdate{{equals={day.isoformat()}}}{{%\n"
            f"            \\tikzset{{every day/.append style={{fill={color}, text=black, "
            f"shape=rectangle, inner sep=2pt}}}}%\n"
            f"          }}{{}}%"
        )
        anchor_lines.append(
            f"          \\ifdate{{equals={day.isoformat()}}}{{%\n"
            f"            \\tikzset{{every day/.style={{anchor=base east}}}}%\n"
            f"          }}{{}}%"
        )

    return "\n".join([
        r"    \begin{tikzpicture}[day xshift=3ex, day yshift=3ex]",
        r"    % month title and weekday-initials header, placed manually (one calendar",
        "    % \"row\" apart each) since the built-in month label collides with a header row",
        f"    \\calendar[dates={month_str}-01 to {month_str}-last,",
        r"        week list,",
        r"        month label above centered,",
        r"        day xshift = 0.6cm,",
        r"        day headings=gray,",
        r"        day letter headings,",
        r"        execute before day scope={%",
        *fill_lines,
        r"        },",
        r"        execute after day scope={%",
        *anchor_lines,
        r"        }]",
        r"        ;",
        r"    %   if (Sunday) [red]",
        r"    %   if (Saturday) [red];",
        r"  \end{tikzpicture}",
    ])


def _calendar_table_re(caption):
    """The table whose caption is caption, never spanning another table (one \\begin...\\end{table} pair): the
    temporary calendar comes after many metadata tables."""
    return re.compile(r"\\begin\{table\}\[H\](?:(?!\\end\{table\}).)*?" + re.escape(caption)
                      + r".*?\\end\{table\}", re.DOTALL)


def calendar_table_tex(sessions, caption, label):
    """Build the whole calendar table: one \\tikzpicture per (year, month) that has at
    least one recording, 3 per row (matching the hand-written original's ccc layout),
    padding any trailing empty cells with '% PLACEHOLDER' like the original did. Without any session, a one-line
    note with the same caption, so that the next update still finds the table. The caption starts with caption
    (what update_calendar_table finds the table by), followed by CALENDAR_LEGEND. A session counts as scintillating
    when its "is_scintillating" is true (report_recordings)."""
    day_counts, day_scintillating = defaultdict(int), defaultdict(int)
    for s in sessions:
        day_counts[s["datetime"].date()] += 1
        day_scintillating[s["datetime"].date()] += bool(s.get("is_scintillating"))
    day_colors = {day: day_color(day_scintillating[day], count) for day, count in day_counts.items()}

    months = sorted({(d.year, d.month) for d in day_colors})
    blocks = [calendar_tikz_block(year, month, day_colors) for year, month in months]

    rows = []
    for i in range(0, len(blocks), 3):
        cells = blocks[i:i + 3]
        while len(cells) < 3:
            cells.append("  % PLACEHOLDER")
        rows.append("\n  &\n".join(cells) + "\n  \\\\[2ex]")
    if not rows:
        rows = [r"  \multicolumn{3}{c}{\textit{No recording stored yet.}} \\[2ex]"]

    return "\n".join([
        r"\begin{table}[H]",
        r"  \centering",
        r"  \begin{tabular}{ccc}",
        "\n".join(rows),
        r"  \end{tabular}",
        # the colours are explained in the text above the table, which refers to it by this label
        f"  \\caption{{{caption} {CALENDAR_LEGEND}}}",
        f"  \\label{{{label}}}",
        r"\end{table}",
    ])


_RECORD_CAPTION_RE = re.compile(r"Metadata for recording \\texttt\{([^}]+)\}, captured starting ([0-9T:.\-]+)Z?\.")


def report_recordings(tex_path):
    """The recordings shown in tex_path, as ({"name", "datetime", "is_scintillating"} of the temporary part, ... of the
    permanent part), read from their metadata tables' captions: what the calendars show, whatever else the
    recordings directory holds (recordings never added to the report, tests) and whether the NAS is mounted.
    is_scintillating: moderate or strong class (recording_class of its gnss_sdr/<name>/ results)."""
    text = tex_path.read_text()
    marker = text.find(PERMANENT_PART_MARKER)
    marker = marker if marker >= 0 else len(text)
    temporary, permanent = [], []
    for match in _RECORD_CAPTION_RE.finditer(text):
        name = match.group(1).replace(r"\_", "_")
        recording = {"name": name, "datetime": datetime.fromisoformat(match.group(2) + "+00:00"),
                     "is_scintillating": recording_class(tex_path.parent / "gnss_sdr" / name) in PERMANENT_CLASSES}
        (temporary if match.start() < marker else permanent).append(recording)
    return temporary, permanent


def update_calendar_table(tex_path, sessions, caption, label):
    """Replace the existing calendar table captioned caption in tex_path with a freshly
    generated one covering every month of sessions with at least one recording. Uses a plain slice
    replacement (not re.sub's replacement string) since the generated LaTeX is full of
    backslashes that re.sub would otherwise try to interpret as backreferences."""
    if not tex_path.exists():
        return
    text = tex_path.read_text()
    m = _calendar_table_re(caption).search(text)
    if not m:
        print(f"warning: no {caption!r} table found in {tex_path}, skipping calendar update")
        return
    text = text[:m.start()] + calendar_table_tex(sessions, caption, label) + text[m.end():]
    tex_path.write_text(text)
    print(f"updated {caption!r} table in {tex_path}")
