# 零基础配置与部署指南（Telegram / Bitget 只读 API / 替代通知方案）

> **隐私安全提示**：本仓库不含任何个人密钥、频道 ID 或历史数据库。请务必在本地复制 `.env.example` 为 `.env`，填入**你自己申请的凭据**，切勿把 `.env` 上传到任何公开仓库或分享给他人。

---

## 一、快速配置自己的 Telegram 机器人与私人频道（推荐主方案）

本程序采用「双窗口分流」设计：
- **机器人私聊窗口（`TELEGRAM_CHAT_ID`）**：日常主动查榜（`/top`、`/check`、`/long`、`/pa`、`/paper`、`/holds`、`/stats`、`/status`），不刷屏；
- **私人信号频道（`SIGNAL_CHANNEL_ID`）**：仅推送 S 级空单、L1 精选低多与实盘持仓风控警报，干净不漏单。

### 第 1 步：向 `@BotFather` 创建自己的机器人
1. 在 Telegram 搜索官方蓝标账号 **`@BotFather`**，点击 Start。
2. 发送 `/newbot`，按提示输入：
   - 机器人显示名称（例如 `My Altcoin Radar`）
   - 机器人用户名（必须以 `bot` 结尾，例如 `my_alt_radar_bot`）
3. 创建成功后，`@BotFather` 会返回一串形如 `123456789:AAHxxxxxxxxxxxxxxxxxxxxxxxx` 的 Token，填入 `.env` 的 `TELEGRAM_BOT_TOKEN`。
4. 点开你刚创建的机器人，点击 **Start** 随便发一句 `hi`（否则机器人无法主动给你发消息）。

### 第 2 步：获取你自己的 `TELEGRAM_CHAT_ID`
任选以下两种方式之一：
- **最简单**：在 Telegram 搜索 `@userinfobot` 或 `@RawDataBot`，点击 Start，即可看到你的数字 `Id`（例如 `1234567890`）。
- **官方接口方式**：给你的机器人发过消息后，在浏览器打开 `https://api.telegram.org/bot<你的TOKEN>/getUpdates`，在返回的 JSON 中找到 `"chat":{"id": 1234567890}`。

将该数字填入 `.env` 的 `TELEGRAM_CHAT_ID`（程序仅响应这一个 Chat ID，外人无法控制你的机器人）。

### 第 3 步：新建私人信号频道并获取 `SIGNAL_CHANNEL_ID`
1. 在 Telegram 左上角新建一个 **Private Channel（私有频道）**（只有你自己可见）。
2. 进入频道设置 → **Administrators（管理员）** → 添加你刚创建的机器人为管理员，至少勾选 **Post Messages（发送消息）** 权限。
3. 在频道里随便发一条消息，把它转发给 `@userinfobot` 或 `@RawDataBot`，即可拿到以 `-100` 开头的频道 ID（例如 `-1001234567890`）。
4. 填入 `.env` 的 `SIGNAL_CHANNEL_ID`（如果不打算用频道分流，也可先填成和 `TELEGRAM_CHAT_ID` 相同）。

---

## 二、可选配置：Bitget V2 只读 API（不填也能完整使用雷达与模拟盘）

> **注意**：`BITGET_API_KEY` / `BITGET_SECRET_KEY` / `BITGET_PASSPHRASE` **完全可选**。
> - **留空不填**：公共行情扫描、`/top`、`/check`、`/long`、`/pa`、`/paper`（1m 真实行情多账本模拟实盘）与 `--export-json` 均可 100% 正常运行；
> - **填写后**：额外解锁 `/holds` 与后台 45 秒静默同步你自己的 Bitget 真实持仓、自动计算无损保本位、漏挂止损提醒和全仓极薄盘预警。

### 申请 Bitget 只读 API 步骤（务必遵守最小权限原则）
1. 登录 Bitget 官网 → 右上角头像 → **API 管理** → **创建 API** → 选择「系统生成 API 密钥」。
2. 备注名任意（如 `radar-readonly`），自定义一个 **Passphrase（口令）** 并妥善记好。
3. **权限勾选（最关键！）**：
   - ✅ 勾选 **只读（Read-only）** —— 只需「合约订单只读」「合约持仓只读」；
   - ❌ **严禁勾选** 交易（Trade）、划转（Transfer）、提现（Withdraw）等任何写权限！
