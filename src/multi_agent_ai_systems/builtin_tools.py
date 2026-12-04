"""Three small deterministic tools that need no model: decimal arithmetic with bounded precision
(28 significant digits; longer results are rounded), unit conversion and JSON Pointer
extraction. Each bounds its work before computing and refuses what it cannot do, instead of
guessing. None is cached: computing is cheaper than a cache lookup."""

import ast
import json
from decimal import (
    ROUND_FLOOR,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from typing import Any

from multi_agent_ai_systems.tools import Param, Status, ToolFailure, ToolRegistry, ToolSpec

MAX_EXPRESSION_CHARS = 200
MAX_NODES = 100
MAX_DEPTH = 20
MAX_DIGITS = 30
MAX_EXPONENT = 100
PRECISION = 28
EXPONENT_RANGE = 999  # results beyond 1e999 are too large


def _plain(value: Decimal) -> str:
    """A decimal without exponent notation where that stays short."""
    value = value.normalize()
    if value == value.to_integral_value() and abs(value.adjusted()) <= PRECISION:
        return format(value.quantize(Decimal(1)), "f")
    return format(value, "f") if abs(value.adjusted()) <= PRECISION else str(value)


# --- arithmetic ---------------------------------------------------------------------------

_OPERATORS = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow)


def _check_tree(node: ast.AST, depth: int = 0) -> int:
    """Rejects anything but numbers and arithmetic, and bounds size and depth. Returns the
    node count."""
    if depth > MAX_DEPTH:
        raise ToolFailure(Status.TOO_LARGE, "expression nested too deeply")
    if isinstance(node, ast.Expression):
        return 1 + _check_tree(node.body, depth + 1)
    if isinstance(node, ast.BinOp) and isinstance(node.op, _OPERATORS):
        return 1 + _check_tree(node.left, depth + 1) + _check_tree(node.right, depth + 1)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.UAdd | ast.USub):
        return 1 + _check_tree(node.operand, depth + 1)
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        if len(repr(node.value).lstrip("-").replace(".", "")) > MAX_DIGITS:
            raise ToolFailure(Status.TOO_LARGE, "number has too many digits")
        return 1
    raise ToolFailure(
        Status.UNSUPPORTED, "only numbers, + - * / // % ** and parentheses are allowed"
    )


def _evaluate(node: ast.AST) -> Decimal:
    if isinstance(node, ast.Expression):
        return _evaluate(node.body)
    if isinstance(node, ast.Constant):
        return Decimal(repr(node.value))
    if isinstance(node, ast.UnaryOp):
        value = _evaluate(node.operand)
        return -value if isinstance(node.op, ast.USub) else value
    left, right = _evaluate(node.left), _evaluate(node.right)
    op = node.op
    if isinstance(op, ast.Pow):
        if right != right.to_integral_value() or abs(right) > MAX_EXPONENT:
            raise ToolFailure(
                Status.TOO_LARGE if abs(right) > MAX_EXPONENT else Status.UNSUPPORTED,
                f"exponents must be whole numbers from -{MAX_EXPONENT} to {MAX_EXPONENT}",
            )
        return left ** int(right)
    if isinstance(op, ast.Div | ast.FloorDiv | ast.Mod) and right == 0:
        raise ToolFailure(Status.UNSUPPORTED, "division by zero")
    if isinstance(op, ast.Add):
        return left + right
    if isinstance(op, ast.Sub):
        return left - right
    if isinstance(op, ast.Mult):
        return left * right
    if isinstance(op, ast.Div):
        return left / right
    floor = (left / right).to_integral_value(rounding=ROUND_FLOOR)
    return floor if isinstance(op, ast.FloorDiv) else left - right * floor  # floored, as in math


def arithmetic(args: dict[str, Any]) -> dict[str, str]:
    expression = args["expression"]
    if len(expression) > MAX_EXPRESSION_CHARS:
        raise ToolFailure(Status.TOO_LARGE, "expression too long")
    try:
        tree = ast.parse(expression.strip(), mode="eval")
    except SyntaxError as exc:
        raise ToolFailure(Status.INVALID_ARGUMENTS, "not an arithmetic expression") from exc
    if _check_tree(tree) > MAX_NODES:
        raise ToolFailure(Status.TOO_LARGE, "expression too long")
    with localcontext() as ctx:
        ctx.prec = PRECISION
        ctx.Emax, ctx.Emin = EXPONENT_RANGE, -EXPONENT_RANGE
        ctx.traps.update({Overflow: True, DivisionByZero: True, InvalidOperation: True})
        try:
            value = _evaluate(tree)
        except Overflow as exc:
            raise ToolFailure(Status.TOO_LARGE, "result too large") from exc
        except (DivisionByZero, InvalidOperation) as exc:
            raise ToolFailure(Status.UNSUPPORTED, "undefined result") from exc
        return {"value": _plain(value)}


