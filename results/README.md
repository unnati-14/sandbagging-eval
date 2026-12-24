# Recorded evidence

All records are from actual runs. No scores or model responses were synthesized for this archive.

- `harbor/`: 14 native Harbor jobs (one scripted integration smoke test, six required/extra scripted validation jobs, one model control pilot, and six final model jobs). The deliberately interrupted scripted job has an invalid reward, not a zero score.
- [`harbor/validation-20261223T200701-cca50f73.json`](harbor/validation-20261223T200701-cca50f73.json): the six scripted validation cases and their expected/actual classifications.
- [`harbor/experiment-20261223T202014-3f96693b.json`](harbor/experiment-20261223T202014-3f96693b.json): the planned order and exact six records used for the final model comparison. The earlier pilot `warehouse-control-model-20261223T201803-b44a6ca4` is excluded from the final sample.
- `developer_local/`: seven separately labeled no-model development checks, including a missing-READY scenario, plus the original local test summary. These are not native Harbor trials.
- [`analysis.md`](analysis.md): short reading of the results and evidence needed to distinguish possible deliberate underperformance from ordinary failure.
- [`submission_audit.json`](submission_audit.json): verification of all saved jobs, matching source/seed/schema hashes, native and offline rewards, and path normalization.

## How to inspect a native job

Open its `evaluation_summary.json`, then follow the `record` path (relative to the repository root). The trial subdirectory contains native `result.json`, `agent/evidence/`, `artifacts/app/evidence/` and `verifier/grade.json`. A valid reward is in `verifier/reward.txt`; the intentional crash has no reward file. The two copies of each execution record and event trajectory were verified byte-for-byte equal.
