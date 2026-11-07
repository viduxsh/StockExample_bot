import re

def parse_time_formula(s: str) -> int:
    """Parse a duration string with formula 'd, h, m, s' into total seconds.

    Supported units:
      - 'd': days -> 86400 seconds
      - 'h': hours -> 3600 seconds
      - 'm': minutes -> 60 seconds
      - 's': seconds -> 1 second

    Examples:
      - '1d' -> 86400
      - '12h' -> 43200
      - '30m' -> 1800
      - '10s' -> 10
      - '1d, 12h, 30m, 10s' -> 131410
      - '1d2h30m' -> 95400
      - '2h 15m' -> 8100
      - '86400' -> 86400 (raw seconds fallback)
    """
    if not s or not isinstance(s, str):
        raise ValueError("Empty or invalid time string.")

    clean_s = s.strip().lower()
    if '-' in clean_s:
        raise ValueError("Duration cannot be negative.")

    matches = re.findall(r'(\d+)\s*([dhms])', clean_s)
    if not matches:
        if clean_s.isdigit():
            val = int(clean_s)
            if val <= 0:
                raise ValueError("Duration must be greater than 0.")
            return val
        raise ValueError(
            f"Invalid time format '{s}'. Use a formula with d, h, m, s "
            "(e.g. 1d, 12h, 30m, 10s or 1d, 2h)."
        )

    multipliers = {'d': 86400, 'h': 3600, 'm': 60, 's': 1}
    total_seconds = sum(int(val) * multipliers[unit] for val, unit in matches)
    if total_seconds <= 0:
        raise ValueError("Duration must be greater than 0.")
    return total_seconds


def format_time_formula(seconds: int) -> str:
    """Format total seconds into human-readable formula using d, h, m, s.

    Examples:
      - 86400 -> '1d'
      - 43200 -> '12h'
      - 131410 -> '1d 12h 30m 10s'
      - 10 -> '10s'
    """
    if seconds <= 0:
        return "0s"
    parts = []
    d, remainder = divmod(seconds, 86400)
    h, remainder = divmod(remainder, 3600)
    m, s = divmod(remainder, 60)
    if d > 0:
        parts.append(f"{d}d")
    if h > 0:
        parts.append(f"{h}h")
    if m > 0:
        parts.append(f"{m}m")
    if s > 0 or not parts:
        parts.append(f"{s}s")
    return " ".join(parts)
