"""
混元 API 客户端 —— 父模型的"抽象能力"来源。

用标准库 urllib 直调 OpenAI 兼容接口，不引入第三方依赖。
模型 = hy4（混元）。返回中若含 reasoning_content（思维链），只取 content 字段。

这是"模型"这一层的接入点。按《模型设计.md》，
父模型的抽象能力（理解本质/归类/抽共性/重排/裁决）由这里的大模型承担。
"""

from __future__ import annotations

import json
import os
import urllib.request
from pathlib import Path

_ENV_PATH = Path(__file__).parent / ".env"


def _load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    if _ENV_PATH.exists():
        for line in _ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


class HunyuanClient:
    """混元聊天客户端。"""

    def __init__(self, base_url: str | None = None, api_key: str | None = None, model: str | None = None):
        env = _load_env()
        self.base_url = base_url or os.environ.get("HY_API_BASE_URL") or env.get("HY_API_BASE_URL", "")
        self.api_key = api_key or os.environ.get("HY_API_KEY") or env.get("HY_API_KEY", "")
        self.model = model or os.environ.get("HY_MODEL") or env.get("HY_MODEL", "hy4")

    def chat(self, system: str, user: str, temperature: float = 0.3) -> str:
        """单轮对话，返回模型的纯文本 content。"""
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "stream": False,
            "temperature": temperature,
        }
        req = urllib.request.Request(
            self.base_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data["choices"][0]["message"]["content"]
