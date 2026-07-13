#!/usr/bin/env python3
"""
Benchmark wrapper for kspir ("Faster FHE-Based Single-Server PIR", CCS'24).

Container contract:
    docker run --rm -v <host_dir>:/benchmark <image>
      reads  /benchmark/config.json
      writes /benchmark/results.json   (canonical schema; adapter: generic)

What kspir's `test-pir` binary exposes, and how config maps onto it:

    num_records        -> r (the "packing number"): database = r * (N/2) entries
                          of 8 KB each, N=4096 -> N/2 = 2048. So r = num_records/2048.
                          Forwarded via the KSPIR_R env var (build-time patched).
                          r is constrained to a power of two in [1, 4096]; the
                          requested num_records is rounded to the nearest valid r
                          and the adjustment is reported in notes.
    record_bytes       -> NOT forwarded. Fixed at 8192 (8 KB), determined by the
                          compile-time N=4096 and the 16-bit plaintext packing.
    lattice_dimension  -> NOT forwarded. Fixed at N=4096 (compiled into params.h;
                          changing it needs new precomputed NTT constants).
    mode / batch_size  -> NOT forwarded. kspir performs single-record retrieval
                          only; batch is not supported.

Phase mapping (binary stdout -> canonical phases):
    "server preprocessing costs X ms"     -> setup
    "query costs X us"                    -> query_generation
    "online server response costs X us"   -> server_answer   (headline metric)
    "decrypt costs X us"                  -> client_extract
    client_offline_download               -> not separately timed (null + note)

All phase times are emitted in MILLISECONDS; comm sizes (when known) in BYTES.
"""

import json
import math
import os
import re
import statistics
import subprocess
import sys

CONFIG_PATH = "/benchmark/config.json"
RESULTS_PATH = "/benchmark/results.json"
BINARY = "/app/build/tests/test-pir"

SCHEME_NAME = "kspir (Faster FHE-Based Single-Server PIR)"

# Compile-time constants baked into src/params.h.
N = 4096                       # RLWE ring / lattice dimension
RECORDS_PER_R = N // 2         # 2048 entries are added to the DB per unit of r
RECORD_BYTES = 8192            # 8 KB per entry, fixed by N and 16-bit packing
R_MIN, R_MAX = 1, N            # packing number bounds (power of two)

# Default number of independent end-to-end trials (override with KSPIR_TRIALS).
DEFAULT_TRIALS = 5

# Regexes for the four timing lines printed by test-pir.
RE_SETUP = re.compile(r"server preprocessing costs\s+([\d.]+)\s*ms")
RE_QUERY = re.compile(r"query costs\s+([\d.]+)\s*us")
RE_ANSWER = re.compile(r"online server response costs\s+([\d.]+)\s*us")
RE_DECRYPT = re.compile(r"decrypt costs\s+([\d.]+)\s*us")
RE_OK = re.compile(r"the recovered result = \[1, 2, 3")


def log(msg):
    print(f"[wrapper] {msg}", flush=True)


def nearest_power_of_two(x):
    """Round positive number x to the nearest power of two (geometric rounding)."""
    if x < 1:
        return 1
    lo = 1 << int(math.floor(math.log2(x)))
    hi = lo << 1
    return lo if (x / lo) <= (hi / x) else hi


def write_results(obj):
    with open(RESULTS_PATH, "w") as f:
        json.dump(obj, f, indent=2)
    log(f"wrote {RESULTS_PATH}")


def write_error_and_exit(config, message, details=None, code=1):
    out = {
        "scheme": SCHEME_NAME,
        "variant": None,
        "status": "error",
        "error": message,
        "details": details or {},
        "parameters_echo": config,
    }
    log(f"ERROR: {message}")
    if details:
        log(f"details: {json.dumps(details)}")
    write_results(out)
    sys.exit(code)


