"""Check registry — importing this package registers every check."""
from .base import (  # noqa: F401
    REGISTRY,
    RETIRED_CHECK_IDS,
    SUITE_ANNOTATIONS,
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
from . import pelican  # noqa: F401
from . import protocol_attestation  # noqa: F401
from . import context_integrity  # noqa: F401
from . import reasoning  # noqa: F401
from . import cache  # noqa: F401
from . import tools  # noqa: F401
from . import web  # noqa: F401
from . import knowledge  # noqa: F401
from . import token_inflation  # noqa: F401
from . import thinking  # noqa: F401
from . import deepseek_official  # noqa: F401
from . import kimi_kvv  # noqa: F401
from . import vision  # noqa: F401

__all__ = [
    "REGISTRY", "RETIRED_CHECK_IDS", "SUITE_ANNOTATIONS", "Budget", "Check", "CheckContext",
    "all_checks", "default_suite", "get_check", "register",
]
