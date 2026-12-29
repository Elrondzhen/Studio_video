"""Modelflare 统一视频客户端 (动态路由的实际执行层)

统一入口: POST /v1/videos -> GET /v1/videos/{id} -> GET /v1/videos/{id}/content
覆盖 Seedance / Wan / Kling / MiniMax / PixVerse / Vidu 等全部路由候选模型。
接口与 SeedanceClient 对齐，workflow 可在固定链路与动态路由之间无缝切换。
"""
from __future__ import annotations

import os
import random
import time
import uuid
from pathlib import Path

import requests

from providers.seedance_client import MockSeedanceClient, _dims
from utils import ensure_dir, get_logger, image_to_data_url, run_ffmpeg

log = get_logger("router_client")


class ModelflareVideoClient:
    def __init__(self, router, settings: dict, usage_cb=None):
        self.router = router
        self.settings = settings
        self.usage_cb = usage_cb
        self.base_url = str(router.cfg.get("api_base", "https://modelflare.dev/v1")).rstrip("/")
        env = router.cfg.get("api_key_env", "MODELFLARE_API_KEY")
        key = os.environ.get(env, "")
        if not key:
            raise RuntimeError(f"缺少环境变量 {env}，无法调用动态路由模型")
        self.headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        rt = settings.get("runtime", {})
        self.max_retries = int(rt.get("max_retries", 3))
        self.backoff = float(rt.get("retry_backoff", 2.0))
        self.timeout = int(rt.get("request_timeout", 120))
        self.poll_interval = float(router.cfg.get("poll_interval", 8))
        self.poll_timeout = float(router.cfg.get("poll_timeout", 1800))

    def _request(self, method: str, url: str, *, payload=None, stream=False,
                 headers=None):
        last_err = None
        for attempt in range(self.max_retries + 1):
            try:
                resp = requests.request(method, url, headers=headers or self.headers,
                                        json=payload, timeout=self.timeout, stream=stream)
                if resp.status_code == 429 or resp.status_code >= 500:
                    raise requests.HTTPError(f"HTTP {resp.status_code}: {resp.text[:300]}")
                if resp.status_code >= 400:
                    raise ValueError(f"Modelflare API {resp.status_code}: {resp.text[:500]}")
                return resp
            except (requests.ConnectionError, requests.Timeout, requests.HTTPError) as e:
                last_err = e
                if attempt < self.max_retries:
                    wait = self.backoff * (2 ** attempt) + random.uniform(0, 1)
                    log.warning("视频请求失败(%s)，%.1fs 后重试 %d/%d", e, wait,
                                attempt + 1, self.max_retries)
                    time.sleep(wait)
        raise RuntimeError(f"Modelflare 视频请求多次失败: {url}") from last_err

    def _pick_model(self, has_image: bool) -> str:
        return self.router.cfg.get("default_model", "seedance-2.6")

    def _content(self, prompt: str, *, first_frame=None, last_frame=None,
                 input_video=None, reference_images=None, max_references: int = 8) -> list:
        content = [{"type": "text", "text": prompt.strip()}]
        for frame, role in ((first_frame, "first_frame"), (last_frame, "last_frame")):
            if frame:
                url = str(frame) if str(frame).startswith(("http://", "https://", "data:")) \
                    else image_to_data_url(frame)
                content.append({"type": "image_url", "image_url": {"url": url},
                                "role": role})
        # 输入优化: 附带参考图作为 reference_image(不额外计费，提升人物一致性)
        if self.router.cfg.get("attach_references", True) and reference_images:
            slots = max(0, max_references - sum(1 for c in content if c["type"] == "image_url"))
            for ref in list(reference_images)[:min(slots, 2)]:
                url = str(ref) if str(ref).startswith(("http://", "https://", "data:")) \
                    else image_to_data_url(ref)
                content.append({"type": "image_url", "image_url": {"url": url},
                                "role": "reference_image"})
        if input_video:
            url = str(input_video) if str(input_video).startswith(("http://", "https://")) \
                else image_to_data_url(input_video)
            content.append({"type": "video_url", "video_url": {"url": url},
                            "role": "reference_video"})
        return content

    def create_task(self, prompt: str, *, first_frame=None, last_frame=None,
                    input_video=None, params=None, model=None, decision=None,
                    reference_images=None) -> str:
        params = dict(params or {})
        model = (decision.model if decision else None) or model or self._pick_model(False)
        spec = self.router.get(model)
        content = self._content(prompt, first_frame=first_frame, last_frame=last_frame,
                                input_video=input_video, reference_images=reference_images,
                                max_references=spec.max_references if spec else 8)
        payload = {
            "model": model,
            "content": content,
            "resolution": (decision.resolution if decision else params.get("resolution", "1080p")),
            "ratio": params.get("ratio", "16:9"),
            "duration": int(params.get("duration", 5)),
            "watermark": bool(params.get("watermark", False)),
            "generate_audio": bool(params.get("generate_audio", False)),
        }
        resp = self._request("POST", f"{self.base_url}/videos", payload=payload)
        body = resp.json()
        task_id = body.get("id") or body.get("task_id")
        if not task_id:
            raise RuntimeError(f"创建视频任务未返回 task_id: {body}")
        log.info("动态路由任务已提交: %s (model=%s, res=%s, ¥%s)",
                 task_id, model, payload["resolution"],
                 f"{decision.cost_rmb:.2f}" if decision else "?")
        return task_id

    def get_task(self, task_id: str) -> dict:
        return self._request("GET", f"{self.base_url}/videos/{task_id}").json()

    def wait_task(self, task_id: str) -> dict:
        deadline = time.time() + self.poll_timeout
        while time.time() < deadline:
            data = self.get_task(task_id)
            status = str(data.get("status", "")).lower()
            if status in ("completed", "succeeded"):
                return data
            if status in ("failed", "cancelled", "expired"):
                raise RuntimeError(f"视频任务 {task_id} {status}: {data.get('error')}")
            time.sleep(self.poll_interval)
        raise TimeoutError(f"视频任务超时: {task_id}")

    def generate(self, prompt: str, out_path: str | Path, *,
                 first_frame=None, last_frame=None, input_video=None,
                 params=None, model=None, task_id: str | None = None,
                 decision=None, reference_images=None) -> dict:
        params = dict(params or {})
        model = (decision.model if decision else None) or model or self._pick_model(False)
        if not task_id:
            task_id = self.create_task(prompt, first_frame=first_frame,
                                       last_frame=last_frame, input_video=input_video,
                                       params=params, model=model, decision=decision,
                                       reference_images=reference_images)
        data = self.wait_task(task_id)
        resp = self._request("GET", f"{self.base_url}/videos/{task_id}/content", stream=True)
        out_path = Path(out_path)
        ensure_dir(out_path.parent)
        with open(out_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=1 << 20):
                f.write(chunk)
        meta = data.get("metadata") or {}
        usage = meta.get("usage") or data.get("usage") or {}
        resolution = (decision.resolution if decision
                      else str(meta.get("resolution") or params.get("resolution", "1080p")))
        w, h = _dims(resolution, str(params.get("ratio", "16:9")))
        fps = self.settings.get("video", {}).get("fps", 24)
        dur = float(params.get("duration", 5))
        tokens = usage.get("completion_tokens") or int(w * h * fps * dur / 1024)
        if self.usage_cb:
            rec = {"provider": "modelflare", "model": model, "kind": "video",
                   "video_tokens": tokens, "duration": dur, "resolution": resolution,
                   "has_input_video": bool(input_video)}
            if decision:
                rec["cost_rmb"] = decision.cost_rmb
                rec["catalog_source"] = decision.catalog_source
            self.usage_cb(rec)
        return {"task_id": task_id, "model": model, "path": str(out_path),
                "video_tokens": tokens, "cost_rmb": decision.cost_rmb if decision else None}


