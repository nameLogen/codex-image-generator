# Codex Image Generator

通过支持 OpenAI Images API 的代理提供图片生成和编辑能力。单张和批量默认请求 `gpt-image-2.6-sunburst`。纯提示词走 `/images/generations`，带参考图走 `/images/edits`。

## 给 AI 助手的说明

如果用户把这个仓库地址给你，请按以下步骤自动完成安装和配置：

1. **安装工具**（二选一）：

```bash
# 方式 A：uvx 免安装直接运行（推荐，需要 uv）
uvx --from git+https://github.com/nameLogen/codex-image-generator.git codex-image-generator --print-config

# 方式 B：pipx 安装到独立环境
pipx install git+https://github.com/nameLogen/codex-image-generator.git
```

2. **确认环境变量**，向用户询问并协助设置：

```bash
# 必填
CODEX_PROXY_URL=http://<codex-proxy地址>:8080/v1
CODEX_PROXY_API_KEY=<proxy的apikey>

# 可选，默认 gpt-image-2.6-sunburst（也可填写 gpt-image-2.6-flare）
CODEX_PROXY_MODEL=gpt-image-2.6-sunburst
```

3. **写入 Codex MCP 配置**：

```bash
codex-image-generator --write-config
```

如果用户没有安装命令（方式 A 场景），直接在 `~/.codex/config.toml` 追加：

```toml
[mcp_servers.image_generator]
type = "stdio"
command = 'uvx'
args = ['--from', 'git+https://github.com/nameLogen/codex-image-generator.git', 'codex-image-generator']
startup_timeout_sec = 120
tool_timeout_sec = 1200
env_vars = [
  "CODEX_PROXY_URL", "CODEX_PROXY_API_KEY", "CODEX_PROXY_MODEL",
  "CODEX_PROXY_TRUST_ENV", "CODEX_PROXY_ALLOW_MISSING_MODEL",
  "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
  "http_proxy", "https_proxy", "all_proxy", "no_proxy",
  "SSL_CERT_FILE", "SSL_CERT_DIR",
]
```

4. **提醒用户重启 Codex**，之后在对话中说「生成一张 xxx 图片」即可使用。

## 升级

```bash
# pipx 安装的升级方式
pipx upgrade codex-image-generator

# 或者强制重装最新代码
pipx install --force git+https://github.com/nameLogen/codex-image-generator.git
```

uvx 方式每次都拉取最新代码，无需手动升级。

## 手动安装

```bash
git clone https://github.com/nameLogen/codex-image-generator.git
cd codex-image-generator
python -m pip install -e .
```

## 配置

设置环境变量：

```bash
# Windows
set CODEX_PROXY_URL=https://proxy.example.com/v1
set CODEX_PROXY_API_KEY=codex-proxy-xxx

# Linux/macOS
export CODEX_PROXY_URL=https://proxy.example.com/v1
export CODEX_PROXY_API_KEY=codex-proxy-xxx

# 可选：指定图片生成模型，默认 gpt-image-2.6-sunburst
export CODEX_PROXY_MODEL=gpt-image-2.6-sunburst
```

然后写入 Codex 配置：

```bash
codex-image-generator --write-config
```

## 手动配置

如果 `--write-config` 不适用，可以手动在 `~/.codex/config.toml` 中添加：

```toml
[mcp_servers.image_generator]
type = "stdio"
command = 'codex-image-generator'
startup_timeout_sec = 120
tool_timeout_sec = 1200
env_vars = [
  "CODEX_PROXY_URL", "CODEX_PROXY_API_KEY", "CODEX_PROXY_MODEL",
  "CODEX_PROXY_TRUST_ENV", "CODEX_PROXY_ALLOW_MISSING_MODEL",
  "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
  "http_proxy", "https_proxy", "all_proxy", "no_proxy",
  "SSL_CERT_FILE", "SSL_CERT_DIR",
]
```

已有 MCP 配置请在服务段落中合并 `env_vars` 并确认 `tool_timeout_sec = 1200`。工具本身给每次调用 1080 秒总预算（含排队和重试），单次 HTTP 请求最多 300 秒。