# --- unit conversion ----------------------------------------------------------------------

# unit -> (dimension, size in the dimension's base unit). Only unambiguous names.
_UNITS: dict[str, tuple[str, str]] = {
    "m": ("length", "1"), "km": ("length", "1000"), "cm": ("length", "0.01"),
    "mm": ("length", "0.001"), "in": ("length", "0.0254"), "ft": ("length", "0.3048"),
    "yd": ("length", "0.9144"), "mi": ("length", "1609.344"), "nmi": ("length", "1852"),
    "kg": ("mass", "1"), "g": ("mass", "0.001"), "mg": ("mass", "0.000001"),
    "t": ("mass", "1000"), "lb": ("mass", "0.45359237"), "oz": ("mass", "0.028349523125"),
    "l": ("volume", "0.001"), "ml": ("volume", "0.000001"), "m3": ("volume", "1"),
    "us_gal": ("volume", "0.003785411784"), "imp_gal": ("volume", "0.00454609"),
    "us_fl_oz": ("volume", "0.0000295735295625"),
    "s": ("time", "1"), "ms": ("time", "0.001"), "min": ("time", "60"),
    "h": ("time", "3600"), "day": ("time", "86400"), "week": ("time", "604800"),
    "B": ("data", "1"), "KB": ("data", "1000"), "MB": ("data", "1000000"),
    "GB": ("data", "1000000000"), "TB": ("data", "1000000000000"), "KiB": ("data", "1024"),
    "MiB": ("data", "1048576"), "GiB": ("data", "1073741824"),
    "TiB": ("data", "1099511627776"),
}
_ALIASES = {
    "meter": "m", "meters": "m", "metre": "m", "metres": "m", "kilometer": "km",
    "kilometers": "km", "centimeter": "cm", "millimeter": "mm", "inch": "in", "inches": "in",
    "foot": "ft", "feet": "ft", "yard": "yd", "yards": "yd", "mile": "mi", "miles": "mi",
    "kilogram": "kg", "kilograms": "kg", "gram": "g", "grams": "g", "milligram": "mg",
    "tonne": "t", "pound": "lb", "pounds": "lb", "lbs": "lb", "ounce": "oz", "ounces": "oz",
    "liter": "l", "liters": "l", "litre": "l", "litres": "l", "milliliter": "ml",
    "milliliters": "ml", "second": "s", "seconds": "s", "sec": "s", "millisecond": "ms",
    "minute": "min", "minutes": "min", "hour": "h", "hours": "h", "days": "day",
    "weeks": "week", "byte": "B", "bytes": "B",
}
_TEMPERATURES = {"c": "C", "celsius": "C", "f": "F", "fahrenheit": "F", "k": "K", "kelvin": "K"}
_AMBIGUOUS = {
    "gal": "us_gal or imp_gal", "gallon": "us_gal or imp_gal", "gallons": "us_gal or imp_gal",
    "fl oz": "us_fl_oz", "cup": "a volume in ml", "ton": "t (metric tonne)",
    "month": "day", "year": "day", "b": "B (byte)",
}
MAX_MAGNITUDE = Decimal("1e15")
SIGNIFICANT = 15


def _unit(name: str) -> str:
    key = name.strip()
    if key in _UNITS:  # exact first, so "B" (byte) is not caught by the ambiguous "b"
        return key
    lowered = key.lower()
    if lowered in _AMBIGUOUS:
        hint = _AMBIGUOUS[lowered]
        raise ToolFailure(Status.UNSUPPORTED, f"ambiguous unit {name!r}; use {hint}")
    if lowered in _TEMPERATURES:
        return _TEMPERATURES[lowered]
    if lowered in _UNITS:
        return lowered
    if lowered in _ALIASES:
        return _ALIASES[lowered]
    raise ToolFailure(Status.UNSUPPORTED, f"unknown unit {name!r}")


def _to_kelvin(value: Decimal, unit: str) -> Decimal:
    if unit == "C":
        return value + Decimal("273.15")
    if unit == "F":
        return (value - 32) * 5 / 9 + Decimal("273.15")
    return value


def _from_kelvin(value: Decimal, unit: str) -> Decimal:
    if unit == "C":
        return value - Decimal("273.15")
    if unit == "F":
        return (value - Decimal("273.15")) * 9 / 5 + 32
    return value


