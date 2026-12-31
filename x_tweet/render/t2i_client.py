# -*- coding: utf-8 -*-
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
"""用户自定义 t2i 渲染服务客户端（支持官方 /generate 与通用 HTML 渲染双协议、自检与熔断）。

安全模型：
    端点地址由管理员在配置中显式填写（如 http://127.0.0.1:8999 或局域网 NAS），
    因此首跳允许内网地址；但任何 301/302 重定向目标仍强制拒绝私网 IP 与 userinfo，
    且限制响应体大小、校验 Content-Type 与图片可解码性。
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import httpx

from ..net import safe_request_stream

try:
    from jinja2 import Environment, BaseLoader, select_autoescape

    _JINJA = Environment(
        loader=BaseLoader(),
        autoescape=select_autoescape(["html", "xml"]),
        auto_reload=False,
        enable_async=False,
    )
except Exception:  # pragma: no cover
    _JINJA = None

from PIL import Image
from io import BytesIO

MAX_T2I_RESPONSE_BYTES = 25 * 1024 * 1024


@dataclass
class ProbeResult:
    ok: bool = False
    protocol: str = ""  # official / raw_html / json_html
    latency_ms: int = 0
    image_size: str = ""
    detail: str = ""
    error: str = ""

    def summary(self, endpoint: str = "") -> str:
        from ..net import redact_url as ru

        ep = ru(endpoint) if endpoint else "（未填写）"
        if self.ok:
            return f"✅ t2i 服务自检通过\n端点：{ep}\n协议：{self.protocol}\n耗时：{self.latency_ms} ms\n图片尺寸：{self.image_size}"
        return f"❌ t2i 服务自检失败\n端点：{ep}\n原因：{self.error or self.detail}"


def render_template_locally(tmpl: str, data: dict[str, Any]) -> str:
    if _JINJA is not None:
        try:
            return _JINJA.from_string(tmpl).render(**data)
        except Exception as exc:
            raise ValueError(f"HTML 模板本地渲染失败：{type(exc).__name__}") from exc
    # 简易兜底替换 {{ key }}
    out = tmpl
    for k, v in data.items():
        out = out.replace("{{ " + k + " }}", str(v))
    return out


class T2iClient:
    def __init__(
        self,
        client: httpx.AsyncClient,
        endpoint: str,
        *,
        protocol: str = "auto",
        timeout: float = 15.0,
        out_dir: Path | str | None = None,
        circuit_threshold: int = 3,
        circuit_cooldown: float = 600.0,
        user_agent: str = "astrbot_plugin_x_tweet/2.0",
    ) -> None:
        self.client = client
        self.endpoint = (endpoint or "").strip().rstrip("/")
        self.protocol = protocol if protocol in ("auto", "official", "raw_html") else "auto"
        self.detected_protocol: str = ""
        self.timeout = float(timeout)
        self.out_dir = Path(out_dir or Path.cwd() / "x_tweet_t2i_out")
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.circuit_threshold = max(1, int(circuit_threshold))
        self.circuit_cooldown = float(circuit_cooldown)
        self.user_agent = user_agent
        self.consecutive_failures = 0
        self.cooldown_until = 0.0

    def in_cooldown(self) -> bool:
        return self.cooldown_until > 0 and time.time() < self.cooldown_until

    def _record_success(self) -> None:
        self.consecutive_failures = 0
        self.cooldown_until = 0.0

    def _record_failure(self) -> None:
        self.consecutive_failures += 1
        if self.consecutive_failures >= self.circuit_threshold:
            self.cooldown_until = time.time() + self.circuit_cooldown

    def _headers(self, content_type: str | None = None) -> dict[str, str]:
        h = {"User-Agent": self.user_agent, "Accept": "image/*, application/json;q=0.9, */*;q=0.5"}
        if content_type:
            h["Content-Type"] = content_type
        return h

    async def _post_and_extract_image(
        self,
        url: str,
        *,
        body_bytes: bytes,
        content_type: str,
    ) -> tuple[bytes | None, str]:
        """发送一次 POST，兼容三种返回：二进制图片 / JSON 图片 URL 或 base64 / JSON data.id 拼接路径。"""
        async for resp, final_url in safe_request_stream(
            self.client,
            "POST",
            url,
            headers=self._headers(content_type),
            timeout=self.timeout,
            allow_private_host=True,  # 首跳允许管理员配置的本地 t2i，重定向跳私网会被 safe_request_stream 拒绝
        ):
            if resp.status_code in (301, 302, 303, 307, 308):
                continue
            if resp.status_code >= 400:
                return None, f"HTTP {resp.status_code}"
            ct = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
            buf = bytearray()
            async for chunk in resp.aiter_bytes(64 * 1024):
                if chunk:
                    buf.extend(chunk)
                if len(buf) > MAX_T2I_RESPONSE_BYTES:
                    return None, "响应体超过 25MB 上限"
            raw = bytes(buf)
            if ct.startswith("image/"):
                return raw, ""
            # 有些服务不返回标准 Content-Type，但若 body 是图片魔数也可识别
            if raw[:8] == b"\x89PNG\r\n\x1a\n" or raw[:2] == b"\xff\xd8" or raw[:4] == b"RIFF":
                return raw, ""
            if ct.startswith("application/json") or raw[:1] in (b"{", b"["):
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except Exception:
                    return None, "返回 Content-Type 非图片且不是合法 JSON"
                # 查找 url / base64 / data.id
                url_cand = ""
                b64_cand = ""
                if isinstance(payload, dict):
                    for k in ("url", "image_url", "image", "data_url"):
                        v = payload.get(k)
                        if isinstance(v, str) and v:
                            if v.startswith(("http://", "https://")):
                                url_cand = v
                            elif v.startswith("data:image/") and "," in v:
                                import base64

                                b64_cand = v.split(",", 1)[1]
                            elif len(v) > 100 and k == "image":
                                b64_cand = v
                    data_obj = payload.get("data")
                    if not url_cand and isinstance(data_obj, dict) and data_obj.get("id"):
                        base_u = final_url.split("/generate")[0] if "/generate" in final_url else self.endpoint
                        base_clean = base_u.rstrip("/")
                        url_cand = base_clean + "/" + str(data_obj["id"])
                    elif not url_cand and not b64_cand and isinstance(payload.get("base64"), str):
                        b64_cand = payload["base64"]
                if b64_cand:
                    import base64

                    try:
                        return base64.b64decode(b64_cand), ""
                    except Exception:
                        return None, "base64 图片解码失败"
                if url_cand:
                    # 二次下载图片（要求公网或与本端点同源，且禁止跳内网）
                    from ..net import is_allowed_url

                    if not is_allowed_url(url_cand, allow_any_host=True):
                        return None, "返回的图片 URL 不是公网安全地址"
                    async for r2, _ in safe_request_stream(
                        self.client,
                        "GET",
                        url_cand,
                        headers={"User-Agent": self.user_agent},
                        timeout=self.timeout,
                    ):
                        if r2.status_code >= 400:
                            return None, f"下载返回的图片 URL 失败 HTTP {r2.status_code}"
                        b2 = bytearray()
                        async for ch in r2.aiter_bytes(64 * 1024):
                            b2.extend(ch)
                            if len(b2) > MAX_T2I_RESPONSE_BYTES:
                                return None, "下载图片超过大小上限"
                        return bytes(b2), ""
                return (
                    None,
                    f"JSON 中未找到图片（keys={list(payload.keys())[:5] if isinstance(payload, dict) else '?'}）",
                )
            return None, f"响应不是图片（Content-Type={ct or '空'}）"
        return None, "请求未返回有效响应"

    def _probe_spec(self, mode: str, tmpl: str, data: dict[str, Any]) -> tuple[str, bytes, str]:
        if mode == "official":
            url = self.endpoint if self.endpoint.endswith("/generate") else self.endpoint + "/generate"
            payload = json.dumps(
                {"tmpl": tmpl, "tmpldata": data, "json": False, "options": {"full_page": True, "type": "png"}},
                ensure_ascii=False,
            ).encode("utf-8")
            return url, payload, "application/json"
        html_doc = render_template_locally(tmpl, data)
        if mode == "json_html":
            return self.endpoint, json.dumps({"html": html_doc}, ensure_ascii=False).encode("utf-8"), "application/json"
        return self.endpoint, html_doc.encode("utf-8"), "text/html"

    def _validate_png_bytes(self, raw: bytes) -> tuple[bool, str]:
        try:
            with Image.open(BytesIO(raw)) as im:
                im.verify()
            with Image.open(BytesIO(raw)) as im:
                w, h = im.size
                if w < 16 or h < 16 or w > 20000 or h > 30000:
                    return False, f"图片尺寸异常（{w}x{h}）"
                return True, f"{w}x{h}"
        except Exception as exc:
            return False, f"图片解码失败：{type(exc).__name__}"

    async def probe(
        self, *, force: bool = False, template: str | None = None, data: dict[str, Any] | None = None
    ) -> ProbeResult:
        """自检端点：返回 ProbeResult，自动探测可用协议。"""
        if not self.endpoint:
            return ProbeResult(ok=False, error="未填写自定义 t2i 端点")
        if self.in_cooldown() and not force:
            remain = int(self.cooldown_until - time.time())
            return ProbeResult(ok=False, error=f"端点处于熔断冷却期（剩余 {remain} 秒）")

        tmpl = (
            template
            or "<html><body style='margin:0;padding:24px;font-family:sans-serif;background:#fff;'><div style='font-size:24px;color:#111;'>astrbot_plugin_x_tweet t2i self-test OK {{ n }}</div></body></html>"
        )
        data = data if data is not None else {"n": 1}

        modes: list[tuple[str, str]] = []
        if self.protocol == "auto" and not self.detected_protocol:
            modes = [("official", "official"), ("raw_html", "raw_html"), ("json_html", "raw_html")]
        else:
            p = self.detected_protocol if (self.protocol == "auto" and self.detected_protocol) else self.protocol
            modes = [(p if p != "json_html" else "json_html", p)]

        last_err = ""
        t0 = time.perf_counter()
        for mode_key, label in modes:
            try:
                url, body, ct = self._probe_spec(mode_key, tmpl, data)
            except Exception as exc:
                last_err = str(exc)
                continue
            try:
                raw, err = await self._post_and_extract_image(url, body_bytes=body, content_type=ct)
            except Exception as exc:
                raw, err = None, f"{type(exc).__name__}"
            if raw is not None:
                ok_img, info = self._validate_png_bytes(raw)
                if ok_img:
                    self._record_success()
                    if self.protocol == "auto" and not self.detected_protocol:
                        self.detected_protocol = mode_key
                    self.detected_protocol = mode_key if self.protocol == "auto" else self.detected_protocol
                    latency = int((time.perf_counter() - t0) * 1000)
                    return ProbeResult(ok=True, protocol=label, latency_ms=latency, image_size=info, detail=mode_key)
                last_err = info
            else:
                last_err = err

        self._record_failure()
        return ProbeResult(
            ok=False,
            latency_ms=int((time.perf_counter() - t0) * 1000),
            error=last_err or "所有候选协议均未返回有效图片",
        )

    async def render(self, tmpl: str, data: dict[str, Any]) -> Optional[Path]:
        """用 t2i 服务渲染模板，成功返回本地 PNG 路径，失败返回 None（不抛异常）。"""
        if not self.endpoint or self.in_cooldown():
            return None
        # 确保协议已知
        if self.protocol == "auto" and not self.detected_protocol:
            pr = await self.probe(template=tmpl[:1200], data={})
            if not pr.ok and not self.detected_protocol:
                return None
        modes: list[str] = []
        if self.protocol != "auto":
            modes = [self.protocol]
        elif self.detected_protocol:
            modes = [self.detected_protocol]
        else:
            modes = ["official", "raw_html"]

        for m in modes:
            mode_key = m if m != "raw_html" else "raw_html"
            try:
                url, body, ct = self._probe_spec(mode_key if mode_key in ("official", "raw_html") else m, tmpl, data)
            except Exception:
                continue
            try:
                raw, err = await self._post_and_extract_image(url, body_bytes=body, content_type=ct)
            except Exception:
                raw, _err = None, "exception"
            if raw is not None:
                ok_img, _ = self._validate_png_bytes(raw)
                if ok_img:
                    self._record_success()
                    digest = hashlib.blake2s(
                        tmpl.encode("utf-8")
                        + b"|"
                        + repr(sorted(data.items())).encode("utf-8")[:500]
                        + str(time.time_ns()).encode(),
                        digest_size=8,
                    ).hexdigest()
                    out = self.out_dir / f"t2i_card_{digest}.png"
                    out.write_bytes(raw)
                    return out
        self._record_failure()
        return None


__all__ = ["T2iClient", "ProbeResult"]
