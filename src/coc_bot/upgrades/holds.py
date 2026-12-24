"""Separate settled-screen holds from an in-flight Home payment.

Only the fleet can park a payment after verifying the village and its owner.
Keep the original held_payment key so an older release still blocks spending
on rollback. A single receipt retains its original format. Simultaneous holds
use a bounded list, with at most one receipt per independent queue.
"""


def category(kind):
    if kind in ('buildings', 'construction', 'wall', 'obstacle'):
        return 'buildings'
    if kind in ('research', 'pets'):
        return kind
    return None


def held_by_category(state):
    """Return None for damaged or ambiguous data. Never guess which queue is safe."""
    if 'held_payment' not in state:
        return {}
    saved = state['held_payment']
    receipts = saved if isinstance(saved, list) else [saved]
    if not 1 <= len(receipts) <= 3:
        return None
    holds = {}
    for receipt in receipts:
        if not isinstance(receipt, dict) or not isinstance(receipt.get('name'), str) or not receipt['name'].strip():
            return None
        key = category(receipt.get('kind'))
        if key is None or key in holds:
            return None
        holds[key] = receipt
    return holds


def payment_held(state, kind):
    holds = held_by_category(state)
    return holds is None or category(kind) in holds


def _with_holds(state, holds):
    updated = state.copy()
    receipts = list(holds.values())
    if receipts:
        updated['held_payment'] = receipts[0] if len(receipts) == 1 else receipts
    else:
        updated.pop('held_payment', None)
    return updated


def park_payment(state, receipt):
    """Move just the verified pending intent, without replacing an existing hold."""
    holds = held_by_category(state)
    key = category(receipt.get('kind'))
    if (holds is None or key is None or key in holds or state.get('pending') != receipt
            or not isinstance(receipt.get('name'), str) or not receipt['name'].strip()):
        return None
    holds[key] = receipt
    updated = _with_holds(state, holds)
    del updated['pending']
    return updated


def for_review(state, kind):
    """Make a private copy for verification. Only a successful proof may save it."""
    holds = held_by_category(state)
    if not holds or 'pending' in state:
        return None
    receipt = holds.pop(category(kind), None)
    if not receipt or receipt.get('kind') != kind:
        return None
    return _with_holds(state, holds) | {'pending': receipt.copy()}
