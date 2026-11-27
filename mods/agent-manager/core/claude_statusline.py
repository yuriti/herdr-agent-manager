"""Claude Code statusLine command: records the subscription limits Claude
passes on stdin (rate_limits) for the Herdr footer, and prints nothing."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from am.limits import record_claude
    record_claude(json.loads(sys.stdin.read() or "{}"))
except Exception:
    pass
