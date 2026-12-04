"""AI 客户端模块：通过 OpenAI 兼容接口调用 DeepSeek API。

特性：
- 指数退避重试（默认 3 次），SDK 层关闭自带重试，由本模块统一控制；
- 可配置超时；
- 返回结构化结果（文本、结束原因、token 用量），便于检测截断。
"""

import logging
import random
import time
from dataclasses import dataclass

import openai

logger = logging.getLogger(__name__)


class AIClientError(Exception):
    """AI 调用失败（重试耗尽或响应不可用）。"""


@dataclass
class GenerationResult:
    text: str
    finish_reason: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    model: str = ""

    @property
    def truncated(self) -> bool:
        """是否因 token 上限被截断。"""
        return self.finish_reason in ("length", "max_tokens")


class AIClient:
    """DeepSeek AI 客户端。"""

    def __init__(self, config: dict):
        ai_config = config["ai"]
        self.provider = "deepseek"
        provider_config = ai_config["deepseek"]

        self.model = provider_config["model"]
        self.max_tokens = int(provider_config.get("max_tokens", 3000))
        self.temperature = float(provider_config.get("temperature", 0.8))
        self.timeout = float(ai_config.get("timeout", 120))
        self.retries = int(ai_config.get("retries", 3))
        self.max_retry_delay = float(ai_config.get("max_retry_delay", 30))

        api_key = provider_config["api_key"]
        base_url = provider_config.get("base_url")

        self.client = openai.OpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=self.timeout,
            max_retries=0,  # 重试由本模块统一控制
        )

    def generate(
        self,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = None,
    ) -> GenerationResult:
        """调用 AI 生成文本，失败时按指数退避自动重试。

        Args:
            system_prompt: 系统提示词
            user_prompt: 用户提示词
            max_tokens: 覆盖默认最大 token 数（用于续写等场景）

        Returns:
            GenerationResult（文本 + 结束原因 + token 用量）

        Raises:
            AIClientError: 重试耗尽后仍失败
        """
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        return self.chat(messages, max_tokens=max_tokens)

    def chat(
        self,
        messages: list,
        max_tokens: int = None,
    ) -> GenerationResult:
        """多轮对话调用。

        Args:
            messages: [{"role": "system"|"user"|"assistant", "content": str}, ...]
            max_tokens: 覆盖默认最大 token 数

        Returns:
            GenerationResult

        Raises:
            AIClientError: 重试耗尽后仍失败
        """
        last_error = None
        for attempt in range(self.retries + 1):
            try:
                return self._call_once(messages, max_tokens)
            except Exception as e:  # noqa: BLE001 - 统一兜底，避免 SDK 异常类型差异
                last_error = e
                if attempt >= self.retries:
                    break
                delay = min(self.max_retry_delay, 2 ** attempt * 2) + random.uniform(0, 1)
                logger.warning(
                    "AI 调用失败（%.1fs 后第 %d/%d 次重试）: %s",
                    delay,
                    attempt + 1,
                    self.retries,
                    e,
                )
                time.sleep(delay)

        raise AIClientError(
            f"{self.provider} ({self.model}) 调用失败，已重试 {self.retries} 次"
            f"（接口: {self.client.base_url}）: {last_error}"
        ) from last_error

    def _call_once(self, messages: list, max_tokens: int = None) -> GenerationResult:
        limit = max_tokens or self.max_tokens

        # DeepSeek 使用 OpenAI 兼容的 Chat Completions 接口。
        response = self.client.chat.completions.create(
            model=self.model,
            max_tokens=limit,
            temperature=self.temperature,
            messages=messages,
        )
        choice = response.choices[0]
        usage = response.usage
        return GenerationResult(
            text=choice.message.content or "",
            finish_reason=choice.finish_reason or "",
            prompt_tokens=getattr(usage, "prompt_tokens", 0) or 0,
            completion_tokens=getattr(usage, "completion_tokens", 0) or 0,
            model=response.model,
        )
