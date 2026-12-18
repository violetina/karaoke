#!/usr/bin/env bash
# Thin shim -> flight-control's `wikibuild` (the canonical, config-driven build/publish tool).
# Kept for backward-compat (fleet-hub-split, build_docs.py, muscle memory). Registry + per-site
# quartz configs now live in flight-control: deploy/wiki-sites.yaml, deploy/docs-sites/.
exec wikibuild "${1:-all}"
