# turnstile-solver-full-reversed

Cloudflare Turnstile, fully reversed — tokens without a browser, without a
solving service, and without a headless Chrome farm. Pure HTTP + a Rust
interpreter that runs the challenge itself. ~5 seconds per token, zero cost
per solve.

![how a token is minted](docs/solve-pipeline.svg)

Solves both shapes of Turnstile:

- **Widgets** — returns the `cf-turnstile` token (POST it with the login form)
- **Challenge pages** — returns the `cf_clearance` cookie

| | |
|---|---|
| One solve, idle | 4.6–6s |
| Throughput, 14 concurrent | ~70 tokens/min, one IP |
| Cost per token | $0 |
| Footprint | one 24MB binary + stdlib Python |

## Quick start

```bash
git clone https://github.com/nexus956/turnstile-solver-full-reversed
cd turnstile-solver-full-reversed
python3 api.py        # zero dependencies, stdlib only
```

```bash
curl -s 'http://localhost:6767/solve?url=https://example.com/login&sitekey=0x4AAAAAAA...'
# {"success": true, "token": "1....", "time": 5.1}
```

The solver binary ships prebuilt (`solver/challenge`, Linux x86_64, built from
the pinned source in `solver/source/`). Tokens are single-use, live ~300s,
and are bound to the page's hostname.

## API

| Route | Params | Returns |
|---|---|---|
| `GET /solve` | `url`, `sitekey` (required); `action`, `cdata`, `proxy`, `timeout` (optional) | `{"success", "token", "time"}` |
| `POST /token` | JSON body: `url`, `sitekey`, `proxy` | single token |
| `POST /tokens` | JSON body: `url`, `sitekey`, `n` (≤32), `proxy` | batch, parallel |
| `GET /health` | — | active solves, capacity |

Busy (all solve slots taken) → `429 {"success": false, "err": "server busy", "retry": true}`.
Failures return the solver's real error line (stale profile, WAF block, rotated
challenge build — each maps to a distinct message).

Every call solves fresh at request time — nothing is pre-solved, nothing
stockpiled. The response token was minted for your call.

## Solving challenge pages (cf_clearance)

`api.py` mints widget tokens. For hosts Cloudflare walls behind its
interstitial page, run the binary directly — same `--solve`, no `--sitekey`:

```bash
cd solver
./challenge --page https://example.com/ new-dir --solve --fingerprint profiles/safari-26-ios.json
# cf_clearance=<value>
```

The solver picks the shape by itself: `--sitekey` solves that widget and
prints the `1...` token; without it, a challenge page gets cleared and the
clearance prints as `cf_clearance=<value>`. The two shapes are distinct —
a challenge page in place of a named widget fails the session, and so does
the reverse.

A clearance is bound to the IP that solved it and to the profile's user
agent — replay the cookie with the same UA, or Cloudflare drops it. With
`--proxy` the clearance binds to the proxy's IP, not yours. The output
directory must be new or empty; the session's artifacts, including the
clearance form the solve submits, land in it.

Full command surface of the binary:

```
challenge --page <page-url> <output-directory> --fingerprint <fingerprint.json>
challenge --page <page-url> <output-directory> --solve --fingerprint <fingerprint.json>
          [--sitekey <key>] [--action <action>] [--cdata <cdata>]
          [--blank-page] [--proxy <url>] [--trust-ca <cert.pem>]
```

Without `--solve`, the same command records the raw challenge payloads to
the output directory — the capture side of the re-recording loop below.

## Numbers

Measured, single machine (12 cores / 7GB), one IP:

| Metric | Value |
|---|---|
| One on-demand solve | 4.0–5.5s (idle), ~9–13s under full load |
| Throughput, 14 concurrent | ~70 tokens/min |
| Batch of 50 | 49/50 in 43s (1 transient, retry-class) |
| RAM per solve | ~205MB |
| Cost per token | $0 |

For comparison: commercial solving services run browser farms at 15–30s per
Turnstile token at ~$2–3 per thousand.

### Where the time goes

Set `CFSOLVE_PROFILE=1` on the solver binary for per-phase timings. A typical
idle solve (~2.5s CPU, one IP):

| Phase | Cost |
|---|---|
| Deobfuscation (`oxc` passes on ~630KB) | 0.45–0.65s |
| Stage-2 disassembly (walk + string folds) | ~1.8s |
| ↳ instruction walk (84k instructions) | ~1.0s |
| ↳ encoded-string fold (dataflow + decoders) | ~0.5s |
| Probe discovery, recognition, envelope | ~0.2s |
| Network (two to three POST round trips, 2MB stage-2 read) | 0.6–1.2s |

The walk and the folds dominate: they run the challenge's own handler
JavaScript through the in-Rust VM. That is the price of solving without a
browser — the alternative is a native handler fast-path recognized per build.


## How it works

The challenge is a Cloudflare-served JavaScript program whose job is to prove
"real browser". This tool reverses each layer instead of running one — the
figure above is the whole pipeline:

1. **TLS impersonation** — the HTTP client (patched `wreq` over BoringSSL)
   presents Safari's exact ClientHello, HTTP/2 frames, and headers.
2. **Deobfuscation** — the ~640KB obfuscated challenge script is unwound with
   `oxc` (AST parsing, constant folding, control-flow recovery).
3. **Virtual machine** — the stage-2 program (~2.1MB served after the first
   POST) is interpreted by an in-Rust VM that executes its probes.
4. **Recorded answers** — a profile (`solver/profiles/safari-26-ios.json`)
   holds the device's recorded probe answers, so fingerprint probes return
   Safari-on-iOS values without a device.
5. **Interaction path** — when the challenge demands the checkbox round, the
   proof worker is answered and the third POST completes the token.

The session is two to three POST round trips total. No browser, no JS engine,
no display.

## Building the solver

Requires the Rust version pinned in `rust-toolchain.toml` (1.98.0), CMake, a
C/C++ compiler, and libclang (BoringSSL build). `vendor/` carries patched
`btls-sys`, `wreq`, and `http2` — the patches add the ClientHello extensions
current Chrome/Safari send; Cargo reads them via the `[patch.crates-io]`
section, so build from this tree as-is:

```bash
cd solver/source
cargo build --release --bin challenge
cp target/release/challenge ../challenge
```

~4 minutes on a modern box.

### Profiles and re-recording

Each profile impersonates a browser and carries recorded answers to the
challenge's probes. When Cloudflare rotates the challenge build, both the
stage-2 reference and the probe answers need re-recording — run the upstream
capture proxy (`solver/source/scripts/`, `examples/`) with a real browser to
harvest a fresh session. The upstream project tracks these rotations closely;
pull and rebuild when solves start failing with a challenge-build error.

## Environment

| Var | Default | Meaning |
|---|---|---|
| `PORT` | 6767 | listen port |
| `BIND` | 127.0.0.1 | set `0.0.0.0` to expose (no auth layer — keep it local or firewall it) |
| `MAX_ACTIVE` | 16 | concurrent solve cap; ~205MB each, so size to free RAM |
| `CFSOLVE_PROFILE` | unset | solver binary only: set to print per-phase timings to stderr |

`--proxy` per request takes `http://`, `https://`, `socks5://`, `socks5h://`
with credentials in the URL.

## Repository layout

```
turnstile-solver-full-reversed/
├── api.py              HTTP API — stdlib Python, zero deps
├── README.md
└── solver/
    ├── challenge       prebuilt solver binary (Linux x86_64)
    ├── profiles/       Safari-on-iOS fingerprint + recorded probe answers
    └── source/         full Rust source of the solver + patched vendor deps
```

