# arXiv Submission Checklist

- [ ] 确认作者顺序、英文署名、单位、通讯邮箱（当前占位：Mo Zhang, HKUST(GZ), mzhang574@connect.hkust-gz.edu.cn）
- [ ] 确认是否需要加导师/合作者，并检查致谢
- [ ] 确认 arXiv 主分类 `cs.MA` 与交叉分类（`cs.AI` / `cs.LG` / `cs.RO`）
- [ ] 确认 arXiv 账号是否需要 endorsement
- [ ] `python paper/build_assets.py` 重新生成 figures/tables 并检查数字
- [ ] Overleaf/本地编译 `main.tex` 无错误、无 overfull 严重警告
- [ ] 逐项核对主文数字与 `evolution_runs/pg_full_r3v4_final/results.json`
- [ ] 检查 Related Work 引用（尤其 2024–2026 新工作是否需要补充）
- [ ] 决定是否补最小消融实验；若不补，确认 Limitations 已写清
- [ ] 确认代码/数据放出方式（匿名仓库 / GitHub / 仅论文附注）
- [ ] 检查作者信息、邮箱、funding、license
- [ ] 生成最终 PDF，记录 arXiv 提交号/时间

## 建议标题

SOLAR-MA: A Plan-Centric Self-Evolving Multi-Agent System with Bounded Repair and Tool Growth

## 备选标题

- SOLAR-MA: Deterministic Plan Graphs for Self-Evolving Multi-Agent Systems
- Plan-Centric Self-Evolution in Multi-Agent LLM Systems: Bounded Repair, Tool Growth, and an Empirical Study
