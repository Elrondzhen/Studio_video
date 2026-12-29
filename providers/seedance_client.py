"""Seedance 客户端 (火山方舟 Ark) —— 只负责视频生成

异步任务: POST /contents/generations/tasks 提交 -> 轮询 GET -> 下载 video_url。
支持 文生视频 / 首帧图生视频 / 首尾帧图生视频。
生成参数以 --flag 形式追加在 prompt 文本末尾(Ark 约定)。
"""
from __future__ import annotations

import os
import time
import uuid
from pathlib import Path

import requests

from utils import ensure_dir, get_logger, image_to_data_url, run_ffmpeg

log = get_logger("seedance")

# 分辨率 -> (宽, 高) 按 16:9 基准，用于成本估算与 mock 占位视频
_RES = {"480p": (864, 480), "720p": (1280, 720), "1080p": (1920, 1080),
        "4k": (3840, 2160), "2k": (2560, 1440)}


def _dims(resolution: str, ratio: str) -> tuple[int, int]:
    w, h = _RES.get(resolution, _RES["1080p"])
    if ratio == "9:16":
        return h, w
    if ratio == "1:1":
        return h, h
    if ratio == "4:3":
        return int(h * 4 / 3), h
    if ratio == "3:4":
        return h, int(h * 4 / 3)
    if ratio == "21:9":
        return int(h * 21 / 9), h
    return w, h  # 16:9 / adaptive


class SeedanceClient:
    def __init__(self, seedance_cfg: dict, settings: dict, usage_cb=None):
        self.cfg = seedance_cfg
        self.settings = settings
        self.usage_cb = usage_cb
        self.base_url = seedance_cfg["base_url"].rstrip("/")
        key = os.environ.get(seedance_cfg.get("api_key_env", "ARK_API_KEY"), "")
        if not key:
            raise RuntimeError(
                f"缺少环境变量 {seedance_cfg.get('api_key_env', 'ARK_API_KEY')}，"
                "或改用 --mock 模式离线联调")
        self.headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        rt = settings.get("runtime", {})
        self.max_retries = int(rt.get("max_retries", 3))
        self.backoff = float(rt.get("retry_backoff", 2.0))
        self.timeout = int(rt.get("request_timeout", 120))
        self.poll_interval = float(seedance_cfg.get("task", {}).get("poll_interval", 10))
        self.poll_timeout = float(seedance_cfg.get("task", {}).get("poll_timeout", 900))

    # ---------- 底层 ----------
    def _request(self, method: str, url: str, *, payload=None, stream=False,
                 headers=None, retries: int | None = None):
        import random
        retries = self.max_retries if retries is None else retries
        last_err = None
        for attempt in range(retries + 1):
            try:
                resp = requests.request(method, url, headers=headers or self.headers,
                                        json=payload, timeout=self.timeout, stream=stream)
                if resp.status_code == 429 or resp.status_code >= 500:
                    raise requests.HTTPError(f"HTTP {resp.status_code}: {resp.text[:300]}")
                if resp.status_code >= 400:
                    raise ValueError(f"Seedance API {resp.status_code}: {resp.text[:500]}")
                return resp
            except (requests.ConnectionError, requests.Timeout, requests.HTTPError) as e:
                last_err = e
                if attempt < retries:
                    wait = self.backoff * (2 ** attempt) + random.uniform(0, 1)
                    log.warning("请求失败(%s)，%.1fs 后重试 %d/%d", e, wait, attempt + 1, retries)
                    time.sleep(wait)
        raise RuntimeError(f"Seedance 请求多次失败: {url}") from last_err

    def _pick_model(self, has_image: bool) -> str:
        if self.cfg.get("use_lite"):
            return self.cfg["models"]["lite_i2v" if has_image else "lite_t2v"]
        return self.cfg.get("default_model") or self.cfg["models"]["pro"]

    @staticmethod
    def _flags(params: dict) -> str:
        parts = []
        for k in ("resolution", "duration", "ratio", "camerafixed", "watermark", "seed"):
            if k in params and params[k] is not None:
                v = params[k]
                if isinstance(v, bool):
                    v = str(v).lower()
                if k == "seed" and int(v) < 0:
                    continue
                parts.append(f"--{k} {v}")
        return " ".join(parts)

    # ---------- 任务 ----------
    def create_task(self, prompt: str, *, first_frame: str | Path | None = None,
                    last_frame: str | Path | None = None,
                    input_video: str | None = None,
                    params: dict | None = None, model: str | None = None,
                    decision=None, reference_images=None) -> str:
        params = dict(self.cfg.get("params", {}), **(params or {}))
        model = model or self._pick_model(has_image=bool(first_frame or last_frame))
        text = f"{prompt.strip()} {self._flags(params)}".strip()
        content = [{"type": "text", "text": text}]
        for frame, role in ((first_frame, "first_frame"), (last_frame, "last_frame")):
            if frame:
                url = str(frame) if str(frame).startswith(("http://", "https://", "data:")) \
                    else image_to_data_url(frame)
                content.append({"type": "image_url", "image_url": {"url": url}, "role": role})
        if input_video:
            # 带输入视频(参考视频/视频编辑)，计费走更低的 input_video 档
            # 字段格式以方舟最新文档为准; 视频需为可公网访问的 URL
            if not str(input_video).startswith(("http://", "https://")):
                raise ValueError("input_video 需为可公网访问的 URL(先上传对象存储)")
            content.append({"type": "video_url", "video_url": {"url": str(input_video)}})
        payload = {"model": model, "content": content}
        resp = self._request("POST", f"{self.base_url}/contents/generations/tasks",
                             payload=payload)
        task_id = resp.json()["id"]
        log.info("视频任务已提交: %s (model=%s)", task_id, model)
        return task_id

    def get_task(self, task_id: str) -> dict:
        resp = self._request("GET", f"{self.base_url}/contents/generations/tasks/{task_id}")
        return resp.json()

    def wait_task(self, task_id: str) -> dict:
        deadline = time.time() + self.poll_timeout
        while time.time() < deadline:
            data = self.get_task(task_id)
            status = data.get("status")
            if status == "succeeded":
                return data
            if status in ("failed", "cancelled", "expired"):
                raise RuntimeError(f"视频任务 {task_id} {status}: {data.get('error')}")
            time.sleep(self.poll_interval)
        raise TimeoutError(f"视频任务超时: {task_id}")

    def generate(self, prompt: str, out_path: str | Path, *,
                 first_frame=None, last_frame=None, input_video=None,
                 params=None, model=None, task_id: str | None = None,
                 decision=None, reference_images=None) -> dict:
        """提交(或复用已有 task_id 断点续传) -> 等待 -> 下载。返回任务元信息。"""
        params = dict(self.cfg.get("params", {}), **(params or {}))
        model = model or self._pick_model(has_image=bool(first_frame or last_frame))
        if not task_id:
            task_id = self.create_task(prompt, first_frame=first_frame,
                                       last_frame=last_frame, input_video=input_video,
                                       params=params, model=model)
        data = self.wait_task(task_id)
        video_url = (data.get("content") or {}).get("video_url")
        if not video_url:
            raise RuntimeError(f"任务成功但无 video_url: {data}")

        out_path = Path(out_path)
        ensure_dir(out_path.parent)
        resp = self._request("GET", video_url, headers={}, stream=True)
        with open(out_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=1 << 20):
                f.write(chunk)

        usage = data.get("usage") or {}
        tokens = usage.get("completion_tokens") or usage.get("total_tokens")
        if not tokens:  # 兜底: 按官方公式估算 w*h*fps*duration/1024
            w, h = _dims(str(params.get("resolution", "1080p")), str(params.get("ratio", "16:9")))
            fps = self.settings.get("video", {}).get("fps", 24)
            tokens = int(w * h * fps * float(params.get("duration", 5)) / 1024)
        if self.usage_cb:
            self.usage_cb({"provider": "seedance", "model": model, "kind": "video",
                           "video_tokens": tokens,
                           "duration": float(params.get("duration", 5)),
                           "resolution": str(params.get("resolution", "1080p")),
                           "has_input_video": bool(input_video)})
        return {"task_id": task_id, "model": model, "video_url": video_url,
                "path": str(out_path), "video_tokens": tokens}


