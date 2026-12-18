"""模型适配器：内置离线 Mock 改写引擎与 OpenAI 兼容 HTTPS 客户端。"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Protocol

from backend.services.validator import validate_base_url


@dataclass
class ModelResult:
    text: str
    input_tokens: int
    output_tokens: int
    latency_ms: int


class ModelAdapterError(RuntimeError):
    """模型调用失败，错误信息保证不包含 API Key。"""


class ModelAdapter(Protocol):
    provider: str
    model_name: str

    def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        top_p: float,
        max_tokens: int,
        profile_id: str,
        round_no: int,
        original_text: str,
        instruction: str = "",
    ) -> ModelResult:
        ...

    def health_check(self) -> tuple[bool, str]:
        ...


def _estimate_tokens(text: str) -> int:
    return max(1, int(len(text) * 0.75))


def _protect_spans(text: str) -> tuple[str, list[tuple[str, str]]]:
    pattern = re.compile(
        r"(?:“[^”]+”|\"[^\"\n]+\"|「[^」]+」|\[\d+(?:\s*[-–,，]\s*\d+)*\]|https?://[^\s,，。；;]+|/[A-Za-z0-9_./-]{3,}|[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z0-9_.-]+|\d+(?:\.\d+)?%?)"
    )
    saved: list[tuple[str, str]] = []

    def _repl(match: re.Match[str]) -> str:
        token = f"__KEEP_{len(saved)}__"
        saved.append((token, match.group(0)))
        return token

    return pattern.sub(_repl, text), saved


def _restore_spans(text: str, saved: list[tuple[str, str]]) -> str:
    restored = text
    for token, original in saved:
        restored = restored.replace(token, original)
    return restored


def _apply_replacements(text: str, pairs: list[tuple[str, str]]) -> str:
    result = text
    for src, dst in pairs:
        if src in result:
            result = result.replace(src, dst)
    return result


class MockModelAdapter:
    """本地离线模拟改写适配器，按 PaperYY 专项两轮方案生成自然可读的改写结果并严格守护事实。"""

    def __init__(self, model_name: str = "mock-rewriter-v1"):
        self.provider = "mock"
        self.model_name = model_name or "mock-rewriter-v1"

    def health_check(self) -> tuple[bool, str]:
        return True, f"本地模拟引擎（{self.model_name}）就绪，无需外部网络或 API Key"

    def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        top_p: float,
        max_tokens: int,
        profile_id: str,
        round_no: int,
        original_text: str,
        instruction: str = "",
    ) -> ModelResult:
        started = time.perf_counter()
        protected, saved = _protect_spans(original_text.strip())

        if instruction:
            rewritten = self._rewrite_revision(protected, instruction)
        else:
            rewritten = self._rewrite_deep_reshape(protected, round_no)

        final_text = _restore_spans(rewritten, saved)
        elapsed_ms = max(1, int((time.perf_counter() - started) * 1000))
        return ModelResult(
            text=final_text,
            input_tokens=_estimate_tokens(system_prompt + user_prompt),
            output_tokens=_estimate_tokens(final_text),
            latency_ms=elapsed_ms,
        )

    def _rewrite_deep_reshape(self, text: str, round_no: int) -> str:
        if round_no == 1:
            pairs = [
                ("采用", "选用"),
                ("使用", "运用"),
                ("基于", "结合"),
                ("通过", "借助"),
                ("利用", "依靠"),
                ("实现", "得以实现"),
                ("进行", "开展"),
                ("显著提升", "有了较明显的提升"),
                ("具有重要意义", "有着不可忽视的作用"),
                ("综上所述，", "从整体情况来看，"),
                ("此外，", "与此同时，"),
                ("因此，", "正因如此，"),
                ("并且", "而且"),
            ]
        else:
            pairs = [
                ("选用", "采取"),
                ("借助", "依托"),
                ("得以实现", "逐步落地实现"),
                ("与此同时，", "另外在实际推进中，"),
                ("正因如此，", "也正因为这一点，"),
                ("开展", "推进"),
                ("不仅", "一方面"),
                ("而且", "同时也"),
                ("从而", "进而让"),
            ]
        updated = _apply_replacements(text, pairs)
        if updated == text and len(text) > 16:
            if "。" in updated:
                first, rest = updated.split("。", 1)
                suffix = "，这一特点在实际场景中表现得比较直接。" if round_no == 1 else "，相关环节之间由此形成更连贯的衔接。"
                updated = f"{first}{suffix}{rest}"
            else:
                updated = f"{updated}，相关表现相对清晰"
        return updated

    def _rewrite_natural_polish(self, text: str, round_no: int) -> str:
        if round_no == 1:
            pairs = [
                ("综上所述，", ""),
                ("值得注意的是，", ""),
                ("不可否认的是，", ""),
                ("具有重要意义", "很关键"),
                ("显著提升", "明显改善"),
                ("赋能", "支持"),
                ("抓手", "切入点"),
                ("进行管理", "管理"),
                ("进行优化", "优化"),
                ("此外，", "另外，"),
                ("因此，", "所以"),
            ]
        else:
            pairs = [
                ("一方面", "先看"),
                ("另一方面", "再看"),
                ("不仅如此，", "再进一步看，"),
                ("依托", "靠"),
                ("借助", "通过"),
                ("从而", "这样一来就能"),
            ]
        updated = _apply_replacements(text, pairs)
        if updated == text and len(text) > 16:
            updated = re.sub(r"，([^，。]{2,8})，", r"；其中\1，", updated, count=1)
        if updated == text and "。" in updated:
            updated = updated.replace("。", "，整体脉络更直接。", 1)
        return updated

    def _rewrite_academic_plain(self, text: str, round_no: int) -> str:
        if round_no == 1:
            pairs = [
                ("综上所述，", "综合前述结果，"),
                ("此外，", "进一步地，"),
                ("因此，", "据此可得，"),
                ("通过", "经由"),
                ("使用", "应用"),
                ("表明", "反映出"),
                ("显著", "较为明显"),
                ("significantly", "notably"),
                ("utilize", "use"),
                ("leverage", "apply"),
                ("furthermore,", "in addition,"),
                ("Furthermore,", "In addition,"),
            ]
        else:
            pairs = [
                ("经由", "依靠"),
                ("应用", "采用"),
                ("反映出", "呈现出"),
                ("进一步地，", "在此基础上，"),
                ("据此可得，", "由此可见，"),
                ("notably", "clearly"),
                ("in addition,", "moreover,"),
            ]
        updated = _apply_replacements(text, pairs)
        if updated == text and len(text) > 16:
            if "。" in updated:
                updated = updated.replace("。", "，上述关系在现有条件下保持成立。", 1)
            elif "." in updated:
                updated = updated.replace(".", ", which remains consistent under the stated conditions.", 1)
        return updated

    def _rewrite_revision(self, text: str, instruction: str) -> str:
        updated = _apply_replacements(
            text,
            [
                ("因此，", "由此来看，"),
                ("此外，", "同时，"),
                ("进行", "完成"),
                ("开展", "实施"),
                ("显著", "明显"),
                ("通过", "依托"),
            ],
        )
        if "简" in instruction or "短" in instruction or "精简" in instruction:
            updated = updated.replace("，这一特点在实际场景中表现得比较直接", "")
            updated = updated.replace("，相关环节之间由此形成更连贯的衔接", "")
            updated = updated.replace("开展", "")
        if updated == text:
            if "。" in updated:
                updated = updated.replace("。", "，表达方式已按要求进一步收束。", 1)
            else:
                updated = f"{updated}，表述更为平实"
        return updated


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            "外部模型接口禁止 HTTP 重定向（SSRF 防护）",
            headers,
            fp,
        )


_SAFE_URL_OPENER = urllib.request.build_opener(_NoRedirectHandler())


class OpenAICompatibleAdapter:
    """OpenAI 兼容 HTTPS Chat Completions 适配器，带 SSRF 防护与指数退避重试。"""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model_name: str,
        connect_timeout: int = 15,
        response_timeout: int = 150,
        max_retries: int = 3,
    ):
        self.provider = "openai_compatible"
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key.strip()
        self.model_name = model_name.strip()
        self.connect_timeout = max(5, min(60, int(connect_timeout)))
        self.response_timeout = max(15, min(180, int(response_timeout)))
        self.max_retries = max(0, min(5, int(max_retries)))

    def _endpoint(self, suffix: str) -> str:
        if self.base_url.endswith(suffix):
            return self.base_url
        if self.base_url.endswith("/v1") or "/v1/" in self.base_url:
            return f"{self.base_url}{suffix}"
        return f"{self.base_url}/v1{suffix}"

    def _sanitize_error(self, message: str) -> str:
        if self._api_key and self._api_key in message:
            return message.replace(self._api_key, "***")
        return message

    def health_check(self) -> tuple[bool, str]:
        ok, err = validate_base_url(self.base_url, resolve_dns=True)
        if not ok:
            return False, err
        if not self._api_key:
            return False, "尚未配置外部模型 API Key"
        if not self.model_name:
            return False, "尚未配置模型名称"

        url = self._endpoint("/models")
        req = urllib.request.Request(
            url,
            method="GET",
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Accept": "application/json",
                "User-Agent": "aigc-web/1.0",
            },
        )
        try:
            with _SAFE_URL_OPENER.open(req, timeout=self.connect_timeout) as resp:
                status = getattr(resp, "status", 200)
                if 200 <= status < 300:
                    return True, f"模型接口连通正常（HTTP {status}）"
                return False, f"模型接口返回异常状态码 HTTP {status}"
        except urllib.error.HTTPError as exc:
            return False, self._sanitize_error(f"模型接口鉴权或路径异常：HTTP {exc.code}")
        except Exception as exc:
            return False, self._sanitize_error(f"连接模型接口失败：{exc}")

    def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        top_p: float,
        max_tokens: int,
        profile_id: str,
        round_no: int,
        original_text: str,
        instruction: str = "",
    ) -> ModelResult:
        ok, err = validate_base_url(self.base_url, resolve_dns=True)
        if not ok:
            raise ModelAdapterError(err)
        if not self._api_key:
            raise ModelAdapterError("未配置外部模型 API Key，请先在设置页录入或切换为本地模拟引擎")

        url = self._endpoint("/chat/completions")
        payload = {
            "model": self.model_name,
            "temperature": temperature,
            "top_p": top_p,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        last_err = ""
        for attempt in range(self.max_retries + 1):
            started = time.perf_counter()
            req = urllib.request.Request(
                url,
                data=body,
                method="POST",
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "User-Agent": "aigc-web/1.0",
                },
            )
            try:
                with _SAFE_URL_OPENER.open(req, timeout=self.response_timeout) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                data = json.loads(raw)
                choices = data.get("choices") or []
                if not choices:
                    raise ModelAdapterError("模型接口响应缺少 choices 字段")
                content = str((choices[0].get("message") or {}).get("content") or "").strip()
                usage = data.get("usage") or {}
                elapsed_ms = max(1, int((time.perf_counter() - started) * 1000))
                return ModelResult(
                    text=content,
                    input_tokens=int(usage.get("prompt_tokens") or _estimate_tokens(system_prompt + user_prompt)),
                    output_tokens=int(usage.get("completion_tokens") or _estimate_tokens(content)),
                    latency_ms=elapsed_ms,
                )
            except urllib.error.HTTPError as exc:
                last_err = self._sanitize_error(f"外部模型接口错误：HTTP {exc.code}")
                retryable = exc.code in (429, 500, 502, 503, 504)
                if not retryable or attempt >= self.max_retries:
                    raise ModelAdapterError(last_err) from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_err = self._sanitize_error(f"外部模型网络超时或连接失败：{exc}")
                if attempt >= self.max_retries:
                    raise ModelAdapterError(last_err) from exc
            except (json.JSONDecodeError, KeyError, TypeError) as exc:
                raise ModelAdapterError(f"无法解析模型返回 JSON：{exc}") from exc

            time.sleep(min(8.0, float(2**attempt)))

        raise ModelAdapterError(last_err or "模型调用失败")


def build_model_adapter(model_cfg: dict[str, object], api_key: str) -> ModelAdapter:
    provider = str(model_cfg.get("provider") or "mock")
    if provider == "openai_compatible":
        return OpenAICompatibleAdapter(
            base_url=str(model_cfg.get("base_url") or ""),
            api_key=api_key,
            model_name=str(model_cfg.get("model_name") or ""),
            connect_timeout=int(model_cfg.get("connect_timeout") or 15),
            response_timeout=int(model_cfg.get("response_timeout") or 150),
            max_retries=int(model_cfg.get("max_retries") or 3),
        )
    return MockModelAdapter(model_name=str(model_cfg.get("model_name") or "mock-rewriter-v1"))
