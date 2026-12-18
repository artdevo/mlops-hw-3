"""Проверка возможностей OpenAI-совместимой модели из .env: что поддерживает, а что нужно обходить.

  make llm-smoke                      # базовые проверки (около 8 коротких запросов)
  make llm-smoke ARGS="--probe 12"    # + пробная параллельная нагрузка: сколько 429 и какой Retry-After

Результат: results/llm_capabilities.json (ключ и токены в него не попадают). От него зависит реализация app/llm/openai_compat.py.
"""
import argparse
import json
import os
import pathlib
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import httpx

BASE = os.environ.get("LLM_BASE_URL", "").rstrip("/")
KEY = os.environ.get("LLM_API_KEY", "")
MODEL = os.environ.get("LLM_MODEL", "")
TOOLS = [
    {"type": "function", "function": {"name": "get_account", "description": "Тариф организации пользователя",
                                      "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "get_service_status", "description": "Статус сервиса",
                                      "parameters": {"type": "object", "additionalProperties": False,
                                                     "properties": {"service_id": {"type": "string",
                                                                                   "enum": ["upload", "auth", "search"]}},
                                                     "required": ["service_id"]}}},
]


def hdr():
    return {"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"}


def short(e: Exception) -> str:
    if isinstance(e, httpx.HTTPStatusError):
        return f"HTTP {e.response.status_code}: {e.response.text[:200]}"
    return f"{type(e).__name__}: {str(e)[:200]}"


def chat(payload: dict, timeout=60.0) -> dict:
    r = httpx.post(f"{BASE}/chat/completions", headers=hdr(), json={"model": MODEL, **payload}, timeout=timeout)
    r.raise_for_status()
    return r.json()


def stream_chat(payload: dict, timeout=60.0) -> dict:
    """Разбирает SSE: собирает текст, tool_calls по индексам, usage; меряет время до первого непустого текста."""
    t0 = time.monotonic()
    out = {"text": "", "tool_calls": {}, "usage": None, "chunks": 0, "ttft_s": None, "total_s": None, "finish": None}
    with httpx.stream("POST", f"{BASE}/chat/completions", headers=hdr(), timeout=timeout,
                      json={"model": MODEL, "stream": True, **payload}) as r:
        if r.status_code >= 400:
            r.read()
            raise httpx.HTTPStatusError("stream failed", request=r.request, response=r)
        for line in r.iter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            ev = json.loads(data)
            out["chunks"] += 1
            if ev.get("usage"):
                out["usage"] = ev["usage"]
            for ch in ev.get("choices") or []:
                d = ch.get("delta") or {}
                if d.get("content"):
                    if out["ttft_s"] is None:
                        out["ttft_s"] = round(time.monotonic() - t0, 3)
                    out["text"] += d["content"]
                for tc in d.get("tool_calls") or []:
                    slot = out["tool_calls"].setdefault(tc.get("index", 0), {"name": "", "arguments": ""})
                    f = tc.get("function") or {}
                    slot["name"] += f.get("name") or ""
                    slot["arguments"] += f.get("arguments") or ""
                if ch.get("finish_reason"):
                    out["finish"] = ch["finish_reason"]
    out["total_s"] = round(time.monotonic() - t0, 3)
    return out


def check(name, fn, results):
    t0 = time.monotonic()
    try:
        res = fn()
        res = {"ok": True, **res}
    except Exception as e:  # noqa: BLE001
        res = {"ok": False, "error": short(e)}
    res["seconds"] = round(time.monotonic() - t0, 2)
    results[name] = res
    print(f"{'OK  ' if res['ok'] else 'FAIL'} {name:28s} {json.dumps({k: v for k, v in res.items() if k not in ('ok',)}, ensure_ascii=False)[:220]}")


def t_models():
    r = httpx.get(f"{BASE}/models", headers=hdr(), timeout=15)
    r.raise_for_status()
    ids = [m.get("id") for m in r.json().get("data", [])]
    return {"listed": len(ids), "model_present": MODEL in ids if ids else None}


def t_plain():
    j = chat({"messages": [{"role": "user", "content": "Ответь одним словом: pong"}], "temperature": 0, "max_tokens": 20})
    return {"text": j["choices"][0]["message"]["content"], "usage": j.get("usage")}


def t_stream_usage():
    s = stream_chat({"messages": [{"role": "user", "content": "Назови три цвета радуги через запятую."}],
                     "temperature": 0, "max_tokens": 60, "stream_options": {"include_usage": True}})
    return {"chunks": s["chunks"], "ttft_s": s["ttft_s"], "total_s": s["total_s"], "usage_in_stream": s["usage"]}


def t_stream_plain():
    s = stream_chat({"messages": [{"role": "user", "content": "Скажи «привет»."}], "temperature": 0, "max_tokens": 20})
    return {"chunks": s["chunks"], "ttft_s": s["ttft_s"], "usage_in_stream": s["usage"]}


def _tool_msgs():
    return [{"role": "user", "content": "Проверь статус сервиса загрузки файлов (service_id=upload) с помощью инструмента."}]


