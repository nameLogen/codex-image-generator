#!/usr/bin/env python3
"""通过 codex-proxy 的 Images API 生成和编辑图片的 MCP 工具。"""

import argparse
import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import json
import os
import random
import re
import sys
import tempfile
import threading
import time
from pathlib import Path
from uuid import uuid4

import httpx
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent, Tool


# 默认 Codex 配置路径
CODEX_CONFIG_PATH = Path.home() / ".codex" / "config.toml"
TOOL_SECTION = "mcp_servers.image_generator"
MCP_ENV_VARS = (
    "CODEX_PROXY_URL", "CODEX_PROXY_API_KEY", "CODEX_PROXY_MODEL",
    "CODEX_PROXY_TRUST_ENV", "CODEX_PROXY_ALLOW_MISSING_MODEL",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR",
)


def get_proxy_config():
    """从环境变量读取 codex-proxy 配置。"""
    base_url = os.environ.get("CODEX_PROXY_URL", "").strip()
    api_key = os.environ.get("CODEX_PROXY_API_KEY", "").strip()

    if not base_url:
        raise ValueError(
            "未设置 CODEX_PROXY_URL 环境变量。\n"
            "示例：set CODEX_PROXY_URL=https://proxy.example.com/v1"
        )
    if not api_key:
        raise ValueError(
            "未设置 CODEX_PROXY_API_KEY 环境变量。\n"
            "示例：set CODEX_PROXY_API_KEY=codex-proxy-xxx"
        )

    return base_url.rstrip("/"), api_key


