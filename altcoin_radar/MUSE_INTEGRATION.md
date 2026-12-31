# Muse / 外部 Agent 接入说明（V2.6）

`altcoin_radar` 只负责产出信号，不含任何下单逻辑。如果你想让 Muse 或其他外部脚本消费这套信号，直接定时调 CLI 读 JSON 就行，信号和执行完全解耦。

## 1. 导出命令

每 5 分钟执行一次：

```bash
python main.py --export-json
```

命令会向 stdout 打印 JSON，同时写一份到 `latest_signals.json`。只输出通过 V2.6 筛选的空单（`RADAR_S_SHORT`）和过 L1 线的低多（`VWAP_PULLBACK_LONG_L1`，要求 `4H Alpha >= 4.0%`、`24h 现货 >= 2M USDT`、`RR >= 1.4`），不包含裸 PA/SMC 信号。

输出结构示例：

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
    "single_symbol_mutex": true,
    "major_signal_channel_configured": false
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

## 2. 建议写进外部执行器的风控规则

1. **先看模拟盘再上真钱**：先用 `/paper` 跑满一周，对比主仓（`50% TP1 + 保本博 TP2`）和 `+0.8R 提前保本` 的实测表现。实盘默认单笔硬损 `5U`（极薄盘 `2.5U`），高把握机会也别超过 `10U`。
2. **逐仓 + 标记价止损 + SL >= 3.5%**：不用全仓，不用最新价触发止损，也别把止损贴在 `< 3.5%` 送插针。
3. **出场方式**：到 `TP1` 先平 `50%`，剩下一半把止损推到无损保本位（含 `0.12%` 双边费）看 `TP2`；偏保守可以在浮盈 `+0.8R` 时先推保本。
4. **杠杆和权限**：按信号里的 `recommended_safe_leverage` 开仓（上限 `15x`，确保结构止损早于强平价），别上 `50x`；如果外部执行器用交易 API，严禁开提现权限。
5. **并发与顺势过滤**：单币有持仓或挂单时不重复开；总并发最多 `4` 单（单边不超过 `3` 单），挂单 6 小时未成交撤单。`btc.is_pumping == true` 或 `v_rebound_brake == true` 时不做空，`btc.is_dumping == true` 时不做多。
