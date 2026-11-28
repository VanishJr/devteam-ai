"""Sample the held-out, dev and extension task lists once and write them to splits/.

Input is the list of eligible task IDs from the reference check. Sampling uses a fixed
seed: 100 held-out IDs from MBPP's test range, 30 dev IDs from its train and validation
ranges, all other eligible IDs as the extension list. The command refuses to overwrite
existing lists. It handles task IDs only, never task content.

Requirements (docs/requirements.md): D1, E1.
"""
