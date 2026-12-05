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
