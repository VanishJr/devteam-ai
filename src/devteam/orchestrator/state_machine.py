"""States and transitions of a run.

States: planning, coding, test_writing, executing, feedback, dispute, ready_for_review,
exported, failed, budget_exhausted. The table with every transition is in
docs/proposal.md, section 6.

The orchestrator owns the iteration limit. The token cap is enforced by the gateway and
can end a run at any model call. A benchmark run ends at ready_for_review and can never
take the "human requests changes" transition.

At the start of every run the engine checks that no scoring module is loaded in the
process.

Requirements (docs/requirements.md): F6, F7, F8.
"""
