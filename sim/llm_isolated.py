"""把一次 LLM 调用放到独立子进程，流式片段通过 JSON 行回传。

主交易进程只持有当前 prompt 和回传片段；模型客户端、连接池和可能的内存在
调用结束时随子进程一起退出，调用异常也不会拖垮交易服务。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def enabled() -> bool:
    return os.environ.get("TRADER_AI_SUBPROCESS", "0").strip().lower() in {"1", "true", "yes", "on"}


def chat_stream(system: str, user: str, max_tokens: int | None = 2048,
                temperature: float = 0.3, reasoning_effort: str = "low",
                on_piece=None, *, diagnostics: dict | None = None,
                candidate_parser=None) -> tuple[str, dict]:
    request = {
        "system": system,
        "user": user,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "reasoning_effort": reasoning_effort,
        "parse_plan": candidate_parser is not None,
    }
    env = os.environ.copy()
    old_path = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(ROOT) + (os.pathsep + old_path if old_path else "")
    cmd = [sys.executable, "-u", "-m", "sim.llm_process"]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        cwd=str(ROOT),
        env=env,
    )
    result = None
    logs: list[str] = []
    try:
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(json.dumps(request, ensure_ascii=False))
        proc.stdin.close()
        for raw in proc.stdout:
            line = raw.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                if len(logs) < 20:
                    logs.append(line)
                continue
            kind = msg.get("type")
            if kind == "piece":
                if on_piece is not None:
                    on_piece(str(msg.get("text") or ""), str(msg.get("kind") or "content"))
            elif kind == "result":
                result = (
                    str(msg.get("text") or ""),
                    msg.get("usage") if isinstance(msg.get("usage"), dict) else {},
                    msg.get("diagnostics") if isinstance(msg.get("diagnostics"), dict) else {},
                )
            elif kind == "error":
                raise RuntimeError(str(msg.get("error") or "LLM 子进程调用失败"))
        code = proc.wait()
    except BaseException:
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass
        raise
    finally:
        try:
            if proc.stdin is not None and not proc.stdin.closed:
                proc.stdin.close()
        except Exception:
            pass
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except Exception:
            pass
    if result is None:
        detail = " | ".join(logs[-3:])[:300]
        raise RuntimeError(f"LLM 子进程未返回结果 (exit={code}){': ' + detail if detail else ''}")
    text, usage, diag = result
    if diagnostics is not None:
        diagnostics.update(diag)
    return text, usage
