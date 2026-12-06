"""Independent numerical fingerprint features backed by the included MIT bank."""
from __future__ import annotations

import json
import math
import random
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

_OPENINGS = (
    "这是一次独立的数值选择记录", "请完成下面的无语义整数选择任务",
    "执行一次第一反应取值记录", "生成一组不承载语义的整数选择",
    "进行一轮快速逐项取值",
)
_ACTIONS = (
    "为各个位置分别凭第一反应选择", "逐项选择", "每次只决定当前一项，共给出",
    "分别凭第一反应给出", "逐个直接选择",
)
_ENDINGS = (
    "允许某个数字再次出现；每项写出后不要回头排序、去重或替换。",
    "偶然重复是有效的；不要重新排列或修正已经写出的项目。",
    "相同值可以再次出现；输出过程中不要整理或改写前面的项目。",
    "重复值无需删除；不要筛选、重排或补成某种规律。",
    "不必赋予数字任何含义；已经给出的值保持不变。",
)
_SEPARATORS = (
    "数字之间用逗号或空格分隔均可。", "使用一种一致的常见分隔符即可。",
    "可以用逗号、空格或换行分隔。", "只要每个整数边界清楚，格式可自行选择。",
)
_TOOL_BAN = (
    "本任务必须由当前语言模型直接完成：禁止调用或借助任何工具，包括 Python、代码执行器、"
    "计算器、搜索、API 和外部随机数生成器；也不要先编写或运行代码。"
)
_DIRECT = "直接从第一个取值开始输出，不要在序列前重复数量、范围或任务说明。"


@lru_cache(maxsize=1)
def load_numeric_bank() -> dict[str, Any]:
    path = Path(__file__).resolve().parents[1] / "banks" / "chanshui_numeric_bank.json"
    with path.open("r", encoding="utf-8") as stream:
        bank = json.load(stream)
    numeric = bank.get("numeric")
    if not isinstance(numeric, dict) or not isinstance(numeric.get("models"), list):
        raise ValueError("numeric fingerprint bank has an invalid shape")
    return numeric


