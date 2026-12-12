# Check health

Check health tells a caller whether the gateway is up, whether it can see the worker's model list, and whether an unknown path is rejected.

## Sub-features

- `health-gateway` answers `GET /healthz` with an empty 200.
- `health-worker` answers `GET /health` on the mock with an empty 200.
- `health-models` answers `GET /v1/models` through the gateway with id `mock-model`.
- `health-missing` answers an unknown gateway path with 404 and `404 page not found`.

## How to get to it (user POV)

- `GET /healthz` on the gateway.
- `GET /health` on the mock worker. The gateway does not serve this path.
- `GET /v1/models` on the gateway.
- `GET /not-a-route` on the gateway.

## Driving it with adaptiveserve-verify

Preconditions:

- `doctor` exits 0 for this pair.

- **Gateway health.** Run `.cursor/skills/verify-adaptiveserve/scripts/adaptiveserve-verify health`. `GET /healthz` returns 200 and an empty body.
- **Worker health.** The same command requests `GET /health` on the mock URL from `doctor`. Status is 200 and the body is empty.
- **Model list.** The same command requests `GET /v1/models` on the gateway. Status is 200 and `data[0].id` is `mock-model`.
- **Unknown path.** The same command requests `GET /not-a-route` on the gateway. Status is 404 and the body is `404 page not found\n`.
- **Proof.** `evidence/health/verdict.txt` starts with `pass`. The directory also holds `models.json` and `not-found.body`.

## Gotchas

- `/health` on the gateway is 404. The gateway's own check is `/healthz`.
- An empty 200 is the healthy body. Do not require JSON on `/healthz`.
- `/v1/models` is proxied. A 200 from `/healthz` does not by itself prove the upstream is reachable. The models request does.
