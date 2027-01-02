# Ionospheric Scintillation Monitoring with the USRP X310

[![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.25143128.svg)](https://doi.org/10.5281/zenodo.25143128)

An automated station that records raw GNSS signals with an Ettus **USRP X310 + TwinRX** in São José dos Campos, SP, Brazil, at the GPS/GNSS Laboratory of the Aeronautics Institute of Technology (ITA). The station is close to the southern crest of the equatorial ionization anomaly.

Every evening, in the post-sunset hours when equatorial plasma bubbles cause scintillation, the station records 5-minute raw I/Q snapshots of several GNSS bands. It processes them with the [GNSS-SDR](https://gnss-sdr.org) software receiver, computes the amplitude ($S_4$) and phase ($\sigma_\phi$) scintillation indices, and keeps the raw data permanently only when it shows moderate or strong scintillation. A LaTeX report ([`report/main.pdf`](report/main.pdf)) is updated after the day's recordings, and is sent by WhatsApp every 5 days if the 5-day window holds scintillation.

## Station architecture

```mermaid
flowchart LR
    ant[GNSS antenna<br/>surveyed position] --> x310[USRP X310<br/>2x TwinRX]
    ref[10 MHz reference] --> x310
    x310 -- "1 GbE, 192.168.10.2" --> host[Linux host]
    host -- "staging/ (local disk)" --> nas[(NAS<br/>recordings/)]
    nas --> gnss[GNSS-SDR<br/>acquisition to PVT]
    gnss --> scint[S4 / sigma_phi<br/>severity class]
    scint --> report[LaTeX report<br/>report/main.pdf]
    report -- "every 5 days,<br/>if scintillation" --> wa[WhatsApp<br/>OpenWA gateway]
    scint -- "moderate / strong" --> perm[(NAS<br/>recordings/scint_corrupted)]
```

**Hardware.** One GNSS antenna feeds the two TwinRX channels of the X310 (RX0 and RX1), which is disciplined by an external 10 MHz reference. The X310 is connected to the host over 1 Gigabit Ethernet, and the recordings are stored on a NAS mounted at `/mnt/nas`, which `recordings/` links to.

**Daily routine** ([`systemd/x310-record.sh`](systemd/x310-record.sh), started every 15 min between 21:00 and 23:00 local time):

1. Checks that the USRP answers (`uhd_find_devices`), and makes at most six 5-min recordings a day, 15 min apart, alternating two band combinations:

   | Recording | Channel 0 | Channel 1 | Format | GNSS-SDR runs |
   |---|---|---|---|---|
   | RC0, RC2, RC4 | L1/E1, 4 MS/s | L5/E5a, 20 MS/s | 8-bit (`ci8`) | GPS L1 C/A + L5, Galileo E1 + E5a |
   | RC1, RC3, RC5 | L1/E1, 4 MS/s | L2, 4 MS/s | 16-bit (`ci16_le`) | GPS L1 C/A + L2C + Galileo E1 |

2. Records to the local `staging/` folder, then packs the two channels into one [SigMF](https://sigmf.org) archive (`<name>.sigmf`) on the NAS, and queues it for processing.

**Processing** ([`systemd/x310-process.sh`](systemd/x310-process.sh), started after the day's last recording, or at 23:05 when fewer were made). GNSS-SDR takes about 20 min per recording, longer than the 15-min gap, so it never runs while recording:

3. Processes every queued recording with GNSS-SDR ([`run_gnss_sdr.sh`](run_gnss_sdr.sh)) and turns every receiver stage into figures and tables ([`gnss_sdr_out2tex.py`](gnss_sdr_out2tex.py)). It also computes a dual-frequency ionosphere-free position ([`gnss_spp_lib.py`](gnss_spp_lib.py)) and the scintillation indices ([`scintillation_lib.py`](scintillation_lib.py)).
4. Adds all of them to the report and recompiles it once ([`update_report.py`](update_report.py)), then commits and pushes the report once.

**Scintillation classes.** $S_4$ is computed over a sliding 60-s window, for satellites above 30° elevation with C/N₀ ≥ 37 dB-Hz. A recording is **moderate** ($S_4 > 0.2$) or **strong** ($S_4 > 0.5$) when one of its satellites stays above the threshold for 30 s; otherwise it has **no scintillation**, or is **unknown** if no satellite could be classified. Part II of the report describes the method.

**Storage.** The report's "Temporary GNSS data" part holds up to 5 recording days. When a 6th day arrives, the 5 days already there leave it, so the part is emptied every 5 days (by 5 days or more at once if several days were pending). The leaving recordings are handled by class:
- **moderate or strong:** the archive is moved to `recordings/scint_corrupted/`, and its metadata and scintillation indices to the report's "Permanent scintillating data" part;
- **no scintillation or unknown:** the archive is **deleted** from the NAS.

## Repository layout

| Path | Purpose |
|---|---|
| [`x310usrp_record.py`](x310usrp_record.py) | records the TwinRX channels to SigMF |
| [`run_gnss_sdr.sh`](run_gnss_sdr.sh), `*.conf` | runs GNSS-SDR on a recording, with one configuration per band combination |
| [`gnss_sdr_out2tex.py`](gnss_sdr_out2tex.py) | figures and tables of every receiver stage |
| [`gnss_spp_lib.py`](gnss_spp_lib.py) | single-point positioning (L1-only or ionosphere-free) from GNSS-SDR's observables |
| [`scintillation_lib.py`](scintillation_lib.py) | $S_4$, $\sigma_\phi$ and the severity class of a GNSS-SDR run |
| [`report_lib.py`](report_lib.py), [`update_report.py`](update_report.py) | builds the LaTeX report, rolls the 5-day window, and draws the calendars |
| [`send_whatsapp_msg.py`](send_whatsapp_msg.py) | 5-day WhatsApp digest with the report PDF |
| [`systemd/`](systemd/) | services and timers of the station |
| [`report/`](report/) | the report (`main.tex`, `main.pdf`) and its generated results (`gnss_sdr/<name>/`) |
| [`instructions/`](instructions/) | guide to configuring the X310 + TwinRX on Ubuntu |

## Installation

Tested on Ubuntu 26.04: the system's UHD 4.9 and GNU Radio 3.10.12 for GNSS-SDR and the UHD tools, and UHD 4.6 + Python 3.12 for the Python code (step 3).

1. **System packages:** the UHD tools, GNSS-SDR 0.0.20, and TeX Live for the report.
   ```bash
   sudo apt install uhd-host gnss-sdr texlive-full biber
   sudo uhd_images_downloader
   ```
   An older GNSS-SDR, gr-osmosdr or UHD built from source and left in `/usr/local` is loaded first and can stop the apt packages from starting: remove it (`ldd $(which gnss-sdr) | grep /usr/local` should print nothing).

2. **Network:** give the host's Ethernet port an address on the X310's network (for example `192.168.10.1/24`), then check that `uhd_find_devices --args addr=192.168.10.2` finds it. See [`instructions/`](instructions/) for the full X310 + TwinRX setup.

3. **Python environment** with [uv](https://docs.astral.sh/uv/): Python 3.12 with **UHD 4.6**, not Ubuntu 26.04's `python3-uhd` (UHD 4.9 + Python 3.14). With UHD 4.9 + Python 3.14, receiving the two channels from two threads at the same time freezes the whole Python process, which is how `x310usrp_record.py` records. UHD 4.6 is built from source into `~/.local/uhd-4.6`, beside the system's UHD 4.9 (the X310's FPGA image works with both, nothing to reflash), and [`pyproject.toml`](pyproject.toml) installs its Python module from a local wheel. UHD 4.6 needs Boost 1.83, which Ubuntu 26.04 no longer ships, so that is built into the same prefix:
   ```bash
   P=$HOME/.local/uhd-4.6; mkdir -p ~/.local/src/uhd-4.6-build && cd ~/.local/src/uhd-4.6-build
   uv python install 3.12 && uv venv -p 3.12 $P/venv && VIRTUAL_ENV=$P/venv uv pip install "numpy<2" mako requests ruamel.yaml setuptools wheel patchelf
   # Boost 1.83
   curl -LO https://archives.boost.io/release/1.83.0/source/boost_1_83_0.tar.bz2 && tar xjf boost_1_83_0.tar.bz2 && cd boost_1_83_0
   ./bootstrap.sh --prefix=$P --with-libraries=system,thread,program_options,filesystem,serialization,chrono,date_time,atomic,regex,test
   ./b2 -j$(nproc) variant=release link=shared threading=multi cxxflags=-std=c++17 install && cd ..
   # UHD 4.6 (X300 only, with the Python API)
   git clone --depth 1 -b v4.6.0.0 https://github.com/EttusResearch/uhd.git && mkdir build && cd build
   cmake ../uhd/host -DCMAKE_INSTALL_PREFIX=$P -DBOOST_ROOT=$P -DBoost_NO_SYSTEM_PATHS=ON -DBoost_NO_BOOST_CMAKE=ON \
     -DCMAKE_POLICY_VERSION_MINIMUM=3.5 -DPYTHON_EXECUTABLE=$P/venv/bin/python -DENABLE_PYTHON_API=ON -DENABLE_X300=ON \
     -DENABLE_B100=OFF -DENABLE_B200=OFF -DENABLE_USRP1=OFF -DENABLE_USRP2=OFF -DENABLE_N300=OFF -DENABLE_N320=OFF \
     -DENABLE_E300=OFF -DENABLE_E320=OFF -DENABLE_X400=OFF -DENABLE_MPMD=OFF -DENABLE_OCTOCLOCK=OFF -DENABLE_USB=OFF \
     -DENABLE_DPDK=OFF -DENABLE_TESTS=OFF -DENABLE_MANUAL=OFF -DENABLE_DOXYGEN=OFF -DENABLE_MAN_PAGES=OFF -DENABLE_C_API=OFF
   make -j$(nproc) && make install
   # the Python module, as the wheel pyproject.toml points to (its libpyuhd finds libuhd 4.6 through RUNPATH)
   cd python && $P/venv/bin/patchelf --set-rpath $P/lib uhd/libpyuhd*.so && $P/venv/bin/python setup.py bdist_wheel
   $P/venv/bin/python -m wheel tags --python-tag cp312 --abi-tag cp312 --platform-tag linux_x86_64 --remove dist/uhd-4.6.0-*.whl
   mkdir -p $P/wheels && cp dist/uhd-4.6.0-cp312-cp312-linux_x86_64.whl $P/wheels/
   cd ~/git/usrp-x310 && uv sync && uv run python -c "import uhd, numpy; print(uhd.__file__, numpy.__version__)"
   ```

4. **Storage:** mount the NAS at `/mnt/nas` and link the recordings folder:
   ```bash
   ln -s /mnt/nas/<user>/recordings_usrp_x310_sjc recordings
   ```

5. **Station services:** the paths (repository, `uv`, NAS folder) are set in [`systemd/x310-common.sh`](systemd/x310-common.sh), the USRP address at the top of [`systemd/x310-record.sh`](systemd/x310-record.sh), and the repository path in the unit files; adapt them, then install the timers as user units (lingering keeps them running without a login):
   ```bash
   systemctl --user link "$PWD"/systemd/*.service "$PWD"/systemd/*.timer
   systemctl --user enable --now x310-record.timer x310-process.timer x310-report.timer
   loginctl enable-linger "$USER"
   ```
   The WhatsApp digest needs a running [OpenWA](https://github.com/rmyndharis/OpenWA) gateway and a `.env` file with `OPENWA_API_KEY`, `OPENWA_SESSION` and `REPORT_WHATSAPP_TO`.

## Usage

**Record** (see `--help` for every option):
```bash
uv run x310usrp_record.py --duration 60 --staging-dir staging                       # L1 + L5, 16-bit
uv run x310usrp_record.py --freq 1575.42e6 1227.6e6 --iq-rate 4e6 4e6 --name test1  # L1 + L2C
```
Each recording is one SigMF archive, `<name>.sigmf`: an uncompressed tar holding `<name>_ch<k>.sigmf-data` (interleaved I/Q, `ci16_le` by default or `ci8` with `--int8-div`) and `<name>_ch<k>.sigmf-meta` (sample rate, center frequency, gain, start time, lost samples) for each channel.

Over 1 GbE, keep the sum of the channels' rates ≲ 25 MS/s. The X310 always sends 16-bit `sc16`, so the default 4 + 20 MS/s is 96 MB/s, close to the limit. A 5-min recording takes about 29 GB at 16 bits or 14.4 GB at 8 bits. X310 rates are 200 MHz divided by an integer, so a requested rate may be adjusted; the script prints the actual value.

**Process and report:**
```bash
./run_gnss_sdr.sh --conf l1ca8bits4msps_l5_8bits20msps.conf --report recordings/<name>.sigmf
uv run gnss_sdr_out2tex.py gnss_sdr_output/<name> --recording recordings/<name>.sigmf
uv run scintillation_lib.py gnss_sdr_output/<name>
uv run update_report.py recordings/<name>.sigmf
```

**Load a channel** (after `tar -xf <name>.sigmf`):
```python
import numpy as np
iq = np.fromfile("<name>/<name>_ch0.sigmf-data", dtype=np.int16).astype(np.float32).view(np.complex64)  # ci16_le
```
```matlab
fid = fopen("<name>/<name>_ch0.sigmf-data"); raw = fread(fid, [2 Inf], "int16=>double"); fclose(fid);
iq = complex(raw(1,:), raw(2,:)).';
```
For 8-bit (`ci8`) recordings, use `np.int8` / `"int8=>double"`.

## Authors

- **Rubem Vasconcelos Pacelli**, Aeronautics Institute of Technology (ITA), São José dos Campos, Brazil

Developed at the [GPS/GNSS Laboratory of ITA](https://github.com/ita-gnss-lab), headed by Prof. Dr. Felix Antreich.

## How to cite

If you use this software or its data, please cite:

```bibtex
@software{pacelli2026usrpx310,
  author    = {Pacelli, Rubem Vasconcelos},
  title     = {Ionospheric Scintillation Monitoring with the {USRP X310}},
  year      = {2026},
  publisher = {Zenodo},
  doi       = {10.5281/zenodo.25143128},
  url       = {https://github.com/ita-gnss-lab/usrp-x310},
  license   = {MIT}
}
```

The DOI [10.5281/zenodo.25143128](https://doi.org/10.5281/zenodo.25143128) covers all versions and always resolves to the latest one. To cite a specific version, use its own DOI from the [Zenodo record](https://doi.org/10.5281/zenodo.25143128) (v1.0.0: [10.5281/zenodo.25143129](https://doi.org/10.5281/zenodo.25143129)).

## License

[MIT](LICENSE)
