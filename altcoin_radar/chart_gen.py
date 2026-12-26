"""
双拼 K 线图生成模块（1H 48根 + 90D 日线，V2.0）：
- 使用 Agg 无头后端，兼容 Windows 与 Linux VPS
- 图表内所有标签、标题、图例严格使用英文，杜绝 Linux 缺中文字体乱码
- 时间轴统一为北京时间（UTC+8）
- 直接在内存中生成 PNG bytes，供 Telegram sendPhoto 推送
"""

from __future__ import annotations

import io

from typing import Any

import matplotlib

matplotlib.use("Agg")

import matplotlib.gridspec as gridspec
import matplotlib.patches as mpatches
import matplotlib.pyplot as plt
import mplfinance as mpf

from strategy import CandidateSignal, format_price


def _build_chart_style():
    mc = mpf.make_marketcolors(
        up="#26a69a",
        down="#ef5350",
        edge="inherit",
        wick="inherit",
        volume={"up": "#26a69a88", "down": "#ef535088"},
    )
    return mpf.make_mpf_style(
        base_mpf_style="nightclouds",
        marketcolors=mc,
        facecolor="#131722",
        figcolor="#0e1117",
        gridcolor="#2a2e39",
        gridstyle="--",
        y_on_right=True,
        rc={
            "axes.labelcolor": "#d1d4dc",
            "xtick.color": "#9ca3af",
            "ytick.color": "#9ca3af",
            "axes.edgecolor": "#2a2e39",
            "font.size": 8.5,
        },
    )