# 图片生成使用的模型，可通过环境变量覆盖。
# gpt-image-2.6-sunburst / gpt-image-2.6-flare 为当前最新模型；默认使用
# sunburst，若需要 flare 或代理内部别名，可设置 CODEX_PROXY_MODEL 覆盖。
DEFAULT_MODEL = "gpt-image-2.6-sunburst"
MAX_PARALLEL_IMAGES = 20
IMAGE_REQUEST_SLOTS = threading.BoundedSemaphore(MAX_PARALLEL_IMAGES)
MAX_RETRIES = 2
REQUEST_TIMEOUT_SECONDS = 300
JOB_TIMEOUT_SECONDS = 1080
MCP_TOOL_TIMEOUT_SECONDS = 1200
LEGACY_QUALITY = {
    "auto": "standard", "low": "standard", "medium": "standard",
    "high": "hd", "xhigh": "hd", "max": "hd",
}
VALID_QUALITIES = (*LEGACY_QUALITY, "standard", "hd")
SIZE_PATTERN = re.compile(r"^(?:auto|[1-9]\d{2,4}x[1-9]\d{2,4})$")
LEGACY_QUALITY_OPTIONS_PATTERN = re.compile(
    r"\b(?:expected|must be|supported values(?: are)?|allowed values(?: are)?)"
    r"\s*(?:one of\s*)?:?\s*['\"]?(standard|hd)['\"]?"
    r"\s*(?:,\s*(?:or\s+)?|\||or\b|and\b)\s*['\"]?(standard|hd)['\"]?"
    r"\s*(?:\.?$|,\s*(?:but\s+)?(?:got|received)\b)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ImageResult:
    output_path: str
    revised_prompt: str
    model: str | None


ReferenceImage = tuple[str, bytes, str]


def get_model():
    """从环境变量读取模型名，未设置时使用默认模型。"""
    return os.environ.get("CODEX_PROXY_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _validate_prompt(prompt: str) -> str:
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt 必须是非空字符串")
    return prompt.strip()


def _validate_size(size: str) -> str:
    if not isinstance(size, str) or not SIZE_PATTERN.fullmatch(size.strip()):
        raise ValueError("size 必须是 auto 或类似 1024x1024 的尺寸")
    return size.strip()


def _validate_quality(quality: str) -> str:
    if not isinstance(quality, str) or quality.strip().lower() not in VALID_QUALITIES:
        raise ValueError(f"quality 必须是 {'、'.join(VALID_QUALITIES)}")
    return quality.strip().lower()


def _prepare_reference_images(reference_image_paths: list[str] | None) -> list[ReferenceImage]:
    """批量任务共享参考图的文件内容。"""
    if reference_image_paths is None:
        return []
    if not isinstance(reference_image_paths, list):
        raise ValueError("reference_image_paths 必须是本地图片路径列表")

    if len(reference_image_paths) > 16:
        raise ValueError("最多可传入 16 张参考图")
    mime_types = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
    }
    images = []
    for image_path in reference_image_paths:
        if not isinstance(image_path, str) or not image_path.strip():
            raise ValueError("参考图路径必须是非空字符串")
        path = Path(image_path).expanduser()
        mime_type = mime_types.get(path.suffix.lower())
        if mime_type is None:
            raise ValueError(f"不支持的参考图格式: {path}，请使用 PNG、JPEG 或 WebP")
        if not path.is_file() and path.exists():
            raise ValueError(f"参考图必须是普通文件: {path}")
        image_bytes = path.read_bytes()
        if not image_bytes:
            raise ValueError(f"参考图文件为空: {path}")
        images.append((path.name, image_bytes, mime_type))
    return images


async def _fetch_image(
    prompt: str,
    size: str,
    quality: str,
    reference_images: list[ReferenceImage],
    deadline: float,
) -> tuple[bytes, str, str | None]:
    base_url, api_key = get_proxy_config()
    model = get_model()
    payload = {
        "model": model,
        "prompt": prompt,
        "size": size,
        "quality": quality,
        "output_format": "png",
    }
    if reference_images:
        url = f"{base_url}/images/edits"
        body_key = "data"
        request_args = {"files": [("image[]", image) for image in reference_images]}
    else:
        url = f"{base_url}/images/generations"
        body_key = "json"
        request_args = {}

    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    allow_missing_model = _env_flag("CODEX_PROXY_ALLOW_MISSING_MODEL")
    trust_env = _env_flag("CODEX_PROXY_TRUST_ENV")
    legacy_quality = LEGACY_QUALITY.get(quality)
    attempt = 0
    try:
        client = httpx.AsyncClient(
            headers=headers, timeout=httpx.Timeout(REQUEST_TIMEOUT_SECONDS, connect=10), trust_env=trust_env
        )
    except (ValueError, OSError, httpx.InvalidURL):
        raise RuntimeError("HTTP 客户端配置无效，请检查代理和证书配置") from None

    async with client:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("生图工具达到总时限")
            delay = 2**attempt + random.uniform(0, 1)
            try:
                response = await asyncio.wait_for(
                    client.post(url, **request_args, **{body_key: payload}),
                    timeout=min(REQUEST_TIMEOUT_SECONDS, remaining),
                )
            except httpx.InvalidURL:
                raise RuntimeError("CODEX_PROXY_URL 无效") from None
            except (asyncio.TimeoutError, httpx.TransportError) as exc:
                failure = f"代理请求失败 ({type(exc).__name__})"
            else:
                if response.is_success:
                    return _parse_image_response(response, model, allow_missing_model)
                if legacy_quality is not None and _rejects_modern_quality(response):
                    # Only retry a pre-generation validation failure. Keep endpoint, model and inputs.
                    payload = {**payload, "quality": legacy_quality}
                    legacy_quality = None
                    continue
                failure = _image_http_error(response)
                if response.status_code != 429 and not 500 <= response.status_code < 600:
                    raise RuntimeError(failure)
                retry_after = response.headers.get("Retry-After", "")
                if retry_after.isascii() and retry_after.isdecimal() and len(retry_after) < 10:
                    delay = max(delay, int(retry_after))
            if attempt == MAX_RETRIES or time.monotonic() + delay >= deadline:
                break
            await asyncio.sleep(delay)
            attempt += 1

    raise RuntimeError(f"{model} 生图失败: {failure}")


def _image_error_fields(response: httpx.Response) -> dict:
    try:
        error = response.json()["error"]
    except (ValueError, KeyError, TypeError):
        return {}
    return error if isinstance(error, dict) else {}


def _rejects_modern_quality(response: httpx.Response) -> bool:
    if response.status_code not in {400, 422}:
        return False
    error = _image_error_fields(response)
    message = error.get("message")
    if not isinstance(message, str):
        return False
    param = error.get("param")
    if param == "quality":
        options = LEGACY_QUALITY_OPTIONS_PATTERN.search(message)
        return options is not None and options[1].lower() != options[2].lower()

    # Some proxies embed the validator's issue list as JSON in the error message.
    prefix = "Invalid request: "
    if param is not None or error.get("code") != "invalid_request" or not message.startswith(prefix):
        return False
    try:
        issues = json.loads(message[len(prefix):])
    except ValueError:
        return False
    return isinstance(issues, list) and len(issues) == 1 and (
        isinstance(issues[0], dict)
        and issues[0].get("code") == "invalid_enum_value"
        and issues[0].get("path") == ["quality"]
        and issues[0].get("options") in (["standard", "hd"], ["hd", "standard"])
    )


def _image_http_error(response: httpx.Response) -> str:
    code = _image_error_fields(response).get("code")
    detail = f" ({code})" if isinstance(code, str) and re.fullmatch(r"[\w.-]{1,80}", code) else ""
    if _rejects_modern_quality(response):
        detail += "，代理拒绝了质量参数"
    return f"Images API 返回 HTTP {response.status_code}{detail}"


def _parse_image_response(
    response: httpx.Response, model: str, allow_missing_model: bool = False
) -> tuple[bytes, str, str | None]:
    try:
        body = response.json()
    except ValueError as exc:
        raise RuntimeError("Images API 返回了无效的 JSON") from exc
    if not isinstance(body, dict):
        raise RuntimeError("Images API 返回了无效的图片结果")
    reported = body.get("model")
    if not allow_missing_model or "model" in body:
        if not isinstance(reported, str) or not reported.strip():
            raise RuntimeError(f"代理未报告实际生图模型，无法验证 {model}，已拒绝保存")
        if reported != model and not re.fullmatch(re.escape(model) + r"-\d{4}-\d{2}-\d{2}", reported):
            reported_label = reported if re.fullmatch(r"[\w.:-]{1,120}", reported) else "无效的模型 ID"
            raise RuntimeError(f"生图模型不匹配，请求 {model}，代理返回 {reported_label}，已拒绝保存")

    try:
        item = body["data"][0]
        image_bytes = base64.b64decode(item["b64_json"], validate=True)
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise RuntimeError("Images API 未返回有效的 Base64 图片") from exc
    if not image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        raise RuntimeError("Images API 未返回请求的 PNG 格式")
    revised = item.get("revised_prompt")
    return image_bytes, revised if isinstance(revised, str) else "", reported


def _request_image(
    prompt: str,
    size: str,
    quality: str,
    destination: Path,
    reference_images: list[ReferenceImage],
    deadline: float,
) -> ImageResult:
    if not IMAGE_REQUEST_SLOTS.acquire(timeout=max(0, deadline - time.monotonic())):
        raise TimeoutError("等待生图并发槽位超时")
    try:
        if destination.exists() or destination.is_symlink():
            raise FileExistsError(f"输出路径已存在: {destination}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        image, revised_prompt, model = asyncio.run(
            _fetch_image(prompt, size, quality, reference_images, deadline)
        )
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(dir=destination.parent, suffix=".tmp", delete=False) as file:
                temp_path = Path(file.name)
                file.write(image)
                file.flush()
                os.fsync(file.fileno())
            # 原子发布，目标已存在时 link 失败。replace 会覆盖并发任务的结果。
            os.link(temp_path, destination)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
        return ImageResult(str(destination), revised_prompt, model)
    finally:
        IMAGE_REQUEST_SLOTS.release()


def _output_destination(path: str) -> Path:
    if not isinstance(path, str) or not path.strip():
        raise ValueError("输出路径必须是非空字符串")
    destination = Path(path).expanduser()
    return destination.parent.resolve() / destination.name


def _generate_single(
    prompt: str,
    size: str = "1024x1024",
    output_path: str | None = None,
    reference_image_paths: list[str] | None = None,
    quality: str = "high",
) -> ImageResult:
    deadline = time.monotonic() + JOB_TIMEOUT_SECONDS
    prompt = _validate_prompt(prompt)
    size = _validate_size(size)
    quality = _validate_quality(quality)
    if output_path is None:
        output_path = f"output_{uuid4().hex[:12]}.png"
    destination = _output_destination(output_path)
    reference_images = _prepare_reference_images(reference_image_paths)
    return _request_image(prompt, size, quality, destination, reference_images, deadline)


def generate_image(
    prompt: str,
    size: str = "1024x1024",
    output_path: str | None = None,
    reference_image_paths: list[str] | None = None,
    quality: str = "high",
) -> tuple[str, str]:
    result = _generate_single(prompt, size, output_path, reference_image_paths, quality)
    return result.output_path, result.revised_prompt


def generate_images(
    prompts: list[str],
    size: str = "1024x1024",
    output_paths: list[str] | None = None,
    output_dir: str = ".",
    filename_prefix: str = "generated",
    reference_image_paths: list[str] | None = None,
    max_parallel: int = MAX_PARALLEL_IMAGES,
    quality: str = "high",
) -> list[dict]:
    """并行生成多张图片；单个任务失败不会丢失其他已完成结果。"""
    deadline = time.monotonic() + JOB_TIMEOUT_SECONDS
    if not isinstance(prompts, list) or not prompts or len(prompts) > MAX_PARALLEL_IMAGES:
        raise ValueError(f"prompts 必须是 1 到 {MAX_PARALLEL_IMAGES} 个提示词的列表")
    prompts = [_validate_prompt(prompt) for prompt in prompts]
    size = _validate_size(size)
    quality = _validate_quality(quality)
    if not isinstance(max_parallel, int) or isinstance(max_parallel, bool) or not 1 <= max_parallel <= MAX_PARALLEL_IMAGES:
        raise ValueError(f"max_parallel 必须是 1 到 {MAX_PARALLEL_IMAGES} 的整数")

    if output_paths is not None:
        if not isinstance(output_paths, list) or len(output_paths) != len(prompts):
            raise ValueError("output_paths 必须与 prompts 数量相同")
        destinations = [_output_destination(path) for path in output_paths]
        if len({path.resolve() for path in destinations}) != len(destinations):
            raise ValueError("output_paths 不能包含重复路径")
    else:
        if not isinstance(output_dir, str) or not output_dir.strip():
            raise ValueError("output_dir 必须是非空字符串")
        if not isinstance(filename_prefix, str) or not filename_prefix.strip() or Path(filename_prefix).name != filename_prefix:
            raise ValueError("filename_prefix 必须是非空文件名片段，不能包含路径")
        output_root = Path(output_dir).expanduser().resolve()
        batch_id = uuid4().hex[:12]
        destinations = [
            output_root / f"{filename_prefix}_{batch_id}_{index:02d}.png"
            for index in range(1, len(prompts) + 1)
        ]

    reference_images = _prepare_reference_images(reference_image_paths)
    results = [None] * len(prompts)

    def worker(index: int) -> dict:
        try:
            image = _request_image(
                prompts[index], size, quality, destinations[index], reference_images, deadline
            )
            return {
                "index": index,
                "output_path": image.output_path,
                "revised_prompt": image.revised_prompt,
                "model": image.model,
            }
        except (OSError, RuntimeError, ValueError, httpx.InvalidURL) as exc:
            return {"index": index, "error": f"{type(exc).__name__}: {exc}"}

    with ThreadPoolExecutor(max_workers=min(max_parallel, len(prompts))) as executor:
        future_to_index = {executor.submit(worker, index): index for index in range(len(prompts))}
        for future in as_completed(future_to_index):
            index = future_to_index[future]
            results[index] = future.result()
    return results


def build_mcp_config():
    """生成需要写入 Codex 配置的 MCP 服务段落。"""
    script_path = Path(sys.argv[0]).resolve()
    is_script_invocation = script_path.suffix.lower() in (".py", ".pyw")

    if is_script_invocation:
        command = sys.executable
        args_line = f"args = {json.dumps([str(script_path)], ensure_ascii=False)}"
    else:
        command = "codex-image-generator"
        args_line = ""

    config = f"""[{TOOL_SECTION}]
type = "stdio"
command = {json.dumps(command, ensure_ascii=False)}
"""
    if args_line:
        config += args_line + "\n"
    config += f"startup_timeout_sec = 120\ntool_timeout_sec = {MCP_TOOL_TIMEOUT_SECONDS}\n"
    config += f"env_vars = {json.dumps(MCP_ENV_VARS)}\n"
    return config


def write_codex_config():
    """把 MCP 服务配置写入 Codex 配置文件。"""
    config_text = build_mcp_config()

    CODEX_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)

    if not CODEX_CONFIG_PATH.exists():
        CODEX_CONFIG_PATH.write_text(config_text, encoding="utf-8")
        print(f"已创建配置: {CODEX_CONFIG_PATH}")
        print(config_text)
        return

    existing = CODEX_CONFIG_PATH.read_text(encoding="utf-8")

    if f"[{TOOL_SECTION}]" in existing:
        print(f"配置已存在: {CODEX_CONFIG_PATH}")
        print("请参照模板合并工具超时与 env_vars：")
        print(config_text)
        return

    with open(CODEX_CONFIG_PATH, "a", encoding="utf-8") as f:
        f.write("\n" + config_text + "\n")

    print(f"已追加配置到: {CODEX_CONFIG_PATH}")
    print(config_text)


