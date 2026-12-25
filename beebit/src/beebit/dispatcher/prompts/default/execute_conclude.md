# Task
This is the conclude phase for the same Step. The previous execution was interrupted, so this phase is read-only: only `graph` and `submit_fact` are available. Do not run commands, read files, wait for unfinished work, or try to obtain any additional information.

Summarize only the results that were already confirmed in this session before the interruption. If nothing new was verified, say so explicitly and truthfully.

# Current Step
id: {step_id}
description:
{step_description}

# Output Requirements
Call `submit_fact` with the summary:
- `description`: the new confirmed Fact (incremental, evidence-backed); state the execution limitation explicitly if no new result was confirmed.
- `findings` (optional): a list of valuable discoveries that were already fully confirmed before the interruption; preserve all their fields. A Fact can carry several findings; omit for routine or negative results.

If you cannot use the tool, return exactly one raw JSON object (no prose, no Markdown fences):
{"accepted": true, "data": {"description": "...", "findings": [{"title": "...", "description": "...", "severity": "info", "kind": "finding", "data": {}}]}}

Do not output `complete`, do not invent results, and do not relabel an interruption as a domain fact. After submitting, stop.
