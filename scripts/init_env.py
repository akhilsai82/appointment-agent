"""Create .env with random secrets. Never overwrites an existing file. Standard library only."""

import secrets
from pathlib import Path

root = Path(__file__).resolve().parent.parent
target = root / ".env"

if target.exists():
    raise SystemExit(".env already exists; leaving it alone")
lines = (root / ".env.example").read_text(encoding="utf-8").splitlines()
filled = [line.replace("<random>", secrets.token_hex(24)) for line in lines]
target.write_text("\n".join(filled) + "\n", encoding="utf-8")
print("Wrote .env. Add your ANTHROPIC_API_KEY to enable the agent.")
