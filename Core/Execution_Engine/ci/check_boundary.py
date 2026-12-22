"""Prevent other AlgoT services from acquiring a broker order submission path."""
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[3]
PATTERNS = (
    re.compile(r"(?<!paper-)api\.alpaca\.markets/v2/orders", re.I),
    re.compile(r"paper-api\.alpaca\.markets", re.I),
    re.compile(r"\bTradingClient\s*\("),
    re.compile(r"\bsubmit_order\s*\("),
    re.compile(r"/v2/orders(?:\b|[/:])"),
)


def main():
    violations = []
    for area in ("Core", "Data", "Monitoring", "kubernetes"):
        for path in (ROOT / area).rglob("*"):
            if path.suffix not in (".py", ".yaml", ".yml") or any(part in ("Execution_Engine", "execution", "tests", "test", "ci", "__pycache__", ".venv", "site-packages") for part in path.parts):
                continue
            content = path.read_text(encoding="utf8", errors="replace")
            if any(pattern.search(content) for pattern in PATTERNS):
                violations.append(str(path.relative_to(ROOT)))
    if violations:
        raise SystemExit("Broker trading API boundary violated: " + ", ".join(violations))
    print("Broker trading API boundary: only Execution Engine has order access")


if __name__ == "__main__":
    main()
