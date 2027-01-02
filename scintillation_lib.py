"""Amplitude (S4) and phase (sigma_phi) scintillation indices of one recording, from its GNSS-SDR run(s), and the
recording's scintillation severity class (report, Part II "Scintillation index computation").

Computed from what GNSS-SDR dumps (run_gnss_sdr.sh --report):
  - trk_<band>_<channel>.mat: prompt correlator outputs (Prompt_I, Prompt_Q), C/N0, carrier lock test, per output
  - observables.mat: carrier phase [cycles] of every channel at common 50 Hz epochs (float64; the tracking dump's
    acc_carrier_phase_rad is float32, ~0.25 rad resolution at 4e6 rad, too coarse for sigma_phi)
  - gps_ephemeris.xml / gal_ephemeris.xml: satellite orbits, for the elevation seen from the surveyed antenna

S4 (Section 7 of the report), per band and satellite:
  1. signal intensity at 50 Hz. The report's rho = NBP - WBP (Eq. 9) needs 20 consecutive 1-ms prompt outputs.
     GNSS-SDR does not dump those once bit-synchronized: it then outputs one line per
     extended integration (20 ms on GPS L1 C/A and Galileo E5a, 10 ms on L5, 4 ms on Galileo E1). On L5, E5a and
     E1, abs_P of that line is the magnitude of the coherent prompt over the whole output period, the pilot
     channel's (Prompt_I/Q is then a single 1-ms data correlation, noisier, which gave a false S4 ~ 0.3 on L5); on
     L1 C/A, abs_P (= |Prompt_I + j Prompt_Q|) is one 1-ms correlation, the other 19 ms are not dumped. So the
     intensity of a 20-ms block is the mean power abs_P^2 of its K phase-locked steady-state outputs (K = 1 on
     L1 C/A and E5a, 2 on L5, 5 on E1), whose noise-induced index for a constant amplitude (complex Gaussian noise)
     is S4_N0^2 = (2 g + 1) / (K (g + 1)^2), g = T_coh C/N0 (T_coh: 1 ms on L1 C/A, the output period elsewhere);
     its leading term 2 / (K T_coh C/N0) is that of Eq. (11). The 1-ms pull-in outputs (~15 s) are left out. A
     power needs no data-bit wipe-off, so no block is dropped for a bit transition. Where two channels track the
     same satellite, the first channel's blocks are kept
  2. detrending (Eq. 10): rho / (6th-order Butterworth low-pass, 0.1 Hz). Zero-phase (forward-backward) rather than
     causal, since a 5-min recording cannot spare a causal filter's start-up transient
  3. S4 over 60 s minus the noise-induced index (Eq. 12, 60-s mean C/N0), zero when the radicand is negative
sigma_phi (Section 8):
  1. clock removal (Eq. 15): carrier phase minus that of a reference satellite on the same band (the one with the
     highest median elevation among the satellites tracked over most of the run)
  2. geometry removal: minus a third-order polynomial fit, per continuous stretch (split at cycle slips and gaps)
  3. 6th-order Butterworth high-pass, 0.1 Hz (zero-phase), as in the report
  4. sigma_phi = standard deviation over 60 s
Severity class (Section 9, Table 3), per recording: S4 over a sliding 60-s window, stepped by 1 s, of the satellites
above ELEVATION_MASK_DEG with a 60-s C/N0 >= CN0_MASK_DB_HZ; a class is reached when S4 stays above its lower
threshold for PERSISTENCE_S consecutive seconds; the recording takes the highest class of any satellite and band.
sigma_phi is reported, it does not decide the class.

Outputs, one set per GNSS-SDR run, in --out (default report/gnss_sdr/<name>, beside gnss_sdr_out2tex.py's):
  - scintillation.json: per band and satellite, the 60-s S4 / sigma_phi / C/N0 / elevation, the sliding-window
    curves, and the run's class (null when no satellite could be classified: unknown, never "no scintillation")
  - scintillation.jpg: S4 and sigma_phi versus the station's local clock time (hh:mm:ss), per band and satellite
  - scintillation.tex: that figure and the run's class, \\input under the "Scintillation Indices" subsubsection of
    the recording's RCx subsection (report_lib.session_subsection_tex, which also gives the recording's class)
A further run of the same recording (--tag, e.g. galileo) writes scintillation_<tag>.json/.tex and
<tag>_scintillation.jpg. A summary is printed. It needs the run's tracking dumps (trk_*.mat), which
systemd/x310-record.sh deletes once the run is processed: run it before that.

The clock time comes from the recording's metadata (--recording); without it, from the time stamp in the run's
name, which is when the recording was started, a few seconds before its first sample.

Examples (a recording's GPS run, then its Galileo run):
  uv run scintillation_lib.py gnss_sdr_output/x310_20261022T190000Z --recording recordings/x310_20261022T190000Z.sigmf
  uv run scintillation_lib.py gnss_sdr_output/x310_20261022T190000Z_galileo --tag galileo \
      --recording recordings/x310_20261022T190000Z.sigmf
"""

