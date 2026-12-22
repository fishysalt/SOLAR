# SOLAR-MA arXiv Preprint Package

目标：这几天内把 **SOLAR-MA 自进化多智能体系统** 作为 arXiv 预印本投出（cs.MA 主分类，cs.AI/cs.LG 交叉分类待确认）。记忆系统 Spider Memory 暂不并入主文，后续单独成篇。

## 当前包含

- `main.tex`：arXiv 可用的 LaTeX 主稿（主文 + 附录 + Reproducibility 声明）
- `references.bib`：20 条相关文献（ReAct / Reflexion / Voyager / ADAS / MemGPT / GraphRAG / LoCoMo 等）
- `figures/architecture.png`：计划图主线架构图
- `figures/results_overview.png`：四臂主结果图
- `figures/rounds.png`：分轮次耗时/tokens 曲线
- `tables/overall.tex`、`paired.tex`、`category.tex`、`rounds.tex`：由 `build_assets.py` 从 `evolution_runs/pg_full_r3v4_final/results.json` 自动生成
- `build_assets.py`：一键重生成图表（改数据后运行 `python paper/build_assets.py`）

## 立即需要确认的信息（提交前）

1. **作者列表与英文署名**：当前仅写 `Mo Zhang`（张末），单位 `The Hong Kong University of Science and Technology (Guangzhou)`；是否需要加导师/合作者、英文名拼写（Mo Zhang / Zhang Mo）？
2. **arXiv 分类**：建议 primary `cs.MA`，cross-list `cs.AI`；是否需要加 `cs.LG` 或 `cs.RO`（具身方向）？
3. **Spider Memory 处理**：主文只作为支持组件提及，不报告其独立实验；是否同意？
4. **是否补跑最小消融实验**：当前主文是 Plan vs Legacy/React/Vanilla；如果加 w/o Engineer、w/o Experience、第二模型，会增强可信度，但需要额外 API 运行时间。arXiv 预印本可以先投当前版本并在文中如实说明限制。
5. **代码/数据链接**：arXiv 提交时是否附 GitHub 链接（`https://github.com/fishysalt` 或新建仓库）？

## 编译与提交

本地未检测到 `pdflatex`/`xelatex`，推荐：

- 把整个 `paper/` 目录上传到 Overleaf，Compiler 选 `pdfLaTeX`，编译 `main.tex`；
- 或安装 TeX Live / MiKTeX 后本地运行 `pdflatex main && bibtex main && pdflatex main && pdflatex main`；
- 检查 PDF 后，在 arXiv 选 `cs.MA`，上传 `main.tex`、`references.bib`、`figures/`、`tables/`（arXiv 支持多文件上传；也可以打包 zip）。

当前 LaTeX 依赖均为 TeX Live 标准包：`geometry`, `amsmath`, `amssymb`, `booktabs`, `graphicx`, `array`, `multirow`, `xcolor`, `hyperref`, `url`。

## 这几天的时间线

| 时间 | 任务 |
|---|---|
| Day 1（今天） | 确认作者/单位/分类；本地/Overleaf 编译出 PDF；检查图表和排版 |
| Day 2 | 补/核对 Related Work 引用；决定是否跑最小消融；补 code/data 链接 |
| Day 3 | 内部通读：claim-证据对应、数字核对、Limitations；生成最终 PDF |
| Day 4 | arXiv 提交（需确认是否需要 endorsement；通常 arXiv 工作日 14:00 ET 前提交，次工作日公告） |

## 注意事项

- 当前主文是 **预印本级别**：明确写出合成任务、单模型、未做完整组件消融、Conductor 级并行未在本次 benchmark 中覆盖、计划级崩溃恢复未完全实现、live code patch 禁用。
- 不要把“自进化”写成无边界自我修改；文中定义为“可验证工具增长 + 分支有界修复 + 经验复用”。
- 记忆系统作为组件，不要在摘要/贡献中夸大为已独立验证；Spider Memory 留到单独论文。
