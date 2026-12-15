#!/usr/bin/env bash
# Kept for the #366 run-book: the palace-nvme-endurance pair is installed by install-system-checks.sh, which renders,
# self-checks and installs every system check (palace-nvme-smart.{service,timer} with this one). Run with sudo.
exec "$(cd "$(dirname "$0")" && pwd)/install-system-checks.sh" nvme-endurance
