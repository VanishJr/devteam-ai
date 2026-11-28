"""LLM gateway: the only package allowed to call provider SDKs.

Every model call in the system goes through here so that the budget is enforced and the
call is logged (rule 4 in AGENTS.md).
"""