class MockSeedanceClient(SeedanceClient):
    """离线联调: 用 ffmpeg testsrc2 生成占位视频，走完整的提交/轮询/下载流程形状"""

    def __init__(self, seedance_cfg: dict, settings: dict, usage_cb=None):
        self.cfg = seedance_cfg
        self.settings = settings
        self.usage_cb = usage_cb
        self.poll_interval = 0
        self.poll_timeout = 60

    def _request(self, *a, **kw):
        raise RuntimeError("mock 模式不应发起真实请求")

    def create_task(self, prompt, *, first_frame=None, last_frame=None,
                    input_video=None, params=None, model=None,
                    decision=None, reference_images=None) -> str:
        return f"mock-{uuid.uuid4().hex[:12]}"

    def get_task(self, task_id):
        return {"id": task_id, "status": "succeeded",
                "content": {"video_url": f"mock://{task_id}.mp4"}}

    def generate(self, prompt, out_path, *, first_frame=None, last_frame=None,
                 input_video=None, params=None, model=None, task_id=None,
                 decision=None, reference_images=None) -> dict:
        params = dict(self.cfg.get("params", {}), **(params or {}))
        task_id = task_id or self.create_task(prompt)
        out_path = Path(out_path)
        ensure_dir(out_path.parent)
        w, h = _dims(str(params.get("resolution", "1080p")), str(params.get("ratio", "16:9")))
        full_w, full_h = w, h
        # mock 占位视频: 长边压到 1280 以内加快联调，保持宽高比
        f = min(1.0, 1280 / max(w, h))
        w, h = max(2, int(w * f) // 2 * 2), max(2, int(h * f) // 2 * 2)
        dur = float(params.get("duration", 5))
        run_ffmpeg(["-f", "lavfi", "-i", f"testsrc2=size={w}x{h}:rate=24",
                    "-t", str(dur), "-pix_fmt", "yuv420p", str(out_path)], self.settings)
        # 成本按请求的真实分辨率估算(而非占位视频尺寸)
        tokens = int(full_w * full_h * 24 * dur / 1024)
        if self.usage_cb:
            self.usage_cb({"provider": "seedance", "model": "mock-seedance", "kind": "video",
                           "video_tokens": tokens, "duration": dur,
                           "resolution": str(params.get("resolution", "1080p")),
                           "has_input_video": bool(input_video)})
        return {"task_id": task_id, "model": "mock-seedance",
                "video_url": f"mock://{task_id}.mp4", "path": str(out_path),
                "video_tokens": tokens}