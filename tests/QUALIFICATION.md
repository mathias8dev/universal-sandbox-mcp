# Storage integration checks

Run these checks from the Universal Sandbox repository with its test
dependencies installed. The runner creates workspace and job directories at
import time. Always select disposable roots before starting Python. The S3
fixture maps a test bucket to a separate directory. It needs no cloud account.

~~~sh
(
  set -eu
  run=$(mktemp -d "$PWD/.check-XXXXXXXX")
  printf 'Disposable test directory %s\n' "$run"
  export TMPDIR="$run" TMUX_TMPDIR="$run"
  export SANDBOX_WORKSPACE="$run/workspace" SANDBOX_STATE="$run/state"
  export PYTHONPATH="$PWD/../mcp-storage/src:$PWD"
  .venv/bin/python -B -m pytest -q -p no:cacheprovider --basetemp "$run/cases" \
    tests/test_cold_workspace.py tests/test_extreme_workspace.py \
    tests/test_restore_transport.py tests/test_qualification_storage.py
)
~~~

For comparison with the installed wheel, set `PYTHONPATH="$PWD"` in a new
run. For the entire suite use `tests` as the pytest target. Delete only the
disposable run directory after inspection. The tests use loopback sockets,
and the terminal test needs tmux. Avoid running two terminal tests against
the same tmux socket directory.

## What to verify

- Cold recovery starts an HTTP runner, backs up two revisions and detaches
  both the original workspace and the gateway catalog. A new runner and
  catalog must recover the quota, copy receipt, retention mode and exact
  bytes. Encrypted runs retain their fixture key separately.
- Transport tests interrupt the request or lose its successful response
  when resuming, appending, preparing or publishing. Each case reopens the
  queue and retries, cancels or competes with a new destination. A published
  file must stay intact. The durable job and recovered history must agree.
  The published 0.8.0 client does not send a separate preparation request.
  Its six preparation cases cannot inject that fault.
- The HTTP range tests use sparse files at 2 GiB, 4 GiB, 100 GiB and 1 TiB.
  Set `MCS_RUN_LARGE=1` to hash every logical byte of the two largest inputs.
  These checks exercise local offset arithmetic, revision checks and the
  runner's fingerprint cache. They do not measure upload bandwidth.
- Rebuild the explorer bundle in the SDK repository first. With Playwright
  browsers installed, run the embedded UI contract for each browser engine.

~~~sh
for engine in chromium firefox webkit
do
  node tests/browser/file-explorer.mjs ../mcp-storage/ui/dist/file-manager.html \
    ../mcp-storage/ui/node_modules/playwright/index.mjs "$engine"
done
~~~

With the repositories side by side, see `../mcp-storage/tests/QUALIFICATION.md`
for the SDK checks covering a local S3 test server, PostgreSQL, interrupted
transfers and concurrent writers.
