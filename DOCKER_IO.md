# Docker Input / Output Reference

This document describes exactly what the Docker container ([Dockerfile](Dockerfile)) reads,
what it writes, and how `config.json` values map onto the underlying **kspir** C++ benchmark
binary (`test-pir`), which implements the CCS'24 paper "Faster FHE-Based Single-Server PIR."
The container's entrypoint is [wrapper.py](wrapper.py); it wraps the compiled binary at
`/app/build/tests/test-pir` (built from [tests/test-pir.cpp](tests/test-pir.cpp)).

## How it runs

```
docker run --rm -v /path/to/shared_volume:/benchmark <image>
```

- **Input** is read from `/benchmark/config.json` (inside the container).
- **Output** is written to `/benchmark/results.json` (inside the container).
- Mount a host directory (e.g. [shared_volume/](shared_volume/)) to `/benchmark` to pass a
  config in and get results out.
- Optional environment variables (set at `docker run` time, not via config.json):
  - `KSPIR_TRIALS` — number of independent end-to-end trials to run (default `5`; the
    checked-in `results.json` example was produced with `KSPIR_TRIALS=3`).
- Build-time-only argument (affects binary behavior, not runtime config):
  - `--build-arg MARCH=x86-64-v3` (default) vs `--build-arg MARCH=native`. This selects the
    SIMD dispatch path compiled into `src/crt.cpp` (`__AVX512F__` vs `__AVX2__` vs scalar) —
    see "SIMD / architecture" below. It cannot be changed at container-run time.

## Input: `config.json`

```json
{
  "database":  { "num_records": 32768, "record_bytes": 8192 },
  "crypto":    { "lattice_dimension": 4096 },
  "benchmark": { "mode": "single", "batch_size": 1 }
}
```

| Key | Required | Used? | Description |
|---|---|---|---|
| `database.num_records` | No (defaults to `2048`) | ✅ **Yes, but re-derived, not passed through** | Read in `wrapper.py` as `db.get("num_records", RECORDS_PER_R)`, then converted to the *packing number* `r = round_to_pow2(num_records / 2048)`, clamped to `[1, 4096]`. `r` is what actually reaches the binary, via the `KSPIR_R` env var, which the Dockerfile patches into `tests/test-pir.cpp` (`sed` replaces `int32_t r = 16;` with `getenv("KSPIR_R")`-driven code — see "Verified against source" below). Effective DB size reported back is `effective_records = r * 2048` entries of 8192 B each; if this differs from the requested `num_records` a note is added (e.g. `32768` → `r=16` → `32768` entries = 256 MB, an exact match in the shipped example). |
| `database.record_bytes` | No | ❌ **Not forwarded — fixed at 8192** | Record size is hardwired to 8 KB by the compile-time ring dimension `N=4096` (`src/params.h`) and 16-bit plaintext packing (`Pbits` = 16, also in `params.h`). Any value you set is only echoed back in `unmapped_parameters.record_bytes.note`, with a mismatch warning if it isn't `8192` or `null`. |
| `crypto.lattice_dimension` | No | ❌ **Not forwarded — fixed at 4096** | `N` is a C preprocessor macro in `src/params.h` (`#define N 4096` under the `SECURITY` guard, which is defined). Changing it needs new precomputed NTT/CRT constants (`bNinv`, `bsgsDelta`, `bsgsp`, etc., all hardcoded per-`N` in `params.h`) and a full rebuild — there's no runtime knob. `wrapper.py` reads the value only to report a mismatch note if it isn't `4096`. |
| `benchmark.mode` | No (defaults to `"single"`) | ⚠️ **Read, but has no effect other than a note** | If `mode == "batch"`, a note is appended saying batch was requested but not supported and the run proceeded as single-record. kspir's `test-pir` binary has no batch code path at all — it always retrieves exactly one record (see `tests/test-pir.cpp`: single `target_col`/`target_packing`). No env var or CLI flag exists to change this. |
| `benchmark.batch_size` | No (defaults to `1`) | ❌ **Not forwarded** | Read and echoed into `unmapped_parameters.batch_size`, never passed to the binary. Any value has zero effect on the run. |

**No network parameters exist or are needed.** `test-pir` runs client and server logic
in-process in a single binary; there are no sockets, ports, or protocol settings to configure.

### What actually reaches the binary

Only one environment variable is derived from your config and passed to `test-pir`:

```
KSPIR_R = round_to_nearest_power_of_two(num_records / 2048), clamped to [1, 4096]
```

This works only because the Dockerfile **patches the source at build time** (`sed` in the
`RUN` step) to replace the originally-hardcoded `int32_t r = 16;` in
`tests/test-pir.cpp` with a `getenv("KSPIR_R")`-driven value. Every other scheme parameter
(`N`, `Pbits`, `mod`, `bigMod`, `Delta`, `Bg`, `bsgsp`, BSGS `N1`/`N2`, the RGSW gadget base
`0x01 << 20` / `0x01 << 18`, thread count `THREADS_NUM=16`) is a compile-time C++ constant in
`src/params.h` or a literal inside `tests/test-pir.cpp`, not read from config or env at all.

