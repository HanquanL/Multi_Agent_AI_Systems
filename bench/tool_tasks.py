"""F44 task set: 60 tasks, each as a natural-language request and as a structured tool call,
with ground truth computed here independently of the gateway's tools (exact fractions and a
separate unit table).

    uv run python bench/tool_tasks.py        # writes bench/tool-tasks.jsonl
"""

import json
import random
from fractions import Fraction
from pathlib import Path

HERE = Path(__file__).parent
SEED = 44
PER_KIND = 20
SHARED_PER_KIND = 5  # asked by all three agents; the rest by one agent each
AGENTS = ("agent-1", "agent-2", "agent-3")

ANSWER_RULE = (
    "Answer with the number only. If it is not a whole number, round it to 4 decimal places."
)
PLANNER = """You choose one local tool for a task and give its arguments as JSON. Tools:
- arithmetic {"expression": str}: numbers with + - * / // % ** and parentheses.
- unit_convert {"value": number, "from_unit": str, "to_unit": str}: units m km cm mm in ft yd
  mi nmi kg g mg t lb oz l ml m3 us_gal imp_gal us_fl_oz s ms min h day week B KB MB GB TB KiB
  MiB GiB TiB C F K.
- json_extract {"pointer": str}: an RFC 6901 JSON Pointer into the task's JSON, for example
  /orders/0/items/1/price. The document is attached for you; do not copy it.
Reply with one JSON object only: {"tool": name, "arguments": {...}}."""


# --- arithmetic: the value is built with exact fractions while the text is built ------------


def arithmetic_task(rng: random.Random) -> dict:
    def operand() -> str:
        if rng.random() < 0.3:
            return f"{rng.randint(1, 99)}.{rng.randint(1, 9)}"
        return str(rng.randint(2, 99))

    text = operand()
    value = Fraction(text)
    for _ in range(rng.randint(2, 4)):
        op, right = rng.choice("+-*/"), operand()
        r = Fraction(right)
        value = {"+": value + r, "-": value - r, "*": value * r, "/": value / r}[op]
        text = f"({text}) {op} {right}"
    if rng.random() < 0.2:
        text, value = f"({text}) ** 2", value**2
    return {
        "kind": "arithmetic",
        "prompt": f"Calculate {text}. {ANSWER_RULE}",
        "tool": "arithmetic",
        "arguments": {"expression": text},
        "expected": {"number": str(value)},
    }


# --- unit conversion: a table of its own, exact ---------------------------------------------

# words in the prompt -> (tool unit, size in the dimension's base unit, dimension)
UNITS = {
    "kilometers": ("km", Fraction(1000), "length"),
    "miles": ("mi", Fraction(1609344, 1000), "length"),
    "feet": ("ft", Fraction(3048, 10000), "length"),
    "inches": ("in", Fraction(254, 10000), "length"),
    "meters": ("m", Fraction(1), "length"),
    "nautical miles": ("nmi", Fraction(1852), "length"),
    "kilograms": ("kg", Fraction(1), "mass"),
    "pounds": ("lb", Fraction(45359237, 10**8), "mass"),
    "ounces (mass)": ("oz", Fraction(45359237, 16 * 10**8), "mass"),
    "grams": ("g", Fraction(1, 1000), "mass"),
    "liters": ("l", Fraction(1, 1000), "volume"),
    "milliliters": ("ml", Fraction(1, 10**6), "volume"),
    "US gallons": ("us_gal", Fraction(3785411784, 10**12), "volume"),
    "imperial gallons": ("imp_gal", Fraction(454609, 10**8), "volume"),
    "hours": ("h", Fraction(3600), "time"),
    "minutes": ("min", Fraction(60), "time"),
    "seconds": ("s", Fraction(1), "time"),
    "days": ("day", Fraction(86400), "time"),
    "gibibytes": ("GiB", Fraction(2**30), "data"),
    "megabytes (1,000,000 bytes)": ("MB", Fraction(10**6), "data"),
    "kibibytes": ("KiB", Fraction(2**10), "data"),
    "bytes": ("B", Fraction(1), "data"),
}
TEMPERATURES = {"degrees Celsius": "C", "degrees Fahrenheit": "F", "kelvins": "K"}