import argparse
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from scipy.ndimage import median_filter
from scipy.signal import butter, sosfiltfilt

from gnss_sdr_out2tex import (ANTENNA_LLH, BAND_LABEL, CLOCK_LABEL, FIG_DPI, FIG_FORMAT, FIG_JPEG_QUALITY, FIG_W,
                              LOCK_OK, band_of_channel, bands_of, clock_time_axis, conf_values, load_mat,
                              local_time_label, read_archive_meta, recording_duration, recording_start)
import matplotlib.pyplot as plt  # noqa: E402 (after gnss_sdr_out2tex, which selects the Agg backend and the style)
from gnss_spp_lib import enu_matrix, llh_to_ecef, load_lnav_ephemeris, load_observables, sat_position

INTENSITY_PERIOD_S = 0.02  # M T_coh: 50 Hz signal intensity, never straddling a GPS L1 C/A data bit
INDEX_WINDOW_S = 60.0  # S4 and sigma_phi averaging time
FILTER_ORDER = 6
FILTER_CUTOFF_HZ = 0.1  # S4 low-pass detrending and sigma_phi high-pass cut-off
MAX_GAP_S = 1.0  # a longer gap in a satellite's intensity or phase series starts a new stretch (filtered apart)
MIN_VALID_FRACTION = 0.8  # of a 60-s window's 50 Hz samples, for an index to be computed over it
CYCLE_SLIP_CYCLES = 0.25  # jump of the phase difference between two epochs taken as a cycle slip
ELEVATION_MASK_DEG = 30.0
CN0_MASK_DB_HZ = 37.0
PERSISTENCE_S = 30  # seconds an index must stay within a class's thresholds
SLIDING_STEP_S = 1.0
# (class name, lower S4 threshold): Table 3 of the report, from the weakest class
SEVERITY_CLASSES = (("no scintillation", 0.0), ("moderate", 0.2), ("strong", 0.5))
EPHEMERIS_FILES = ("gps_ephemeris.xml", "gal_ephemeris.xml")
GALILEO_BANDS = ("1B", "5X")
# coherent integration time [s] of the dumped abs_P where it is not the output period: GNSS-SDR's GPS L1 C/A
# tracking outputs every 20 ms once bit-synchronized, but abs_P (and Prompt_I/Q) is then one 1-ms correlation
ABS_P_COHERENT_TIME_S = {"1C": 1e-3}


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("run_dir", type=Path,
                        help="gnss_sdr_output/<name>[_<tag>] of a run_gnss_sdr.sh --report run, with its tracking dumps")
    parser.add_argument("--tag", default="", help="further run of the same recording (e.g. galileo): suffix of its "
                        "outputs, as gnss_sdr_out2tex.py --tag (default: none, the recording's first run)")
    parser.add_argument("--out", type=Path, default=None,
                        help="output directory (default: <tex root>/gnss_sdr/<name>)")
    parser.add_argument("--tex-root", type=Path, default=Path("report"),
                        help="directory main.tex is compiled in; the figure path in scintillation.tex is relative to it")
    parser.add_argument("--from-json", action="store_true",
                        help="redraw the figure and .tex from the run's existing scintillation[_<tag>].json in --out "
                             "instead of computing the indices (no tracking dumps needed): S4 and the class as saved, "
                             "sigma_phi recomputed from the run's observables when they exist")
    parser.add_argument("--recording", type=Path, default=None,
                        help="the recording's .sigmf archive, for the UTC time of its first sample (the figure's clock "
                             "time; default: the time stamp in the run's name, a few seconds earlier)")
    return parser.parse_args()