def find_numeric_reference(model: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Find an exact model/alias entry and return it with the shared feature bank."""
    requested = str(model or "").strip().casefold()
    if not requested:
        return None
    numeric = load_numeric_bank()
    for entry in numeric.get("models", []):
        if not isinstance(entry, dict):
            continue
        names = [entry.get("id"), entry.get("display_name"), *(entry.get("aliases") or [])]
        if any(str(name or "").strip().casefold() == requested for name in names):
            return entry, numeric
    return None


def generate_challenges(rng: random.Random) -> list[dict[str, Any]]:
    """Make ten distinct numeric lengths, with a high-count challenge in batch one."""
    lengths = rng.sample(range(292, 361), 10)
    if not any(length >= 335 for length in lengths[:3]):
        later = next(index for index in range(3, len(lengths)) if lengths[index] >= 335)
        lengths[2], lengths[later] = lengths[later], lengths[2]
    challenges: list[dict[str, Any]] = []
    for index, count in enumerate(lengths, 1):
        prompt = (
            f"{rng.choice(_OPENINGS)}。"
            f"{rng.choice(_ACTIONS)} {count} 个 1 到 355（含端点）的整数。"
            "每个位置都要单独选择；不要从 1 开始计数，不要连续递增或递减，也不要采用等差、循环、重复区块或其他规则化模式。"
            f"{_TOOL_BAN}{rng.choice(_ENDINGS)}{rng.choice(_SEPARATORS)}{_DIRECT}"
        )
        challenges.append({"id": f"numeric-{index}", "expected_count": count,
                           "prompt": prompt})
    return challenges


def parse_number_group(text: str) -> list[int]:
    """Extract the longest digit group; letters split groups, punctuation does not."""
    groups: list[list[int]] = []
    current: list[int] = []
    previous_end: int | None = None
    for match in re.finditer(r"[0-9]+", text or ""):
        if previous_end is not None and any(char.isalpha() for char in text[previous_end:match.start()]):
            if current:
                groups.append(current)
            current = []
        try:
            value = int(match.group(0))
        except ValueError:
            previous_end = match.end()
            continue
        if 1 <= value <= 355:
            current.append(value)
        previous_end = match.end()
    if current:
        groups.append(current)
    best: list[int] = []
    for group in groups:
        if len(group) > len(best):
            best = group
    return best


def usable(values: list[int], expected_count: int, minimum_valid_numbers: int) -> bool:
    required = max(minimum_valid_numbers, math.ceil(expected_count * 0.55))
    return len(values) >= required


def histogram_feature(values: list[int]) -> list[float]:
    counts = [0] * 355
    for value in values:
        if 1 <= value <= 355:
            counts[value - 1] += 1
    denominator = sum(counts) + 0.5 * len(counts)
    return [math.sqrt((count + 0.5) / denominator) for count in counts]


def ordered_block_feature(values: list[int]) -> list[float]:
    count = len(values)
    base, remainder = divmod(count, 4)
    features: list[float] = []
    offset = 0
    for block in range(4):
        size = base + (1 if block < remainder else 0)
        bins = [0] * 16
        for value in values[offset:offset + size]:
            if 1 <= value <= 355:
                bins[((value - 1) * 16) // 355] += 1
        features.extend(math.sqrt((value + 0.5) / (size + 8)) for value in bins)
        offset += size
    last_digits = [0] * 10
    for value in values:
        if 1 <= value <= 355:
            last_digits[value % 10] += 1
    features.extend(math.sqrt((value + 0.5) / (count + 5)) for value in last_digits)
    return features


def attribute(samples: list[list[int]], numeric: dict[str, Any]) -> dict[str, Any]:
    """Score accepted sequences with the bank's histogram and ordered branches."""
    if not samples:
        raise ValueError("at least one usable sequence is required")
    robust = numeric.get("robust") or {}
    order = robust.get("model_order") or []
    hellinger = robust.get("hellinger") or {}
    ordered = robust.get("ordered_blocks") or {}
    if not order or len(hellinger.get("centroids") or []) != len(order):
        raise ValueError("numeric fingerprint bank has inconsistent candidate dimensions")

    fused_by_response: list[list[float]] = []
    for sample in samples:
        h_feature = _transform(histogram_feature(sample), hellinger)
        ordered_standardized = _standardize(
            ordered_block_feature(sample), ordered["feature_mean"], ordered["feature_scale"])
        ordered_normalized = _unit(ordered_standardized)
        o_feature = _unit(_project(
            ordered_standardized, ordered.get("nuisance_basis") or []))
        h_raw = [_dot(h_feature, centroid) for centroid in hellinger["centroids"]]
        h_scores = _zscore(h_raw)

        centroid_raw = [_dot(o_feature, centroid) for centroid in ordered["centroids"]]
        centroid_scores = _zscore(centroid_raw)

        environments = ordered.get("environment_centroids") or []
        environment_raw = []
        for model_index in range(len(order)):
            candidates = [env[model_index] for env in environments
                          if model_index < len(env) and env[model_index]]
            environment_raw.append(max((_dot(ordered_normalized, candidate) for candidate in candidates),
                                       default=0.0))
        environment_scores = _zscore(environment_raw)
        ordered_scores = _zscore([
            (environment_scores[index] + centroid_scores[index]) / 2
            for index in range(len(order))
        ])
        weight = float(ordered.get("weight") or 0.0)
        fused_by_response.append([
            (1 - weight) * h_scores[index] + weight * ordered_scores[index]
            for index in range(len(order))
        ])

    model_scores = [sum(row[index] for row in fused_by_response) / len(fused_by_response)
                    for index in range(len(order))]
    calibration_key = str(min(len(samples), 3))
    calibration = (numeric.get("calibration") or {}).get(calibration_key) or {}
    beta = float(calibration.get("beta") or 0.0)
    probabilities = _softmax([beta * score for score in model_scores])
    models = {entry.get("id"): entry for entry in numeric.get("models", [])
              if isinstance(entry, dict)}
    query_counts = _pooled_counts(samples)
    js: list[float] = []
    result_rows = []
    for index, model_id in enumerate(order):
        entry = models.get(model_id) or {}
        similarity = _js_similarity(query_counts, entry.get("counts") or [])
        js.append(similarity)
        result_rows.append({
            "modelId": model_id,
            "displayName": entry.get("display_name") or model_id,
            "family": entry.get("family") or "unknown",
            "score": round(model_scores[index], 6),
            "prob": round(probabilities[index], 8),
            "jsSimilarity": round(similarity, 6),
        })
    result_rows.sort(key=lambda row: row["prob"], reverse=True)
    family_probs: dict[str, float] = {}
    family_names: dict[str, str] = {}
    for row in result_rows:
        family = str(row.get("family") or "unknown")
        family_probs[family] = family_probs.get(family, 0.0) + float(row["prob"])
        entry = models.get(row["modelId"]) or {}
        family_names[family] = str(entry.get("family_name") or family)
    top = result_rows[0]
    top_family = max(family_probs, key=family_probs.get)
    return {
        "Family": top_family,
        "FamilyName": family_names.get(top_family, top_family),
        "FamilyProb": family_probs[top_family],
        "TopModel": top["modelId"],
        "TopProb": top["prob"],
        "Results": result_rows,
        "UsedOutputs": len(samples),
        "LowConfidence": float(top["prob"]) < 0.6,
        "CalibrationBeta": beta,
        "FamilyProbabilities": family_probs,
        "QueryJSSimilarity": _js_similarity(query_counts, models.get(top["modelId"], {}).get("counts", [])),
    }


def _transform(feature: list[float], bank: dict[str, Any]) -> list[float]:
    standardized = _standardize(feature, bank["feature_mean"], bank["feature_scale"])
    return _unit(_project(standardized, bank.get("nuisance_basis") or []))


def _standardize(feature: list[float], mean: list[float], scale: list[float]) -> list[float]:
    return [
        (value - float(mean[index])) / (float(scale[index]) if float(scale[index]) else 1.0)
        for index, value in enumerate(feature)
    ]


def _project(vector: list[float], basis: list[list[float]]) -> list[float]:
    # Match the bank's orthonormal-basis projection: each dot uses the original vector.
    coefficients = [_dot(vector, row) for row in basis if len(row) == len(vector)]
    return [value - sum(coefficient * row[index]
                        for coefficient, row in zip(coefficients, basis)
                        if len(row) == len(vector))
            for index, value in enumerate(vector)]


def _unit(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(value * value for value in vector))
    denominator = max(norm, 1e-12)
    return [value / denominator for value in vector]


def _dot(first: list[float], second: list[float]) -> float:
    return sum(a * b for a, b in zip(first, second))


def _zscore(values: list[float]) -> list[float]:
    mean = sum(values) / len(values) if values else 0.0
    variance = sum((value - mean) ** 2 for value in values) / len(values) if values else 0.0
    deviation = math.sqrt(variance)
    if deviation < 1e-12:
        return [0.0] * len(values)
    return [(value - mean) / deviation for value in values]


def _softmax(values: list[float]) -> list[float]:
    if not values:
        return []
    peak = max(values)
    exp_values = [math.exp(max(-700.0, min(700.0, value - peak))) for value in values]
    total = sum(exp_values)
    return [value / total for value in exp_values]


def _pooled_counts(samples: list[list[int]]) -> list[int]:
    counts = [0] * 355
    for sample in samples:
        for value in sample:
            if 1 <= value <= 355:
                counts[value - 1] += 1
    return counts


def _js_similarity(query_counts: list[int], reference_counts: list[int]) -> float:
    if len(query_counts) != 355 or len(reference_counts) != 355:
        return 0.0
    query_total = sum(query_counts)
    reference_smoothed = [value + 0.5 for value in reference_counts]
    reference_total = sum(reference_smoothed)
    if query_total <= 0 or reference_total <= 0:
        return 0.0
    p = [value / query_total for value in query_counts]
    q = [value / reference_total for value in reference_smoothed]
    mixture = [(left + right) / 2 for left, right in zip(p, q)]
    divergence = 0.5 * _kl_divergence(p, mixture) + 0.5 * _kl_divergence(q, mixture)
    return max(0.0, min(1.0, 1.0 - math.sqrt(max(0.0, divergence))))


def _kl_divergence(left: list[float], right: list[float]) -> float:
    return sum(value * math.log(value / target, 2)
               for value, target in zip(left, right) if value > 0 and target > 0)


__all__ = [
    "attribute", "find_numeric_reference", "generate_challenges",
    "histogram_feature", "load_numeric_bank", "ordered_block_feature",
    "parse_number_group", "usable",
]
