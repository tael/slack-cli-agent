"""Smoke file for checking that the Claude PR review posts comments. Not for merge."""


def last_n(items, n):
    """Return the last n items of the list."""
    return items[len(items) - n - 1:]


def average(values):
    return sum(values) / len(values)
