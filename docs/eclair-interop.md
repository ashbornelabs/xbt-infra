# Manual Eclair interoperability testing

This check exercises the XBT Eclair checkout against the CLN and LND containers on one shared Knots regtest chain. It tests both Eclair↔CLN and Eclair↔LND. The check is opt-in and manually invoked; it does not add or change CI jobs.

The XBT BOLTs at commit `1f3d88f79c46bd39d06114f23fbbafbff035938a` define the protocol requirements. CLN and LND are test peers. The harness checks that required feature bits are present and exits with a failure when they are missing.

## What the run covers

- Eclair and peer feature negotiation for `option_blake2b` and `option_unified_sigs`.
- A unified-signature channel for each pair. CLN reports the negotiated channel type; LND reports its `unified_sigs` channel flag.
- BOLT 11 payments in both directions for each pair, and `option_blake2b` in each invoice.
- BOLT 12 offer and payment flows in both directions. The harness checks `option_blake2b` in offer features and in the invoice's offer, invoice-request and invoice feature fields. CLN's `decode` RPC parses those protocol fields, including for strings exchanged with LND.
- Cooperative close for each pair, including both close signatures' `SIGHASH_ALL_UNIFIED` (`0x21`) byte.

The run prints metadata for Knots, Eclair, CLN and LND, including versions, the configured source revision references, image references and local image IDs. It also prints each check result. Keep the complete output with the test record.

## Build Eclair and start the environment

Build from the XBT Eclair checkout. The first build downloads and compiles dependencies and may take a while. This example assumes the checkout is at `~/code/eclair`:

```bash
ECLAIR_DIR="$HOME/code/eclair"
ECLAIR_SOURCE_COMMIT="$(git -C "$ECLAIR_DIR" rev-parse HEAD)"
if [[ -n "$(git -C "$ECLAIR_DIR" status --porcelain)" ]]; then
  ECLAIR_SOURCE_STATE=dirty
else
  ECLAIR_SOURCE_STATE=clean
fi
docker build -t eclair-xbt:local "$ECLAIR_DIR"
docker image inspect eclair-xbt:local --format '{{.Id}}'
```

If the Eclair checkout is dirty, record the changes as well as the commit and `dirty` state. A commit and image ID do not identify uncommitted or untracked source changes.

From the xbt-infra checkout, start the shared Knots chain, Fulcrum, CLN, LND and Eclair:

```bash
cd "$HOME/code/xbt-infra"
bin/xbt up --eclair
bin/xbt status
```

`bin/xbt up --eclair` creates or loads the isolated Knots wallet named `eclair`. Eclair keeps its Lightning data in its own Docker volume. The three Lightning nodes share the Knots chain, not their node data. The Eclair profile uses the local regtest unsafe-startup override described in the README; do not use that setting on a public network.

The harness connects Eclair to CLN and LND itself. It needs fresh CLN channel state for the full run. Since each run opens and closes channels and creates payments and offers, reset the disposable environment before repeating the complete run:

```bash
bin/xbt down
bin/xbt up --eclair
```

`bin/xbt down` deletes all environment volumes, including the Knots chain, miner wallet, Eclair wallet, and Lightning node data. Only reset when those local regtest data can be discarded.

## Run and save the check

Run from the xbt-infra checkout in the same shell where `ECLAIR_SOURCE_COMMIT` and `ECLAIR_SOURCE_STATE` were set above. The script exercises both pairs in one invocation:

```bash
set -o pipefail
RESULT_LOG="/tmp/xbt-eclair-interop-$(date +%Y%m%d-%H%M%S).log"
python3 checks/eclair_interop.py \
  --eclair-source-commit "$ECLAIR_SOURCE_COMMIT" \
  --eclair-source-state "$ECLAIR_SOURCE_STATE" \
  --timeout 120 | tee "$RESULT_LOG"
```

The check exits nonzero if a command fails, a required feature marker is missing, a payment or channel check fails, or it cannot complete a cooperative close. `--timeout` controls waits for peer and channel readiness.

For channel opening, the harness reads Eclair's channel state and the peer's channel state to determine whether more funding confirmations are needed. It does not assume a fixed confirmation depth. When a node reports that it still needs confirmations, the harness mines one block at a time after both Lightning nodes have caught up with Knots. It returns only after both Eclair and its peer report the channel open. If the wait times out, the error includes the last observed channel states and block heights to help diagnose the stall.

For node diagnostics, save these alongside the output if a check fails:

```bash
bin/xbt status
bin/xbt logs knots cln lnd eclair
```

## Record results and limitations

Keep a run record with:

- Date and time, xbt-infra branch and commit, the exact command, and the saved harness output.
- Eclair source commit and clean/dirty state. For a dirty checkout, preserve the patch and any untracked source files needed to recreate the image.
- The versions, image references and image IDs printed in the metadata. The IDs identify the local images used by that run; they do not prove that a published image was built from a particular source commit.
- The harness records the configured CLN and LND source targets (tag and commit) separately from the image reference and image ID. These are intended source revisions, not proof that the images were built from those commits. Verify any source-to-image provenance separately; a tag or digest alone is not cryptographic build provenance.
- Pass/fail outcome for each pair and scenario, plus relevant container logs for failures.
- Any manual setup differences and limitations observed.

Results apply to the exact source and images used in that run. CLN and LND behavior is interoperability evidence, not protocol authority. The suite is a manual regtest check; it does not establish production behavior or replace the XBT BOLTs.
