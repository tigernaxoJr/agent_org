# Adapter output fixtures

The successful Codex records are selected events from the 2026-12-20 session resume experiment. The active-writer error comes from the parallel experiment. Claude’s stream result comes from probe2, and its single-object result comes from the session resume experiment. The agy records come from probe4.

Session identifiers were replaced. The trimmed Codex and Claude records retain only the fields used by these tests and omit account metadata, file paths, and unrelated output. The inline quota and unverified error examples in the unit tests are synthetic.

The Codex and Claude `edit*.jsonl` files are synthetic phase-metering scenarios. The agy seed exercises its recorded aggregate-only format.
