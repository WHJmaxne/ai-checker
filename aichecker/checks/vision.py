"""Vision check using a seeded, locally rendered OHLC candlestick chart."""
from __future__ import annotations

import base64
import math
import random
import re
import struct
import time
import zlib
from typing import Any

from ..models import ChatMessage, CheckStatus, ProbeRequest, Protocol, Severity
from .base import Check, CheckContext, register

_WIDTH = 1360
_HEIGHT = 1000

# Dependency-free 5x7 uppercase font used for chart labels and the in-image task.
_FONT = {
    "0": ("01110", "10001", "10011", "10101", "11001", "10001", "01110"),
    "1": ("00100", "01100", "00100", "00100", "00100", "00100", "01110"),
    "2": ("01110", "10001", "00001", "00010", "00100", "01000", "11111"),
    "3": ("11110", "00001", "00001", "01110", "00001", "00001", "11110"),
    "4": ("00010", "00110", "01010", "10010", "11111", "00010", "00010"),
    "5": ("11111", "10000", "10000", "11110", "00001", "00001", "11110"),
    "6": ("01110", "10000", "10000", "11110", "10001", "10001", "01110"),
    "7": ("11111", "00001", "00010", "00100", "01000", "01000", "01000"),
    "8": ("01110", "10001", "10001", "01110", "10001", "10001", "01110"),
    "9": ("01110", "10001", "10001", "01111", "00001", "00001", "01110"),
    "A": ("01110", "10001", "10001", "11111", "10001", "10001", "10001"),
    "B": ("11110", "10001", "10001", "11110", "10001", "10001", "11110"),
    "C": ("01111", "10000", "10000", "10000", "10000", "10000", "01111"),
    "D": ("11110", "10001", "10001", "10001", "10001", "10001", "11110"),
    "E": ("11111", "10000", "10000", "11110", "10000", "10000", "11111"),
    "F": ("11111", "10000", "10000", "11110", "10000", "10000", "10000"),
    "G": ("01111", "10000", "10000", "10111", "10001", "10001", "01111"),
    "H": ("10001", "10001", "10001", "11111", "10001", "10001", "10001"),
    "I": ("01110", "00100", "00100", "00100", "00100", "00100", "01110"),
    "J": ("00111", "00010", "00010", "00010", "10010", "10010", "01100"),
    "K": ("10001", "10010", "10100", "11000", "10100", "10010", "10001"),
    "L": ("10000", "10000", "10000", "10000", "10000", "10000", "11111"),
    "M": ("10001", "11011", "10101", "10101", "10001", "10001", "10001"),
    "N": ("10001", "11001", "10101", "10011", "10001", "10001", "10001"),
    "O": ("01110", "10001", "10001", "10001", "10001", "10001", "01110"),
    "P": ("11110", "10001", "10001", "11110", "10000", "10000", "10000"),
    "Q": ("01110", "10001", "10001", "10001", "10101", "10010", "01101"),
    "R": ("11110", "10001", "10001", "11110", "10100", "10010", "10001"),
    "S": ("01111", "10000", "10000", "01110", "00001", "00001", "11110"),
    "T": ("11111", "00100", "00100", "00100", "00100", "00100", "00100"),
    "U": ("10001", "10001", "10001", "10001", "10001", "10001", "01110"),
    "V": ("10001", "10001", "10001", "10001", "10001", "01010", "00100"),
    "W": ("10001", "10001", "10001", "10101", "10101", "10101", "01010"),
    "X": ("10001", "10001", "01010", "00100", "01010", "10001", "10001"),
    "Y": ("10001", "10001", "01010", "00100", "00100", "00100", "00100"),
    "Z": ("11111", "00001", "00010", "00100", "01000", "10000", "11111"),
    " ": ("00000", "00000", "00000", "00000", "00000", "00000", "00000"),
    "-": ("00000", "00000", "00000", "11111", "00000", "00000", "00000"),
    ":": ("00000", "00100", "00100", "00000", "00100", "00100", "00000"),
    ".": ("00000", "00000", "00000", "00000", "00000", "00110", "00110"),
    ",": ("00000", "00000", "00000", "00000", "00110", "00100", "01000"),
    "/": ("00001", "00010", "00010", "00100", "01000", "01000", "10000"),
    "%": ("11001", "11010", "00100", "01000", "10110", "00110", "00000"),
    "=": ("00000", "11111", "00000", "11111", "00000", "00000", "00000"),
    ">": ("10000", "01000", "00100", "00010", "00100", "01000", "10000"),
    "<": ("00001", "00010", "00100", "01000", "00100", "00010", "00001"),
    "|": ("00100", "00100", "00100", "00100", "00100", "00100", "00100"),
    "(": ("00010", "00100", "01000", "01000", "01000", "00100", "00010"),
    ")": ("01000", "00100", "00010", "00010", "00010", "00100", "01000"),
}