def generate_dual_chart(signal: CandidateSignal) -> bytes:
    """生成 1H + 90D 双拼 K 线图并返回 PNG 字节流。"""
    df_1h_plot = signal.df_1h.tail(48).copy()
    df_1d_plot = signal.df_1d.tail(90).copy()
    dec = signal.price_decimals

    style = _build_chart_style()
    fig = plt.figure(figsize=(16, 7.6), dpi=150, facecolor="#0e1117")
    gs = gridspec.GridSpec(
        2,
        2,
        figure=fig,
        height_ratios=[3.2, 1.0],
        width_ratios=[1.05, 1.0],
        hspace=0.06,
        wspace=0.14,
        left=0.04,
        right=0.95,
        top=0.87,
        bottom=0.09,
    )

    ax_1h = fig.add_subplot(gs[0, 0])
    ax_1h_vol = fig.add_subplot(gs[1, 0], sharex=ax_1h)
    ax_1d = fig.add_subplot(gs[0, 1])
    ax_1d_vol = fig.add_subplot(gs[1, 1], sharex=ax_1d)

    # ==================== 左图：最近 48 根 1H K 线 ====================
    addplots_1h = [
        mpf.make_addplot(df_1h_plot["MA5"], ax=ax_1h, color="#f59e0b", width=1.0),
        mpf.make_addplot(df_1h_plot["MA10"], ax=ax_1h, color="#3b82f6", width=1.1),
        mpf.make_addplot(df_1h_plot["MA20"], ax=ax_1h, color="#a855f7", width=1.1),
        mpf.make_addplot(
            df_1h_plot["VWAP15"], ax=ax_1h, color="#06b6d4", width=1.2, linestyle="--"
        ),
    ]

    mpf.plot(
        df_1h_plot[["Open", "High", "Low", "Close", "Volume"]],
        type="candle",
        ax=ax_1h,
        volume=ax_1h_vol,
        addplot=addplots_1h,
        style=style,
        datetime_format="%m-%d %H:%M",
        xrotation=20,
        show_nontrading=False,
    )

    x_left = 0.01
    if signal.has_valid_entry:
        ax_1h.axhspan(
            signal.entry_low,
            signal.entry_high,
            color="#3b82f6",
            alpha=0.14,
            zorder=0,
        )
        ax_1h.axhline(
            signal.entry_low, color="#3b82f6", linestyle="--", linewidth=1.0, alpha=0.9
        )
        ax_1h.axhline(
            signal.entry_high, color="#3b82f6", linestyle="--", linewidth=1.0, alpha=0.9
        )
        ax_1h.axhline(
            signal.sl, color="#ef4444", linestyle="--", linewidth=1.2, alpha=0.95
        )
        ax_1h.axhline(
            signal.tp1, color="#22c55e", linestyle="--", linewidth=1.2, alpha=0.95
        )
        ax_1h.axhline(
            signal.tp2, color="#16a34a", linestyle=":", linewidth=1.0, alpha=0.85
        )

        ax_1h.text(
            x_left,
            signal.sl,
            f" Mark SL {format_price(signal.sl, dec)} (+{signal.sl_pct:.1f}%)",
            transform=ax_1h.get_yaxis_transform(),
            color="#fca5a5",
            fontsize=8,
            va="bottom",
            ha="left",
            bbox=dict(facecolor="#7f1d1d", alpha=0.75, edgecolor="none", pad=1.5),
        )
        ax_1h.text(
            x_left,
            signal.entry_mid,
            f" Entry 50/50 {format_price(signal.entry_low, dec)}~{format_price(signal.entry_high, dec)}",
            transform=ax_1h.get_yaxis_transform(),
            color="#bfdbfe",
            fontsize=8,
            va="center",
            ha="left",
            bbox=dict(facecolor="#1e3a8a", alpha=0.75, edgecolor="none", pad=1.5),
        )
        tp1_rr_str = f"1:{signal.rr_tp1:.2f} / 1:{signal.rr_tp2:.2f}" if signal.rr_tp1 > 0 else "Low RR"
        ax_1h.text(
            x_left,
            signal.tp1,
            f" TP1 {format_price(signal.tp1, dec)} ({tp1_rr_str})",
            transform=ax_1h.get_yaxis_transform(),
            color="#bbf7d0",
            fontsize=8,
            va="top",
            ha="left",
            bbox=dict(facecolor="#14532d", alpha=0.75, edgecolor="none", pad=1.5),
        )

        y_min_1h = min(float(df_1h_plot["Low"].min()), signal.tp2, signal.tp1, signal.entry_low)
        y_max_1h = max(float(df_1h_plot["High"].max()), signal.sl, signal.entry_high)
    else:
        ax_1h.axhline(
            signal.wait_vwap_price, color="#f59e0b", linestyle="--", linewidth=1.2, alpha=0.95
        )
        ax_1h.axhline(
            signal.tp1, color="#22c55e", linestyle=":", linewidth=1.0, alpha=0.85
        )
        ax_1h.text(
            x_left,
            signal.wait_vwap_price,
            f" Wait Break 1H VWAP {format_price(signal.wait_vwap_price, dec)}",
            transform=ax_1h.get_yaxis_transform(),
            color="#fde68a",
            fontsize=8,
            va="bottom",
            ha="left",
            bbox=dict(facecolor="#78350f", alpha=0.8, edgecolor="none", pad=1.5),
        )
        y_min_1h = min(float(df_1h_plot["Low"].min()), signal.tp1, signal.wait_vwap_price)
        y_max_1h = float(df_1h_plot["High"].max())

    y_pad_1h = (y_max_1h - y_min_1h) * 0.08 if y_max_1h > y_min_1h else y_max_1h * 0.02
    ax_1h.set_ylim(y_min_1h - y_pad_1h, y_max_1h + y_pad_1h)

    ax_1h.set_title(
        f"{signal.symbol} - 1H (Last {len(df_1h_plot)} Bars, UTC+8) | MA5/10/20 & VWAP15",
        color="#e5e7eb",
        fontsize=10.5,
        fontweight="bold",
        pad=8,
    )
    ax_1h_vol.set_ylabel("Vol", color="#9ca3af", fontsize=8)
    plt.setp(ax_1h.get_xticklabels(), visible=False)

    legend_handles = [
        plt.Line2D([0], [0], color="#f59e0b", lw=1.2, label="MA5"),
        plt.Line2D([0], [0], color="#3b82f6", lw=1.2, label="MA10"),
        plt.Line2D([0], [0], color="#a855f7", lw=1.2, label="MA20"),
        plt.Line2D([0], [0], color="#06b6d4", lw=1.2, ls="--", label="VWAP15"),
    ]
    ax_1h.legend(
        handles=legend_handles,
        loc="upper right",
        fontsize=7.5,
        frameon=True,
        facecolor="#131722",
        edgecolor="#2a2e39",
        labelcolor="#d1d4dc",
        ncol=4,
    )

    # ==================== 右图：最近 90 根 1D K 线 ====================
    mpf.plot(
        df_1d_plot[["Open", "High", "Low", "Close", "Volume"]],
        type="candle",
        ax=ax_1d,
        volume=ax_1d_vol,
        style=style,
        datetime_format="%Y-%m-%d",
        xrotation=20,
        show_nontrading=False,
    )

    ax_1d.axhline(
        signal.high_90d, color="#f59e0b", linestyle="--", linewidth=1.2, alpha=0.95
    )
    ax_1d.axhline(
        signal.price, color="#38bdf8", linestyle=":", linewidth=1.2, alpha=0.95
    )

    ax_1d.text(
        0.01,
        signal.high_90d,
        f" 90D High {format_price(signal.high_90d, dec)}",
        transform=ax_1d.get_yaxis_transform(),
        color="#fde68a",
        fontsize=8,
        va="bottom",
        ha="left",
        bbox=dict(facecolor="#78350f", alpha=0.75, edgecolor="none", pad=1.5),
    )
    ax_1d.text(
        0.01,
        signal.price,
        f" Current {format_price(signal.price, dec)}",
        transform=ax_1d.get_yaxis_transform(),
        color="#bae6fd",
        fontsize=8,
        va="top",
        ha="left",
        bbox=dict(facecolor="#0c4a6e", alpha=0.75, edgecolor="none", pad=1.5),
    )

    y_min_1d = float(df_1d_plot["Low"].min())
    y_max_1d = max(float(df_1d_plot["High"].max()), signal.high_90d)
    y_pad_1d = (y_max_1d - y_min_1d) * 0.08 if y_max_1d > y_min_1d else y_max_1d * 0.02
    ax_1d.set_ylim(y_min_1d - y_pad_1d, y_max_1d + y_pad_1d)

    ax_1d.set_title(
        f"{signal.symbol} - 1D (Last {len(df_1d_plot)} Days, UTC+8) | 90D Structure",
        color="#e5e7eb",
        fontsize=10.5,
        fontweight="bold",
        pad=8,
    )
    ax_1d_vol.set_ylabel("Vol", color="#9ca3af", fontsize=8)
    plt.setp(ax_1d.get_xticklabels(), visible=False)

    # 顶部总标题（全英文，展示 V2.0 分数与期现状态）
    tier = signal.score_result.tier
    score = signal.score_result.total_score
    mode_tag = f"[{signal.setup_mode} {score}pt] "
    spot_short = signal.spot_divergence.status
    fig.suptitle(
        f"{mode_tag}{signal.symbol} | Price {format_price(signal.price, dec)} "
        f"| 24h {signal.change_24h_pct:+.2f}% | DD {signal.drawdown_pct:.1f}% "
        f"| Funding {signal.funding_rate_pct:+.4f}% | Spot:{spot_short} | {signal.scan_time_bj}",
        color="#f9fafb",
        fontsize=11.0,
        fontweight="bold",
        y=0.96,
    )

    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=150, facecolor=fig.get_facecolor())
    plt.close(fig)
    buf.seek(0)
    return buf.read()


