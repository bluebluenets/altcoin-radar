---
name: chart-visual-check
description: >-
  Use this skill whenever editing chart_gen.py or modifying PA/SMC/AB=CD
  plotting, annotations, fonts, or dual-panel K-line layouts. Generates real
  PNG output and visually inspects it before finishing.
---

# Chart Visual Regression Runbook

修改 `altcoin_radar/chart_gen.py` 后，禁止只看代码就宣称「画图正常」，必须完成视觉闭环验收：

## 步骤
1. 使用项目虚拟环境生成一张真实 K 线双拼图或 PA/SMC 画线图到临时路径（如 `altcoin_radar/test_chart_preview.png`，验收后删除，勿留脏文件）。
2. 调用 `read_file` 直接查看生成的 PNG 图片，逐项检查：
   - **字体与编码**：中文标题、图例、价格标签无方块乱码或截断。
   - **标注防重叠**：Entry / SL / TP1 / TP2 价位标签、MSS / OB 框、AB=CD 折线与预测箭头之间无严重遮挡。
   - **坐标轴与比例**：右侧价格轴范围合理，止损/止盈线均完整落在画布内，无被裁切。
   - **移动端可读性**：模拟手机小屏查看时，关键数字与红绿K线对比度清晰。
3. 若发现遮挡或裁切，先修复 `chart_gen.py` 再重新出图复检，直到视觉无明显瑕疵。
4. 删除临时预览 PNG，并运行 `altcoin_radar\.venv\Scripts\python.exe scripts\guard.py`。
