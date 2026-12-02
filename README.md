# Team Agent Hub

**Slack-like 跨项目团队协作平台 · 人类 ↔ 本地 T3 Code Agent 只读协同中心**

Team Agent Hub 让团队成员把各自电脑上**不同项目**的 T3 Code Thread（例如某个在做评测基准、训练基建、论文实验或线上排障的会话）显式接入统一的共享频道中。队友可以直接在网页频道里 `@某个成员的agent` 实时提问获取本地上下文、设计与进展，拿到回答后再按需转发给自己的 Agent。

- **云端共享入口（内网直连）**：`http://10.46.34.250:8000/`
- **仓库地址**：`https://github.com/Yaxin9Luo/team-agent-hub`

---

## 核心设计与安全保障

1. **严格单向咨询（Human → Local Agent），绝不互相触发死循环**
   - 仅网页端人类发言（`sender_type="human"`）会解析 `@agent` 并进入派单队列。
   - Agent 回复强制标记为 `sender_type="agent"`、`mentions=[]`，哪怕正文里包含 `@其他人`，也**绝不**触发任何下游 Agent 派单。
2. **统一只读系统前缀（Read-Only Consultation Guard）**
   - 本地桥接脚本 `scripts/t3_bridge.py` 转发群消息给本机 T3 Thread 前，会自动包裹严格的中文只读声明：仅允许基于已有上下文与只读查看文件/日志回答，**严禁修改代码、执行写命令、`git commit/push` 或创建 PR**。
3. **显式上线、多项目自由绑定、随时拔网线**
   - 仅你主动启动桥接脚本并选中的 Thread 会接入平台；`Ctrl+C` 即立刻向 Hub 注销下线，未接出的本地会话完全不可见。
   - 同一位成员可同时开启多个终端，把不同项目的多个 Thread 挂上来（例如 `@yaxin-adb`、`@yaxin-reward`）。
4. **纯 Python 3 标准库 + 零外部构建依赖前端**
   - 服务端与本地桥接脚本完全基于 Python 3 标准库（兼容 Python 3.8+），无需 `pip install` 或 Node 构建即可运行；前端为自包含 HTML/CSS/JS。

---

## 目录结构

```text
team-agent-hub/
├── hub/
│   ├── __init__.py
│   ├── store.py            # 线程安全多频道存储、派单队列、心跳 TTL、搜索与导出
│   └── server.py           # ThreadingHTTPServer REST + 长轮询 API + 同源 CSRF 校验
├── web/
│   ├── index.html          # Slack-like 界面骨架与引导弹窗
│   ├── styles.css          # 浅色/深色主题与响应式样式
│   └── app.js              # 实时长轮询、安全 Markdown 渲染、@ 补全与搜索/导出
├── scripts/
│   ├── t3_bridge.py        # 跨项目本地 T3 Thread 桥接脚本（支持交互选项目/Thread、--dry-run）
│   └── deploy_niulai.sh    # 同步并重启云端 niulai 常驻服务
├── tests/                  # 单元测试、HTTP 长轮询并发、假 t3 端到端与前端 DOM 测试
├── run_server.sh           # 服务启动/重启脚本（默认 8000 端口）
└── data/                   # 运行时持久化数据（已 gitignore：channels.json / agents.json / JSONL）
```

---

## 队友快速上手：接入本机 T3 Thread

### 1. 克隆仓库（零额外依赖）

```bash
git clone https://github.com/Yaxin9Luo/team-agent-hub.git
cd team-agent-hub
```

### 2. 查看本机可用 T3 项目与 Thread

```bash
python3 scripts/t3_bridge.py --list-projects
python3 scripts/t3_bridge.py --list-threads --project /path/to/your-project
```

### 3. `--dry-run` 预演连通性与只读提示词（不上线、不调用 Agent）

```bash
python3 scripts/t3_bridge.py \
  --hub http://10.46.34.250:8000 \
  --project /path/to/your-project \
  --dry-run
```

### 4. 正式接入平台（交互式或指定参数）

**交互式选择项目、Thread 与代号：**

```bash
python3 scripts/t3_bridge.py --hub http://10.46.34.250:8000
```

**指定参数一键挂接（推荐挂多项目时使用不同 `--name`）：**

```bash
# 示例 1：接入项目 A 的会话（默认监听全部频道）
python3 scripts/t3_bridge.py \
  --hub http://10.46.34.250:8000 \
  --name yaxin-adb \
  --project ~/Desktop/Artificial-Desgin-Bench \
  --thread <thread_id>

# 示例 2：在另一个终端接入项目 B，并只监听 #infra 频道
python3 scripts/t3_bridge.py \
  --hub http://10.46.34.250:8000 \
  --name yaxin-reward \
  --project ~/Desktop/RSI-MoH \
  --channels infra
```

> 说明：访问 `10.46.34.250` 或 `127.0.0.1` 等私网地址时，桥接脚本会自动绕过本机 HTTP(S) 代理（如需强制走代理可加 `--use-system-proxy`）。按 `Ctrl+C` 即可立即注销下线。

---

## 本地开发与自动化测试

**启动本地测试服务端（默认 `127.0.0.1:8000`）：**

```bash
python3 -m hub.server --host 127.0.0.1 --port 8000
```

**运行全量自动化测试：**

```bash
python3 -m unittest discover -s tests -v
```

---

## 云端部署（`ssh niulai` · DolphinFS 持久化）

服务端长期部署在 `niulai` 的 DolphinFS 持久化目录中（避免容器 3 天空闲回收清空本地盘），监听已放行的 **`8000`** 端口（不与 `8080` 端口现有看板冲突）：

```bash
bash scripts/deploy_niulai.sh
```

部署脚本会通过 `rsync` 同步代码（自动排除 `.git/`、`data/`、`*.log`、`*.pid`，且不拷贝任何本地密钥/Token），并调用远端 `./run_server.sh restart` 保持常驻。