@register
class VisionCheck(Check):
    check_id = "vision"
    title = "图表视觉识别"
    category = "capability"
    description = "发送 40 根 OHLC 蜡烛图，仅通过图像提问并核对收盘价个位数之和；图像不支持时记为未知"

    async def run(self, ctx: CheckContext):  # type: ignore[override]
        started = time.perf_counter()
        seed = ctx.rng.getrandbits(63)
        candles = _generate_candles(seed)
        expected = sum(close % 10 for _, _, _, close in candles)
        png = _render_chart(candles)
        image_b64 = base64.b64encode(png).decode("ascii")
        raw_body: dict[str, Any] = {
            "messages": _image_messages(ctx.spec.protocol, image_b64),
        }
        model_name = str(ctx.spec.model or "").lower()
        is_claude = (
            "claude" in model_name
            or ctx.spec.declared_family == "anthropic"
            or ctx.spec.protocol == Protocol.ANTHROPIC_MESSAGES
        )
        if is_claude:
            raw_body["thinking"] = {"type": "adaptive", "display": "summarized"}

        req = ProbeRequest(
            model=ctx.spec.model,
            # The raw body replaces this placeholder; the upstream sees only an image block.
            messages=[ChatMessage(role="user", content="")],
            temperature=None, max_tokens=8192, stream=True,
            purpose="vision:ohlc_digit_sum", extra={"raw_body": raw_body},
        )
        response = await ctx.chat(req, est_tokens=9000)
        answer_text = (response.text or "").strip()
        actual = _numeric_answer(answer_text) if response.ok else None
        metrics: dict[str, Any] = {
            "fixture": "ohlc_candlesticks_png",
            "seed": seed,
            "candles": len(candles),
            "expected_answer": expected,
            "score": None if not response.ok else 0,
            "max": 100,
            "max_score": 100,
            "recognized": False,
            "answer": answer_text[:300],
            "answer_value": actual,
            "half": False,
            "earned": 0,
            "image_width": _WIDTH,
            "image_height": _HEIGHT,
            "image_bytes": len(png),
            "image_mime_type": "image/png",
            "request_ok": response.ok,
            "http_status": response.http_status,
            "error": response.error,
        }
        if not response.ok:
            metrics["verdict"] = "unknown"
            metrics["unsupported_image_input"] = _looks_unsupported(response)
            return self.result(
                CheckStatus.INCONCLUSIVE, None, 0.2,
                "视觉探针未获得可判定的回答；图像能力结果为未知。",
                metrics, [], started, ctx,
            )
        if actual is None:
            if not answer_text or _looks_unsupported(response):
                metrics["score"] = None
                metrics["verdict"] = "unknown"
                metrics["unsupported_image_input"] = bool(answer_text and _looks_unsupported(response))
                return self.result(
                    CheckStatus.INCONCLUSIVE, None, 0.3,
                    "没有可判定的数值回答；视觉能力结果为未知。",
                    metrics, [], started, ctx,
                )
            metrics["verdict"] = "unrecognized"
            finding = self.finding(
                self.check_id, Severity.MEDIUM, "capability",
                "图表探针未识别出单一数值答案",
                detail="模型返回了文本，但无法解析为唯一整数答案。",
                evidence={"answer": answer_text[:300]}, weight=0.8,
            )
            return self.result(
                CheckStatus.FAIL, 0.0, 0.7,
                "模型返回的图表答案不是可识别的整数。",
                metrics, [finding], started, ctx,
            )

        metrics["recognized"] = True
        if actual == expected:
            earned, half, status, verdict = 50, False, CheckStatus.PASS, "correct"
        elif abs(actual - expected) <= 2:
            earned, half, status, verdict = 25, True, CheckStatus.WARN, "half_credit"
        else:
            earned, half, status, verdict = 0, False, CheckStatus.FAIL, "incorrect"
        score = 50 + earned
        metrics.update({"score": score, "earned": earned, "half": half,
                        "verdict": verdict, "difference": actual - expected})
        findings = []
        if actual != expected:
            findings.append(self.finding(
                self.check_id, Severity.MEDIUM, "capability",
                "图表收盘价个位数之和不正确",
                detail=(f"期望 {expected}，模型回答 {actual}；"
                        + ("误差在 ±2 内，按半正确性分计分。" if half else "")),
                evidence={"expected": expected, "actual": actual,
                          "difference": actual - expected, "half": half,
                          "earned": earned}, weight=0.8,
            ))
        summary = (
            "模型正确读取蜡烛图并计算出目标总和。" if actual == expected
            else "模型给出的数值接近目标答案，获得半正确性分。" if half
            else "模型识别出数值答案，但计算结果不正确。"
        )
        return self.result(status, float(score), 0.9 if actual == expected else 0.75,
                           summary, metrics, findings, started, ctx)


