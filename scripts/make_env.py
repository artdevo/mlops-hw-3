"""Создаёт .env и дописывает недостающие токены для ВСЕХ учётных записей из data/service_state.json (идемпотентно).
Существующие значения (в том числе ключ LLM) никогда не перезаписываются."""
import json
import re
import secrets
from pathlib import Path

root = Path(__file__).resolve().parents[1]


def token_names(identities: list[dict]) -> list[str]:
    return [f"TOKEN_{re.sub(r'[^A-Za-z0-9]', '_', i['user_id']).upper()}" for i in identities]


def ensure_tokens(text: str, names: list[str]) -> str:
    """Для каждого имени гарантирует строку NAME=<значение>: пустое значение заполняется, отсутствующая строка дописывается."""
    lines = text.splitlines()
    for name in names:
        idx = next((n for n, l in enumerate(lines) if l.startswith(name + "=")), None)
        if idx is None:
            lines.append(f"{name}={secrets.token_urlsafe(24)}")
        elif not lines[idx].split("=", 1)[1].strip():
            lines[idx] = f"{name}={secrets.token_urlsafe(24)}"
    return "\n".join(lines) + "\n"


def main() -> None:
    env_path, example = root / ".env", root / ".env.example"
    created = not env_path.exists()
    text = example.read_text(encoding="utf-8") if created else env_path.read_text(encoding="utf-8")
    state = root / "data" / "service_state.json"
    names = token_names(json.loads(state.read_text(encoding="utf-8"))["identities"]) if state.exists() else \
        ["TOKEN_ALICE", "TOKEN_ANTON", "TOKEN_OLGA", "TOKEN_BORIS"]
    new_text = ensure_tokens(text, names)
    if created or new_text != text:
        env_path.write_text(new_text, encoding="utf-8")
    if created:
        print(".env создан. Заполните в нём LLM_BASE_URL, LLM_API_KEY, LLM_MODEL (ключ в репозиторий и образы не попадает).")


if __name__ == "__main__":
    main()
