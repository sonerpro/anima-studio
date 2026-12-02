# -*- coding: utf-8 -*-
"""极简本地 LLM 服务（OpenAI 兼容 /v1/chat/completions），只用 llama_cpp，不装额外包。

关键点：这些 Qwen3.5 无审核模型默认会先思考。这里用 ChatML 手工拼 prompt，
并在 assistant 开头预填一个空的 <think></think>，强制它直接输出正文。

用法：
  python_embeded\\python.exe tools/local_llm_server.py <model.gguf> [port] [n_ctx]
"""
import json
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from llama_cpp import Llama

MODEL = sys.argv[1]
PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 8090
N_CTX = int(sys.argv[3]) if len(sys.argv) > 3 else 4096

print("loading", MODEL, flush=True)
LLM = Llama(model_path=MODEL, n_ctx=N_CTX, n_batch=512, n_gpu_layers=-1,
            flash_attn=True, verbose=False, n_threads=8)
print("ready", flush=True)
LOCK = threading.Lock()
THINK_RE = re.compile(r"<think>.*?</think>", re.S)


def render(messages):
    parts = []
    for m in messages:
        role = m.get("role", "user")
        content = m.get("content", "")
        parts.append(f"<|im_start|>{role}\n{content}<|im_end|>\n")
    parts.append("<|im_start|>assistant\n<think>\n\n</think>\n\n")
    return "".join(parts)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _json(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.startswith("/v1/models"):
            self._json(200, {"object": "list", "data": [{"id": "local", "object": "model"}]})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        if not self.path.startswith("/v1/chat/completions"):
            self._json(404, {"error": "not found"})
            return
        try:
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n) or b"{}")
            prompt = render(body.get("messages", []))
            max_tokens = int(body.get("max_tokens", 900))
            temperature = float(body.get("temperature", 0.5))
            with LOCK:
                out = LLM(prompt, max_tokens=max_tokens, temperature=temperature,
                          top_p=0.95, stop=["<|im_end|>"])
            text = out["choices"][0]["text"].strip()
            text = THINK_RE.sub("", text).strip()
            self._json(200, {
                "id": "local",
                "object": "chat.completion",
                "model": "local",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                             "finish_reason": "stop"}],
                "usage": out.get("usage", {}),
            })
        except Exception as e:  # noqa: BLE001
            self._json(500, {"error": str(e)})


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