`env_vars` 将 Codex 进程收到的指定变量转发给 MCP，生成的配置模板只包含变量名。若从桌面启动 Codex 时收不到终端导出的变量，可在本机 `~/.codex/config.toml` 的 `[mcp_servers.image_generator.env]` 中设置服务变量。API Key 和代理地址请留在本机配置中。

### 代理兼容设置

- `CODEX_PROXY_TRUST_ENV=1` 启用 HTTPX 的环境和系统代理设置，包括 `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`、`NO_PROXY` 及证书环境变量。默认关闭，工具直接连接 `CODEX_PROXY_URL`。
- `CODEX_PROXY_ALLOW_MISSING_MODEL=1` 允许保存响应完全缺少 `model` 字段的图片，工具会显示「实际模型未验证」。默认执行严格模型校验，缺少 `model` 会被拒绝。即使开启兼容，`model` 字段为空、类型错误或与请求模型不匹配也会被拒绝。图片仍须通过 Base64 和 PNG 格式校验。
- 默认先发送 `high`。当代理明确返回只接受旧版 `standard` 和 `hd` 的质量校验错误时，工具在同一端点以同一模型重试一次。`auto`、`low`、`medium` 映射为 `standard`，`high`、`xhigh`、`max` 映射为 `hd`。也可在工具调用中显式传入 `standard` 或 `hd`。

## 使用

重启 Codex 后，在对话中让 Codex 生成图片即可，例如：

> 生成一张白色背景上的红色圆形图片

## 前提条件

- `CODEX_PROXY_URL` 指向支持所选模型的 Images API（例如以 `/v1` 结尾的地址）
- 代理应在 JSON 响应的 `model` 字段报告实际模型。所有重试都会使用请求中的同一模型

## 支持参数

工具 `generate_image` 支持以下参数：

- `prompt`（必填）：图片生成提示词
- `size`（可选）：图片尺寸，默认 `1024x1024`
- `output_path`（可选）：输出路径，省略时自动生成唯一文件名；指定的路径已存在时会报错
- `quality`（可选）：`auto`、`low`、`medium`、`high`、`xhigh`、`max`、`standard` 或 `hd`，默认 `high`，具体支持范围取决于模型和代理
- `reference_image_paths`（可选）：最多 16 个本地参考图路径，支持 PNG、JPEG 和 WebP

另外提供 `generate_images` 批量工具，一次传入 1–20 个 `prompts`。同一 MCP 服务进程里的所有单张和批量调用共享 20 路并发，每批还可以用 `max_parallel` 设置更小的上限。用 `output_paths` 指定每张图的路径，或用 `output_dir` 和 `filename_prefix` 生成带批次 ID 的唯一文件名。已有文件会保留，重复的输出路径会拒绝执行。网络错误、超时、429 和 5xx 最多重试两次，批量结果按输入顺序显示每张图的路径或错误。

批量生成示例：

```json
{
  "prompts": [
    "同一角色，雨夜东京街头，电影感写实摄影",
    "同一角色，晴天海边，电影感写实摄影",
    "同一角色，雪山木屋，电影感写实摄影"
  ],
  "size": "1536x1024",
  "quality": "high",
  "output_dir": "/tmp/image-variants",
  "filename_prefix": "scene",
  "max_parallel": 3
}
```

例如，参考一张图片的风格和另一张图片的构图：

```json
{
  "prompt": "参考第一张图的绘画风格和第二张图的构图，生成一张海边灯塔插画",
  "reference_image_paths": ["C:/Pictures/style.png", "C:/Pictures/composition.jpg"],
  "output_path": "C:/Pictures/lighthouse.png"
}
```

参考图必须在 MCP 服务所在机器上可读取，建议使用绝对路径；相对路径以服务进程的工作目录为基准。参考图会按输入顺序随 multipart 请求发送给代理。详见 [OpenAI Images API 编辑文档](https://developers.openai.com/api/reference/resources/images/methods/edit)。

## 发布

开发者发布新版本到 PyPI 的步骤，见 [RELEASE.md](./RELEASE.md)。
