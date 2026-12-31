# 配置与部署说明

仓库里不包含任何私人密钥、频道 ID 或数据库。把 `altcoin_radar/.env.example` 复制成 `altcoin_radar/.env`，填上你自己的配置就能跑。**别把 `.env` 提交到公开仓库。**

> **给 AI 助手 / 帮忙配置的人（先读这 4 条）**
> 1. **不需要交易所账号、不需要 Bitget API Key**：全部行情扫描、画图、`4H` 主流币 Fib、模拟盘和 `--export-json` **100% 使用 Bitget 公开只读 GET 接口**。只有需要同步个人实盘持仓 `/holds` 时才选填只读 API。
> 2. **安全边界**：本仓库严禁出现任何下单、撤单、改杠杆、划转、提现接口。部署前务必运行 `python scripts/guard.py` 与 `python altcoin_radar/test_v26.py`。
> 3. **给长辈 / 零基础用户收提醒的最佳路线（国内直连免代理）**：不需要装 Telegram、不需要教命令行——优先用**飞书群自定义机器人 Webhook**（或企业微信群机器人 / PushPlus 微信服务号），写一个极简定时脚本每 5 分钟执行一次 `python altcoin_radar/main.py --export-json`，去重后把 `signals` 数组格式化成中文卡片 POST 到 Webhook 即可。
> 4. **信号来源字段（`latest_signals.json` -> `signals[].source`）**：
>    - `MAJOR_FIB_REVERSAL`：BTC/ETH 纯 `4H` Fib `1.113–1.618` 假突破反转（推荐重点推送）；
>    - `VWAP_PULLBACK_LONG_L1`：过 L1 门槛的强势现货回踩低多；
>    - `RADAR_S_SHORT`：S 级暴涨山寨空单（可优先推 `is_elite_resonance: true` 的精选共振单）。

---

## 1. 申请 Telegram 机器人和私人频道

程序分窗口用起来比较清爽：
- **机器人私聊（`TELEGRAM_CHAT_ID`）**：平时发 `/top`、`/check`、`/long`、`/pa`、`/paper`、`/holds`、`/stats`、`/status` 查盘用，不自动刷屏；
- **私人频道（`SIGNAL_CHANNEL_ID`）**：推符合条件的 S 级空单（BTC 多头区仅放行 `⭐ 精选共振`）、L1 低多和持仓预警，防止聊天记录把信号顶没了；
- **主流币独立频道（`MAJOR_SIGNAL_CHANNEL_ID`，可选）**：只推 `BTCUSDT / ETHUSDT` 纯 `4H` Fib `1.113–1.618` 假突破反转信号。

### 拿 `TELEGRAM_BOT_TOKEN`
1. 在 Telegram 搜 `@BotFather`，点 Start。
2. 发 `/newbot`，先起个显示名，再起个以 `bot` 结尾的用户名。
3. 复制它返回的那串 Token（形如 `123456789:AAH...`），填进 `.env` 的 `TELEGRAM_BOT_TOKEN`。
4. 点开刚建好的机器人，点 Start 随便发一句 `hi`，不然它没法主动给你发消息。

### 拿 `TELEGRAM_CHAT_ID`
二选一：
- 搜 `@userinfobot` 或 `@RawDataBot` 点 Start，直接看它返回的纯数字 `Id`。
- 或者给自己的机器人发完消息后，浏览器打开 `https://api.telegram.org/bot<你的TOKEN>/getUpdates`，找 `"chat":{"id": ...}` 里的数字。

填进 `.env` 的 `TELEGRAM_CHAT_ID`（机器人只认这一个 ID，别人发指令不会理）。

### 拿 `SIGNAL_CHANNEL_ID`
1. 在 Telegram 新建一个 **Private Channel**（私有频道）。
2. 频道设置 → Administrators → 把刚才建的机器人拉进管理员，给它 **Post Messages** 权限。
3. 在频道里随便发一句话，转发给 `@userinfobot` 或 `@RawDataBot`，拿到 `-100` 开头的数字 ID，填进 `SIGNAL_CHANNEL_ID`。
4. 如果不想分两个窗口，把 `SIGNAL_CHANNEL_ID` 填成和 `TELEGRAM_CHAT_ID` 一样也行。

---

## 2. Bitget 只读 API（可选）

不填 Bitget API 也能正常跑行情扫描、画图、模拟盘和 `--export-json`。填了之后会多出 `/holds` 和每 45 秒同步一次你自己的真实持仓（算保本价、查有没有漏挂止损、极薄盘开全仓提醒）。

申请步骤：
1. 登录 Bitget → API 管理 → 创建 API → 选「系统生成」。
2. 自己设一个 `Passphrase`（口令）记好。
3. 权限**只勾只读**（合约持仓只读、合约订单只读）。**不要勾交易、划转、提现。**
4. 如果跑在固定 IP 的服务器上，顺手把服务器 IP 绑上更稳妥。
5. 把 `API Key`、`Secret Key`、`Passphrase` 填进本地 `.env`。

---

## 3. 跑在哪比较好

- **海外小鸡（Linux VPS，新加坡/东京/韩国）**：最省事，`.env` 里 `PROXY_URL=` 留空直连，24 小时不断电，模拟盘也不会因为电脑休眠断档。
- **自己 Windows / Mac 电脑**：需要代理的话填本地代理端口（比如 `PROXY_URL=http://127.0.0.1:7890`）。Windows 装完虚拟环境并配好 `.env` 后，直接双击根目录的 `start_radar.bat` 就能开。

安装命令：
```bash
cd altcoin_radar
python -m venv .venv
.venv\Scripts\activate      # Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python ../scripts/guard.py
python test_v26.py
python main.py
```

---

## 4. 不想用 Telegram 的替代办法

如果你懒得折腾代理，或者习惯别的聊天软件，程序自带 `python main.py --export-json`，会直接把当前有效信号写进 `latest_signals.json` 并打印到标准输出，接别的渠道很简单：

- **Discord**：建一个只有自己的私人服务器，开两个文字频道分别拿 Webhook URL，把 `notifier.py` 的推送请求换掉，或者定时读 `latest_signals.json` POST 过去，体验最接近 Telegram。
- **飞书 / 钉钉 / 企业微信**：建单人群加个自定义群机器人拿 Webhook，写个几十行脚本每 5 分钟跑一次 `--export-json` 转发到群里，国内直连不卡。
- **Bark（iOS）/ PushPlus / Server酱**：如果只要手机弹窗响一声提醒你看盘，不需要 `/check` 这类交互菜单，用 Bark 推强提醒最省心。
- **Muse / n8n / 其他 Agent**：直接定时调用 `python main.py --export-json` 解析 JSON，字段格式见 [altcoin_radar/MUSE_INTEGRATION.md](./altcoin_radar/MUSE_INTEGRATION.md)。

---

## 5. 常见报错

- **连不上 Telegram**：国内本地跑需要开代理并在 `.env` 填对 `PROXY_URL`；海外 VPS 留空即可。
- **频道收不到推送**：检查机器人是不是已经加为该频道的管理员，且 `SIGNAL_CHANNEL_ID` 带 `-100` 前缀。
- **Bitget 报 40009 / 40014**：核对 `BITGET_PASSPHRASE` 有没有打错、API 权限是否勾选了合约持仓和订单只读。
- **只想跑回测**：不用填 `.env`，直接打开首页的 Colab 链接就能跑。