# ===================== MCP 服务部分 =====================

app = Server("codex-image-generator")


@app.list_tools()
async def list_tools():
    return [
        Tool(
            name="generate_image",
            description="高质量生成一张图片并保存到本地文件，可传入本地参考图；默认使用 high 质量并自动重试",
            inputSchema={
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "minLength": 1,
                        "description": "图片生成提示词",
                    },
                    "size": {
                        "type": "string",
                        "description": "图片尺寸，例如 1024x1024、1024x1536、2048x2048、3840x2160",
                        "default": "1024x1024",
                    },
                    "output_path": {
                        "type": "string",
                        "description": "显式指定图片保存路径，已有文件会报错；省略时自动生成唯一文件名",
                    },
                    "quality": {
                        "type": "string",
                        "enum": list(VALID_QUALITIES),
                        "description": "生成质量，默认 high；高质量通常更适合最终成图",
                        "default": "high",
                    },
                    "reference_image_paths": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1},
                        "maxItems": 16,
                        "description": "可选的本地参考图路径列表，建议使用绝对路径；支持 PNG、JPEG、WebP。图片必须在 MCP 服务所在机器上可读取",
                    },
                },
                "required": ["prompt"],
            },
        ),
        Tool(
            name="generate_images",
            description="并行生成 1 到 20 张图片。所有调用共享 20 路并发；单张失败不会影响其他结果",
            inputSchema={
                "type": "object",
                "properties": {
                    "prompts": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": MAX_PARALLEL_IMAGES,
                        "items": {"type": "string", "minLength": 1},
                        "description": "提示词列表；想生成同一提示词的多个变体时可重复传入同一个提示词",
                    },
                    "size": {
                        "type": "string",
                        "description": "图片尺寸，例如 1024x1024、1024x1536、2048x2048、3840x2160",
                        "default": "1024x1024",
                    },
                    "quality": {
                        "type": "string",
                        "enum": list(VALID_QUALITIES),
                        "description": "生成质量，默认 high",
                        "default": "high",
                    },
                    "output_paths": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1},
                        "description": "可选的逐张输出路径，数量须与 prompts 相同，已有文件会报错；省略时按批次自动生成唯一文件名",
                    },
                    "output_dir": {
                        "type": "string",
                        "description": "未传 output_paths 时的输出目录，默认当前目录",
                        "default": ".",
                    },
                    "filename_prefix": {
                        "type": "string",
                        "description": "自动命名的文件名前缀，默认 generated",
                        "default": "generated",
                    },
                    "max_parallel": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": MAX_PARALLEL_IMAGES,
                        "description": "并发数上限，默认 20；代理限流时可调低",
                        "default": MAX_PARALLEL_IMAGES,
                    },
                    "reference_image_paths": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1},
                        "maxItems": 16,
                        "description": "可选的本地参考图路径列表；同一批任务共享这些参考图",
                    },
                },
                "required": ["prompts"],
            },
        ),
    ]


