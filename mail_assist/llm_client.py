"""LLM 客户端包装模块 (兼容 OpenAI 规范)."""

import json
import re
import httpx
from typing import Dict, Any, Optional
from openai import OpenAI
from loguru import logger
from .config import LLMConfig

class LLMClient:
    """兼容 OpenAI 接口标准的统一大模型调用器."""

    def __init__(self, config: LLMConfig):
        self.config = config
        self.client: Optional[OpenAI] = None
        self.agent_client: Optional[OpenAI] = None
        self.last_error: Optional[str] = None
        if config.api_key and config.api_key != "YOUR_LLM_API_KEY":
            self.client = OpenAI(
                base_url=config.base_url, api_key=config.api_key, max_retries=0,
                http_client=httpx.Client(timeout=config.timeout, trust_env=False),
            )
            self.agent_client = OpenAI(
                base_url=config.agent_base_url, api_key=config.api_key, max_retries=0,
                http_client=httpx.Client(timeout=config.agent_timeout, trust_env=False),
            )

    def _call_chat_completions(self, messages, response_format=None, *, agent: bool = False) -> str:
        client = self.agent_client if agent else self.client
        if not client:
            raise RuntimeError("未配置本机模型网关凭据")
        kwargs = {"model": self.config.model, "messages": messages, "temperature": self.config.temperature}
        if response_format:
            kwargs["response_format"] = response_format
        response = client.chat.completions.create(**kwargs)
        content = response.choices[0].message.content or ""
        if not content.strip():
            raise RuntimeError("模型未返回有效回答")
        return content

    def available_models(self) -> list[str]:
        if not self.client:
            return []
        return [model.id for model in self.client.models.list().data]

    def test_model(self, model_name: str) -> tuple[bool, str]:
        if not self.client:
            return False, "未配置本机网关凭据"
        import time
        start = time.monotonic()
        try:
            response = self.client.chat.completions.create(
                model=model_name, messages=[{"role": "user", "content": "Reply OK"}],
                max_tokens=16, timeout=12.0,
            )
            if response.choices[0].message.content:
                return True, f"{time.monotonic() - start:.2f}s"
            return False, "模型未返回回答"
        except Exception as error:
            return False, str(error)[:160]

    def is_configured(self) -> bool:
        return self.client is not None and self.agent_client is not None

    def chat_json(self, system_prompt: str, user_prompt: str, *, agent: bool = False) -> Optional[Dict[str, Any]]:
        """普通邮件直接请求，论文分析使用 high 历史检索 agent."""
        try:
            content = self._call_chat_completions(
                [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
                response_format={"type": "json_object"}, agent=agent,
            )
            data = self._parse_json_safely(content)
            if not data:
                raise ValueError("模型返回了空或无效 JSON")
            self.last_error = None
            return data
        except Exception as error:
            self.last_error = str(error)
            logger.error(f"[LLM] 分析失败: {error}")
            return None

    def chat_text(self, messages: list, *, agent: bool = False) -> str:
        answer = self._call_chat_completions(messages, agent=agent)
        self.last_error = None
        return answer.strip()
    def _parse_json_safely(self, text: str) -> Dict[str, Any]:
        """清理并解析大模型返回的 JSON 字符串."""
        text = text.strip()
        # 剥离 ```json ... ``` 标记
        match = re.search(r'```(?:json)?\s*([\s\S]*?)\s*```', text)
        if match:
            text = match.group(1).strip()
        try:
            return json.loads(text, strict=False)
        except json.JSONDecodeError:
            # 尝试提取首个花括号对
            brace_match = re.search(r'\{[\s\S]*\}', text)
            if brace_match:
                candidate = brace_match.group(0)
                try:
                    return json.loads(candidate, strict=False)
                except Exception:
                    # 去除多余尾部逗号等常见格式瑕疵
                    cleaned = re.sub(r',\s*([\}\]])', r'\1', candidate)
                    try:
                        return json.loads(cleaned, strict=False)
                    except Exception:
                        pass
            logger.warning(f"[LLM] 无法将模型响应解析为合法 JSON: {text[:150]}...")
            return {}
