# HyperAgents for Codex

This profile applies HyperAgents selection, trace browsing, validation, and
recording while evolving the built-in Codex target and mutable operator layer.
It uses the full 89-task `terminal-bench@2.0` dataset with the deterministic,
`membership_sha256`-pinned **50 Train / 19 Gate / 20 Sealed** split (`seed: 0`,
`docs/data/terminal-bench-2.0-split.json`) and the pinned Codex mutation-agent
image documented in `recipes/README.md`.
