"""Cache accounting shared by live checks and historical report projections.

This measures reported reads beyond a conservative reusable-prefix bound, not
cache hit share, tokenizer inflation, or proof of the provider's actual billing.
"""
from __future__ import annotations

from typing import Any

from ..models import Protocol
from .usage import full_input_tokens, token_count


def cache_accounting(metrics: dict[str, Any]) -> dict[str, Any]:
    """Project this check's append-only conversation, not unrelated requests."""
    raw = metrics.get("rounds")
    rounds = raw if isinstance(raw, list) else []
    protocol = metrics.get("protocol")
    expected = (token_count(metrics.get("round_count"))
                if "round_count" in metrics else len(rounds))
    sequence_valid = bool(expected and len(rounds) == expected and all(
        isinstance(row, dict) and token_count(row.get("round")) == index
        for index, row in enumerate(rounds, 1)))
    expected = expected if expected is not None else len(rounds)
    previous_input: int | None = None
    previous_round: int | None = None
    prior_prefixes: list[tuple[int, int | None, int]] = []
    unknown_prior = False
    unbounded_prior = False
    samples: list[dict[str, Any]] = []
    read_total = write_total = input_total = abnormal_total = 0
    reads_known = writes_known = hit_rounds = valid = 0
    for index, row in enumerate(rounds, 1):
        if not isinstance(row, dict):
            unknown_prior = unbounded_prior = True
            continue
        turn = token_count(row.get("round")) or index
        read = token_count(row.get("cache_read_tokens"))
        write = token_count(row.get("cache_creation_tokens"))
        full, basis = full_input_tokens(row.get("prompt_tokens"), read, write, protocol)
        ok = row.get("ok") is True and row.get("attempted", True) is not False
        sample: dict[str, Any] = {
            "round": turn, "full_input_tokens": full,
            "input_basis": basis, "reusable_upper_tokens": None,
            "abnormal_read_tokens": None, "reason": None,
        }
        samples.append(sample)
        if not ok:
            sample["reason"] = "request_incomplete"
            unknown_prior = True
            if row.get("attempted", True) is not False:
                unbounded_prior = True
            previous_input = None
            previous_round = turn
            continue
        if read is not None:
            reads_known += 1
            read_total += read
            hit_rounds += int(read > 0)
        if write is not None:
            writes_known += 1
            write_total += write

        upper: int | None = None
        reason: str | None = None
        retry = (token_count(row.get("attempts")) or 1) > 1 or bool(row.get("retry_cache_ambiguous"))
        if full is None or full <= 0:
            reason = basis if full is None else "input_total_zero"
        elif read is None:
            reason = "cache_read_missing"
        elif read == 0:
            upper = 0
        elif retry or unknown_prior:
            # A failed wire attempt may already have populated cache. Without
            # its write evidence a later hit is not proof of injected reads.
            reason = "retry_or_prior_request_uncertain"
        elif not sequence_valid:
            reason = "round_sequence_invalid"
        elif previous_input is not None and previous_input > 0 and previous_round == turn - 1:
            # This probe appends history: every earlier successful input remains
            # a possible cached prefix. Counts can vary between upstream routes,
            # so a lower latest count must not erase a larger observed prefix.
            bound, source_turn = max(
                (prompt + (assistant or 0), source)
                for prompt, assistant, source in prior_prefixes
            )
            if read <= bound or (not unbounded_prior and all(
                    assistant is not None for _, assistant, _ in prior_prefixes)):
                upper = min(full, bound)
                sample["reusable_source_round"] = source_turn
            elif read > full:
                upper = full
            elif unbounded_prior:
                reason = "prior_input_bound_missing"
            else:
                # Legacy rows may omit retained output; it can explain a hit
                # beyond the known input, but never a read above current input.
                reason = "retained_assistant_bound_missing"
        elif turn == 1:
            # Live probes record the short public prefix before the fresh nonce.
            # Legacy positive-first-read rows lack that evidence; stay unknown.
            upper = token_count(row.get("cold_prefix_upper_tokens"))
            if upper is None:
                reason = "cold_prefix_bound_missing"
            else:
                upper = min(full, upper)
        else:
            reason = "reusable_prefix_bound_missing"

        if reason is not None and full and read is not None and read > full:
            # An uncertain history can explain a hit, but cannot make cache
            # reads exceed the current request's explicitly reported input.
            upper, reason = full, None
        sample["reusable_upper_tokens"] = upper
        sample["reason"] = reason
        if reason is None and upper is not None and read is not None and full:
            abnormal = max(0, read - upper)
            sample["abnormal_read_tokens"] = abnormal
            abnormal_total += abnormal
            input_total += full
            valid += 1
        previous_input = full
        if full is not None and full > 0:
            prior_prefixes.append((full, token_count(row.get("retained_assistant_upper_tokens")), turn))
        if not full or retry:
            # Later successful responses cannot recover an unreported earlier
            # input count when the provider's accounting itself can fluctuate.
            unbounded_prior = True
        previous_round = turn
        unknown_prior = False

    missing = max(0, expected - valid)
    complete = bool(sequence_valid and valid == expected)
    rate = 100 * abnormal_total / input_total if complete and input_total > 0 else None
    return {
        "version": 3, "injection_percent": rate, "complete": complete,
        "valid_rounds": valid, "expected_rounds": expected, "missing_rounds": missing,
        "abnormal_read_tokens": abnormal_total if valid else None,
        "comparable_input_tokens": input_total if valid else None,
        "reported_read_tokens": read_total if reads_known else None,
        "reported_write_tokens": write_total if writes_known else None,
        "reported_read_rounds": reads_known, "reported_write_rounds": writes_known,
        "hit_rounds": hit_rounds, "rounds": samples,
        "basis": "excess_reads_over_reusable_prefix / comparable_full_input",
        "limitation": "仅核验上报缓存读取是否超出已发送前缀的保守上界；不证明服务端缓存或实际扣费，也不验证分词总量真伪。",
    }