def generate_pa_smc_chart(setup: Any) -> bytes:
    """
    V2.5.2 自动画线 PA / SMC / AB=CD 双拼 K 线图（1H 自动画线结构 + 4H 大周期趋势）：
    - 自动绘制：上升趋势线、三角形水平颈线、SMC MSS 突破线、OB 需求/供给半透明矩形框、AB=CD 折线与预测目标箭头！
    - 全英文图表标注，防止跨平台中文字体乱码，时间轴为 UTC+8。
    """
    df_1h = setup.df_1h.copy()
    df_4h = setup.df_4h.copy()
    dec = int(setup.price_decimals)
    n1 = len(df_1h)

    style = _build_chart_style()
    fig = plt.figure(figsize=(16.5, 7.8), dpi=150, facecolor="#0e1117")
    gs = gridspec.GridSpec(
        2,
        2,
        figure=fig,
        height_ratios=[3.3, 1.0],
        width_ratios=[1.15, 0.95],
        hspace=0.06,
        wspace=0.14,
        left=0.04,
        right=0.95,
        top=0.87,
        bottom=0.09,
    )

    ax_1h = fig.add_subplot(gs[0, 0])
    ax_1h_vol = fig.add_subplot(gs[1, 0], sharex=ax_1h)
    ax_4h = fig.add_subplot(gs[0, 1])
    ax_4h_vol = fig.add_subplot(gs[1, 1], sharex=ax_4h)

    # ==================== 左图：1H 自动画线结构（趋势线 + SMC + AB=CD） ====================
    add_1h = [
        mpf.make_addplot(df_1h["EMA20"], ax=ax_1h, color="#3b82f6", width=1.1),
        mpf.make_addplot(df_1h["EMA50"], ax=ax_1h, color="#f59e0b", width=1.1),
        mpf.make_addplot(df_1h["VWAP15"], ax=ax_1h, color="#06b6d4", width=1.0, linestyle="--"),
    ]
    mpf.plot(
        df_1h[["Open", "High", "Low", "Close", "Volume"]],
        type="candle",
        ax=ax_1h,
        volume=ax_1h_vol,
        addplot=add_1h,
        style=style,
        datetime_format="%m-%d %H:%M",
        xrotation=20,
        show_nontrading=False,
    )

    y_lows = [float(df_1h["Low"].min())]
    y_highs = [float(df_1h["High"].max())]
    x_max_proj = n1 + 6

    # 1) 绘制拐点骨架微标（Swing H / L）
    for pv in getattr(setup, "pivots_1h", [])[-8:]:
        if 0 <= pv.idx < n1:
            ax_1h.scatter(
                pv.idx,
                pv.price,
                color="#fbbf24" if pv.kind == "H" else "#38bdf8",
                s=18,
                zorder=5,
                alpha=0.85,
            )

    # 2) 自动绘制上升趋势线（向右延伸 5 根预判支撑）
    if setup.trendline_1h is not None:
        x1, y1, x2, y2, tl_lbl = setup.trendline_1h
        slope = (y2 - y1) / max(1, (x2 - x1))
        x_ext = min(n1 + 5, x2 + 6)
        y_ext = y1 + slope * (x_ext - x1)
        ax_1h.plot([x1, x_ext], [y1, y_ext], color="#38bdf8", linewidth=2.0, linestyle="-", zorder=6)
        ax_1h.text(
            x_ext,
            y_ext,
            f" {tl_lbl}",
            color="#7dd3fc",
            fontsize=8,
            va="top",
            ha="left",
            bbox=dict(facecolor="#0c4a6e", alpha=0.8, edgecolor="none", pad=1.5),
        )
        y_lows.append(min(y1, y_ext))
        y_highs.append(max(y1, y_ext))

    # 3) 自动绘制三角形水平颈线
    if setup.neckline_1h is not None:
        nx, ny, n_lbl = setup.neckline_1h
        ax_1h.plot([nx, n1 + 4], [ny, ny], color="#facc15", linewidth=1.6, linestyle="-.", zorder=6)
        ax_1h.text(
            nx,
            ny,
            f" {n_lbl} {format_price(ny, dec)}",
            color="#fef08a",
            fontsize=8,
            va="bottom",
            ha="left",
            bbox=dict(facecolor="#713f12", alpha=0.8, edgecolor="none", pad=1.5),
        )
        y_highs.append(ny)

    # 4) 自动绘制 SMC MSS 突破线 & OB 需求/供给半透明框
    if setup.mss_line_1h is not None:
        mx, my, m_lbl = setup.mss_line_1h
        ax_1h.plot([mx, n1 + 2], [my, my], color="#c084fc", linewidth=1.6, linestyle="--", zorder=6)
        ax_1h.text(
            mx,
            my,
            f" {m_lbl} {format_price(my, dec)}",
            color="#e9d5ff",
            fontsize=8,
            va="bottom",
            ha="left",
            bbox=dict(facecolor="#581c87", alpha=0.85, edgecolor="none", pad=1.5),
        )
        y_highs.append(my)
        y_lows.append(my)

    if setup.ob_box_1h is not None:
        ox, o_lo, o_hi, o_lbl = setup.ob_box_1h
        rect = mpatches.Rectangle(
            (ox, o_lo),
            width=(n1 + 3 - ox),
            height=max(o_hi - o_lo, o_lo * 0.002),
            facecolor="#22c55e" if setup.direction == "long" else "#ef4444",
            edgecolor="#4ade80" if setup.direction == "long" else "#f87171",
            alpha=0.18,
            linewidth=1.0,
            zorder=2,
        )
        ax_1h.add_patch(rect)
        ax_1h.text(
            ox + 0.5,
            (o_lo + o_hi) / 2.0,
            f"{o_lbl} {format_price(o_lo, dec)}~{format_price(o_hi, dec)}",
            color="#bbf7d0" if setup.direction == "long" else "#fecaca",
            fontsize=7.8,
            va="center",
            ha="left",
        )
        y_lows.append(o_lo)
        y_highs.append(o_hi)

    # 5) 自动绘制 AB=CD 折线（A->B->C 实线 + C->D 虚线箭头与 D 点目标）
    if setup.abcd_1h is not None:
        ab = setup.abcd_1h
        ax_pt, ay_pt = ab["A"]
        bx_pt, by_pt = ab["B"]
        cx_pt, cy_pt = ab["C"]
        dx_pt = min(n1 + 10, int(ab["D_idx"]))
        dy_pt = float(ab["D_100"])
        x_max_proj = max(x_max_proj, dx_pt + 2)
        col_ab = "#f472b6"
        ax_1h.plot([ax_pt, bx_pt, cx_pt], [ay_pt, by_pt, cy_pt], color=col_ab, linewidth=2.0, zorder=7)
        ax_1h.annotate(
            "",
            xy=(dx_pt, dy_pt),
            xytext=(cx_pt, cy_pt),
            arrowprops=dict(arrowstyle="->", color=col_ab, lw=1.8, ls="--"),
            zorder=7,
        )
        for lbl, px, py in (("A", ax_pt, ay_pt), ("B", bx_pt, by_pt), ("C", cx_pt, cy_pt)):
            ax_1h.text(px, py, f" {lbl}", color="#fbcfe8", fontsize=8.5, fontweight="bold", zorder=8)
        ax_1h.text(
            dx_pt,
            dy_pt,
            f" D(AB=CD) {format_price(dy_pt, dec)}",
            color="#fbcfe8",
            fontsize=8,
            fontweight="bold",
            va="bottom" if ab["direction"] == "long" else "top",
            ha="left",
            bbox=dict(facecolor="#831843", alpha=0.85, edgecolor="none", pad=1.5),
            zorder=8,
        )
        y_lows.extend([ay_pt, by_pt, cy_pt, dy_pt])
        y_highs.extend([ay_pt, by_pt, cy_pt, dy_pt])

    # 6) 绘制 Entry / SL / TP1 交易水平线
    if setup.has_plan:
        x_left = 0.01
        ax_1h.axhline(setup.entry_price, color="#3b82f6", linestyle="--", linewidth=1.1, alpha=0.9)
        ax_1h.axhline(setup.sl, color="#ef4444", linestyle="--", linewidth=1.2, alpha=0.95)
        ax_1h.axhline(setup.tp1, color="#22c55e", linestyle="--", linewidth=1.2, alpha=0.95)
        ax_1h.text(
            x_left,
            setup.entry_price,
            f" Entry {format_price(setup.entry_price, dec)}",
            transform=ax_1h.get_yaxis_transform(),
            color="#bfdbfe",
            fontsize=8,
            va="center",
            ha="left",
            bbox=dict(facecolor="#1e3a8a", alpha=0.8, edgecolor="none", pad=1.5),
        )
        ax_1h.text(
            x_left,
            setup.sl,
            f" SL {format_price(setup.sl, dec)} (-{setup.sl_pct:.1f}%)",
            transform=ax_1h.get_yaxis_transform(),
            color="#fca5a5",
            fontsize=8,
            va="top" if setup.direction == "long" else "bottom",
            ha="left",
            bbox=dict(facecolor="#7f1d1d", alpha=0.8, edgecolor="none", pad=1.5),
        )
        ax_1h.text(
            x_left,
            setup.tp1,
            f" TP1 {format_price(setup.tp1, dec)} (1:{setup.rr_tp1:.2f})",
            transform=ax_1h.get_yaxis_transform(),
            color="#bbf7d0",
            fontsize=8,
            va="bottom" if setup.direction == "long" else "top",
            ha="left",
            bbox=dict(facecolor="#14532d", alpha=0.8, edgecolor="none", pad=1.5),
        )
        y_lows.extend([setup.sl, setup.entry_price, setup.tp1])
        y_highs.extend([setup.sl, setup.entry_price, setup.tp1])

    ax_1h.set_xlim(-1, x_max_proj)
    y_min_1 = min(y_lows)
    y_max_1 = max(y_highs)
    pad_1 = (y_max_1 - y_min_1) * 0.08 if y_max_1 > y_min_1 else y_max_1 * 0.02
    ax_1h.set_ylim(y_min_1 - pad_1, y_max_1 + pad_1)
    ax_1h.set_title(
        f"{setup.symbol} - 1H Auto-Drawn PA / SMC / AB=CD (UTC+8)",
        color="#e5e7eb",
        fontsize=10.5,
        fontweight="bold",
        pad=8,
    )
    ax_1h_vol.set_ylabel("Vol", color="#9ca3af", fontsize=8)
    plt.setp(ax_1h.get_xticklabels(), visible=False)

    # ==================== 右图：4H 趋势与 EMA20/50/200 ====================
    add_4h = [
        mpf.make_addplot(df_4h["EMA20"], ax=ax_4h, color="#3b82f6", width=1.1),
        mpf.make_addplot(df_4h["EMA50"], ax=ax_4h, color="#f59e0b", width=1.1),
        mpf.make_addplot(df_4h["EMA200"], ax=ax_4h, color="#a855f7", width=1.2),
    ]
    mpf.plot(
        df_4h[["Open", "High", "Low", "Close", "Volume"]],
        type="candle",
        ax=ax_4h,
        volume=ax_4h_vol,
        addplot=add_4h,
        style=style,
        datetime_format="%m-%d",
        xrotation=20,
        show_nontrading=False,
    )
    ax_4h.axhline(setup.price, color="#38bdf8", linestyle=":", linewidth=1.1, alpha=0.9)
    ax_4h.set_title(
        f"{setup.symbol} - 4H Macro Trend (EMA20/50/200, UTC+8)",
        color="#e5e7eb",
        fontsize=10.5,
        fontweight="bold",
        pad=8,
    )
    ax_4h_vol.set_ylabel("Vol", color="#9ca3af", fontsize=8)
    plt.setp(ax_4h.get_xticklabels(), visible=False)

    dir_en = "LONG" if setup.direction == "long" else "SHORT"
    fig.suptitle(
        f"[{setup.pattern_label_en} | {dir_en} | {setup.score}pt] {setup.symbol} "
        f"| Price {format_price(setup.price, dec)} | 24h {setup.change_24h_pct:+.1f}% "
        f"| SafeLev {setup.safe_leverage}x | {setup.scan_time_bj}",
        color="#f9fafb",
        fontsize=11.0,
        fontweight="bold",
        y=0.96,
    )

    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=150, facecolor=fig.get_facecolor())
    plt.close(fig)
    buf.seek(0)
    return buf.read()
