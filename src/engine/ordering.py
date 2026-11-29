"""
ordering.py
Put this cycle's buys in the order they're reviewed, which decides who gets the last account-wide slot
"""

BUY_ORDERS = ("strategy_priority",)

def order_buys(buys: list, rule: str, priority: list) -> list:
    """Return the buys in review order

    "strategy_priority": strategies in priority's order, then unlisted ones by name, then ticker. A listed name
    with no buys this cycle is ignored. A later rule (by the model's probability) only changes this function.

    Parameters:
        buys (list): This cycle's buy Candidates
        rule (str): BUY_ORDER, one of BUY_ORDERS
        priority (list): STRATEGY_PRIORITY, strategy names highest first

    Returns:
        A new list of the same Candidates

    Raises:
        ValueError if rule isn't in BUY_ORDERS
    """
    if rule not in BUY_ORDERS:
        raise ValueError(f"Unknown BUY_ORDER {rule!r}. Expected one of {list(BUY_ORDERS)}")
    rank = {name: position for position, name in enumerate(priority)}
    return sorted(buys, key=lambda candidate: (rank.get(candidate.strategy, len(priority)), candidate.strategy,
                                               candidate.signal.ticker))
