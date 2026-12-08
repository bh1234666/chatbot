# Run-009

009 本地智能体框架公开源码。提供本地对话、工具调度、记忆与上下文管理、Web 界面及可选 QQ 接入。示例默认不连接模型。

Windows / Python 3.11+，在仓库目录执行：

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements-core.txt
New-Item -ItemType Directory -Force data
Copy-Item config.example.json data/config.json
.\.venv\Scripts\python backend_server.py --host 127.0.0.1 --port 8765
```

打开 http://127.0.0.1:8765/local-agent 。按需配置自己的模型和密钥。公开版使用独立的通用人设，不附带私人聊天、运行数据、模型权重或本地桌宠。

## 旧 Chatbot 兼容运行

009 不是旧 HTTP API 和数据库的直接替换。仍需原版客户端、Prometheus 指标、旧分层记忆、dream 流程或 Windows 启动脚本时，在完整 Git 克隆中运行：

```console
python legacy_checkout.py
```

它在旁边的新目录检出固定的最后一个旧版公开提交，不覆盖 009。按该目录 README 独立安装和配置；旧版默认使用 8000 端口，009 示例使用 8765。浅克隆应先执行 `git fetch --unshallow`。旧版工具、QQ 和模型仍需各自的外部服务。两个版本不共用数据库，也不会自动迁移账号或私有人设。

## 可选能力：启动后接入

核心只需 requirements-core.txt。文档和科学计算工具按需安装 requirements.txt。模型密钥、QQ、OCR、语音引擎及权重均非启动条件。默认配置可打开本地界面；生成聊天回复需要配置可用模型。

**模型 API OCR**：图片理解、文字提取和 Dream 文档 OCR 默认共用当前主模型的地址、模型名和密钥，无需再配置第二个视觉模型或安装本地 OCR 引擎。主模型须支持图片输入；未配置或关闭模型时不发请求。OCR 仍通过原有权限、资源预算和来源凭证检查。

**第三方 TTS、OCR**：自行运行外部服务，在端点管理中创建对应 kind（tts 或 ocr）、launch_mode=external，address 指向服务的 HTTP POST 地址；验证并发布后启用。端点适配请求和 JSON 响应见 backend/external.py。停用端点即可关闭。公开版不附带开源插件实现、依赖安装包或模型权重。

**自定义语音模块**：独立实现 backend/speech/contracts.py 的 speech-module/1 协议，在自己的组合入口调用 speech_modules.register，再由端点 configuration.speech_module 选择 provider_id。本地 ASR、嵌入 worker 等需另外提供，不属于核心启动依赖。

**外部 ASR**：在 data/config.json 的 background_media_understanding 中启用后台感知，并设置 `"speech_transcription":{"enabled":true,"url":"http://127.0.0.1:8090/transcribe","timeout_seconds":60}`。重启后，服务接收 POST 的原始音视频字节（Content-Type 为实际媒体类型），成功时返回 HTTP 200 和 `{"text":"转写结果"}`。可用 api_key_env 指定 Bearer 密钥环境变量。远程服务须使用 HTTPS。未启用时不加载模型、不发请求。