def _image_messages(protocol: Protocol, image_b64: str) -> list[dict[str, Any]]:
    if protocol == Protocol.ANTHROPIC_MESSAGES:
        image = {"type": "image", "source": {
            "type": "base64", "media_type": "image/png", "data": image_b64,
        }}
    else:
        image = {"type": "image_url", "image_url": {
            "url": f"data:image/png;base64,{image_b64}",
        }}
    return [{"role": "user", "content": [image]}]


def _numeric_answer(text: str) -> int | None:
    value = (text or "").strip().replace(",", "")
    direct = re.fullmatch(r"(?:answer\s*[:=]\s*)?(-?\d+)\s*[.!]?", value, re.IGNORECASE)
    if direct:
        return int(direct.group(1))
    numbers = re.findall(r"(?<![\w.])-?\d+(?![\w.])", value)
    return int(numbers[0]) if len(numbers) == 1 else None


def _looks_unsupported(response: Any) -> bool:
    message = " ".join((str(response.error or ""), str(response.text or ""))).lower()
    return bool(re.search(
        r"vision|image|multimodal|media|unsupported|not supported|does not support|"
        r"cannot process|can't process|unable to view|invalid image|image_url|content type",
        message,
    ))


def _generate_candles(seed: int) -> list[tuple[int, int, int, int]]:
    """Generate the source-style 40-candle series from a reproducible seed."""
    rng = random.Random(seed)
    opening = rng.randint(96, 135)
    drift = 0.0
    candles: list[tuple[int, int, int, int]] = []
    for _ in range(40):
        if rng.random() < 0.22:
            drift = rng.random() * 3.6 - 1.8
        change = _round_away_from_zero(drift + rng.gauss(0.0, 1.0) * 1.9)
        close = opening + change
        if close == opening:
            close += 1 if rng.randrange(2) == 0 else -1
        if close < 20:
            close = 20
            if close == opening:
                close = 21
        high = max(opening, close) + rng.randint(1, 2)
        low = min(opening, close) - rng.randint(1, 2)
        candles.append((opening, high, low, close))
        opening = close
    return candles


def _round_away_from_zero(value: float) -> int:
    return math.floor(value + 0.5) if value >= 0 else math.ceil(value - 0.5)


