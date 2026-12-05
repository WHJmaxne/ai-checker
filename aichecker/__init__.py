"""aichecker — AI upstream channel auditor.

Detects whether an upstream API channel (new-api / sub2api / one-api /
any OpenAI-compatible relay) really serves the model it claims, whether it
waters the model down, injects prompts, fakes token/cache accounting or
over-bills.
"""

__version__ = "0.1.0"