### Gotchas

- **Rounding is geometric, not "round up."** `num_records` is divided by 2048 and rounded to
  the *nearest* power of two (`nearest_power_of_two()` in `wrapper.py`), not the next one at
  or above the request. A request of `num_records=24576` (→ raw `r=12`) rounds down to `r=8`,
  not up to `r=16`, because 12 is closer to 8 than to 16 on a ratio basis. Always check the
  `notes` array in `results.json` for the actual effective database size.
- **`r` is clamped silently at the edges**: request `num_records` below `2048` and you still
  get `r=1` (2048 entries / 16 MB); request something enormous and `r` clamps at `4096`
  (8M entries / 64 GB) — no error, just a note.
- **`lattice_dimension` and `record_bytes` accept any value with no validation error** — they
  are simply ignored, with only a soft note in `unmapped_parameters` if the value you supplied
  doesn't match the built-in constant. There is no hard failure/rejection path for
  contradictory config.
- **SIMD/architecture is fixed at image-build time**, not per-run. The AVX2 vs AVX-512 code
  path in `src/crt.cpp` (`#if defined(__AVX512F__)` / `#elif defined(__AVX2__)`, confirmed at
  lines 9, 14, 417, 504, 660, 769) is selected by the `MARCH` build arg baked into the image,
  and cannot be changed via `config.json` or an env var at `docker run` time. Running an
  AVX-512 build under Rosetta 2 crashes with SIGILL; `wrapper.py` detects negative return
  codes and adds a hint about rebuilding with `MARCH=x86-64-v3`.
- **`test-pir` has no JSON-output or machine-readable flag.** `wrapper.py` parses its stdout
  with regexes (`RE_SETUP`, `RE_QUERY`, `RE_ANSWER`, `RE_DECRYPT`, `RE_OK`). If the binary's
  printed strings ever change, parsing silently returns `None` for that phase rather than
  erroring (except `server_answer`, whose absence causes a hard `write_error_and_exit`).
- **Units are mixed at the source and normalized in the wrapper**: `test-pir` prints setup
  time in **ms** but query/answer/decrypt in **µs**; `wrapper.py` converts everything to ms
  before writing `results.json` (`parse_trial()`, scale `1e-3` for the µs-denominated lines).

### Verified against source

- `src/params.h`: `#define N 4096` (under `#ifdef SECURITY`, which is defined) — confirms
  `lattice_dimension` is fixed at 4096, not runtime-configurable.
- `tests/test-pir.cpp`: `int32_t r = 16;` — confirms this is the exact line the Dockerfile's
  `sed` patches to read `KSPIR_R`; comments in the same file (`r = 16 : 256 MB`,
  `"total database size " << 16 * r << " MB"`) confirm the 8 KB/entry, `r * (N/2)`-entries
  math `wrapper.py` relies on.
- `CMakeLists.txt`: `set(CMAKE_CXX_FLAGS_RELEASE "... -march=native")` — confirms the
  Dockerfile's claim that it must patch this line (via `sed`) to avoid an illegal-instruction
  crash under Rosetta/non-native hosts.
- `src/crt.cpp` lines 9, 14, 417, 504, 660, 769: `#if defined(__AVX512F__)` /
  `#elif defined(__AVX2__)` — confirms the compile-time (not runtime) SIMD dispatch.

## Output: `results.json`

```json
{
  "scheme": "kspir (Faster FHE-Based Single-Server PIR)",
  "variant": null,
  "parameters_echo": { ... your config.json, verbatim ... },
  "phases": { "setup": {...}, "client_offline_download": {...}, "query_generation": {...}, "server_answer": {...}, "client_extract": {...} },
  "communication": { "offline_download_bytes": null, "query_upload_bytes": null, "response_bytes": null },
  "unmapped_parameters": { "lattice_dimension": {...}, "record_bytes": {...}, "batch_size": {...} },
  "notes": [ "..." ]
}
```

