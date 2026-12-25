#!/bin/sh
# Run the existing Python worker tests against the Go binary. Needs SCRATCH, and PG_TEST_BIN_DIR for the database.
set -eu
here=$(cd "$(dirname "$0")/.." && pwd)
root=$(cd "$here/../.." && pwd)
. "$here/scripts/env.sh"
GO_MODULE=$here
GO_WORKER="$SCRATCH/worker-go"
(cd "$here" && go build -trimpath -ldflags="-s -w" -o "$GO_WORKER" ./cmd/worker)
rm -f "$SCRATCH"/worker-limit-*
export GO_MODULE GO_WORKER PYTHONPATH="$here/scripts" PYTHONDONTWRITEBYTECODE=1
cd "$root"
[ $# -gt 0 ] || set -- tests/agent_chat/test_instance_worker.py tests/agent_chat/test_instance_client.py \
	tests/agent_chat/test_sender_receipts.py
exec uv run --frozen --python 3.11 python -m pytest -q -p no:cacheprovider -p go_worker_plugin "$@"