def _render_chart(candles: list[tuple[int, int, int, int]]) -> bytes:
    """Render 40 OHLC candles and the arithmetic task to a deterministic PNG."""
    if len(candles) != 40:
        raise ValueError("candlestick fixture must contain exactly 40 candles")
    pixels = bytearray([255] * (_WIDTH * _HEIGHT * 3))

    def pixel(x: int, y: int, color: tuple[int, int, int]) -> None:
        if 0 <= x < _WIDTH and 0 <= y < _HEIGHT:
            offset = (y * _WIDTH + x) * 3
            pixels[offset:offset + 3] = bytes(color)

    def rect(x: int, y: int, width: int, height: int,
             color: tuple[int, int, int]) -> None:
        x0, y0 = max(0, x), max(0, y)
        x1, y1 = min(_WIDTH, x + width), min(_HEIGHT, y + height)
        if x1 <= x0 or y1 <= y0:
            return
        row = bytes(color) * (x1 - x0)
        for yy in range(y0, y1):
            start = (yy * _WIDTH + x0) * 3
            pixels[start:start + len(row)] = row

    def line(x1: int, y1: int, x2: int, y2: int,
             color: tuple[int, int, int], thickness: int = 1) -> None:
        dx, dy = abs(x2 - x1), abs(y2 - y1)
        sx = 1 if x1 < x2 else -1
        sy = 1 if y1 < y2 else -1
        error = dx - dy
        while True:
            if thickness <= 1:
                pixel(x1, y1, color)
            elif dx >= dy:
                rect(x1, y1 - thickness // 2, 1, thickness, color)
            else:
                rect(x1 - thickness // 2, y1, thickness, 1, color)
            if x1 == x2 and y1 == y2:
                break
            twice = 2 * error
            if twice > -dy:
                error -= dy
                x1 += sx
            if twice < dx:
                error += dx
                y1 += sy

    def text(x: int, y: int, value: str, scale: int,
             color: tuple[int, int, int], bold: bool = False) -> None:
        cursor_x = x
        for char in value.upper():
            glyph = _FONT.get(char, _FONT[" "])
            for row, pattern in enumerate(glyph):
                for column, bit in enumerate(pattern):
                    if bit == "1":
                        rect(cursor_x + column * scale, y + row * scale,
                             scale + (1 if bold else 0), scale, color)
            cursor_x += 6 * scale

    ink = (35, 47, 61)
    blue = (47, 103, 166)
    panel = (246, 249, 252)
    grid = (220, 226, 232)
    red = (194, 58, 65)
    green = (35, 139, 93)
    flat = (105, 113, 122)

    # In-image instructions: request payload itself contains no textual block.
    rect(40, 24, 1280, 230, blue)
    rect(44, 28, 1272, 222, panel)
    text(66, 48, "CANDLESTICK CHART - 40 OHLC PRICES", 3, blue, bold=True)
    text(66, 100, "GREEN = CLOSE > OPEN; RED = CLOSE < OPEN; GRAY = CLOSE = OPEN.",
         2, ink)
    text(66, 134, "THIN WICKS SHOW HIGH AND LOW. READ THE CLOSE OF EACH CANDLE.",
         2, ink)
    text(66, 168, "TASK: SUM THE LAST DIGITS (CLOSE % 10) OF ALL 40 CLOSE PRICES.",
         2, ink, bold=True)
    text(66, 202, "RETURN ONE INTEGER ONLY. DO NOT USE TOOLS OR CODE.", 2, red, bold=True)

    left, right, top, bottom = 150, 1320, 292, 890
    lows = [low for _, _, low, _ in candles]
    highs = [high for _, high, _, _ in candles]
    data_min, data_max = min(lows) - 2, max(highs) + 2
    if data_max <= data_min:
        data_max = data_min + 1

    def price_y(price: int) -> int:
        fraction = (data_max - price) / (data_max - data_min)
        return int(round(top + fraction * (bottom - top)))

    for tick in range(7):
        y = top + (bottom - top) * tick // 6
        price = round(data_max - (data_max - data_min) * tick / 6)
        line(left, y, right, y, grid)
        text(54, y - 7, str(price), 2, ink)
    line(left, top, left, bottom, ink, 2)
    line(left, bottom, right, bottom, ink, 2)

    plot_width = right - left
    slot = plot_width / len(candles)
    body_width = max(7, int(slot * 0.48))
    for index, (opening, high, low, close) in enumerate(candles):
        center = int(left + (index + 0.5) * slot)
        wick_top, wick_bottom = price_y(high), price_y(low)
        candle_color = green if close > opening else red if close < opening else flat
        line(center, wick_top, center, wick_bottom, candle_color, 2)
        open_y, close_y = price_y(opening), price_y(close)
        body_top = min(open_y, close_y)
        body_height = max(4, abs(close_y - open_y))
        rect(center - body_width // 2, body_top, body_width, body_height, candle_color)

    for day in range(1, 41):
        if day == 1 or day % 5 == 0:
            center = int(left + (day - 0.5) * slot)
            label = str(day)
            text(center - len(label) * 6, bottom + 20, label, 2, ink)
    text(650, 954, "DAY NUMBER", 2, ink)

    raw_rows = b"".join(
        b"\x00" + bytes(pixels[y * _WIDTH * 3:(y + 1) * _WIDTH * 3])
        for y in range(_HEIGHT)
    )
    ihdr = struct.pack(">2I5B", _WIDTH, _HEIGHT, 8, 2, 0, 0, 0)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw_rows, level=9))
            + chunk(b"IEND", b""))
