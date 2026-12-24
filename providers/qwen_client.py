"""Qwen 客户端 (阿里云百炼 DashScope)

负责全部 LLM 任务: 文本生成(chat)、视觉理解(vision)、关键帧文生图(generate_image)。
文本/视觉走 OpenAI 兼容接口; 文生图走 DashScope 原生异步接口。
"""
from __future__ import annotations

import json
import random
import time
import uuid
from pathlib import Path

import requests

from utils import ensure_dir, extract_json, get_logger, image_to_data_url, run_ffmpeg

log = get_logger("qwen")


class QwenClient:
    def __init__(self, qwen_cfg: dict, settings: dict, usage_cb=None):
        import os
        self.cfg = qwen_cfg
        self.settings = settings
        self.usage_cb = usage_cb
        self.base_url = qwen_cfg["base_url"].rstrip("/")
        self.native_base_url = qwen_cfg["native_base_url"].rstrip("/")
        key = os.environ.get(qwen_cfg.get("api_key_env", "DASHSCOPE_API_KEY"), "")
        if not key:
            raise RuntimeError(
                f"缺少环境变量 {qwen_cfg.get('api_key_env', 'DASHSCOPE_API_KEY')}，"
                "或改用 --mock 模式离线联调")
        self.headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        rt = settings.get("runtime", {})
        self.max_retries = int(rt.get("max_retries", 3))
        self.backoff = float(rt.get("retry_backoff", 2.0))
        self.timeout = int(rt.get("request_timeout", 120))

    # ---------- 底层请求 ----------
    def _request(self, method: str, url: str, *, headers=None, payload=None,
                 stream: bool = False):
        last_err = None
        for attempt in range(self.max_retries + 1):
            try:
                resp = requests.request(method, url, headers=headers or self.headers,
                                        json=payload, timeout=self.timeout, stream=stream)
                if resp.status_code == 429 or resp.status_code >= 500:
                    raise requests.HTTPError(f"HTTP {resp.status_code}: {resp.text[:300]}")
                if resp.status_code >= 400:
                    # 4xx(除429)不重试，直接抛出便于定位参数问题
                    raise ValueError(f"Qwen API {resp.status_code}: {resp.text[:500]}")
                return resp
            except (requests.ConnectionError, requests.Timeout, requests.HTTPError) as e:
                last_err = e
                if attempt < self.max_retries:
                    wait = self.backoff * (2 ** attempt) + random.uniform(0, 1)
                    log.warning("请求失败(%s)，%.1fs 后重试 %d/%d", e, wait, attempt + 1, self.max_retries)
                    time.sleep(wait)
        raise RuntimeError(f"Qwen 请求多次失败: {url}") from last_err

    def _record_usage(self, model: str, usage: dict) -> None:
        if self.usage_cb and usage:
            self.usage_cb({
                "provider": "qwen", "model": model, "kind": "text",
                "input_tokens": usage.get("prompt_tokens", 0),
                "output_tokens": usage.get("completion_tokens", 0),
            })

    # ---------- 文本 ----------
    def chat(self, messages: list[dict], *, agent: str = "default",
             model: str | None = None, temperature: float | None = None,
             mock_response=None) -> str:
        model = model or self.cfg["models"]["text"]
        if temperature is None:
            temperature = self.cfg.get("temperature", {}).get(
                agent, self.cfg.get("temperature", {}).get("default", 0.7))
        payload = {"model": model, "messages": messages, "temperature": temperature}
        resp = self._request("POST", f"{self.base_url}/chat/completions", payload=payload)
        data = resp.json()
        self._record_usage(model, data.get("usage", {}))
        return data["choices"][0]["message"]["content"]

    def chat_json(self, messages: list[dict], *, agent: str = "default",
                  model: str | None = None, temperature: float | None = None,
                  mock_response=None):
        """要求模型输出 JSON，解析失败自动追加一轮修复请求"""
        text = self.chat(messages, agent=agent, model=model, temperature=temperature,
                         mock_response=mock_response)
        try:
            return extract_json(text)
        except ValueError:
            log.warning("[%s] JSON 解析失败，尝试修复", agent)
            fix_messages = messages + [
                {"role": "assistant", "content": text},
                {"role": "user", "content": "以上输出不是合法 JSON。请只输出修正后的合法 JSON，不要任何解释或代码围栏。"},
            ]
            return extract_json(self.chat(fix_messages, agent=agent, model=model,
                                          temperature=0.0, mock_response=mock_response))

    # ---------- 视觉 ----------
    def vision(self, prompt: str, image_paths: list[str | Path], *,
               system: str | None = None, agent: str = "qc_agent",
               as_json: bool = False, mock_response=None):
        content = [{"type": "text", "text": prompt}]
        for p in image_paths:
            url = str(p) if str(p).startswith(("http://", "https://", "data:")) \
                else image_to_data_url(p)
            content.append({"type": "image_url", "image_url": {"url": url}})
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": content})
        model = self.cfg["models"]["vision"]
        if as_json:
            return self.chat_json(messages, agent=agent, model=model,
                                  mock_response=mock_response)
        return self.chat(messages, agent=agent, model=model, mock_response=mock_response)

    # ---------- 文生图 (DashScope 原生异步) ----------
    def generate_image(self, prompt: str, out_path: str | Path, *,
                       size: str | None = None, negative_prompt: str | None = None) -> Path:
        ip = self.cfg.get("image_params", {})
        model = self.cfg["models"]["image"]
        payload = {
            "model": model,
            "input": {"prompt": prompt,
                      "negative_prompt": negative_prompt or ip.get("negative_prompt", "")},
            "parameters": {"size": size or ip.get("size", "1664*928"),
                           "n": int(ip.get("n", 1))},
        }
        headers = dict(self.headers, **{"X-DashScope-Async": "enable"})
        resp = self._request("POST",
                             f"{self.native_base_url}/services/aigc/text2image/image-synthesis",
                             headers=headers, payload=payload)
        task_id = resp.json()["output"]["task_id"]
        log.info("文生图任务已提交: %s", task_id)

        deadline = time.time() + float(ip.get("poll_timeout", 300))
        interval = float(ip.get("poll_interval", 3))
        while time.time() < deadline:
            time.sleep(interval)
            r = self._request("GET", f"{self.native_base_url}/tasks/{task_id}")
            out = r.json().get("output", {})
            status = out.get("task_status")
            if status == "SUCCEEDED":
                results = out.get("results") or []
                if not results or "url" not in results[0]:
                    raise RuntimeError(f"文生图成功但无结果: {out}")
                img = self._request("GET", results[0]["url"], headers={})
                out_path = Path(out_path)
                ensure_dir(out_path.parent)
                out_path.write_bytes(img.content)
                if self.usage_cb:
                    self.usage_cb({"provider": "qwen", "model": model, "kind": "image",
                                   "images": len(results)})
                return out_path
            if status in ("FAILED", "CANCELED", "UNKNOWN"):
                raise RuntimeError(f"文生图失败: {out}")
        raise TimeoutError(f"文生图超时: {task_id}")


