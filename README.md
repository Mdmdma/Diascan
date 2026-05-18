# Diascan

Software suite for a 35 mm slide ("dia") scanner: Arduino-driven slide transport, tethered Sony camera capture, and RAW post-processing — all in one repo.

Status: early scaffold. No implementation yet. See [`CLAUDE.md`](CLAUDE.md) for the architecture, the tech-stack decisions, and the agent-instruction contract (every change to code must touch the nearest `CLAUDE.md`; a pre-commit hook enforces this via checksum manifests).

## Setup

```sh
# one-time
pre-commit install
```

## Run the setup UI

```sh
uv run python serve.py          # dev: hot reload (edits to src/diascan/ restart within ~1 s)
# or
uv run diascan-setup            # one-shot, no reload
```

Browser opens at http://127.0.0.1:8080. Without an Arduino plugged in the
UI runs against the in-memory stub transport.

## Updating agent instructions after a code change

```sh
python scripts/update_manifest.py
```

Then update the prose in the affected `CLAUDE.md` and commit everything together.
