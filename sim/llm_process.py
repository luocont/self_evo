"""单次 LLM 调用的子进程入口，stdin 读一个 JSON 请求，stdout 回传 JSON 行。"""
from __future__ import annotations

import json
import sys


def _emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def main() -> None:
    raw = sys.stdin.readline().strip()
    if not raw:
        return
    request = json.loads(raw)
    from sim import llm

    candidate_parser = None
    if request.get("parse_plan"):
        from sim.ai_decider import _parse_plan_json
        candidate_parser = _parse_plan_json

    def on_piece(text: str, kind: str) -> None:
        _emit({"type": "piece", "text": text, "kind": kind})

    diagnostics: dict = {}
    try:
        content, usage = llm.chat_stream(
            request["system"],
            request["user"],
            max_tokens=request.get("max_tokens"),
            temperature=float(request.get("temperature", 0.3)),
            reasoning_effort=str(request.get("reasoning_effort", "low")),
            on_piece=on_piece,
            diagnostics=diagnostics,
            candidate_parser=candidate_parser,
        )
        _emit({"type": "result", "text": content, "usage": usage,
               "diagnostics": diagnostics})
    except Exception as exc:
        _emit({"type": "error", "error": f"{type(exc).__name__}: {exc}"})
        raise SystemExit(1)


if __name__ == "__main__":
    main()