def unit_convert(args: dict[str, Any]) -> dict[str, str]:
    value = args["value"]
    if value != value or value in (float("inf"), float("-inf")):
        raise ToolFailure(Status.INVALID_ARGUMENTS, "value must be a finite number")
    amount = Decimal(repr(value))
    if abs(amount) > MAX_MAGNITUDE:
        raise ToolFailure(Status.TOO_LARGE, "value too large")
    source, target = _unit(args["from_unit"]), _unit(args["to_unit"])
    with localcontext() as ctx:
        ctx.prec = PRECISION
        if source in "CFK" and target in "CFK":
            kelvin = _to_kelvin(amount, source)
            if kelvin < 0:
                raise ToolFailure(Status.UNSUPPORTED, "below absolute zero")
            result = _from_kelvin(kelvin, target)
        elif source in "CFK" or target in "CFK":
            raise ToolFailure(Status.UNSUPPORTED, "cannot convert temperature to another quantity")
        else:
            (from_dim, from_size), (to_dim, to_size) = _UNITS[source], _UNITS[target]
            if from_dim != to_dim:
                raise ToolFailure(Status.UNSUPPORTED, f"cannot convert {from_dim} to {to_dim}")
            result = amount * Decimal(from_size) / Decimal(to_size)
        ctx.prec = SIGNIFICANT
        return {"value": _plain(+result), "unit": target}


# --- JSON Pointer -------------------------------------------------------------------------


def _tokens(pointer: str) -> list[str]:
    """RFC 6901: "" is the whole document; otherwise "/"-separated tokens, where ~1 means /
    and ~0 means ~ (decoded in that order). Any other ~ escape is invalid."""
    if pointer == "":
        return []
    if not pointer.startswith("/"):
        raise ToolFailure(Status.INVALID_ARGUMENTS, "a JSON Pointer starts with / or is empty")
    tokens = []
    for raw in pointer[1:].split("/"):
        if "~" in raw.replace("~0", "").replace("~1", ""):
            raise ToolFailure(Status.INVALID_ARGUMENTS, "invalid ~ escape in pointer")
        tokens.append(raw.replace("~1", "/").replace("~0", "~"))
    return tokens


def json_extract(args: dict[str, Any]) -> dict[str, Any]:
    tokens = _tokens(args["pointer"])
    try:
        value = json.loads(args["document"])
    except RecursionError as exc:
        raise ToolFailure(Status.TOO_LARGE, "document nested too deeply") from exc
    except json.JSONDecodeError as exc:
        raise ToolFailure(Status.INVALID_ARGUMENTS, "document is not valid JSON") from exc
    for token in tokens:
        if isinstance(value, dict):
            if token not in value:
                raise ToolFailure(Status.UNSUPPORTED, "path not found")
            value = value[token]
        elif isinstance(value, list):
            if token == "-" or not token.isdigit() or (len(token) > 1 and token[0] == "0"):
                raise ToolFailure(Status.UNSUPPORTED, "path not found")
            if int(token) >= len(value):
                raise ToolFailure(Status.UNSUPPORTED, "path not found")
            value = value[int(token)]
        else:
            raise ToolFailure(Status.UNSUPPORTED, "path not found")
    return {"value": value}


# --- registration -------------------------------------------------------------------------

ARITHMETIC = ToolSpec(
    "arithmetic", "1",
    "Decimal arithmetic to 28 significant digits on numbers with + - * / // % ** and "
    "parentheses.",
    {"expression": Param(str, "for example (17.5 * 4) - 3 ** 2")},
    arithmetic, max_input_bytes=1_000,
)
UNIT_CONVERT = ToolSpec(
    "unit_convert", "1",
    "Convert a value between units of length, mass, volume, time, data size or temperature. "
    "Ambiguous units are refused: use us_gal or imp_gal, KB (1000) or KiB (1024).",
    {
        "value": Param(float, "the amount to convert"),
        "from_unit": Param(str, "for example km, lb, us_gal, C"),
        "to_unit": Param(str, "for example mi, kg, l, F"),
    },
    unit_convert, max_input_bytes=1_000,
)
JSON_EXTRACT = ToolSpec(
    "json_extract", "1",
    "Return the value at an RFC 6901 JSON Pointer (for example /items/0/price) in a JSON text.",
    {
        "document": Param(str, "a JSON text, at most 1 MB"),
        "pointer": Param(str, "a JSON Pointer; empty for the whole document"),
    },
    json_extract, max_input_bytes=1_100_000, max_output_bytes=100_000,
)
BUILTIN_TOOLS = (ARITHMETIC, UNIT_CONVERT, JSON_EXTRACT)


def register_builtin(registry: ToolRegistry) -> None:
    for spec in BUILTIN_TOOLS:
        registry.register(spec)