4. （可选）如果你固定在一台海外 VPS 运行，可绑定该 VPS 的公网 IP 进一步加固安全。
5. 将生成后的 `API Key`、`Secret Key` 和你设的 `Passphrase` 填入本地 `.env` 对应字段。

---

## 三、网络与部署环境推荐

| 运行环境 | `PROXY_URL` 设置 | 优缺点与建议 |
| --- | --- | --- |
| **海外轻量 Linux VPS**（推荐 24/7） | 留空 `PROXY_URL=` | 新加坡 / 东京 / 韩国等节点直连 Bitget 与 Telegram，不关机、不掉线、无需折腾本地代理 |
| **本地 Windows / macOS 电脑** | 如需代理则填本地端口，例如 `http://127.0.0.1:7890` | 适合白天盯盘测试；电脑关机或休眠时扫描与模拟盘会暂停 |

### 本地首次运行步骤
```bash
cd altcoin_radar
python -m venv .venv

# Windows:
.venv\Scripts\activate
# Linux / macOS:
source .venv/bin/activate

pip install -r requirements.txt
cp .env.example .env
# 用记事本或编辑器打开 .env 填入上面申请的凭据

# 先做安全自检与离线测试
python ../scripts/guard.py
python test_v26.py

# 启动 V2.6 常驻模式
python main.py
```

Windows 用户配置好 `.venv` 和 `.env` 后，以后直接双击根目录的 `start_radar.bat` 即可一键启动。

---

## 四、不想用 Telegram？其他推荐通知与接入方案

如果你偏好国内直连免代理，或想把信号接到其他生态，推荐以下几种替代路径：

1. **Discord 私有服务器 + Webhook（交互体验最接近 Telegram）**
   - 免费、支持图文卡片、频道天然分流（可建 `#s-signals` 与 `#alerts` 两个频道）；
   - 只需把信号通过 `python main.py --export-json` 读出 `latest_signals.json`，或将 `notifier.py` 的推送请求改为 Discord Webhook `POST` 即可。
2. **飞书 / 钉钉 / 企业微信自定义群机器人（国内手机直连、零代理）**
   - 新建只有你自己的单人群 → 添加「自定义机器人」拿到 Webhook URL；
   - 配合定时任务（Windows 任务计划 / Linux `cron`）每 5 分钟跑一次 `python main.py --export-json`，把 `signals` 数组格式化推送到群里，适合只看提醒、不折腾交互菜单的用户。
3. **Bark（iOS 极简强提醒）/ Server酱 / PushPlus（微信推送）**
   - 特别适合**只要手机弹窗强提醒**的场景（例如 Bark 支持自定义高优先级铃声，不漏 S 级信号），零服务器维护成本。
4. **接入 AI Agent / 自动化工作流（Muse / n8n / OpenClaw）**
   - 本仓库内置无噪声标准 JSON 输出模式：`python main.py --export-json`；
   - 详见 [`altcoin_radar/MUSE_INTEGRATION.md`](./altcoin_radar/MUSE_INTEGRATION.md)，可直接作为任意 AI Agent 或 n8n 流程的上游信号源（请继续坚持先用模拟盘验证、严守逐仓与标记价止损纪律）。

---

## 五、常见问题排查

- **启动时 Telegram 超时**：检查本地代理是否开启，并在 `.env` 中正确填写 `PROXY_URL`（如 `http://127.0.0.1:7890`）；海外 VPS 则留空。
- **私人频道收不到消息**：确认已把机器人添加为该频道的 **管理员**，且 `SIGNAL_CHANNEL_ID` 以 `-100` 开头。
- **Bitget 报认证错误（如 40009 / 40014）**：核对 `.env` 中的 `BITGET_PASSPHRASE` 是否与创建 API 时完全一致、权限是否包含「合约持仓/订单只读」、以及本机系统时间是否准确（程序自带服务器时钟偏移校准）。
- **只看回测不想部署机器人**：无需填写任何 `.env`，直接点击首页的 Google Colab 链接即可在免费云端 CPU 环境复现全部回测。
