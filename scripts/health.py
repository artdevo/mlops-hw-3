"""make health: опрашивает приложение; код возврата != 0, если обязательные зависимости недоступны. LLM — отдельной строкой."""
import json
import sys
import urllib.request

try:
    with urllib.request.urlopen("http://localhost:8000/health", timeout=10) as r:
        data = json.load(r)
except Exception as e:  # noqa: BLE001
    print(f"app: unavailable ({type(e).__name__})")
    sys.exit(1)

print("app:", data["status"], "| config:", data["config_version"],
      "| режим:", "ЛАБОРАТОРНЫЙ (TEST_MODE=1: /_test/* включены)" if data.get("test_mode") else "обычный")
for name, state in data["required"].items():
    print(f"  {name}: {state}")
print("llm (необязательная для health зависимость):", data["llm"])
sys.exit(0 if data["status"] == "ok" else 1)
