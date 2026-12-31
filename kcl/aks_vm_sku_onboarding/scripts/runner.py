"""Live execution remains disabled until its safety gates are implemented."""

import subprocess
import time


PAIR_TIMEOUT_SECONDS = 4 * 60 * 60


class PairTimeout(RuntimeError):
    """The paired-round deadline elapsed before or during a read."""


class UncertainMutation(RuntimeError):
    """A timed-out mutation must be reconciled, not automatically retried."""


class PairDeadline:
    """A monotonic four-hour budget shared by both arms of one pair."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._started = clock()
        self._deadline = self._started + PAIR_TIMEOUT_SECONDS

    def remaining(self):
        now = self._clock()
        if now < self._started:
            raise RuntimeError("monotonic clock moved backwards")
        remaining = self._deadline - now
        if remaining <= 0:
            raise PairTimeout("paired-round deadline elapsed")
        return remaining

    def run(self, args, *, mutation):
        """Bound a subprocess; timeout of a submitted mutation is indeterminate."""
        if not isinstance(args, list) or not args or any(not isinstance(arg, str) or not arg for arg in args):
            raise ValueError("command must be a nonempty argument array")
        if type(mutation) is not bool:
            raise ValueError("mutation must be explicitly classified")
        timeout = self.remaining()
        try:
            return subprocess.run(args, check=True, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            if mutation:
                raise UncertainMutation("mutation timed out; reconcile its actual state") from exc
            raise PairTimeout("paired-round read timed out") from exc


def execute(entry, plan, dry_run):
    if not dry_run:
        raise RuntimeError(
            "Live execution is disabled: resource reconciliation, proof validation, "
            "shared leases, and verified cleanup are not implemented."
        )
    return {
        "status": "planning-only",
        "entry": entry,
        "plan": plan,
        "qualifyingRounds": 0,
    }
