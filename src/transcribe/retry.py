"""Retry policy for one ASR transport stage. Attempts are zero-indexed."""


def attempt_limit(max_retries: int) -> int:
    """The historical *_RETRIES setting includes the initial request."""
    return max(1, int(max_retries))


def can_retry(attempt: int, limit: int, *, retryable: bool) -> bool:
    """A retry requires both a transient failure and another available attempt."""
    return retryable and attempt + 1 < limit
