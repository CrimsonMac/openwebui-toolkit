"""
title: Calculator & Time
author: Crimson
version: 1.1.0
description: Exact arithmetic, unit conversion and date maths, so the model never has to do them in its head. No dependencies, no network.
"""

import ast
import calendar
import math
import operator
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

_BIN = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY = {ast.UAdd: operator.pos, ast.USub: operator.neg}

_FUNCS = {
    name: getattr(math, name)
    for name in (
        "sqrt", "cbrt", "exp", "log", "log2", "log10", "sin", "cos", "tan", "asin",
        "acos", "atan", "atan2", "sinh", "cosh", "tanh", "degrees", "radians",
        "floor", "ceil", "trunc", "gcd", "lcm", "comb", "perm", "hypot",
    )
    if hasattr(math, name)
}
_FUNCS.update(abs=abs, min=min, max=max, sum=lambda *a: sum(a))
_FUNCS["comb"] = lambda n, k: math.comb(_limit(n, 10000, "comb argument"), k)
_FUNCS["perm"] = lambda n, k=None: math.perm(_limit(n, 5000, "perm argument"), k)
_FUNCS["round"] = lambda x, digits=None: round(x) if digits is None else round(x, _limit(digits, 300, "number of digits"))
_FUNCS["factorial"] = lambda n: math.factorial(_limit(n, 2000, "factorial argument"))
_CONSTS = {"pi": math.pi, "e": math.e, "tau": math.tau}


def _limit(n, cap, what):
    if abs(n) > cap:
        raise ValueError(f"{what} too large (limit {cap})")
    return n


def _eval(node):
    if isinstance(node, ast.Expression):
        return _eval(node.body)
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return node.value
    if isinstance(node, ast.Name) and node.id in _CONSTS:
        return _CONSTS[node.id]
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY:
        return _UNARY[type(node.op)](_eval(node.operand))
    if isinstance(node, ast.BinOp) and type(node.op) in _BIN:
        left, right = _eval(node.left), _eval(node.right)
        if isinstance(node.op, ast.Pow):
            _limit(right, 10000, "exponent")
            if isinstance(left, int) and isinstance(right, int) and right > 0:
                if left.bit_length() * right > 200000:
                    raise ValueError("result too large")
        return _BIN[type(node.op)](left, right)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in _FUNCS
        and not node.keywords
    ):
        return _FUNCS[node.func.id](*[_eval(a) for a in node.args])
    raise ValueError(f"unsupported syntax: {ast.dump(node)[:60]}")


def _fmt(x, digits: int = 15) -> str:
    if isinstance(x, float):
        if x.is_integer() and abs(x) < 1e15:
            return str(int(x))
        return f"{x:.{digits}g}"
    if isinstance(x, int) and x.bit_length() > 14000:  # Python refuses to print more than 4300 digits
        raise ValueError(f"the result has about {int(x.bit_length() * 0.30103) + 1} digits, too many to show; use log10(...) for its size")
    return str(x)

def _num(value, kind=int):
    """Models often send numbers as text."""
    if isinstance(value, str):
        value = value.strip().lstrip("#")
        if re.fullmatch(r"[+-]?[1-9]\d{0,2}(?:,\d{3})+(?:\.\d+)?", value):
            value = value.replace(",", "")  # 1,250 is 1250
        value = value.replace(",", ".")
    elif value is None:
        value = 0
    return kind(float(value))



