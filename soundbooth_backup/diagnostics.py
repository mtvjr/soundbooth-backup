"""Developer diagnostics without exception payloads, locals, or source text."""

import sys
import traceback


def unexpected_failure(error: Exception, operation: str) -> str:
    """Retain useful stack locations while excluding credentials carried by errors."""
    kind = type(error).__name__
    lines = [f"Unexpected {kind} during {operation}:"]
    lines.extend(
        f"  {frame.filename}:{frame.lineno} in {frame.name}"
        for frame in traceback.extract_tb(error.__traceback__)
    )
    print("\n".join(lines), file=sys.stderr)
    return f"An unexpected {kind} occurred. See terminal diagnostics for details."