class MockQwenClient(QwenClient):
    """离线联调: 不调用 API，返回 agent 提供的 canned 数据; 图片用 ffmpeg 生成占位图"""

    def __init__(self, qwen_cfg: dict, settings: dict, usage_cb=None):
        self.cfg = qwen_cfg
        self.settings = settings
        self.usage_cb = usage_cb

    def _request(self, *a, **kw):
        raise RuntimeError("mock 模式不应发起真实请求")

    def chat(self, messages, *, agent="default", model=None, temperature=None,
             mock_response=None) -> str:
        if mock_response is not None:
            return json.dumps(mock_response, ensure_ascii=False) \
                if not isinstance(mock_response, str) else mock_response
        return "{}"

    def generate_image(self, prompt, out_path, *, size=None, negative_prompt=None) -> Path:
        out_path = Path(out_path)
        ensure_dir(out_path.parent)
        w, h = (size or self.cfg.get("image_params", {}).get("size", "1664*928")).split("*")
        run_ffmpeg(["-f", "lavfi", "-i", f"color=c=0x1a1a2e:s={w}x{h}",
                    "-frames:v", "1", str(out_path)], self.settings)
        if self.usage_cb:
            self.usage_cb({"provider": "qwen", "model": "mock-image", "kind": "image", "images": 1})
        return out_path