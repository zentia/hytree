"""
混元 API 客户端（P0）—— 父模型的"抽象能力"来源。

用标准库 urllib 直调 OpenAI 兼容接口，不引入第三方依赖。
模型 = hy4（混元）。返回中若含 reasoning_content（思维链），只取 content 字段。

P0 加固（全部属于承载基础设施层，不参与生长决策）：
- 错误分类：可重试（网络/429/5xx/超时）vs 不可重试（4xx 参数/鉴权错误）。
- 指数退避重试（含抖动），避免偶发失败中断生长。
- 超时分级：连接/读取分别配置，单次请求有上限。
- 密钥优先级：显式参数 > 环境变量 > .env（.env 仅本地开发用）。
"""

from __future__ import annotations

import json
import os
import random
import time
import urllib.error
import urllib.request
from pathlib import Path

_ENV_PATH = Path(__file__).parent / ".env"

# urllib 的 timeout 是 socket 级（连接+读取共用），故只有一个总超时常量
REQUEST_TIMEOUT = 60
MAX_RETRIES = 3
BACKOFF_BASE = 0.5

# 承载层可观测性：全局 API 调用计数（含子 agent / 工具循环里的调用）
_CALL_COUNTER = 0


def api_calls() -> int:
    return _CALL_COUNTER


class HunyuanError(Exception):
    """不可重试错误（鉴权/参数/响应格式等）。"""


class HunyuanRetryable(HunyuanError):
    """可重试错误，重试耗尽后抛出。"""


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


def _config(key: str, default: str) -> str:
    return os.environ.get(key) or _load_env().get(key, default)


# 角色 → 模型 的分层（对应《模型设计.md》"父抽象、子具象"）：
#   父模型 / 抽象层 = hy4-flash（轻量，做归类/抽共性/约束/调权/裁决）
#   子模型 / 执行层 = hy4      （完整能力，聚焦事务本身，P2 执行体使用）
HY_ABSTRACT_MODEL = "hy4-flash"
HY_CHILD_MODEL = "hy4"
HY_SUPERVISOR_MODEL = "hy4"

# 叶子节点可指派的执行后端规格（单一源）。workbuddy_cli 是可插拔占位，
# 待 WorkBuddy 无头入口就绪后由 backends.WorkbuddyCliBackend 接上。
EXEC_SPECS = ("hy4", "hy4-flash", "workbuddy_cli")


def abstract_client(**kwargs) -> "HunyuanClient":
    """父模型/抽象层客户端（hy4-flash）。"""
    return HunyuanClient(model=_config("HY_ABSTRACT_MODEL", HY_ABSTRACT_MODEL), **kwargs)


def child_client(model: str | None = None, **kwargs) -> "HunyuanClient":
    """按父模型指派的规格取子模型客户端；未指派时用配置默认（hy4）。

    P2 执行体应传入 node.model，消费父模型唯一的决定权。
    """
    return HunyuanClient(model=model or _config("HY_CHILD_MODEL", HY_CHILD_MODEL), **kwargs)


class HunyuanClient:
    """混元聊天客户端。"""

    def __init__(self, base_url: str | None = None, api_key: str | None = None,
                 model: str | None = None, max_retries: int = MAX_RETRIES):
        env = _load_env()
        self.base_url = base_url or os.environ.get("HY_API_BASE_URL") or env.get("HY_API_BASE_URL", "")
        self.api_key = api_key or os.environ.get("HY_API_KEY") or env.get("HY_API_KEY", "")
        self.model = model or os.environ.get("HY_MODEL") or env.get("HY_MODEL", "hy4")
        self.max_retries = max_retries

    def chat(self, system: str, user: str, temperature: float = 0.3) -> str:
        """单轮对话，返回模型的纯文本 content。带指数退避重试。"""
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "stream": False,
            "temperature": temperature,
        }
        data_bytes = json.dumps(payload).encode("utf-8")
        last_err: Exception | None = None

        global _CALL_COUNTER
        for attempt in range(self.max_retries + 1):
            _CALL_COUNTER += 1
            req = urllib.request.Request(
                self.base_url,
                data=data_bytes,
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                return data["choices"][0]["message"]["content"]
            except urllib.error.HTTPError as e:
                # 4xx（除 429）不可重试；429/5xx 可重试
                if 400 <= e.code < 500 and e.code != 429:
                    raise HunyuanError(f"HTTP {e.code}（不可重试）：{e.reason}") from e
                last_err = e
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                last_err = e
            except (KeyError, IndexError, json.JSONDecodeError) as e:
                raise HunyuanError(f"响应格式异常：{e}") from e

            if attempt < self.max_retries:
                time.sleep(BACKOFF_BASE * (2 ** attempt) + random.uniform(0, 0.2))

        raise HunyuanRetryable(f"重试 {self.max_retries} 次后仍失败：{last_err}")
