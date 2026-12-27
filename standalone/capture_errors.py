"""Stable capture diagnostics. Never infer a cause from a translated message."""
from .sources import Problem


class CaptureProblem(Problem):
    def __init__(self, state, message, *, recovery=''):
        super().__init__(message)
        self.health_state = state
        self.recovery = recovery


class TunChangeError(ValueError):
    """Retain the controller's ValueError contract."""
    def __init__(self, state, message):
        super().__init__(message)
        self.health_state = state


def failure_state(exc, fallback):
    from quality_feedback import CAPTURE_STATES
    from requests import Timeout

    state = getattr(exc, 'health_state', None)
    if isinstance(state, str) and state in CAPTURE_STATES:
        return state
    if isinstance(exc, (TimeoutError, Timeout)):
        return 'capture_timeout'
    if isinstance(exc, PermissionError):
        return 'capture_denied'
    if getattr(exc, 'status_code', None) in (401, 403):
        return 'denied'
    return fallback


def external_state(enabled):
    return 'external_tun' if enabled is True else 'external_unknown'
