"""Bind budgets for D1 reads."""

# D1 caps one statement at 100 binds.
D1_MAX_BOUND_PARAMETERS = 100


def d1_ids_per_statement(fixed_binds: int) -> int:
    """Reserve fixed parameters from D1's 100-bind statement limit."""
    return D1_MAX_BOUND_PARAMETERS - fixed_binds