# Factor to the base unit of each kind.
_UNITS = {
    "length": {
        "mm": 0.001, "cm": 0.01, "m": 1, "km": 1000, "in": 0.0254, "inch": 0.0254,
        "ft": 0.3048, "foot": 0.3048, "feet": 0.3048, "yd": 0.9144, "mi": 1609.344,
        "mile": 1609.344, "nmi": 1852,
    },
    "mass": {
        "mg": 1e-6, "g": 0.001, "kg": 1, "t": 1000, "oz": 0.028349523125,
        "lb": 0.45359237, "lbs": 0.45359237, "st": 6.35029318,
    },
    "volume": {
        "ml": 0.001, "cl": 0.01, "dl": 0.1, "l": 1, "m3": 1000, "tsp": 0.00492892159375,
        "tbsp": 0.01478676478125, "floz": 0.0295735295625, "cup": 0.2365882365,
        "pt": 0.473176473, "qt": 0.946352946, "gal": 3.785411784,
    },
    "time": {
        "ms": 0.001, "s": 1, "sec": 1, "min": 60, "h": 3600, "hr": 3600, "hour": 3600,
        "day": 86400, "d": 86400, "week": 604800, "year": 31557600,
    },
    "data": {
        "bit": 0.125, "b": 1, "byte": 1, "kb": 1e3, "mb": 1e6, "gb": 1e9, "tb": 1e12,
        "kbit": 125, "mbit": 125e3, "gbit": 125e6, "tbit": 125e9,
        "kib": 1024, "mib": 1024**2, "gib": 1024**3, "tib": 1024**4,
    },
    "speed": {"m/s": 1, "km/h": 1 / 3.6, "kph": 1 / 3.6, "mph": 0.44704, "kn": 0.514444, "knot": 0.514444},
    "area": {"cm2": 1e-4, "m2": 1, "km2": 1e6, "ha": 1e4, "ft2": 0.09290304, "acre": 4046.8564224},
    "energy": {"j": 1, "kj": 1000, "cal": 4.184, "kcal": 4184, "wh": 3600, "kwh": 3.6e6},
    "pressure": {"pa": 1, "kpa": 1000, "bar": 1e5, "atm": 101325, "psi": 6894.757293168},
}
_TEMPS = {"c", "f", "k", "celsius", "fahrenheit", "kelvin"}


def _unit_key(u: str) -> str:
    u = str(u).strip().replace("°", "").replace(" ", "").replace("²", "2").replace("³", "3")
    if u in ("Kb", "Mb", "Gb", "Tb"):  # small b = bit
        return u[0].lower() + "bit"
    u = u.lower()
    known = {k for table in _UNITS.values() for k in table}
    for singular in (u[:-1], u[:-2]) if u.endswith("s") and u not in known else ():
        if singular in known:
            return singular
    return u


def _add_months(d: datetime, n: int) -> datetime:
    """n months later, on the last day of the month when the day does not exist there."""
    m = d.month - 1 + n
    year, month = d.year + m // 12, m % 12 + 1
    if not 1 <= year <= 9999:
        raise ValueError("the year must be between 1 and 9999")
    return d.replace(year=year, month=month, day=min(d.day, calendar.monthrange(year, month)[1]))


def _parse_dt(s: str, tz: str = "") -> datetime:
    """A date or time in the timezone of the valve, without tzinfo so that any two can be compared."""
    s = str(s or "").strip()
    zone = ZoneInfo(tz) if tz else None
    if s.lower() in ("now", "today"):
        now = datetime.now(zone).replace(tzinfo=None)
        return now if s.lower() == "now" else now.replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        d = datetime.fromisoformat(s)
        return d.astimezone(zone).replace(tzinfo=None) if d.tzinfo else d
    except ValueError:
        pass
    for f in ("%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%d-%m-%Y %H:%M", "%d/%m/%Y %H:%M"):
        try:
            return datetime.strptime(s, f)
        except ValueError:
            continue
    raise ValueError(f"cannot read date '{s}'; use YYYY-MM-DD or YYYY-MM-DD HH:MM")


