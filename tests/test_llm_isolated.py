import json

import pytest

from sim import llm_isolated


class _FakeStdin:
    def __init__(self):
        self.data = ""
        self.closed = False

    def write(self, value):
        self.data += value

    def close(self):
        self.closed = True


class _FakeStdout:
    def __init__(self, lines):
        self.lines = lines

    def __iter__(self):
        yield from self.lines

    def close(self):
        pass


class _FakeProc:
    def __init__(self, lines, code=0):
        self.stdin = _FakeStdin()
        self.stdout = _FakeStdout(lines)
        self.code = code
        self.killed = False

    def wait(self, timeout=None):
        return self.code

    def kill(self):
        self.killed = True


def _popen(lines, code=0):
    return lambda *args, **kwargs: _FakeProc(lines, code)


def test_isolated_call_streams_and_returns_result(monkeypatch):
    lines = [
        json.dumps({"type": "piece", "text": "think", "kind": "reasoning"}) + "\n",
        json.dumps({"type": "piece", "text": '{"ok":', "kind": "content"}) + "\n",
        json.dumps({"type": "result", "text": '{"ok":true}', "usage": {"total_tokens": 3},
                    "diagnostics": {"termination": "done"}}) + "\n",
    ]
    monkeypatch.setattr(llm_isolated.subprocess, "Popen", _popen(lines))
    pieces = []
    diag = {}
    text, usage = llm_isolated.chat_stream(
        "system", "user", on_piece=lambda t, k: pieces.append((t, k)),
        diagnostics=diag,
    )
    assert text == '{"ok":true}'
    assert usage == {"total_tokens": 3}
    assert diag == {"termination": "done"}
    assert pieces == [("think", "reasoning"), ('{"ok":', "content")]


def test_isolated_call_surfaces_child_error(monkeypatch):
    lines = [json.dumps({"type": "error", "error": "RuntimeError: boom"}) + "\n"]
    monkeypatch.setattr(llm_isolated.subprocess, "Popen", _popen(lines, code=1))
    with pytest.raises(RuntimeError, match="boom"):
        llm_isolated.chat_stream("system", "user")