@app.call_tool()
async def call_tool(name: str, arguments: dict):
    if name not in {"generate_image", "generate_images"}:
        raise ValueError(f"未知工具: {name}")

    if name == "generate_image":
        result = await asyncio.to_thread(_generate_single, **arguments)
        text = (
            f"图片已生成并保存到: {result.output_path}\n"
            f"{_model_status(result.model)}"
        )
        if result.revised_prompt:
            text += f"\n改写后提示词: {result.revised_prompt}"
    else:
        results = await asyncio.to_thread(generate_images, **arguments)
        successes = sum("output_path" in result for result in results)
        lines = [f"批量生图完成：成功 {successes} 张，失败 {len(results) - successes} 张。"]
        for result in results:
            index = result["index"] + 1
            if "error" in result:
                lines.append(f"[{index}] 失败: {result['error']}")
                continue
            lines.append(
                f"[{index}] {result['output_path']}\n"
                f"{_model_status(result['model'])}"
            )
            if result["revised_prompt"]:
                lines.append(f"改写后提示词: {result['revised_prompt']}")
        return CallToolResult(
            content=[TextContent(type="text", text="\n".join(lines))],
            isError=successes == 0,
        )

    return [TextContent(type="text", text=text)]


def _model_status(model: str | None) -> str:
    if model is None:
        return "代理未报告生图模型，实际模型未验证"
    return f"代理报告的生图模型: {model}"


async def run_mcp_server():
    async with stdio_server() as (read_stream, write_stream):
        await app.run(read_stream, write_stream, app.create_initialization_options())


def main():
    parser = argparse.ArgumentParser(description="Codex 图片生成 MCP 工具")
    parser.add_argument(
        "--print-config",
        action="store_true",
        help="打印需要写入 Codex 配置的 MCP 段落",
    )
    parser.add_argument(
        "--write-config",
        action="store_true",
        help="自动把 MCP 配置写入 ~/.codex/config.toml",
    )
    args = parser.parse_args()

    if args.print_config:
        print(build_mcp_config())
        return

    if args.write_config:
        write_codex_config()
        return

    asyncio.run(run_mcp_server())


if __name__ == "__main__":
    main()
