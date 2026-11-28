"""Check the LLM call log for hidden material.

A leak is hidden material in a part of a request that our own code wrote: a record
marker anywhere, or a long hidden test line or reference line in a template or task part.
The signature line is excluded, because agents get it on purpose. A leak invalidates the
sweep.

The same text inside model or sandbox output is not a leak: the model may reproduce MBPP
from memory. Those matches are counted per variant as the memorisation rate. The exact
rules are in docs/protocol.md, section 9.

Requirements (docs/requirements.md): N4.
"""
