"""One owner for periodic memory organization: the Memory Hub.

Home's older automatic writers stay off. Explicit manual actions and Home's
raw-event outbox are not affected by this policy.
"""


def home_owns_periodic_organization() -> bool:
    return False
