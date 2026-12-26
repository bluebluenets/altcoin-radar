# Muse / 外部 AI Agent 接入指南（V2.6 实证双核 · 默认 5U / 最高 10U 逐仓实盘护栏规范）

本仓库（`altcoin_radar` **V2.6**）严格保持**纯公开只读信号引擎**定位，不含任何交易所下单私钥逻辑。若你希望将本策略接入 **Muse**（或其他支持 CLI / MCP / Webhook 的个人 AI Agent）去跑小资金实盘（默认单笔硬损 `5U`，极薄盘 `2.5U`，高风险高收益机会适度上调且不超过 `10U`），推荐按以下「信号与执行解耦」方式对接：

---

## 1. 标准信号采集命令（零 HTML 噪声）

让 Muse 定时（如每 5 分钟）调用：

```bash
python main.py --export-json
```

程序仅输出经过 10 个月全市场实证正期望的双核引擎信号（`RADAR_S_SHORT` + `VWAP_PULLBACK_LONG_L1`，已排除裸 PA/SMC 逆势信号，其中低多严格按 **L1 精选线** `4H Alpha >= +4.0%`、`24h 现货 >= 2M USDT`、`RR >= 1.4` 过滤），向标准输出（stdout）并同步向 `latest_signals.json` 写入标准 JSON：

```json
{
  "version": "V2.6",
  "generated_at_bj": "2026-12-25 22:00:00 UTC+8",
  "btc": {
    "price": 49500.0,
    "change_1h_pct": 0.12,
    "change_4h_pct": 0.45,
    "is_pumping": false,
    "is_dumping": false
  },
  "risk_guardrails": {
    "default_risk_usdt": 5.0,
    "max_high_conviction_risk_usdt": 10.0,
    "ultra_thin_risk_usdt": 2.5,
    "min_sl_pct": 3.5,
    "max_safe_leverage": 15,
    "low_oi_warn_usdt": 15000000.0,
    "l1_long_filter": {
      "min_alpha_4h_pct": 4.0,
      "min_spot_vol_usdt": 2000000.0,
      "min_rr": 1.4
    },
    "exit_plan": "50% TP1 + 50% BE -> TP2",
    "early_be_r": 0.8,
    "btc_macro_trend_switch": true,
    "margin_mode": "isolated",
    "sl_trigger_type": "mark_price",
    "max_concurrent_positions": 4,
    "single_symbol_mutex": true
  },
  "signals": [
    {
      "symbol": "RIVERUSDT",
      "side": "long",
      "source": "VWAP_PULLBACK_LONG_L1",
      "pattern": "VWAP_PULLBACK",
      "score": 82,
      "current_price": 1.235,
      "entry_price": 1.212,
      "sl": 1.158,
      "sl_pct": 4.46,
      "tp1": 1.320,
      "tp2": 1.410,
      "rr_tp1": 2.0,
      "recommended_safe_leverage": 15,
      "margin_mode": "isolated",
      "is_ultra_thin": false,
      "exit_plan": "50% TP1 + 50% BE -> TP2",
      "tags": ["L1精选低多", "Alpha +6.2%", "现货 4.5M"]
    }
  ]
}
```

---

## 2. 给 Muse 的 V2.6 实盘硬风控指令（务必写进 Muse 系统规则）

1. **先跑满 7 天模拟对照再上真钱**：先对比本库 `/paper` 面板中 **V2.6 主仓（50%TP1+保本TP2 · 组合C）** 与 **+0.8R 提前保本对照** 一周真实行情表现，再决定 Muse 参数；实盘默认单笔硬损 `5U`（极薄盘 `2.5U`），仅高信念机会可适度提高到 `<= 10U`。
2. **强制逐仓（Isolated）+ 标记价格止损（Mark Price）+ 止损宽度 `>= 3.5%`**：严禁全仓、严禁用最新价止损、严禁把止损贴紧到 `< 3.5%` 送插针并放大手续费。
3. **V2.6 实证出场纪律**：触及 `TP1` 时平仓 **`50%`** 落袋，立即将剩余 `50%` 尾仓止损移至**无损保本位（含 0.12% 双边费）**博取 `TP2`；偏稳健风格可在浮盈达 **`+0.8R`** 时提前将止损移至无损保本位。
4. **杠杆安全边界**：直接读取信号里的 `recommended_safe_leverage`（自动封顶 `15x`，确保结构止损严格早于强平价触发）；严禁开启 `50x` 极限高倍，API Key **严禁开启提现权限**。
5. **单币互斥、并发上限与组合 C 宏观开关**：同一币种已有持仓或未成交限价单时严禁重复下单；总并发不超过 `4` 单（单向 `<= 3` 单），挂单 6 小时未成交自动撤单；BTC 日线破 MA20 主跌区禁开新多，主升区禁开新空，`btc.is_pumping == true` 禁开空，`btc.is_dumping == true` 禁开多，`v_rebound_brake == true` 禁开空。