class Tools:
    class Valves(BaseModel):
        default_timezone: str = Field(
            "", description="IANA timezone used when none is given. Empty = the server's local timezone."
        )

    def __init__(self):
        self.valves = self.Valves()

    async def calculate(self, expression: str) -> str:
        """
        Evaluate a maths expression exactly. Use this for ANY arithmetic instead of computing it yourself.
        Supports + - * / // % **, parentheses, pi, e, and functions such as sqrt, log, log10, sin, cos, tan,
        factorial, comb, gcd, round, min, max. Angles are in radians: write sin(radians(30)) for 30 degrees. Percent example: "15% of 80" is written as "0.15 * 80".

        :param expression: The expression, for example "(1249.50 * 12) / 3 + sqrt(144)".
        :return: The result, or an error message explaining what to fix.
        """
        expression = str(expression if expression is not None else "").strip()
        if not expression:
            return "Error: no expression given."
        try:
            expr = expression.replace("^", "**").replace("×", "*").replace("÷", "/")
            if len(expr) > 500:
                return "Error: expression too long."
            return f"{expression} = {_fmt(_eval(ast.parse(expr.strip(), mode='eval')))}"
        except ZeroDivisionError:
            return "Error: division by zero."
        except Exception as e:
            hint = " Use '.' as the decimal separator." if "," in expression else ""
            return f"Error: {e}.{hint}"

    async def convert_units(self, value: float, from_unit: str, to_unit: str) -> str:
        """
        Convert a quantity between units of the same kind: length, mass, volume, time, data size,
        speed, area, energy, pressure or temperature.

        :param value: The number to convert, for example 5.5.
        :param from_unit: Unit to convert from, for example "km", "lb", "gal", "mph", "GiB", "F".
        :param to_unit: Unit to convert to, for example "mi", "kg", "l", "km/h", "MB", "C".
        :return: The converted value, or the list of supported units if one is unknown.
        """
        try:
            value = _num(value, float)
        except ValueError:
            return f"Error: '{value}' is not a number."
        a, b = _unit_key(from_unit), _unit_key(to_unit)
        if a in _TEMPS and b in _TEMPS:
            a, b = a[0], b[0]
            kelvin = {"c": value + 273.15, "f": (value - 32) * 5 / 9 + 273.15, "k": value}[a]
            out = {"c": kelvin - 273.15, "f": (kelvin - 273.15) * 9 / 5 + 32, "k": kelvin}[b]
            return f"{_fmt(value)} °{a.upper()} = {_fmt(round(out, 4))} °{b.upper()}"
        for kind, table in _UNITS.items():
            if a in table and b in table:
                out = value * table[a] / table[b]
                bits = " Mb and Gb were read as megabit and gigabit; write MB or GB for bytes." if "bit" in (a + b) and "bit" not in f"{from_unit}{to_unit}".lower() else ""
                return f"{_fmt(value)} {from_unit} = {_fmt(out, 12)} {to_unit} ({kind}){bits}"
        known = "; ".join(f"{k}: {', '.join(t)}" for k, t in _UNITS.items())
        return f"Error: cannot convert '{from_unit}' to '{to_unit}'. Supported units — {known}; temperature: C, F, K."

    async def current_time(self, timezone: str = "") -> str:
        """
        Get the current date, time, weekday and ISO week number. Use this whenever the answer depends on today's date.

        :param timezone: IANA timezone name such as "Europe/Berlin" or "America/New_York". Leave empty for the default.
        :return: The current local date and time.
        """
        name = timezone.strip() or self.valves.default_timezone
        try:
            now = datetime.now(ZoneInfo(name)) if name else datetime.now().astimezone()
        except Exception:
            return f"Error: unknown timezone '{timezone}'. Use an IANA name like 'Europe/Berlin'."
        return (
            f"{now:%A %Y-%m-%d %H:%M:%S} {name or now.tzname()} (UTC{now:%z}), "
            f"ISO week {now.isocalendar().week}, day {now.timetuple().tm_yday} of the year"
        )

    async def date_difference(self, start: str, end: str) -> str:
        """
        Compute the exact time between two dates or datetimes.

        :param start: Start date, "YYYY-MM-DD" or "YYYY-MM-DD HH:MM", or "today" (from midnight) or "now".
        :param end: End date in the same format, or "today".
        :return: The difference in days, weeks, and years/months/days.
        """
        try:
            a, b = _parse_dt(start, self.valves.default_timezone), _parse_dt(end, self.valves.default_timezone)
            lo, hi = sorted((a, b))
            # Whole months first, then the days left over.
            months = (hi.year - lo.year) * 12 + hi.month - lo.month
            if _add_months(lo, months) > hi:
                months -= 1
            days = (hi - _add_months(lo, months)).days
        except Exception as e:
            return f"Error: {e}"
        sign = "-" if b < a else ""
        total = hi - lo
        out = (
            f"From {a:%Y-%m-%d %H:%M} ({a:%A}) to {b:%Y-%m-%d %H:%M} ({b:%A}): "
            f"{sign}{total.days} days ({sign}{total.days / 7:.1f} weeks), "
            f"or {sign}{months // 12} years, {months % 12} months, {days} days"
        )
        if total.seconds:
            out += f", plus {total.seconds // 3600} h {total.seconds % 3600 // 60} min"
        return out

    async def add_to_date(self, start: str, days: int = 0, weeks: int = 0, months: int = 0, years: int = 0) -> str:
        """
        Add (or subtract, with negative numbers) days, weeks, months and years to a date.

        :param start: Start date, "YYYY-MM-DD" or "today".
        :param days: Days to add. Negative subtracts.
        :param weeks: Weeks to add. Negative subtracts.
        :param months: Months to add. Negative subtracts.
        :param years: Years to add. Negative subtracts.
        :return: The resulting date and its weekday.
        """
        try:
            d = _add_months(_parse_dt(start, self.valves.default_timezone), _num(months) + 12 * _num(years))
            d += timedelta(days=_num(days), weeks=_num(weeks))
        except Exception as e:
            return f"Error: {e}"
        return f"{d:%Y-%m-%d} ({d:%A}), ISO week {d.isocalendar().week}"
