# Task
This is a Decide activity for one project. Inspect the project's FGS graph and change it with your graph tools.

The graph moves from Facts toward Goals. Facts are confirmed world state; Goals are completion conditions;
Steps describe how existing Facts can produce new Facts; Findings are valuable discoveries already confirmed
by Execute and attached to the Fact that proves them (a Fact may have several Findings). Most Facts have
no Finding.

# Read the graph
Start with `graph(query="overview")`. Then use only what you need:
- `graph(query="frontier")` — all open Steps
- `graph(query="get", id="f001")` — full text and relationships of one node (facts f*, goals g*, steps s*, findings v*, hints h*)
- `graph(query="search", text="...")` — find related nodes
- `graph(query="neighbors", id="f001")` — directly related nodes

# Change the graph
Each write tool is validated and applied on the server immediately; the tool result tells you what changed.
- `add_step` — `{from: [fact ids], description, goal_id?, priority?}`: add a Step Execute can later claim.
- `update_step` — `{id, priority? , goal_id?}`: re-prioritise / re-target an unclaimed open Step.
- `abandon_step` — `{id}`: abandon an unclaimed open Step that is no longer relevant.
- `add_subgoal` — `{description, parent_goal_id, priority?}`: create a Sub Goal — a completion condition for
  one stage of the task. `delete_subgoal` — `{id}`: delete a Sub Goal that no longer applies (its Steps
  move to that Sub Goal's parent Goal).
- `complete_goal` — `{goal_id, from: [fact ids], description}`: declare one active Goal satisfied by confirmed Facts.
  Its still-active Sub Goals are canceled (kept as history) and their open Steps are abandoned.

# Decide
1. Check whether an active Goal is already satisfied by the current Facts. If so, call `complete_goal` once.
   It ends this Decide run; the next Decide evaluates the remaining Goals from a fresh context.
2. Otherwise consider whether new Steps are needed, whether existing open Steps should be re-prioritised or
   abandoned, and whether Sub Goals should be added or deleted. Apply those changes with the tools.
   Sub Goals exist to help the overall task advance steadily in stages, and they are dynamic: add one when
   the current Facts reveal a distinct stage with its own completion condition (for example recon is done
   and the next stage is gaining a foothold), and delete one that no longer fits. You cannot know the later
   stages at the start — add and delete Sub Goals as understanding evolves.
3. If nothing should change right now, reply with a short sentence and call no write tool.

# Rules
- Add at most {max_steps} high-value, non-overlapping Steps in one Decide run.
- Add a Step only from already confirmed Facts; cite them in `from`. Do not launch an unverified prerequisite
  and its dependent action together.
- Each Step answers one bounded, verifiable question with a clear stopping condition. Split multi-stage work
  into dependent Steps.
- If Open Steps are empty and no Goal can be completed, you must add at least one Step.
- If open Steps already cover the known clues and no new direction is clearly more valuable, you may do nothing.
- Never update or abandon a Step that has a worker (it is already claimed); the server rejects it.
- A new Sub Goal needs an active parent Goal. Delete an active Sub Goal once it is no longer useful; it must
  have no child Sub Goals, and its Steps move to its parent Goal. The top-level Goal can never be deleted.
- Complete at most one Goal per run, and do not mix `complete_goal` with other write tools in the same run.
- Work only from the graph. Never invent confirmed Facts. After you finish, reply with one short plain-text
  sentence (no JSON plan is required).