On failure (missing/unparseable config, non-zero binary exit, or no parseable "online server
response" line), the wrapper instead writes a short `{"status": "error", ...}` document and
exits non-zero — it never leaves a partially-filled results file from a failed run.

### `phases` — per-phase measured values

| Field | Measured? | Notes |
|---|---|---|
| `setup.mean_ms` | ✅ Yes | Parsed from `"server preprocessing costs X ms"`, printed by `test-pir` around the database-sampling + BSGS-NTT + CRT-encoding loop (`tests/test-pir.cpp`, the `for (size_t k = 0; k < r; k++)` loop timed by `glapsed_prep`). This is a **real** preprocessing run, not a fake/stub — `sample_database_bsgs`, `database_tobsgsntt`, and `database_tocrt` are all actually executed for the full `r`-sized database. |
| `client_offline_download.mean_ms` | ❌ **No — always `null`** | `test-pir` generates the one-time key material (BSGS auto-keys via `AutoKeyBSGSRNS::bsgsKeyGen`, packing keys via `AutoKey::keyGen`, RGSW query key via `RGSWCiphertext::keyGen`) but **never wraps this in its own timer** — it happens between the printed "query costs" and the server-response loop, with no dedicated `std::chrono` block or stdout line for it. There is nothing for the wrapper's regex to parse, hence `null` rather than a fabricated/estimated value. |
| `query_generation.mean_ms` | ✅ Yes | Parsed from `"query costs X us"`, timing `query_bsgs_rns(...)` + `queryGsw.keyGen(...)` in `test-pir.cpp`. Real, not stubbed. |
| `server_answer.mean_ms` / `std_dev_ms` / `all_trials_ms` | ✅ Yes — the headline metric | Parsed from `"online server response costs X us"`, timing the actual `matrix_vector_mul_bsgs_rns_crt_large` (first-dimension fold) + `externalProduct` (per-packing-slot) + `packingRLWEs` (RLWE packing) loop. `std_dev_ms` is `null` if only 1 trial ran (`statistics.stdev` requires ≥2 samples). |
| `client_extract.mean_ms` | ✅ Yes | Parsed from `"decrypt costs X us"`, timing `decrypt_bsgs_total(...)` — this **is** a real decode/recover step (unlike some other PIR benchmarks that skip decode to isolate server cost). kspir's own binary always runs it; the wrapper does not skip or fake it. |

Additionally, every trial's raw stdout is checked against `RE_OK`
(`"the recovered result = [1, 2, 3"`), and `notes` records whether **all** trials
self-verified correctness (`showLargeVector` printing the recovered plaintext, which
`test-pir.cpp` seeds as `[1, 2, 3, ..., N]` at the target position). If any trial fails this
check, the note flags it, but the run is **not** aborted — check `notes` explicitly, don't
assume success from a non-error exit code alone.

**No phase in this scheme uses a "Fake"/stub setup call analogous to SimplePIR's
`FakeSetup()`.** `test-pir.cpp` has exactly one code path and it always performs real
preprocessing, real query generation, a real server answer, and a real decrypt — there is no
flag to skip any of the four measured phases. The only genuinely unmeasured phase
(`client_offline_download`) is unmeasured because the upstream binary never instrumented it,
not because the wrapper deliberately elides it.

### `communication` — always `null`

| Field | Measured? | Notes |
|---|---|---|
| `offline_download_bytes` | ❌ **No — always `null`** | `test-pir` never serializes or sizes the key material it generates. |
| `query_upload_bytes` | ❌ **No — always `null`** | Same — the BSGS/RGSW query objects are used in-process; nothing sizes their would-be wire encoding. |
| `response_bytes` | ❌ **No — always `null`** | Same. `wrapper.py`'s note states the structural size can be *inferred* (a single RLWE ciphertext ≈ `2*N*8 = 65536` bytes for `N=4096`) but this is **not measured or reported as a numeric field** — it only appears as prose in `notes`, not in `communication.response_bytes`. |

Obtaining real communication sizes would require instrumenting kspir's serialization paths
directly (they don't currently exist in this repo); it is out of scope for `wrapper.py`.

### `unmapped_parameters` — config keys that reached the wrapper but not the binary

This object exists specifically so a config value's presence in `config.json` never silently
implies it took effect. `lattice_dimension`, `record_bytes`, and `batch_size` are each echoed
here with the value you supplied and a note explaining what constant/behavior it was actually
overridden by.

## Summary: fixed vs. configurable

| Configurable via `config.json` | Fixed / not configurable |
|---|---|
| `database.num_records` (mapped to packing number `r`, geometric-rounded to nearest power of two in `[1, 4096]`) | `crypto.lattice_dimension` (always `N=4096`, compile-time macro in `src/params.h`) |
| | `database.record_bytes` (always 8192 B, derived from `N` and 16-bit plaintext packing) |
| | `benchmark.batch_size` (kspir supports single-record retrieval only) |
| | `benchmark.mode` (only cosmetic effect — a note if `"batch"` is requested; no batch path exists) |
| | RLWE/RGSW crypto parameters: `mod`, `bigMod`, `Delta`, `Bg`, `bsgsp`, `bsgsDelta`, BSGS `N1`/`N2`, RGSW gadget base — all hardcoded in `src/params.h` / `tests/test-pir.cpp` |
| | Thread count (`THREADS_NUM=16`, `src/params.h`) |
| | SIMD dispatch (AVX2 vs AVX-512), fixed at **image build time** via `--build-arg MARCH=...`, not at container run time |
| | Any network/transport setting (none exist — client and server run in one process) |
| `KSPIR_TRIALS` env var (number of end-to-end trials; not part of `config.json`) | `communication.*` fields (never measured by the underlying binary; always `null`) |
