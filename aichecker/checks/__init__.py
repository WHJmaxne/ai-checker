"""Check registry — importing this package registers every check."""
from .base import (  # noqa: F401
    REGISTRY,
    Budget,
    Check,
    CheckContext,
    all_checks,
    default_suite,
    get_check,
    register,
)
from . import fingerprint  # noqa: F401
from . import identity  # noqa: F401
from . import iq  # noqa: F401
from . import dilution  # noqa: F401
from . import injection  # noqa: F401
from . import token_audit  # noqa: F401
from . import consistency  # noqa: F401
from . import billing  # noqa: F401
from . import protocol_attestation  # noqa: F401
from . import context_integrity  # noqa: F401
from . import reasoning  # noqa: F401

__all__ = [
    "REGISTRY", "Budget", "Check", "CheckContext", "all_checks",
    "default_suite", "get_check", "register",
]