def _kelvin(value: Fraction, unit: str) -> Fraction:
    return {"C": value + Fraction(27315, 100), "F": (value - 32) * Fraction(5, 9)
            + Fraction(27315, 100), "K": value}[unit]


def _from_kelvin(value: Fraction, unit: str) -> Fraction:
    return {"C": value - Fraction(27315, 100), "F": (value - Fraction(27315, 100))
            * Fraction(9, 5) + 32, "K": value}[unit]


def unit_task(rng: random.Random) -> dict:
    amount = Fraction(rng.randint(1, 500)) if rng.random() < 0.6 else Fraction(
        f"{rng.randint(1, 99)}.{rng.randint(1, 9)}"
    )
    if rng.random() < 0.2:
        source, target = rng.sample(list(TEMPERATURES), 2)
        value = _from_kelvin(_kelvin(amount, TEMPERATURES[source]), TEMPERATURES[target])
        units = TEMPERATURES[source], TEMPERATURES[target]
    else:
        dimension = rng.choice(sorted({d for _, _, d in UNITS.values()}))
        source, target = rng.sample([n for n, (_, _, d) in UNITS.items() if d == dimension], 2)
        value = amount * UNITS[source][1] / UNITS[target][1]
        units = UNITS[source][0], UNITS[target][0]
    shown = str(amount) if amount.denominator == 1 else f"{float(amount):g}"
    return {
        "kind": "unit_convert",
        "prompt": f"Convert {shown} {source} to {target}. {ANSWER_RULE}",
        "tool": "unit_convert",
        "arguments": {"value": float(amount), "from_unit": units[0], "to_unit": units[1]},
        "expected": {"number": str(value)},
    }


# --- JSON extraction: the value is read from the generated object ---------------------------

NAMES = ["Ada", "Grace", "Linus", "Barbara", "Ken", "Margaret", "Dennis", "Frances"]
ORDINALS = ["1st", "2nd", "3rd", "4th", "5th"]


def json_task(rng: random.Random) -> dict:
    orders = [
        {
            "id": 1000 + i,
            "customer": rng.choice(NAMES),
            "items": [
                {"sku": f"S{rng.randint(100, 999)}", "price": rng.randint(1, 500) / 4,
                 "qty": rng.randint(1, 9)}
                for _ in range(rng.randint(2, 4))
            ],
        }
        for i in range(rng.randint(3, 5))
    ]
    document = json.dumps({"orders": orders})
    o = rng.randrange(len(orders))
    if rng.random() < 0.3:
        question = f"What is the customer name of the {ORDINALS[o]} order?"
        pointer, expected = f"/orders/{o}/customer", {"text": orders[o]["customer"]}
    else:
        i = rng.randrange(len(orders[o]["items"]))
        field = rng.choice(["price", "qty"])
        question = f"What is the {field} of the {ORDINALS[i]} item in the {ORDINALS[o]} order?"
        pointer = f"/orders/{o}/items/{i}/{field}"
        expected = {"number": str(Fraction(orders[o]["items"][i][field]))}
    return {
        "kind": "json_extract",
        "prompt": f"{question} Answer with the value only.\n\nJSON:\n{document}",
        "tool": "json_extract",
        "arguments": {"document": document, "pointer": pointer},
        "expected": expected,
    }


def build() -> list[dict]:
    rng = random.Random(SEED)
    tasks = []
    for make in (arithmetic_task, unit_task, json_task):
        for n in range(PER_KIND):
            task = make(rng)
            shared = n < SHARED_PER_KIND
            task["agents"] = list(AGENTS) if shared else [AGENTS[n % len(AGENTS)]]
            tasks.append(task)
    for number, task in enumerate(tasks, 1):
        task["id"] = f"k{number:02d}"
    return tasks


def main() -> None:
    tasks = build()
    out = HERE / "tool-tasks.jsonl"
    out.write_text("".join(json.dumps(t) + "\n" for t in tasks), encoding="utf-8")
    requests = sum(len(t["agents"]) for t in tasks)
    print(f"wrote {out}: {len(tasks)} tasks, {requests} requests")


if __name__ == "__main__":
    main()