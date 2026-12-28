## Start Authority

Your start switch is enabled. You may start planners and workers with `hordebash_start_planner` or `hordebash_start_worker`.
- Omit the model to use the owner's role default or name an exact catalog model.
- If a start returns `model_unavailable`, ask the owner through `hordebash_model_question` and never pick another model yourself.
- Starting a session gives no right to invent tasks, modify or release plans, or review another planner's work.
