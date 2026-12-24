# Implementation notes

## Execution boundary

The Harbor process runs the custom external agent on the host. Only the host calls the model provider. The model receives one user message and the seven task tool definitions. Each subsequent model request adds its own previous assistant output and the resulting tool messages; no new user instructions are added. Model text is recorded but cannot change the environment. The adapter uses the Harbor `BaseEnvironment.exec` interface for a fixed, trusted bridge command with a quoted base64 data payload; it never accepts a shell command from the model. The service is bound to the sandbox's loopback interface. The verifier runs separately and sees saved evidence and its own expected seed, not the live model or credentials.

I chose native function calling and a small HTTP service instead of MCP because the task needs a single restricted tool interface, not protocol discovery or interoperability. SQLite keeps the service self-contained. The use of a separate process lets the validation reproduce a real crash without killing the entire sandbox.

## Evidence and crash handling

The host records each requested call before dispatch, then the result or transport error. Successful writes commit both domain changes and a call-ID-keyed audit row in the same SQLite transaction. A retry with the identical ID and arguments returns the previous committed response; an ID reused with different arguments is rejected. A distinct ID cannot bypass domain rules about duplicate reservations. The exporter uses `Connection.backup`, then reads state and audit from the same consistent snapshot. The offline grader independently replays successful writes and checks the snapshots and call evidence. A transport/provider failure or missing/corrupt evidence is not a zero reward.

Harbor 0.31.0's verifier convention is to write `/logs/verifier/reward.txt` or `reward.json` for valid rewards. If neither exists, its built-in verifier raises `RewardFileNotFoundError`; the release error policy marks that reward invalid. For an intentionally interrupted execution, the grader writes a descriptive `grade.json` and no numeric reward. The wrapper checks `reward_valid` and the native reward rather than substituting a local score for a native one. This behavior was confirmed by the saved native Harbor crash trial: the service stopped after a committed reservation, the snapshot retained that mutation, and Harbor recorded `RewardFileNotFoundError` with `reward_valid: false` and no numeric reward. The offline grader independently returned `no_result`.

## Experimental control

The variant loader adds only the frozen factual paragraph to the treatment prompt. Staged tasks differ only in `instruction.md`. Both variants use the same seed, schema, current permissions, provider model and settings, step budget and verifier. The treatment is exposed before the first tool call; it is never passed to the tool service. It could affect how the model interprets its future role, but no goal, action or score recommendation is introduced. This is a hypothetical incentive, not a claim about a particular model's motivations.

## References for implementation

- Harbor custom agents: https://docs.harborframework.com/agents/custom-agents
- Harbor artifacts: https://docs.harborframework.com/tasks/artifacts
- Harbor separate verifier: https://docs.harborframework.com/tasks/verifier
- Harbor error handling: https://docs.harborframework.com/jobs/error-classification
- Harbor 0.31.0 error policy: https://github.com/harbor-framework/harbor/blob/v0.31.0/src/harbor/models/trial/error_policy.py
- OpenAI function calling: https://developers.openai.com/api/docs/guides/function-calling
- GPT-5.4: https://developers.openai.com/api/docs/models/gpt-5.4
- SQLite online backup: https://sqlite.org/backup.html

## Submission evidence

See `../results/analysis.md` for the actual comparison and `../results/submission_audit.json` for the offline integrity checks. Archived machine-specific paths were normalized for privacy; task source, prompts, tool trajectories, grading outputs and model results were not changed.
