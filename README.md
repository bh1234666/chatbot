# Run-009

009 本地智能体框架公开源码。提供本地对话、工具调度、记忆与上下文管理、Web 界面及可选 QQ 接入。示例默认不连接模型。

Windows / Python 3.11+，在仓库目录执行：

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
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