def run_binary_once(env, trial_idx, ntrials):
    """Run test-pir once, streaming output live (per contract) while capturing it.

    test-pir has no JSON-output flag, so we tee stdout: each line is echoed live
    for progress AND accumulated for parsing. Returns (returncode, full_output).
    """
    log(f"=== trial {trial_idx + 1}/{ntrials}: {BINARY} (KSPIR_R={env.get('KSPIR_R')}) ===")
    proc = subprocess.Popen(
        [BINARY],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    captured = []
    for line in proc.stdout:
        sys.stdout.write(line)
        sys.stdout.flush()
        captured.append(line)
    proc.wait()
    return proc.returncode, "".join(captured)


def parse_trial(text):
    """Extract phase times from one run's output. Returns dict in MILLISECONDS."""
    def first(rx, scale):
        m = rx.search(text)
        return float(m.group(1)) * scale if m else None

    return {
        "setup_ms": first(RE_SETUP, 1.0),       # already ms
        "query_ms": first(RE_QUERY, 1e-3),      # us -> ms
        "answer_ms": first(RE_ANSWER, 1e-3),    # us -> ms
        "decrypt_ms": first(RE_DECRYPT, 1e-3),  # us -> ms
        "recovered_ok": bool(RE_OK.search(text)),
    }


def mean_or_none(vals):
    vals = [v for v in vals if v is not None]
    return statistics.fmean(vals) if vals else None


def main():
    # ---- Load config -------------------------------------------------------
    if not os.path.exists(CONFIG_PATH):
        write_error_and_exit({}, f"missing input config: {CONFIG_PATH}")
    try:
        with open(CONFIG_PATH) as f:
            config = json.load(f)
    except Exception as e:  # noqa: BLE001
        write_error_and_exit({}, f"could not parse {CONFIG_PATH}: {e}")

    db = config.get("database", {}) or {}
    crypto = config.get("crypto", {}) or {}
    bench = config.get("benchmark", {}) or {}

    num_records = int(db.get("num_records", RECORDS_PER_R))
    record_bytes = db.get("record_bytes", None)
    lattice_dimension = crypto.get("lattice_dimension", None)
    mode = bench.get("mode", "single")
    batch_size = bench.get("batch_size", 1)

    notes = []

    # ---- Map num_records -> packing number r (the one honored parameter) ----
    r_raw = max(1.0, num_records / RECORDS_PER_R)
    r = nearest_power_of_two(r_raw)
    r = max(R_MIN, min(R_MAX, r))
    effective_records = r * RECORDS_PER_R
    notes.append(
        f"num_records={num_records} mapped to packing number r={r} "
        f"(r must be a power of two in [{R_MIN},{R_MAX}]; database = r*(N/2) "
        f"= {effective_records} entries of {RECORD_BYTES} B = "
        f"{effective_records * RECORD_BYTES // (1024 * 1024)} MB)."
    )
    if effective_records != num_records:
        notes.append(
            f"Requested num_records={num_records} rounded to {effective_records} "
            f"to satisfy the power-of-two packing constraint."
        )

    # ---- Record parameters that are NOT forwarded to the binary ------------
    unmapped = {}

    unmapped["lattice_dimension"] = {
        "value": lattice_dimension,
        "note": (
            f"Compiled in as N={N} (src/params.h); changing it requires new "
            f"precomputed NTT constants and a rebuild. Not forwarded."
            + ("" if lattice_dimension in (None, N)
               else f" Requested {lattice_dimension} != built-in {N}.")
        ),
    }
    unmapped["record_bytes"] = {
        "value": record_bytes,
        "note": (
            f"Record size is fixed at {RECORD_BYTES} B (8 KB), determined by N={N} "
            f"and 16-bit plaintext packing. Not forwarded."
            + ("" if record_bytes in (None, RECORD_BYTES)
               else f" Requested {record_bytes} != fixed {RECORD_BYTES}.")
        ),
    }
    unmapped["batch_size"] = {
        "value": batch_size,
        "note": (
            "kspir performs single-record retrieval only; batch is not supported. "
            f"mode={mode!r}, batch_size={batch_size} are read but not forwarded."
        ),
    }
    if mode == "batch":
        notes.append(
            "mode='batch' requested but kspir does not support batched retrieval; "
            "ran single-record."
        )

    # ---- Build environment for the binary ----------------------------------
    env = dict(os.environ)
    env["KSPIR_R"] = str(r)

    build_march = os.environ.get("KSPIR_BUILD_MARCH", "unknown")
    notes.append(
        f"Built with -march={build_march}. With x86-64-v3 (AVX2) the AVX2 code "
        f"path in src/crt.cpp is used and the binary is Rosetta-compatible; "
        f"AVX-512 is only engaged when built with a v4/native target on an "
        f"AVX-512 host."
    )

    try:
        ntrials = max(1, int(os.environ.get("KSPIR_TRIALS", DEFAULT_TRIALS)))
    except ValueError:
        ntrials = DEFAULT_TRIALS
    notes.append(
        f"{ntrials} independent end-to-end trial(s); each re-runs the full "
        f"pipeline (preprocessing + query + server answer + decrypt)."
    )

    # ---- Run trials --------------------------------------------------------
    trials = []
    for i in range(ntrials):
        rc, text = run_binary_once(env, i, ntrials)
        if rc != 0:
            details = {"exit_code": rc, "trial": i + 1, "KSPIR_R": r}
            if rc < 0:
                signum = -rc
                details["signal"] = signum
                hint = (
                    "SIGILL/SIGSEGV under Rosetta 2 typically means the binary "
                    "executed an AVX-512 instruction, which Rosetta does not "
                    "emulate. Rebuild with --build-arg MARCH=x86-64-v3 (AVX2) for "
                    "Mac/Rosetta, or run on native x86-64 with AVX-512."
                )
                if signum in (4, 11):
                    details["hint"] = hint
                log(f"binary terminated by signal {signum}. {hint}")
            write_error_and_exit(
                config,
                f"test-pir exited with code {rc} on trial {i + 1}",
                details,
                code=1,
            )
        trials.append(parse_trial(text))

    # ---- Aggregate ---------------------------------------------------------
    answer_samples = [t["answer_ms"] for t in trials if t["answer_ms"] is not None]
    if not answer_samples:
        write_error_and_exit(
            config,
            "could not parse 'online server response' timing from test-pir output",
            {"trials_parsed": trials},
        )

    server_answer = {
        "mean_ms": statistics.fmean(answer_samples),
        "std_dev_ms": statistics.stdev(answer_samples) if len(answer_samples) > 1 else None,
        "all_trials_ms": answer_samples,
        "num_trials": len(answer_samples),
        "note": "Online server response: first-dimension fold + external product + RLWE packing.",
    }

    setup_mean = mean_or_none([t["setup_ms"] for t in trials])
    query_mean = mean_or_none([t["query_ms"] for t in trials])
    extract_mean = mean_or_none([t["decrypt_ms"] for t in trials])

    all_recovered_ok = all(t["recovered_ok"] for t in trials)
    notes.append(
        "Correctness self-check: recovered result begins with [1,2,3,...] in "
        + ("all trials." if all_recovered_ok else "NOT all trials (verify run).")
    )

    phases = {
        "setup": {
            "mean_ms": setup_mean,
            "note": "Server database preprocessing (sampling + BSGS-NTT + CRT encoding).",
        },
        "client_offline_download": {
            "mean_ms": None,
            "note": (
                "Not separately timed by test-pir. The one-time key material "
                "(BSGS auto-keys, packing keys, RGSW query key) is generated but "
                "the binary neither times nor sizes its upload/download."
            ),
        },
        "query_generation": {
            "mean_ms": query_mean,
            "note": "Client builds the BSGS RNS query and the RGSW query key.",
        },
        "server_answer": server_answer,
        "client_extract": {
            "mean_ms": extract_mean,
            "note": "Client decrypts/decodes the packed RLWE response (decrypt_bsgs_total).",
        },
    }

    communication = {
        "offline_download_bytes": None,
        "query_upload_bytes": None,
        "response_bytes": None,
    }
    notes.append(
        "Communication sizes are not emitted by test-pir, so they are reported "
        "as null. Structurally the response is a single RLWE ciphertext (~2*N*8 = "
        f"{2 * N * 8} bytes for N={N}); the bulk of the upload is the one-time "
        "key-switching/packing key material. Measuring these would require "
        "instrumenting the serialization paths."
    )

    results = {
        "scheme": SCHEME_NAME,
        "variant": None,
        "parameters_echo": config,
        "phases": phases,
        "communication": communication,
        "unmapped_parameters": unmapped,
        "notes": notes,
    }
    write_results(results)
    log("done.")


if __name__ == "__main__":
    main()
