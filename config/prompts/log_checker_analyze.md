---
id: log_checker_analyze
task: default
description: >-
  Second opinion on a run whose log the pattern checker flagged: real bug or
  false positive (core/log_checker.LogChecker._gemini_analyze).
variables: []
---
You are a log analyst for a solar finance automation system. Review this agent run and decide: are there real code failures (exceptions, auth errors, API failures, missing data that should exist) or are all anomalies expected/informational? Reply in ONE sentence starting with REAL BUG or FALSE POSITIVE.
