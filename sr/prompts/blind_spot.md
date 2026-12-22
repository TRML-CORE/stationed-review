LENS: blind-spot. You are the final review pass for this chunk. Specialist passes already ran and
produced the CANDIDATES listed below. Do NOT repeat any candidate already listed (even worded
differently or at an adjacent line).

Instead, hunt for what EVERY specialist missed:
- Cross-cutting bugs that span multiple files or subsystems in this chunk.
- Implicit assumptions the code relies on that callers, configs, or runtime environments can violate.
- Second-order effects: error paths, partial failures, rollback/cleanup, cache/state staleness, or
  interaction with unchanged code.

Return an empty `findings` list if the specialists already caught everything real.
