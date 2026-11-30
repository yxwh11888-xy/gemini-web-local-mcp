# gemini-web-local-mcp

**让 Gemini 网页版（自定义应用）直接读写你本机的多个目录 —— 零第三方依赖，单文件，Windows / macOS 通用。**

Gemini 网页版的「自定义应用」只接受一个公网 HTTPS 的 MCP 地址，不运行本地进程，所以 Claude Desktop 那套 stdio 方案在这里全部失效。这个项目补的就是这一段：**本机跑一个 MCP 服务，再用一条 Cloudflare 隧道把它桥到公网。**

```
Gemini 网页版 → HTTPS → Cloudflare Tunnel → 127.0.0.1:8787 → 你挂进去的目录
```

![架构](docs/images/01-架构图.png)

---

## 为什么做这个

手上有两份额度，分开算：**Antigravity 一份，Gemini 网页端一份**，互不相通。

日常是这样：Antigravity 的额度先在项目里跑完，代码改到一半停在文件夹；而 Gemini 网页端那份额度还是满的，用不上——因为它看不见本地项目文件夹。

真正卡住的不是模型能力，是**两份额度之间不通，网页端够不到本地项目**。这个项目补的就是这一段：接上之后，Antigravity 见底的那一刻，可以直接让 Gemini 网页端接着改本地项目。

---

## 它现在能干什么

![能干什么](docs/images/05-能干什么.png)

在 Gemini 里直接这么说，它就真的去做：

- 「把 F 盘这几个项目的 readme 都读一遍，提炼共性，写一份对比表存成 md」
- 「这篇稿子拆成 30 条小红书标题，按爆款潜力排序，存到 csv」
- 「按年份归档下载文件夹里的素材，同类建子文件夹，文件名加前缀」
- 「把这 12 个链接的图全部下到素材库，命名成 序号_关键词.png」
- 「在项目目录里装依赖跑一遍，把报错贴给我」
- 「这批 _temp 临时文件清掉吧」——它会弹窗让你确认再动手

能力边界由 `workspaces.json` 决定：**只挂进去的目录能碰，其余一律拒绝。**

---

## 12 个工具

| 级别 | 工具 | 说明 |
|---|---|---|
| 只读 | `list_workspaces` | 列出已挂载目录 |
| 只读 | `list_files` | 浏览文件与目录 |
| 只读 | `search_text` | 跨文件全文搜索 |
| 只读 | `read_file` | 读文本文件（支持行范围） |
| 编辑 | `create_directory` | 建文件夹（可嵌套） |
| 编辑 | `write_file` | 新建或覆盖文本文件 |
| 编辑 | `replace_in_file` | 精确子串替换 |
| 编辑 | `move_or_rename` | 移动或重命名 |
| 编辑 | `write_binary_file` | 存 Base64 编码的图片等二进制 |
| 高危 | `delete_path` | 删除文件/文件夹 |
| 高危 | `download_url_to_file` | 从 URL 下载到本地 |
| 高危 | `run_command` | 执行终端命令 |

高危三个标记了 `destructiveHint` / `openWorldHint`，Gemini 端每次都会弹窗确认。

---

## 快速开始

### 0. 环境

- Python **3.9+**（只用标准库，**不需要 pip install 任何东西**）
- [cloudflared](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/)

```powershell
# Windows
winget install --id Cloudflare.cloudflared --accept-package-agreements --accept-source-agreements

# macOS
brew install cloudflared
```

### 1. 放脚本、写配置

```powershell
mkdir F:\gemini-mcp
cd F:\gemini-mcp
# 把 local_gemini_mcp.py 放进来
```

复制 `workspaces.example.json` 为 `workspaces.json`，改成你要挂的目录：

```json
{
  "d_drive": "D:\\",
  "f_drive": "F:\\"
}
```

> Windows 路径用双反斜杠，macOS 用正斜杠。
> **支持热更新**：改完保存即生效，不用重启服务，也不用回 Gemini 重新授权。
>
> ⚠️ 不要把 `C:\`、`C:\Windows`（macOS 的 `/`、`/System`）挂进去。

### 2. 启动服务

```powershell
python local_gemini_mcp.py --config workspaces.json --port 8787
```

![启动日志](docs/images/02-启动日志.png)

记住终端里打出来的 **6 位 PIN**。然后开第二个窗口：

```powershell
cloudflared tunnel --url http://127.0.0.1:8787
```

拿到 `https://xxxx-xxxx.trycloudflare.com`，**末尾拼上 `/mcp`** —— 这就是要填给 Gemini 的地址。

或者直接双击 `start_mcp.bat`（macOS 用 `start_mcp.command`），一次拉起两个窗口。

### 3. 在 Gemini 里绑定

`gemini.google.com` → 设置 → 个性化智能服务 → 已关联的应用 → **自定义应用** → 添加。

