"""Tests for tools/calc_time.py. Run: python tests/test_calc_time.py"""

import asyncio
import importlib.util
import sys
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "calc_time", Path(__file__).resolve().parent.parent / "tools" / "calc_time.py"
)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
T = mod.Tools()
run = asyncio.run


def test_calculate():
    assert run(T.calculate("(1249.50 * 12) / 3 + sqrt(144)")).endswith("= 5010")
    assert run(T.calculate("2^10")).endswith("= 1024")
    assert run(T.calculate("factorial(20)")).endswith("= 2432902008176640000")
    assert run(T.calculate("0.1 + 0.2")).endswith("= 0.3")
    assert run(T.calculate("round(pi, 4)")).endswith("= 3.1416")


def test_calculate_rejects_unsafe_and_huge():
    for bad in ("__import__('os').system('id')", "9**9**9", "open('x')", "(1).__class__", "1/0", "3,5 * 2", "factorial(99999)"):
        assert run(T.calculate(bad)).startswith("Error"), bad


def test_convert():
    assert "= 62.1371192237 mi" in run(T.convert_units(100, "km", "mi"))
    assert "= 100 °C" in run(T.convert_units(212, "F", "C"))
    assert "= 1024 MiB" in run(T.convert_units(1, "GiB", "MiB"))
    assert run(T.convert_units(1, "kg", "km")).startswith("Error")


def test_dates():
    out = run(T.date_difference("2024-01-31", "2026-11-10"))
    assert "1014 days" in out and "2 years, 9 months, 10 days" in out
    assert run(T.date_difference("2026-03-01", "2026-02-01")).count("-28 days") == 1
    assert run(T.add_to_date("2024-01-31", months=1)).startswith("2024-02-29 (Thursday)")
    assert run(T.add_to_date("2026-11-10", days=-10, years=1)).startswith("2027-10-31")
    assert run(T.add_to_date("not a date")).startswith("Error")


def test_time():
    assert "UTC+0900" in run(T.current_time("Asia/Tokyo"))
    assert "UTC" in run(T.current_time())
    assert run(T.current_time("Mars/Olympus")).startswith("Error")


def test_never_stalls_and_never_rounds():
    import time
    T = mod.Tools()
    started = time.monotonic()
    for expr in ("comb(10000000, 5000000)", "perm(9000000, 4000000)", "round(1.5, 10**9)"):
        assert "too large" in run(T.calculate(expr)), expr
    assert "too many to show" in run(T.calculate("factorial(2000)"))
    assert time.monotonic() - started < 1
    assert run(T.calculate("comb(49, 6)")).endswith("= 13983816") and run(T.calculate("round(2.675, 1)")).endswith("= 2.7")
    assert run(T.calculate("12345678901.55 + 1")).endswith("= 12345678902.55")
    assert run(T.calculate("0.1 + 0.2")).endswith("= 0.3")
    assert run(T.calculate(None)).startswith("Error")


def test_today_and_date_parts():
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    T = mod.Tools()
    tomorrow = f"{datetime.now() + timedelta(days=1):%Y-%m-%d}"
    out = run(T.date_difference("today", tomorrow))
    assert ": 1 days" in out and "plus" not in out, out
    out = run(T.date_difference("2025-01-31", "2025-03-01"))
    assert "29 days" in out and "0 years, 1 months, 1 days" in out, out
    assert "1 years, 0 months, 0 days" in run(T.date_difference("2024-02-29", "2025-02-28"))
    out = run(T.date_difference("2025-03-01", "2025-01-31"))
    assert "-29 days" in out and "-0 years, 1 months, 1 days" in out, out
    assert "days" in run(T.date_difference("2025-01-01T00:00:00Z", "2025-02-01"))
    assert run(T.add_to_date("2025-01-31", months="1")).startswith("2025-02-28")
    assert run(T.add_to_date("2025-01-31", days="30")).startswith("2025-03-02")
    assert run(T.add_to_date("2025-01-31", years=9000)).startswith("Error")
    T.valves.default_timezone = "Etc/GMT+12"
    assert run(T.add_to_date("today")).startswith(f"{datetime.now(ZoneInfo('Etc/GMT+12')):%Y-%m-%d}")


def test_units_as_people_write_them():
    T = mod.Tools()
    assert "= 160.9344 km" in run(T.convert_units("100", "miles", "km"))
    assert "= 254 cm" in run(T.convert_units(100, "inches", "cm"))
    assert run(T.convert_units("1,250", "g", "kg")).startswith("1250 g = 1.25 kg")
    out = run(T.convert_units(100, "Mb", "MB"))
    assert "= 12.5 MB" in out and "megabit" in out
    assert run(T.convert_units("many", "g", "kg")).startswith("Error")


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok    {name}")
            except Exception as e:  # noqa: BLE001
                failed += 1
                print(f"FAIL  {name}: {type(e).__name__}: {e}")
    sys.exit(1 if failed else 0)
