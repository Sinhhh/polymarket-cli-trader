"""Autonomous paper trading (roadmap v0.11): the runtime's reconcile, exits and
entries steps. Paper only: every order it builds has source 'runtime' and
paper=True, and prepare_order refuses anything else before any network call."""
