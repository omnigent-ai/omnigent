"""Bind budgets for D1 reads."""


def d1_ids_per_statement(fixed_binds: int) -> int:
    """Reserve fixed parameters from D1's 100-bind statement limit."""
    return 100 - fixed_binds
