# FastAPI backtest server

The server is a thin concurrent control plane layered on the published
`pineforge-release` image. Market data remains a host-side provider concern;
the harness sends normalized OHLCV, raw PineScript, syminfo, runtime options,
and strategy inputs to `POST /v1/backtests`.

## Endpoints

- `GET /healthz` — process liveness.
- `GET /readyz` — release tools, concurrency counters, and cache statistics.
- `POST /v1/backtests` — synchronous backtest request; concurrent HTTP requests
  execute independently up to the configured process limit.
- `GET /docs` — generated OpenAPI documentation.

Clients may supply `X-Request-ID`; otherwise the server creates one. When
`PINEFORGE_SERVER_API_KEY` is set, the backtest endpoint requires
`Authorization: Bearer <token>`. Health endpoints intentionally remain
unauthenticated for container orchestration.

The request option `trade_start_time_ms` suppresses order execution before the
given Unix-millisecond boundary while still processing every submitted bar.
The CLI harness sets this automatically when `--warmup-bars` is nonzero; direct
API clients must submit both the warmup bars and the boundary explicitly.

## Concurrency and overload behavior

Run one Uvicorn worker per container. The service owns a process-wide semaphore;
additional Uvicorn workers would multiply the configured compiler limit.
Scale horizontally with multiple containers when more capacity is required.

| Environment variable | Default | Meaning |
|---|---:|---|
| `PINEFORGE_SERVER_CONCURRENCY` | `2` in the image | simultaneous compile/backtest processes |
| `PINEFORGE_SERVER_MAX_QUEUE` | `8` in the image | admitted requests waiting for a slot |
| `PINEFORGE_SERVER_QUEUE_TIMEOUT` | `30` | seconds before a queued request returns 503 |
| `PINEFORGE_SERVER_EXECUTION_TIMEOUT` | `300` | total transpile, compile, and backtest deadline |

When running and queued capacity is full, new requests receive HTTP 429. A
transpile, compile, or engine failure returns HTTP 422 with a structured phase,
code, message, and request ID. Execution timeouts return HTTP 504.

## Compile cache

Pine source is transpiled for each request. The server hashes the generated C++
and combines that digest with the release image, engine/codegen versions,
architecture, and parity-critical compiler flags. The resulting key identifies
the compiled `.so` artifact.

This deliberately does not key compiled artifacts by Pine source: codegen
changes can alter generated C++ for identical Pine, while different Pine inputs
can theoretically produce the same translation unit. Writes are atomic and
concurrent misses for one key are deduplicated.

| Environment variable | Default | Meaning |
|---|---:|---|
| `PINEFORGE_SERVER_CACHE_DIR` | `/cache` in the image | compiled artifact directory |
| `PINEFORGE_SERVER_CACHE_MAX_ENTRIES` | `1024` | maximum retained `.so` files |
| `PINEFORGE_SERVER_CACHE_MAX_BYTES` | `2147483648` | maximum retained bytes |

Mount `/cache` as a named volume to preserve compiled strategies across server
restarts. The cache metadata returned with each result includes `key`, `hit`,
and `generated_cpp_sha256`.

## Runtime channel

The Dockerfile defaults to a semver-and-digest-pinned release image, the same as
`pineforge_data.DEFAULT_RELEASE_IMAGE`. In a checkout of this repository, this
builds the server on that default:

```bash
docker build -f docker/server.Dockerfile -t pineforge-data-server .
```

Override the image at build time for a rolling development server:

```bash
docker build -f docker/server.Dockerfile \
  --build-arg PINEFORGE_RELEASE_IMAGE=ghcr.io/pineforge-4pass/pineforge-release:latest \
  -t pineforge-data-server:rolling .
```

To reproduce results made with 1.16.0, the default of `pineforge-data` 0.4.0,
name that image and the hub commit that made it:

```bash
docker build -f docker/server.Dockerfile \
  --build-arg PINEFORGE_RELEASE_IMAGE=ghcr.io/pineforge-4pass/pineforge-release:1.16.0@sha256:64f832009f5f650a76a6cecba00baa7c3b8243b403602f573864f8ed5af34b60 \
  --build-arg PINEFORGE_HUB_COMMIT=3edd1935c0d1760017597c412be4569129c6da6b \
  -t pineforge-data-server:1.16.0 .
```

Do not use the rolling channel for reproducibility-sensitive production runs.
The cache key includes component/release identity, so a runtime upgrade cannot
reuse a compiled artifact from a different engine version.

## Deployment boundary

The server accepts CPU- and memory-intensive work. Bind it to a private network,
set an API key, enforce request-size and rate limits at the ingress, and do not
expose it directly to the public internet. The container runs as UID 10001;
deploy it with a read-only root filesystem, an executable `/tmp` tmpfs, dropped
capabilities, `no-new-privileges`, a writable cache volume, and a folder on disk
at `/var/tmp`. The engine puts there what outgrows memory and refuses a tmpfs
for it. The image declares `/var/tmp` as a volume, so `docker run` provides it;
elsewhere mount a disk folder yourself (`--mount type=volume,dst=/var/tmp`, or an
`emptyDir` in Kubernetes). A container started without `--rm` leaves that volume
behind when it is removed; `docker rm -v` takes it along.

On one computer, reachable only from there, with the default image built above:

```bash
docker run -d --read-only --tmpfs /tmp:exec --cap-drop ALL \
  --security-opt no-new-privileges -v pineforge-cache:/cache \
  -p 127.0.0.1:8000:8000 pineforge-data-server
```

`pineforge-backtest` then takes `--server-url http://127.0.0.1:8000`.

A request can carry the facts of the market in `syminfo`, in the form of the image's
market file, such as `{"syminfo": {"mintick": 0.00001}}`. Update the server together with
its clients: an older one doesn't know the field. The command then stops, for the run would
count in steps of 0.01; where the step is that, it runs and says which facts are missing.

## Release provenance

The server and local Docker runtime share the digest in
`pineforge_data.DEFAULT_RELEASE_IMAGE`. Automated dependency PRs also pin the
hub commit in the server Dockerfile. Local Docker responses report the image's
OCI revision as `runtime.hub_commit`; server responses report the corresponding
build pin. CI inspects the built server's inherited OCI labels and compares
both real concurrent backtest responses with the same manifest. A configured
image name alone cannot satisfy the release gate.

This repository distributes the package and a locally runnable Dockerfile.
There is no hosted server deployment or production database migration in the
release adapter. See [Releasing](releasing.md) for CI, receipt and rollback
behavior.