def start_of_recording(recording, run_name):
    """(UTC time of the recording's first sample, its duration [s] or None): from its SigMF metadata, or else the time
    stamp in the run's name (x310_<yyyymmdd>T<hhmmss>Z, when x310-record.sh started the recording, a few seconds
    before its first sample) and no duration."""
    if recording is not None:
        metas = read_archive_meta(recording)
        return recording_start(metas), recording_duration(metas)
    match = re.match(r"x310_(\d{8}T\d{6})Z", run_name)
    if not match:
        raise SystemExit(f"error: no time stamp in the run's name {run_name!r}; give --recording")
    print("warning: no --recording; clock time from the run's name, a few seconds before the first sample")
    return datetime.strptime(match.group(1), "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc), None


# ------------------------------------------------------------------------------------------------- helpers
def butterworth(kind, sample_rate_hz):
    return butter(FILTER_ORDER, FILTER_CUTOFF_HZ, btype=kind, fs=sample_rate_hz, output="sos")


def contiguous_stretches(times, max_gap):
    """[(start, stop)] index ranges of times (sorted) without a gap longer than max_gap."""
    breaks = np.flatnonzero(np.diff(times) > max_gap) + 1
    edges = np.concatenate([[0], breaks, [len(times)]])
    return list(zip(edges[:-1], edges[1:]))


def filter_on_grid(times, values, sos, sample_period):
    """values (at times, with gaps) filtered by sos on the uniform grid of sample_period, each stretch without a gap
    longer than MAX_GAP_S apart (missing samples linearly interpolated for the filter only). Returns the filtered
    values at times, NaN where a stretch is too short for the filter."""
    filtered = np.full(len(values), np.nan)
    padding = 3 * (2 * len(sos) + 1)  # sosfiltfilt's default padlen
    for start, stop in contiguous_stretches(times, MAX_GAP_S):
        grid = np.arange(times[start], times[stop - 1] + sample_period / 2, sample_period)
        if len(grid) <= padding:
            continue
        on_grid = sosfiltfilt(sos, np.interp(grid, times[start:stop], values[start:stop]))
        filtered[start:stop] = np.interp(times[start:stop], grid, on_grid)
    return filtered


def window_starts(first_time, last_time, step):
    """Start times (multiples of step) of the INDEX_WINDOW_S windows that hold at least MIN_VALID_FRACTION of their
    length within [first_time, last_time]: the windows over the recording's ragged start and end are kept when they
    have enough samples (their callers count them)."""
    slack = (1 - MIN_VALID_FRACTION) * INDEX_WINDOW_S
    first_start = np.ceil((first_time - slack) / step) * step
    return np.arange(max(first_start, 0.0), last_time - INDEX_WINDOW_S + slack + 1e-9, step)


def noise_s4_squared(cn0_linear_hz, coherent_time_s, outputs_per_block):
    """Noise-induced S4^2 of the mean power of outputs_per_block correlations over coherent_time_s each, for a
    constant amplitude: (2 g + 1) / (K (g + 1)^2), g = T_coh C/N0."""
    snr = coherent_time_s * cn0_linear_hz
    return (2 * snr + 1) / (outputs_per_block * (snr + 1) ** 2)


# ------------------------------------------------------------------------------------------- inputs per run
def load_tracking(run_dir):
    """{(band, PRN): [tracking dump of one channel, restricted to that PRN]} with float64 arrays."""
    tracking = {}
    for path in sorted(run_dir.glob("trk_*_*.mat")):
        match = re.match(r"trk_(\w\w)_(\d+)\.mat$", path.name)
        if not match:
            continue
        dump = load_mat(path)
        if dump.get("PRN") is None or dump["PRN"].size < 100:
            continue
        for prn in np.unique(dump["PRN"][dump["PRN"] > 0]).astype(int):
            is_prn = dump["PRN"] == prn
            tracking.setdefault((match.group(1), prn), []).append(
                {key: value[is_prn].astype(float) for key, value in dump.items() if value.size == is_prn.size})
    return tracking


def elevation_function(run_dir, observables):
    """f(PRN, receiver time [s from the run start]) -> elevation [deg] (None without ephemeris), from the decoded
    ephemeris and the surveyed antenna position. The receiver time is mapped to the GNSS time of week with the
    observables (epoch k at k * period), well within the second an elevation needs."""
    ephemeris = {}
    for name in EPHEMERIS_FILES:
        if (run_dir / name).exists():
            ephemeris.update(load_lnav_ephemeris(run_dir / name))
    if not ephemeris or observables is None:
        return lambda prn, time: None
    receiver_tow = observables["RX_time"].max(axis=0)
    is_valid = receiver_tow > 0
    if not is_valid.any():
        return lambda prn, time: None
    epoch_times = np.arange(receiver_tow.size) * observables["period"]
    tow_offset = np.median(receiver_tow[is_valid] - epoch_times[is_valid])
    antenna_ecef = llh_to_ecef(*ANTENNA_LLH)
    to_enu = enu_matrix(ANTENNA_LLH[0], ANTENNA_LLH[1])

    def elevation(prn, time):
        if prn not in ephemeris:
            return None
        satellite_ecef, _ = sat_position(ephemeris[prn], time + tow_offset)
        line_of_sight = to_enu @ (satellite_ecef - antenna_ecef)
        return round(float(np.degrees(np.arcsin(line_of_sight[2] / np.linalg.norm(line_of_sight)))), 1)
    return elevation


def load_run_observables(run_dir, bands):
    path = run_dir / "observables.mat"
    if not path.exists():
        return None
    n_channels = sum(n for _, _, n in bands)
    observables = load_observables(path, n_channels)
    receiver_tow = observables["RX_time"].max(axis=0)
    steps = np.diff(receiver_tow[receiver_tow > 0])
    observables["period"] = float(np.median(steps[steps > 0])) if np.any(steps > 0) else INTENSITY_PERIOD_S
    return observables


# ------------------------------------------------------------------------------------------------------ S4
def signal_intensity(dumps, sample_rate):
    """50 Hz signal intensity of one satellite on one band: (times [s], rho, C/N0 [dB-Hz], output period [s], K),
    rho being the mean wide-band power of the K phase-locked steady-state outputs of each 20-ms block."""
    durations_of_dumps = [np.diff(dump["PRN_start_sample_count"] / sample_rate) for dump in dumps]
    all_durations = np.round(np.concatenate(durations_of_dumps), 4) if durations_of_dumps else np.zeros(0)
    all_durations = all_durations[(all_durations > 0) & (all_durations <= INTENSITY_PERIOD_S)]
    if all_durations.size < 2:
        return None
    # steady-state output period: the one covering the most time (1-ms pull-in outputs are many, but short)
    candidates, counts = np.unique(all_durations, return_counts=True)
    output_period = float(candidates[np.argmax(candidates * counts)])
    outputs_per_block = max(1, int(round(INTENSITY_PERIOD_S / output_period)))
    times, intensities, cn0s = [], [], []
    for dump, durations in zip(dumps, durations_of_dumps):
        start_times = dump["PRN_start_sample_count"] / sample_rate
        durations = np.append(durations, output_period)
        is_usable = (np.abs(durations - output_period) < 1e-4) & (dump["carrier_lock_test"] > LOCK_OK)
        index = np.flatnonzero(is_usable)
        block_numbers = np.floor(start_times[index] / INTENSITY_PERIOD_S + 1e-6).astype(np.int64)
        block_numbers, first_members, member_counts = np.unique(block_numbers, return_index=True, return_counts=True)
        is_full = member_counts == outputs_per_block
        power = dump["abs_P"][index] ** 2
        cn0 = dump["CN0_SNV_dB_Hz"][index]
        for block_number, first in zip(block_numbers[is_full], first_members[is_full]):
            members = slice(first, first + outputs_per_block)
            times.append(block_number * INTENSITY_PERIOD_S)
            intensities.append(np.mean(power[members]))
            cn0s.append(np.mean(cn0[members]))
    if len(times) < 2:
        return None
    times = np.asarray(times)
    order = np.argsort(times, kind="stable")
    _, first_of_each_time = np.unique(times[order], return_index=True)  # one block per time: the first channel's
    order = order[first_of_each_time]
    return (times[order], np.asarray(intensities)[order], np.asarray(cn0s)[order], output_period,
            outputs_per_block)


def s4_series(intensity_data, coherent_time, window_step):
    """S4 (Eq. 12) and the mean C/N0 [dB-Hz] over the INDEX_WINDOW_S windows stepped by window_step:
    [(window start [s], S4, C/N0)]."""
    times, intensities, cn0s, _, outputs_per_block = intensity_data
    trend = filter_on_grid(times, intensities, butterworth("low", 1 / INTENSITY_PERIOD_S), INTENSITY_PERIOD_S)
    with np.errstate(divide="ignore", invalid="ignore"):
        detrended = intensities / trend
    is_valid = np.isfinite(detrended) & (trend > 0)
    series = []
    expected = INDEX_WINDOW_S / INTENSITY_PERIOD_S
    for start in window_starts(times[0], times[-1] + INTENSITY_PERIOD_S, window_step):
        in_window = is_valid & (times >= start) & (times < start + INDEX_WINDOW_S)
        if in_window.sum() < MIN_VALID_FRACTION * expected:
            continue
        values = detrended[in_window]
        cn0_linear = np.mean(10 ** (cn0s[in_window] / 10))
        radicand = (np.mean(values ** 2) - np.mean(values) ** 2) / np.mean(values) ** 2 \
            - noise_s4_squared(cn0_linear, coherent_time, outputs_per_block)
        series.append((float(start), float(np.sqrt(max(radicand, 0.0))), float(10 * np.log10(cn0_linear))))
    return series


# ------------------------------------------------------------------------------------------------ sigma_phi
def carrier_phases(observables, bands):
    """{(band, PRN): (epoch times [s], carrier phase [rad])} of the valid observables epochs."""
    phases = {}
    period = observables["period"]
    for channel in range(observables["PRN"].shape[0]):
        band = band_of_channel(bands, channel)
        prns = observables["PRN"][channel]
        is_valid = (observables["Flag_valid_pseudorange"][channel] > 0) & (prns > 0)
        for prn in np.unique(prns[is_valid]).astype(int):
            epochs = np.flatnonzero(is_valid & (prns == prn))
            times, phase = phases.get((band, prn), (np.zeros(0), np.zeros(0)))
            phase_rad = 2 * np.pi * observables["Carrier_phase_cycles"][channel, epochs]
            phases[(band, prn)] = (np.concatenate([times, epochs * period]), np.concatenate([phase, phase_rad]))
    return {key: (times[np.argsort(times)], phase[np.argsort(times)]) for key, (times, phase) in phases.items()}


def reference_satellites(phases, elevation):
    """{band: PRN of the phase reference}: of the satellites with at least 90% of the band's longest phase series,
    the highest one (median elevation over the run)."""
    references = {}
    for band in {band for band, _ in phases}:
        candidates = {prn: times for (b, prn), times in ((key, value[0]) for key, value in phases.items()) if b == band}
        longest = max(len(times) for times in candidates.values())
        best_elevation = -np.inf
        for prn, times in candidates.items():
            if len(times) < 0.9 * longest:
                continue
            value = elevation(prn, float(np.median(times)))
            value = -90.0 if value is None else value
            if value > best_elevation:
                best_elevation, references[band] = value, prn
    return references


def sigma_phi_series(times, phase, reference_times, reference_phase, period, window_step):
    """sigma_phi [rad] over the INDEX_WINDOW_S windows stepped by window_step: [(window start [s], sigma_phi)]."""
    common, own_index, reference_index = np.intersect1d(np.round(times / period).astype(np.int64),
                                                        np.round(reference_times / period).astype(np.int64),
                                                        return_indices=True)
    if common.size < 2:
        return []
    common_times = common * period
    difference = phase[own_index] - reference_phase[reference_index]  # Eq. (15): the receiver clock cancels
    # stretches without gaps or cycle slips. A slip: the phase change between consecutive epochs departing from the
    # one the local phase rate (median over 0.5 s) predicts for the time between them. Comparing the change itself,
    # not the rate, made every short gap (GNSS-SDR can flag a few epochs invalid every few seconds) a jump of
    # Doppler difference x gap, and a moving mean spread each one over its 25 neighbours: no 60-s stretch was left
    step = np.diff(difference)
    time_steps = np.diff(common_times)
    local_rate = median_filter(step / time_steps, size=25, mode="nearest")
    is_break = (time_steps > MAX_GAP_S) | (np.abs(step - local_rate * time_steps) > 2 * np.pi * CYCLE_SLIP_CYCLES)
    edges = np.concatenate([[0], np.flatnonzero(is_break) + 1, [common.size]])
    detrended = np.full(common.size, np.nan)
    sos = butterworth("high", 1 / period)
    for start, stop in zip(edges[:-1], edges[1:]):
        if stop - start < INDEX_WINDOW_S / period:
            continue
        stretch_times = common_times[start:stop] - common_times[start]
        polynomial = np.polyfit(stretch_times, difference[start:stop], 3)  # geometry
        residual = difference[start:stop] - np.polyval(polynomial, stretch_times)
        detrended[start:stop] = filter_on_grid(stretch_times, residual, sos, period)  # across short gaps too
    series = []
    for start in window_starts(common_times[0], common_times[-1] + period, window_step):
        in_window = np.isfinite(detrended) & (common_times >= start) & (common_times < start + INDEX_WINDOW_S)
        if in_window.sum() >= MIN_VALID_FRACTION * INDEX_WINDOW_S / period:
            series.append((float(start), float(np.std(detrended[in_window]))))
    return series


# ---------------------------------------------------------------------------------------- severity class
def severity_class(sliding_s4):
    """Highest class whose lower S4 threshold is exceeded for PERSISTENCE_S consecutive seconds of sliding_s4
    ([(window start [s], S4)] of one satellite and band, masked windows already left out)."""
    reached = SEVERITY_CLASSES[0][0]
    for name, threshold in SEVERITY_CLASSES[1:]:
        run_length, previous_start = 0, None
        for start, s4 in sliding_s4:
            is_consecutive = previous_start is not None and start - previous_start <= SLIDING_STEP_S + 1e-6
            run_length = (run_length + 1 if is_consecutive else 1) if s4 > threshold else 0
            previous_start = start if s4 > threshold else None
            if run_length * SLIDING_STEP_S >= PERSISTENCE_S:
                reached = name
                break
    return reached


def class_rank(name):
    return [class_name for class_name, _ in SEVERITY_CLASSES].index(name)


# ---------------------------------------------------------------------------------------------------- main
def process_run(run_dir):
    """(run title, [{band, satellite, windows: [{start_s, S4, sigma_phi_rad, CN0_dB_Hz, elevation_deg}],
    curve: {time_s, S4, sigma_phi_rad, is_classified}, class, is_phase_reference, ...}]) of one GNSS-SDR run."""
    _, conf = conf_values(run_dir)
    bands = bands_of(conf)
    sample_rate = float(conf.get("GNSS-SDR.internal_fs_sps", 0))
    observables = load_run_observables(run_dir, bands)
    elevation = elevation_function(run_dir, observables)
    phases = carrier_phases(observables, bands) if observables is not None else {}
    references = reference_satellites(phases, elevation) if phases else {}
    constellation = "Galileo" if bands and bands[0][0] in GALILEO_BANDS else "GPS"
    run_title = f"{constellation} " + " + ".join(BAND_LABEL[band] for band, _, _ in bands)
    results = []
    for (band, prn), dumps in sorted(load_tracking(run_dir).items()):
        intensity_data = signal_intensity(dumps, sample_rate)
        if intensity_data is None:
            continue
        coherent_time = ABS_P_COHERENT_TIME_S.get(band, intensity_data[3])
        # Galileo PRNs as E11, beside GPS PRN numbers
        label = f"E{prn:02d}" if band in GALILEO_BANDS else f"G{prn:02d}"
        reference = references.get(band)
        has_sigma_phi = (band, prn) in phases and reference is not None and reference != prn

        def sigma_phi_by_start(step):
            if not has_sigma_phi:
                return {}
            return dict(sigma_phi_series(*phases[(band, prn)], *phases[(band, reference)], observables["period"], step))

        sigma_phi = sigma_phi_by_start(INDEX_WINDOW_S)
        windows = []
        for start, s4, cn0 in s4_series(intensity_data, coherent_time, INDEX_WINDOW_S):
            windows.append({"start_s": start, "S4": round(s4, 4),
                            "sigma_phi_rad": round(sigma_phi[start], 4) if start in sigma_phi else None,
                            "CN0_dB_Hz": round(cn0, 1), "elevation_deg": elevation(prn, start + INDEX_WINDOW_S / 2)})
        # sliding windows: the curves, and the class from the windows above the elevation and C/N0 masks
        sliding_sigma_phi = sigma_phi_by_start(SLIDING_STEP_S)
        curve = {"time_s": [], "S4": [], "sigma_phi_rad": [], "is_classified": []}
        for start, s4, cn0 in s4_series(intensity_data, coherent_time, SLIDING_STEP_S):
            satellite_elevation = elevation(prn, start + INDEX_WINDOW_S / 2)
            curve["time_s"].append(start + INDEX_WINDOW_S / 2)  # window centre
            curve["S4"].append(round(s4, 4))
            curve["sigma_phi_rad"].append(round(sliding_sigma_phi[start], 4) if start in sliding_sigma_phi else None)
            curve["is_classified"].append(satellite_elevation is not None and satellite_elevation >= ELEVATION_MASK_DEG
                                          and cn0 >= CN0_MASK_DB_HZ)
        sliding = [(time - INDEX_WINDOW_S / 2, s4)
                   for time, s4, is_classified in zip(curve["time_s"], curve["S4"], curve["is_classified"])
                   if is_classified]
        results.append({"band": BAND_LABEL[band], "satellite": label, "windows": windows, "curve": curve,
                        "output_period_ms": round(intensity_data[3] * 1e3, 1),
                        "outputs_per_block": int(intensity_data[4]),
                        "is_phase_reference": bool(reference == prn), "is_classified": bool(sliding),
                        "class": severity_class(sliding)})
    return run_title, results


def refresh_sigma_phi(run_dir, satellites):
    """Recompute sigma_phi (60-s windows and sliding curve) of satellites, as saved in a scintillation.json, from the
    run's observables, which systemd/x310-record.sh keeps (unlike the tracking dumps S4 needs). The class depends on
    S4 only and stays as saved. Returns satellites unchanged without observables."""
    _, conf = conf_values(run_dir)
    bands = bands_of(conf)
    observables = load_run_observables(run_dir, bands)
    if observables is None:
        return satellites
    phases = carrier_phases(observables, bands)
    references = reference_satellites(phases, elevation_function(run_dir, observables)) if phases else {}
    band_of_label = {label: band for band, label in BAND_LABEL.items() if band in references}
    for satellite in satellites:
        band = band_of_label.get(satellite["band"])
        prn = int(satellite["satellite"][1:])
        reference = references.get(band)
        satellite["is_phase_reference"] = bool(reference == prn)
        has_sigma_phi = (band, prn) in phases and reference is not None and reference != prn

        def sigma_phi_by_start(step):
            if not has_sigma_phi:
                return {}
            return dict(sigma_phi_series(*phases[(band, prn)], *phases[(band, reference)], observables["period"], step))

        windows_sigma_phi, sliding_sigma_phi = sigma_phi_by_start(INDEX_WINDOW_S), sigma_phi_by_start(SLIDING_STEP_S)
        for window in satellite["windows"]:
            value = windows_sigma_phi.get(window["start_s"])
            window["sigma_phi_rad"] = None if value is None else round(value, 4)
        curve = satellite["curve"]
        curve["sigma_phi_rad"] = [None if (value := sliding_sigma_phi.get(time - INDEX_WINDOW_S / 2)) is None
                                  else round(value, 4) for time in curve["time_s"]]
    return satellites


def run_class(satellites):
    """Highest class of the classified satellites; None (unknown) when none could be classified (no tracking dumps,
    or none above the masks). report_lib.roll_temporary_window deletes an unknown recording like a "no scintillation"
    one when it leaves the 15-day window."""
    return max((s["class"] for s in satellites if s["is_classified"]), key=class_rank, default=None)


# ---------------------------------------------------------------------------------------------------- report
def scintillation_figure(satellites, start_utc, duration):
    """S4 (top row) and sigma_phi (bottom row) versus the local clock time, one column per band, one colour per satellite: solid
    where the window counts for the class, dotted where the satellite is below the elevation or C/N0 mask."""
    bands = list(dict.fromkeys(s["band"] for s in satellites))
    # constrained layout: it makes room for the legends below the axes while keeping the subplots close together
    fig, axes = plt.subplots(2, len(bands), figsize=(FIG_W, 4.2), squeeze=False, sharex=True, layout="constrained")
    fig.get_layout_engine().set(w_pad=0.02, h_pad=0.02, wspace=0.02, hspace=0.02)
    for column, band in enumerate(bands):
        s4_axis, sigma_phi_axis = axes[0, column], axes[1, column]
        for satellite in (s for s in satellites if s["band"] == band):
            curve = satellite["curve"]
            if not curve["time_s"]:
                continue
            times = np.asarray(curve["time_s"])
            is_classified = np.asarray(curve["is_classified"])
            sigma_phi = np.array([np.nan if v is None else v for v in curve["sigma_phi_rad"]])
            label = satellite["satellite"] + (" (ref.)" if satellite["is_phase_reference"] else "")
            line, = s4_axis.plot(times, np.where(is_classified, curve["S4"], np.nan), lw=0.8, label=label)
            color = line.get_color()
            s4_axis.plot(times, np.where(is_classified, np.nan, curve["S4"]), ":", lw=0.8, color=color)
            sigma_phi_axis.plot(times, np.where(is_classified, sigma_phi, np.nan), lw=0.8, color=color)
            sigma_phi_axis.plot(times, np.where(is_classified, np.nan, sigma_phi), ":", lw=0.8, color=color)
        for name, threshold in SEVERITY_CLASSES[1:]:
            s4_axis.axhline(threshold, ls="--", lw=0.6, color="gray")
            s4_axis.annotate(name, (1, threshold), xycoords=("axes fraction", "data"), xytext=(-2, 2),
                             textcoords="offset points", ha="right", fontsize=5, color="gray")
        s4_axis.set(title=band, ylabel="$S_4$", ylim=(0, max(0.6, s4_axis.get_ylim()[1])))
        sigma_phi_axis.set(xlabel=CLOCK_LABEL, ylabel="$\\sigma_\\phi$ [rad]")
        sigma_phi_axis.set_ylim(bottom=0)
        # below the column, outside the axes: inside them it hid the curves
        handles, labels = s4_axis.get_legend_handles_labels()
        sigma_phi_axis.legend(handles, labels, fontsize=5, ncol=3, title="satellite", title_fontsize=5,
                              loc="upper center", bbox_to_anchor=(0.5, -0.24), frameon=False)
    clock_time_axis(axes, start_utc, duration)
    return fig


def write_report(out, tex_root, tag, run_title, satellites, start_utc, duration):
    """scintillation[_<tag>].tex (the figure and the run's class) and its figure, in out."""
    figure_path = out / (f"{tag}_scintillation.{FIG_FORMAT}" if tag else f"scintillation.{FIG_FORMAT}")
    tex_path = out / (f"scintillation_{tag}.tex" if tag else "scintillation.tex")
    lines = [f"\\paragraph[{run_title}]{{{run_title}.}}"]  # the PDF bookmark without the dot
    if not any(s["curve"]["time_s"] for s in satellites):
        lines.append("\\textit{Not produced: no satellite tracked long enough for a 60-s index.}")
    else:
        fig = scintillation_figure(satellites, start_utc, duration)
        fig.savefig(figure_path, dpi=FIG_DPI, pil_kwargs={"quality": FIG_JPEG_QUALITY, "optimize": True,
                                                          "progressive": True})
        plt.close(fig)
        figure_reference = figure_path.relative_to(tex_root).as_posix()
        recording_class = run_class(satellites)
        # the class first: a run-in \paragraph heading is typeset with the text that follows it, after any [H] figure
        lines += [f"Severity class of this run: \\textbf{{{recording_class or 'unknown'}}}"
                  + ("" if recording_class else " (no satellite above the masks)") + ".",
                  r"\begin{figure}[H]", r"  \centering", f"  \\includegraphics[width=\\linewidth]{{{figure_reference}}}",
                  f"  \\caption{{Scintillation indices of the {run_title} run versus the "
                  f"{local_time_label(start_utc).replace(chr(0x2212), '$-$').removesuffix(')')}; "
                  f"centre of the 60-s window, "
                  f"stepped by 1~s): amplitude $S_4$ (top; dashed: the moderate and strong class thresholds) and "
                  f"phase $\\sigma_\\phi$ (bottom, relative to the band's phase reference satellite, ref., which has "
                  f"none). Solid: windows that count for the severity class (elevation $\\geq "
                  f"{ELEVATION_MASK_DEG:.0f}^\\circ$, C/N$_0 \\geq {CN0_MASK_DB_HZ:.0f}$~dB-Hz); dotted: masked.}}",
                  r"\end{figure}"]
    tex_path.write_text("\n".join(lines) + "\n")
    return tex_path


def main():
    args = parse_args()
    name = args.run_dir.name.removesuffix(f"_{args.tag}") if args.tag else args.run_dir.name
    out = args.out or args.tex_root / "gnss_sdr" / name
    out.mkdir(parents=True, exist_ok=True)
    start_utc, duration = start_of_recording(args.recording, args.run_dir.name)
    json_path = out / (f"scintillation_{args.tag}.json" if args.tag else "scintillation.json")
    if args.from_json:
        saved = json.loads(json_path.read_text())
        run_title, satellites = saved["title"], refresh_sigma_phi(args.run_dir, saved["satellites"])
    else:
        run_title, satellites = process_run(args.run_dir)
    recording_class = run_class(satellites)
    json_path.write_text(json.dumps({"run": args.run_dir.name, "title": run_title, "class": recording_class,
                                     "start_utc": start_utc.isoformat(), "satellites": satellites}, indent=1))
    tex_path = write_report(out, args.tex_root, args.tag, run_title, satellites, start_utc, duration)

    print(f"{'band':7} {'sat':4} {'K':>2} {'class':16} 60-s windows: S4 / sigma_phi [rad] / C/N0 [dB-Hz] / elev [deg]")
    for s in satellites:
        cells = " | ".join(
            f"{w['S4']:.2f} / {'--' if w['sigma_phi_rad'] is None else format(w['sigma_phi_rad'], '.2f')} / "
            f"{w['CN0_dB_Hz']:.0f} / {'--' if w['elevation_deg'] is None else format(w['elevation_deg'], '.0f')}"
            for w in s["windows"])
        marks = (" (phase ref.)" if s["is_phase_reference"] else "") + ("" if s["is_classified"] else " (masked)")
        print(f"{s['band']:7} {s['satellite']:4} {s['outputs_per_block']:>2} {s['class']:16} {cells}{marks}")
    print(f"run class: {recording_class or 'unknown (no satellite above the masks with tracking dumps)'}"
          f"  ->  wrote {json_path}, {tex_path}")


if __name__ == "__main__":
    main()
