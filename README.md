# writer_ai_one — AI 小说写作智能体技能包

Hermes Agent 的 Writer 技能，提供完整的小说创作流水线：

- **引擎层** (memory.py) — 合同驱动写作、事件溯源、CQRS、RAG 向量检索
- **写前加载器** (prewrite.py) — 章纲+宪法+状态+上下文一站式加载
- **知识库** (references/) — 平台要求、读者心理学、题材公式、钩子技法、AI去味方法论
- **AI去味引擎** — 22特征质检 + 7模式诊断 + 6门禁修正

## 目录结构

```
SKILL.md          — 技能主文件（能力清单 + 写作流水线 + 协议）
memory.py         — 引擎层（SQLite 驱动，合同/事件/CQRS/RAG）
prewrite.py       — 写前上下文加载工具
references/       — 12份写作知识库
```

## 前置条件

- Hermes Agent（CLI AI Agent 框架）
- Python 3.11+
- SQLite3

## 使用

在 Hermes Agent 中加载 writer 技能后：

```
@writer 开新书 [题材]
@writer 写第X章 [梗概]
@writer 审查第X章
@writer 去味 第X章
```

或在终端直接操作：

```bash
python3 memory.py --project ~/writer-projects/书名 <命令>
python3 prewrite.py ~/writer-projects/书名 章号
```
