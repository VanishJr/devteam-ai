"""Token budget and ledger for one run.

A run gets one cap on total tokens: input plus output, thinking included. The cap is
identical for every variant. Before a call, the input tokens are counted and the response
is limited to what is left. If too little would remain, the call is refused and the run
ends as budget-exhausted. A response cut off by the limit ends the run the same way.

The ledger records usage per role and per kind of call, and the running total whenever a
revision is saved, which is what makes the comparison at equal spend possible. On resume
it is rebuilt from the call log, so a resumed run gets no extra budget.

The iteration limit is not here; the orchestrator owns it. The exact rules are in
docs/protocol.md, section 4.

Requirements (docs/requirements.md): F12, N5, E2.
"""