def t_tool_call():
    j = chat({"messages": _tool_msgs(), "tools": TOOLS, "tool_choice": "auto", "temperature": 0, "max_tokens": 100})
    calls = j["choices"][0]["message"].get("tool_calls") or []
    if not calls:
        return {"tool_calls": 0, "text": (j["choices"][0]["message"].get("content") or "")[:100]}
    args = json.loads(calls[0]["function"]["arguments"])
    return {"tool_calls": len(calls), "name": calls[0]["function"]["name"], "args": args,
            "args_correct": args == {"service_id": "upload"}}


def t_tool_stream():
    s = stream_chat({"messages": _tool_msgs(), "tools": TOOLS, "tool_choice": "auto", "temperature": 0, "max_tokens": 100,
                     "stream_options": {"include_usage": True}})
    calls = list(s["tool_calls"].values())
    if not calls:
        return {"tool_calls": 0, "text": s["text"][:100]}
    args = json.loads(calls[0]["arguments"])
    return {"tool_calls": len(calls), "name": calls[0]["name"], "args": args, "args_correct": args == {"service_id": "upload"},
            "usage_in_stream": s["usage"]}


def t_roundtrip():
    j = chat({"messages": _tool_msgs(), "tools": TOOLS, "tool_choice": "auto", "temperature": 0, "max_tokens": 100})
    msg = j["choices"][0]["message"]
    calls = msg.get("tool_calls") or []
    if not calls:
        return {"skipped": "модель не вызвала инструмент"}
    messages = _tool_msgs() + [
        {"role": "assistant", "content": msg.get("content"), "tool_calls": calls},
        {"role": "tool", "tool_call_id": calls[0]["id"],
         "content": json.dumps({"service_id": "upload", "status": "degraded", "incident_id": "INC-17"})}]
    j2 = chat({"messages": messages, "tools": TOOLS, "temperature": 0, "max_tokens": 120})
    text = j2["choices"][0]["message"].get("content") or ""
    return {"final_text": text[:160], "mentions_status": "degraded" in text.lower() or "INC-17" in text}


def t_probe(n: int):
    def one(_):
        t0 = time.monotonic()
        try:
            r = httpx.post(f"{BASE}/chat/completions", headers=hdr(), timeout=60,
                           json={"model": MODEL, "messages": [{"role": "user", "content": "ok"}], "max_tokens": 5})
            return r.status_code, r.headers.get("retry-after"), time.monotonic() - t0
        except Exception as e:  # noqa: BLE001
            return type(e).__name__, None, time.monotonic() - t0
    with ThreadPoolExecutor(max_workers=n) as ex:
        res = list(ex.map(one, range(n)))
    codes: dict = {}
    for c, _, _ in res:
        codes[str(c)] = codes.get(str(c), 0) + 1
    lat = [t for c, _, t in res if c == 200]
    return {"parallel": n, "status_counts": codes, "retry_after_seen": sorted({str(ra) for _, ra, _ in res if ra}),
            "p50_s": round(statistics.median(lat), 2) if lat else None}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--probe", type=int, default=0, help="число параллельных запросов для пробы лимитов (0 = пропустить)")
    args = ap.parse_args()
    if not (BASE and KEY and MODEL):
        sys.exit("Заполните LLM_BASE_URL, LLM_API_KEY и LLM_MODEL в .env и перезапустите: make up")
    results: dict = {}
    print(f"model={MODEL} host={urlparse(BASE).netloc}\n")
    for name, fn in [("models_list", t_models), ("plain_completion", t_plain), ("stream_with_usage_option", t_stream_usage),
                     ("stream_without_options", t_stream_plain), ("tool_call", t_tool_call),
                     ("tool_call_stream", t_tool_stream), ("tool_roundtrip", t_roundtrip)]:
        check(name, fn, results)
    if args.probe:
        check("rate_probe", lambda: t_probe(args.probe), results)

    su, ts = results.get("stream_with_usage_option", {}), results.get("tool_call_stream", {})
    verdict = {
        "streaming": results.get("stream_without_options", {}).get("ok", False),
        "stream_usage_option_accepted": su.get("ok", False),
        "usage_reported_in_stream": bool(su.get("usage_in_stream")),
        "native_tool_calling": results.get("tool_call", {}).get("tool_calls", 0) > 0,
        "tool_args_valid": results.get("tool_call", {}).get("args_correct", False),
        "tool_calls_streamable": ts.get("tool_calls", 0) > 0,
        "tool_roundtrip_ok": bool(results.get("tool_roundtrip", {}).get("mentions_status")),
    }
    print("\nВывод:", json.dumps(verdict, ensure_ascii=False, indent=1))
    advice = []
    if not verdict["native_tool_calling"]:
        advice.append("Штатного tool calling нет: нужен запасной JSON-протокол команд с той же валидацией.")
    if not verdict["usage_reported_in_stream"]:
        advice.append("Usage в потоке не приходит: токены оцениваем локально и помечаем tokens_estimated=true.")
    if not verdict["stream_usage_option_accepted"]:
        advice.append("stream_options не принимается: вызывать стрим без него.")
    for a in advice:
        print("->", a)
    out = pathlib.Path("results"); out.mkdir(exist_ok=True)
    (out / "llm_capabilities.json").write_text(json.dumps(
        {"model": MODEL, "host": urlparse(BASE).netloc, "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
         "verdict": verdict, "advice": advice, "checks": results}, ensure_ascii=False, indent=1), encoding="utf-8")
    print("\nСохранено: results/llm_capabilities.json")


if __name__ == "__main__":
    main()
