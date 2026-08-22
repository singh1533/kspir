# =============================================================================
# kspir — "Faster FHE-Based Single-Server PIR" (CCS'24)  — benchmark image
# =============================================================================
# C++/CMake project (NOT Rust), so the Rust build.rs / RUSTFLAGS SIGILL caveat
# does not apply. The analogous hazard here is the project's hardcoded
# `-march=native` in CMakeLists.txt, which we override below.
#
# SIMD dispatch in src/crt.cpp is COMPILE-TIME: __AVX512F__ -> __AVX2__ -> scalar.
#   * Build with -march=x86-64-v3 (AVX2): __AVX512F__ is undefined, the AVX2 path
#     compiles, and the binary RUNS under Rosetta 2 (which emulates AVX2 but NOT
#     AVX-512). This is the default and is Rosetta-safe.
#   * Build with -march=native on a real Ice-Lake+ host for publication runs:
#     __AVX512F__ becomes defined and the AVX-512 fast path is used.
# Force x86_64 so timings/binaries match the Linux benchmark server.
# =============================================================================
FROM --platform=linux/amd64 ubuntu:22.04

# x86 SIMD target. Default = AVX2 (Rosetta-safe). For native publication builds:
#   docker build --build-arg MARCH=native ...
ARG MARCH=x86-64-v3
ENV MARCH=${MARCH}
# Recorded so the wrapper can stamp the build target into results.json notes.
ENV KSPIR_BUILD_MARCH=${MARCH}
ENV DEBIAN_FRONTEND=noninteractive

# ---- Toolchain -------------------------------------------------------------
# build-essential -> g++/make ; clang -> /usr/bin/clang++ (CMakeLists forces it,
# README recommends clang++12+; Ubuntu 22.04 ships clang-14) ; git -> HEXL clone.
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
        cmake \
        git \
        clang \
        python3 \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# ---- Intel HEXL v1.2.5 (NTT backend the project links against) -------------
# This is a DEPENDENCY (not the scheme source), so cloning upstream is correct.
# Installed to /usr/local to match the path hardcoded in src/CMakeLists.txt.
# HEXL does RUNTIME CPU dispatch, so it is Rosetta-safe regardless of MARCH.
RUN git clone https://github.com/intel/hexl.git -b v1.2.5 --single-branch /tmp/hexl \
    && cmake -S /tmp/hexl -B /tmp/hexl/build \
        -DCMAKE_BUILD_TYPE=Release \
        -DHEXL_SHARED_LIB=OFF \
        -DHEXL_TESTING=OFF \
        -DHEXL_BENCHMARK=OFF \
        -DCMAKE_C_COMPILER=clang \
        -DCMAKE_CXX_COMPILER=clang++ \
    && cmake --build /tmp/hexl/build -j"$(nproc)" \
    && cmake --install /tmp/hexl/build \
    && rm -rf /tmp/hexl

# ---- Scheme source (LOCAL copy — may contain fixes; DO NOT git clone) -------
COPY . /app
WORKDIR /app

# Patch 1: replace the unsafe `-march=native` with the chosen x86 target and add
#          -pthread (the project uses std::thread). Applies to both DEBUG/RELEASE
#          flag lines in CMakeLists.txt.
# Patch 2: make the hardcoded packing number `r` (database scale) overridable via
#          the KSPIR_R env var so the wrapper can honor config.json:num_records.
#          getenv/atoi are already available (<stdlib.h> is included).
RUN sed -i "s/-march=native/-march=${MARCH} -pthread/g" CMakeLists.txt \
    && sed -i 's/int32_t r = 16;/int32_t r = (getenv("KSPIR_R") != nullptr) ? atoi(getenv("KSPIR_R")) : 16;/' tests/test-pir.cpp

# ---- Build (only the test-pir target) --------------------------------------
# We intentionally build ONLY test-pir: building all tests would pull in
# tests/test-avx512.cpp, whose raw _mm512 intrinsics do not compile when
# __AVX512F__ is undefined (i.e. under an AVX2 build).
RUN cmake -S . -B build \
        -DCMAKE_BUILD_TYPE=Release \
        -DCMAKE_CXX_COMPILER=clang++ \
        -DCMAKE_EXE_LINKER_FLAGS=-pthread \
    && cmake --build build --target test-pir -j"$(nproc)"

# ---- Benchmark harness -----------------------------------------------------
COPY wrapper.py /app/wrapper.py
RUN mkdir -p /benchmark

ENTRYPOINT ["python3", "/app/wrapper.py"]