粘贴 `https://xxxx.trycloudflare.com/mcp`，**其他设置保持空白**，下一步。

会跳到本机授权页，核对待挂载目录后输入 PIN：

![授权页](docs/images/04-授权页.png)

绑定完成后，在任何新对话里输入 `@` 选中该应用即可使用。

> 若浏览器插件拦截跨站回调报错，用无痕窗口绑定一次即可，绑完普通窗口通用。

### 4. 验证

```powershell
curl http://127.0.0.1:8787/
# {"status": "ok", ..., "workspaces": ["d_drive", "f_drive"], "safe_mode": false}
```

端到端实测（注册 → PIN 授权 → PKCE 换票 → 列工具 → 真读磁盘）：

![实测](docs/images/03-实测链路.png)

---

## 安全

![安全闸门](docs/images/06-安全闸门.png)

六层默认防护：

1. **路径白名单** —— 只认 `workspaces.json` 注册的目录，`../` 越界直接 `PermissionError`
2. **敏感文件黑名单** —— `.env`、`*.pem`、`id_rsa`、`credentials.json`、`.ssh`、`.aws` 等自动屏蔽
3. **只监听 127.0.0.1** —— 服务本身不对外，公网只能走隧道
4. **OAuth 2.1 + PKCE** —— 客户端动态注册，匿名请求一律 401
5. **6 位 PIN** —— 首次绑定必须手输，连错 5 次锁 5 分钟
6. **高危逐次确认** —— 删除/下载/命令标记 destructive，Gemini 端每次弹窗

### 只读模式

```powershell
python local_gemini_mcp.py --config workspaces.json --port 8787 --safe-mode
```

`--safe-mode` 直接砍掉 `delete_path`、`download_url_to_file`、`run_command`，只留读写。日常 90% 的需求它够用。

### 这是"够用"，不是"安全"

`run_command` 能执行任意终端命令。**拿到你的 URL + PIN，等于拿到你电脑的 shell。**

- 不用就关：`stop_mcp.bat` / `stop_mcp.command`
- PIN 只留在自己屏幕上，不截图、不贴群
- 拿不准就 `--safe-mode`

---

## 已知限制与排错

| 现象 | 原因 / 处理 |
|---|---|
| 隧道域名每次重启都变 | 免账号 quick tunnel 是临时的。要固定地址需注册 Cloudflare 账号，做 named tunnel 并绑自有域名 |
| `QUIC` 握手超时 / 连不上 | 代理环境常见。加 `--protocol http2`：<br>`cloudflared tunnel --protocol http2 --url http://127.0.0.1:8787` |
| 浏览器报跨站回调错误 | 用无痕窗口绑定一次 |
| 一键停止后公网还通 | 按窗口标题 `taskkill` 杀不掉隐藏进程，本仓库的 `stop_mcp.bat` 已改为按命令行匹配 |
| Gemini 把路径拼错 | 用**别名 + 相对路径**（如 `f_drive` 下的 `项目/a.md`），别让它拼全路径 |
| `list_files` 卡死 | 别挂系统盘。`C:\Windows`、`Program Files`、`AppData` 文件量过大 |
| 没有 `cloudflared` 命令 | Windows 上直接调用 `C:\Program Files (x86)\cloudflared\cloudflared.exe`，或刷新 PATH |

其他：

- 免账号隧道 **无 SLA**，Cloudflare 官方明确写着 no uptime guarantee，不适合生产
- 单用户设计，没有多用户体系，不适合团队共享
- 状态（客户端、token、PIN 失败计数）全在内存里，重启即清空，需要重新授权

### 可选参数

```
--config PATH           workspaces.json 路径（支持热更新）
--workspace alias=path  直接挂载目录，可重复
--host / --port         绑定地址与端口，默认 127.0.0.1:8787
--pin                   自定义 PIN（默认随机 6 位），也可用环境变量 MCP_PIN
--public-url            显式指定公网 HTTPS 基地址（反向代理场景）
--safe-mode             关闭删除、下载、执行命令三个工具
```

---

## 环境验证情况

| 项 | 状态 |
|---|---|
| Windows 11 + Python 3.13 + cloudflared 2026.11.2 | 实测通过（含端到端 OAuth 与磁盘读写） |
| macOS | 按官方文档适配，未实测 |

---

## English quick start

```bash
python local_gemini_mcp.py --config workspaces.json --port 8787
cloudflared tunnel --url http://127.0.0.1:8787
```

Then add `https://<random>.trycloudflare.com/mcp` as a **Custom app** in Gemini (Settings → Personal Intelligence → Connected apps → Custom apps), keep every other field empty, and enter the 6-digit PIN shown in your terminal.

No third-party dependencies. Python 3.9+ standard library only.

---

## License

MIT
