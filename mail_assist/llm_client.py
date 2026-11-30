"""LLM 客户端包装模块 (兼容 OpenAI 规范)."""

import json
import os
import re
from urllib.parse import urlparse
import httpx
from typing import Dict, Any, List, Optional
from openai import OpenAI
from loguru import logger
from .config import LLMConfig


def _gateway_root_url(base_url: str) -> str:
    root = (base_url or "").strip().rstrip("/")
    for suffix in ("/agent/v1", "/v1"):
        if root.endswith(suffix):
            return root[: -len(suffix)]
    return root


def _format_channel_label(backend: Optional[str], upstream_base_url: str = "") -> str:
    if backend == "openai-compatible":
        host = urlparse(upstream_base_url).netloc if upstream_base_url else ""
        return f"OpenAI 兼容 API (`{host}`)" if host else "OpenAI 兼容 API"
    if backend == "antigravity":
        return "Antigravity OAuth"
    return "共享网关 (未读取到上游通道)"


def _format_model_display(configured_model: str, effective_model: str, gateway_default_model: Optional[str]) -> str:
    if configured_model == "default":
        if effective_model and effective_model != "default":
            return f"`{effective_model}` (跟随全局 `default`)"
        return "`default` (未解析到全局默认模型)"
    if gateway_default_model:
        if effective_model == gateway_default_model:
            return f"`{effective_model}` (独立指定，与全局默认一致)"
        return f"`{effective_model}` (独立指定，全局默认: `{gateway_default_model}`)"
    return f"`{effective_model}`"


class LLMClient:
    """兼容 OpenAI 接口标准的统一大模型调用器."""

    def __init__(self, config: LLMConfig):
        self.config = config
        self.client: Optional[OpenAI] = None
        self.agent_client: Optional[OpenAI] = None
        self.last_error: Optional[str] = None
        self.last_resolved_model: Optional[str] = None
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
        resolved = getattr(response, "model", None)
        if resolved:
            self.last_resolved_model = str(resolved)
        content = response.choices[0].message.content or ""
        if not content.strip():
            raise RuntimeError("模型未返回有效回答")
        return content

    def available_models(self) -> list[str]:
        if not self.client:
            return []
        return sorted(model.id for model in self.client.models.list().data)

    def fetch_gateway_settings(self) -> Optional[Dict[str, Any]]:
        """读取本机共享网关的当前通道、全局默认模型与推理深度配置."""
        root = _gateway_root_url(self.config.base_url or self.config.agent_base_url)
        key = os.environ.get("LLM_GATEWAY_KEY") or self.config.api_key
        if not root or not key or key == "YOUR_LLM_API_KEY":
            return None
        try:
            with httpx.Client(timeout=5.0, trust_env=False) as client:
                resp = client.get(f"{root}/settings", headers={"Authorization": f"Bearer {key}"})
            if resp.status_code == 200:
                payload = resp.json()
                settings = payload.get("settings") if isinstance(payload, dict) else None
                if isinstance(settings, dict):
                    return settings
        except Exception as error:
            logger.debug(f"[LLM] 读取共享网关配置失败: {error}")
        return None

    def get_runtime_model_info(self, configured_model: Optional[str] = None, gateway_settings: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """解析实际生效模型、上游通道与双路由推理深度 (邮件直连 + 论文 Agent)."""
        cfg_model = (configured_model if configured_model is not None else self.config.model or "default").strip() or "default"
        gw = gateway_settings if gateway_settings is not None else self.fetch_gateway_settings()
        gw_default = (gw.get("default_model") or "").strip() if isinstance(gw, dict) else ""
        gw_default_opt = gw_default or None
        follows_default = cfg_model == "default"
        effective_model = (gw_default_opt or self.last_resolved_model or "default") if follows_default else cfg_model
        backend = gw.get("backend") if isinstance(gw, dict) else None
        upstream_base_url = str(gw.get("base_url") or "") if isinstance(gw, dict) else ""
        direct_effort = str(gw.get("direct_effort") or "low") if isinstance(gw, dict) else None
        agent_effort = str(gw.get("agent_effort") or "high") if isinstance(gw, dict) else None
        models: List[str] = []
        if isinstance(gw, dict) and isinstance(gw.get("models"), list) and gw["models"]:
            models = sorted(str(m) for m in set(gw["models"]))
        if direct_effort and agent_effort:
            effort_display = f"邮件直连 `{direct_effort}` (`/v1`) · 论文研读 `{agent_effort}` (Agent `/agent/v1`)"
            effort_short = f"Effort: 邮件 `{direct_effort}` / 论文 `{agent_effort}`"
        else:
            effort_display = "未知 (网关未返回)"
            effort_short = "Effort: 未知"
        route_display = f"`{self.config.base_url}` (邮件直连) · `{self.config.agent_base_url}` (论文 Agent)"
        return {
            "configured_model": cfg_model,
            "effective_model": effective_model,
            "gateway_default_model": gw_default_opt,
            "follows_default": follows_default,
            "backend": backend,
            "upstream_base_url": upstream_base_url,
            "channel_label": _format_channel_label(backend, upstream_base_url),
            "direct_effort": direct_effort,
            "agent_effort": agent_effort,
            "model_display": _format_model_display(cfg_model, effective_model, gw_default_opt),
            "effort_display": effort_display,
            "effort_short": effort_short,
            "route_display": route_display,
            "models": models,
        }

    def test_model(self, model_name: str) -> tuple[bool, str]:
        if not self.client:
            return False, "未配置本机网关凭据"
        import time
        start = time.monotonic()
        try:
            response = self.client.chat.completions.create(
                model=model_name, messages=[{"role": "user", "content": "Reply OK"}],
                max_tokens=16, timeout=30.0,
            )
            resolved = getattr(response, "model", None)
            if resolved:
                self.last_resolved_model = str(resolved)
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
