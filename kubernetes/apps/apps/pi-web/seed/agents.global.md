# Delegation in pi-web

- To hand work to a subagent, use the `Agent` tool (profiles `explore`, `plan`, `general-purpose`). For several
  independent tasks, start several background `Agent` calls. Its children show in pi-web as sessions of their own.
- Call `subagents_enable` only when the user asks for pi-subagents by name, for one of its agents (`scout`, `worker`,
  `reviewer`, `oracle`, `delegate`), or for a pi-subagents workflow, chain, review loop or council. A request for
  "a subagent" or for parallel work is not such a request: use `Agent`.