class MockRouterVideoClient(MockSeedanceClient):
    """离线联调动态路由: 走真实路由决策与实时价格计费，视频用 ffmpeg 占位"""

    def __init__(self, router, settings: dict, usage_cb=None):
        self.router = router
        self.settings = settings
        self.usage_cb = usage_cb
        self.cfg = {"params": {}}
        self.poll_interval = 0
        self.poll_timeout = 60
        self.calls: list[dict] = []

    def generate(self, prompt, out_path, *, first_frame=None, last_frame=None,
                 input_video=None, params=None, model=None, task_id=None,
                 decision=None, reference_images=None) -> dict:
        params = dict(self.cfg.get("params", {}), **(params or {}))
        model = (decision.model if decision else None) or model or "mock-route"
        resolution = decision.resolution if decision else str(params.get("resolution", "1080p"))
        ratio = str(params.get("ratio", "16:9"))
        dur = float(params.get("duration", 5))
        full_w, full_h = _dims(resolution, ratio)
        f = min(1.0, 1280 / max(full_w, full_h))
        w, h = max(2, int(full_w * f) // 2 * 2), max(2, int(full_h * f) // 2 * 2)
        out_path = Path(out_path)
        ensure_dir(out_path.parent)
        run_ffmpeg(["-f", "lavfi", "-i", f"testsrc2=size={w}x{h}:rate=24",
                    "-t", str(dur), "-pix_fmt", "yuv420p", str(out_path)], self.settings)
        tokens = int(full_w * full_h * 24 * dur / 1024)
        self.calls.append({"model": model, "resolution": resolution, "ratio": ratio,
                           "duration": dur, "first_frame": bool(first_frame),
                           "reference_images": len(reference_images or []),
                           "cost_rmb": decision.cost_rmb if decision else None})
        if self.usage_cb:
            rec = {"provider": "modelflare", "model": model, "kind": "video",
                   "video_tokens": tokens, "duration": dur, "resolution": resolution,
                   "has_input_video": bool(input_video)}
            if decision:
                rec["cost_rmb"] = decision.cost_rmb
                rec["catalog_source"] = decision.catalog_source
            self.usage_cb(rec)
        return {"task_id": task_id or f"mock-route-{uuid.uuid4().hex[:12]}",
                "model": model, "path": str(out_path), "video_tokens": tokens,
                "cost_rmb": decision.cost_rmb if decision else None}
