# -*- coding: utf-8 -*-
"""本地视觉 LLM 服务（OpenAI 兼容 /v1/chat/completions，支持 image_url）。

用法：
  python_embeded\\python.exe tools\\local_vl_server.py <model.gguf> <mmproj.gguf> [port] [n_ctx]

和 local_llm_server.py 的差别：这里挂了 mmproj（CLIP 视觉塔），能把图喂进去；
走 llama_cpp 的 Qwen3VL chat handler，messages 里的 image_url 用 data URI。
"""
import base64
import json
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from llama_cpp import Llama
from llama_cpp.llama_chat_format import Qwen3VLChatHandler

MODEL = sys.argv[1]
MMPROJ = sys.argv[2]
PORT = int(sys.argv[3]) if len(sys.argv) > 3 else 8091
N_CTX = int(sys.argv[4]) if len(sys.argv) > 4 else 8192
N_GPU_LAYERS = int(sys.argv[5]) if len(sys.argv) > 5 else -1

class NoThinkQwen3VLChatHandler(Qwen3VLChatHandler):
    """官方 Qwen3/3.5/3.8 非思考模板：force_reasoning=False 时预填已闭合的空 <think>\\n\\n</think>\\n\\n，直接输出正文。"""
    CHAT_FORMAT = Qwen3VLChatHandler.CHAT_FORMAT.replace(
        "{%- if force_reasoning -%}{{- '<think>\n' -}}{%- endif -%}",
        "{%- if force_reasoning -%}{{- '<think>\n' -}}{%- else -%}{{- '<think>\n\n</think>\n\n' -}}{%- endif -%}",
    )


print("loading", MODEL, "ctx=", N_CTX, "ngl=", N_GPU_LAYERS, flush=True)
CHAT = NoThinkQwen3VLChatHandler(clip_model_path=MMPROJ, force_reasoning=False, verbose=False)
# type_k=8, type_v=8 (GGML_TYPE_Q8_0) 将 KV Cache 显存减半，16GB 显存跑 27B 更稳
LLM = Llama(model_path=MODEL, n_ctx=N_CTX, n_batch=256, n_gpu_layers=N_GPU_LAYERS,
            chat_handler=CHAT, flash_attn=True, type_k=8, type_v=8, verbose=False, n_threads=8)
print("ready", flush=True)
LOCK = threading.Lock()
THINK_RE = re.compile(r"<think>.*?</think>", re.S)


def norm_messages(messages):
    """把 OpenAI 的 content 数组转成 llama_cpp 认的 {type: image_url / text}。"""
    out = []
    for m in messages:
        role = m.get("role", "user")
        content = m.get("content", "")
        if isinstance(content, str):
            out.append({"role": role, "content": content})
            continue
        parts = []
        for c in content:
            t = c.get("type")
            if t == "text":
                parts.append({"type": "text", "text": c.get("text", "")})
            elif t == "image_url":
                url = (c.get("image_url") or {}).get("url") or c.get("image_url") or ""
                if url.startswith("data:"):
                    parts.append({"type": "image_url", "image_url": {"url": url}})
                else:
                    with open(url, "rb") as f:
                        b64 = base64.b64encode(f.read()).decode()
                    parts.append({"type": "image_url",
                                  "image_url": {"url": "data:image/png;base64," + b64}})
        out.append({"role": role, "content": parts})
    return out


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
            self._json(200, {"object": "list", "data": [{"id": "local-vl", "object": "model"}]})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        if not self.path.startswith("/v1/chat/completions"):
            self._json(404, {"error": "not found"})
            return
        try:
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n) or b"{}")
            msgs = norm_messages(body.get("messages", []))
            max_tokens = int(body.get("max_tokens", 1200))
            temperature = float(body.get("temperature", 0.7))
            top_p = float(body.get("top_p", 0.8))
            top_k = int(body.get("top_k", 20))
            min_p = float(body.get("min_p", 0.0))
            presence_penalty = float(body.get("presence_penalty", 1.5))
            repeat_penalty = float(body.get("repeat_penalty", 1.0))
            with LOCK:
                out = LLM.create_chat_completion(
                    messages=msgs,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    top_p=top_p,
                    top_k=top_k,
                    min_p=min_p,
                    presence_penalty=presence_penalty,
                    repeat_penalty=repeat_penalty,
                )
            text = (out["choices"][0]["message"].get("content") or "").strip()
            text = THINK_RE.sub("", text).strip()
            if "<think>" in text and "</think>" not in text:
                text = text.split("<think>", 1)[0].strip()
            self._json(200, {"id": "local-vl", "object": "chat.completion", "model": "local-vl",
                             "choices": [{"index": 0, "finish_reason": "stop",
                                          "message": {"role": "assistant", "content": text}}],
                             "usage": out.get("usage", {})})
        except Exception as e:  # noqa: BLE001
            self._json(500, {"error": str(e)})


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
