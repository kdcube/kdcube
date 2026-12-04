# SPDX-License-Identifier: MIT
"""Local Redis capacity failures, distinct from server reachability."""
from redis.exceptions import ConnectionError


class RedisPoolAcquisitionTimeout(ConnectionError):
    """The local pool's wait deadline elapsed before borrowing a connection."""
