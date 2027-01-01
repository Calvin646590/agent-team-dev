"""真实 Claude Code 运行时 + 本地假模型，供 test_runtime.py 使用。

假模型只按剧本返回工具调用；插件加载、hook、subagent、worktree、权限判断都由真实运行时执行。
不登录、不访问 Anthropic、不产生费用。
能证明「集成是通的」；不能证明「真实模型会照提示词做」。
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from harness import PLUGIN, TMP


def find_claude():
    """CLAUDE_BIN > PATH 里的 claude > 当前 Claude Code 会话自带的可执行文件。"""
    for path in (os.environ.get("CLAUDE_BIN"), shutil.which("claude"),
                 os.environ.get("CLAUDE_CODE_EXECPATH")):
        if path and os.access(path, os.X_OK):
            return path
    return None


def tool(name, **tool_input):
    return {"tool": name, "input": tool_input}


def text_of(content):
    if isinstance(content, str):
        return content
    parts = []
    for block in content:
        inner = block.get("text") or block.get("content") or ""
        parts.append(inner if isinstance(inner, str) else text_of(inner))
    return "\n".join(parts)


def script_name(body):
    """这段对话走哪个剧本：提示词里的 [[script:NAME]]，或内核派发的子任务 id。返回 (名字, 起始消息序号)。"""
    for i, msg in enumerate(body["messages"]):
        found = re.search(r"\[\[script:([\w-]+)\]\]|agent-team 子任务 ([\w.-]+)：", text_of(msg["content"])) \
            if msg["role"] == "user" else None
        if found:
            return found.group(1) or found.group(2), i
    return None, 0


class ApiError(Exception):
    """剧本故意制造的 API 错误，不算测试出错。"""


class MockModel:
    """按剧本回答：scripts[名字] 是一组步骤，每个工具轮次走一步。名字见 script_name。

    步骤可以是 tool(...)、tool(...) 的列表（同一条消息并发），或返回前两者的函数（入参为请求体）。
    剧本走完后回复 finals.get(NAME, "done")；finals 的值也可以是返回文本的函数。
    """

    def __init__(self, scripts, finals=None):
        self.scripts, self.finals = scripts, finals or {}
        self.requests, self.errors, self.count = [], [], 0
        self.lock = threading.Lock()
        model = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_HEAD(self):
                self.send_response(200)
                self.end_headers()

            do_GET = do_HEAD

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
                if "count_tokens" in self.path:
                    return self.send_json(200, {"input_tokens": 1})
                try:
                    message = model.answer(body)
                except Exception as e:  # 400 不会被运行时重试，避免测试挂住
                    if not isinstance(e, ApiError):
                        model.errors.append(repr(e))
                    return self.send_json(400, {"type": "error", "error": {
                        "type": "invalid_request_error", "message": repr(e)}})
                if not body.get("stream"):
                    return self.send_json(200, message)
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.end_headers()
                for event in stream_events(message):
                    self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())

            def send_json(self, code, obj):
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def answer(self, body):
        calls, final = [], "done"
        name, start = script_name(body)
        if name:
            rounds = sum(1 for m in body["messages"][start:] if m["role"] == "assistant"
                         and isinstance(m["content"], list)
                         and any(b.get("type") == "tool_use" for b in m["content"]))
            steps = self.scripts[name]
            step = steps[rounds] if rounds < len(steps) else None
            step = step(body) if callable(step) else step
            calls = [] if step is None else step if isinstance(step, list) else [step]
            if not calls:
                final = self.finals.get(name, "done")
                final = final(body) if callable(final) else final
        with self.lock:
            self.requests.append(body)
            base = self.count
            self.count += max(1, len(calls))
        content = [{"type": "tool_use", "id": f"toolu_{base + i:05d}", "name": c["tool"], "input": c["input"]}
                   for i, c in enumerate(calls)] or [{"type": "text", "text": final}]
        return {"id": f"msg_{base:05d}", "type": "message", "role": "assistant",
                "model": body.get("model", "mock"), "content": content,
                "stop_reason": "tool_use" if calls else "end_turn", "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1}}


def stream_events(message):
    yield {"type": "message_start", "message": {**message, "content": [], "stop_reason": None}}
    for i, block in enumerate(message["content"]):
        if block["type"] == "tool_use":
            start, delta = {**block, "input": {}}, {"type": "input_json_delta",
                                                    "partial_json": json.dumps(block["input"])}
        else:
            start, delta = {"type": "text", "text": ""}, {"type": "text_delta", "text": block["text"]}
        yield {"type": "content_block_start", "index": i, "content_block": start}
        yield {"type": "content_block_delta", "index": i, "delta": delta}
        yield {"type": "content_block_stop", "index": i}
    yield {"type": "message_delta", "delta": {"stop_reason": message["stop_reason"], "stop_sequence": None},
           "usage": {"output_tokens": 1}}
    yield {"type": "message_stop"}


class Run:
    """一次无头会话的结果。results 是 (是否出错, 文本) 列表，含 subagent 的工具结果。"""

    def __init__(self, proc, model):
        self.code, self.stderr = proc.returncode, proc.stderr
        self.events = [json.loads(line) for line in proc.stdout.splitlines() if line.startswith("{")]
        self.requests, self.errors = model.requests, model.errors
        self.results = [(bool(b.get("is_error")), text_of([b]))
                        for e in self.events if e.get("type") == "user"
                        for b in e["message"]["content"]
                        if isinstance(b, dict) and b.get("type") == "tool_result"]

    def init(self):
        return next(e for e in self.events if e.get("subtype") == "init")

    def sent(self, needle, to=None):
        """needle 是否出现在发给模型的消息里；to 限定某个剧本 / 子任务。"""
        return any(needle in text_of(m["content"]) for r in self.requests if to in (None, script_name(r)[0])
                   for m in r["messages"])

    def denials(self):
        """没有授权而被拒的调用：命令或文件路径。"""
        return [d["tool_input"].get("command") or d["tool_input"].get("file_path") or d["tool_name"]
                for d in self.events[-1].get("permission_denials", [])]

    def failed(self, needle):
        return any(err and needle in text for err, text in self.results)


def claude(home, *args, cwd=None, timeout=180, **env):
    """运行 Claude Code。环境变量只保留必需项，用户目录换成 home，碰不到本机的真实配置。"""
    return subprocess.run(
        [find_claude(), *args], cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout,
        env={"PATH": os.environ["PATH"], "HOME": home, "TERM": "dumb", "LANG": "en_US.UTF-8",
             "CLAUDE_CONFIG_DIR": os.path.join(home, ".claude"), "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", **env})


def run_session(cwd, scripts, finals=None, prompt="[[script:main]]", allow=("Agent", "Skill", "Bash"),
                mode="acceptEdits", home=None):
    """在 cwd 里用真实运行时跑一次会话。给了 home 就用那里装好的插件，否则用全新的用户目录并直接加载插件源码。"""
    model = MockModel(scripts, finals)
    source = ("user,project",) if home else ("project", "--plugin-dir", PLUGIN)
    try:
        return Run(claude(
            home or tempfile.mkdtemp(dir=TMP), "-p", prompt, "--model", "claude-haiku-4-5", "--output-format", "stream-json",
            "--verbose", "--strict-mcp-config", "--no-session-persistence", "--permission-mode", mode,
            *(("--allowedTools", *allow) if allow else ()), "--setting-sources", *source,
            cwd=cwd, ANTHROPIC_BASE_URL=model.url, ANTHROPIC_API_KEY="local-mock"), model)
    finally:
        model.server.shutdown()
