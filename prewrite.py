#!/usr/bin/env python3
"""prewrite — 写前上下文加载器
用法: python3 prewrite.py <项目目录> <章号>
输出：章纲 + 前文摘要 + 设定 + 角色 + 伏笔 + 知识库 + 反模板自查
"""
import sys, os, sqlite3, time, json

def load_outline(outline_path, ch_num):
    label = f"第{ch_num}章"
    if not os.path.exists(outline_path):
        return "  (章纲文件未找到)"
    with open(outline_path) as f:
        text = f.read()
    capture = False
    result = []
    for line in text.split("\n"):
        s = line.strip()
        if not s.startswith("### "):
            if capture:
                result.append(line)
            continue
        parts = s.split(" ")
        if len(parts) < 2:
            if capture:
                result.append(line)
            continue
        second = parts[1]
        if label in second:
            capture = True
            result.append(line)
        elif capture:
            break
    return "\n".join(result) if result else f"  (未找到第{ch_num}章程纲)"

def load_prev_summary(db_path, ch_num):
    if ch_num <= 1:
        return "  (第1章，无前文)"
    prev = f"第{ch_num-1}章"
    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        cur = conn.execute("SELECT content FROM memories WHERE type='summary' AND key=? ORDER BY ROWID DESC LIMIT 1", (prev,))
        row = cur.fetchone()
        conn.close()
        return row[0] if row else f"  (第{ch_num-1}章摘要未找到)"
    except Exception as e:
        return f"  (读取失败: {e})"

def load_rules(rules_path):
    if not os.path.exists(rules_path):
        return "  (写作规则文件未找到)"
    with open(rules_path) as f:
        text = f.read()
    kw = ["禁止","禁用","上限","必须","人称","视角","时态","段落","对话","情绪","结尾","字数","比喻","副词","第1~5"]
    result = []
    for line in text.split("\n"):
        s = line.strip()
        if s and any(k in s for k in kw):
            result.append(f"  {s}")
    return "\n".join(result[:15])

def load_chars(settings_dir):
    if not os.path.exists(settings_dir):
        return "  (settings/目录未找到)"
    result = []
    for fname in sorted(os.listdir(settings_dir)):
        if fname.startswith("角色_") and fname.endswith(".md"):
            with open(os.path.join(settings_dir, fname)) as f:
                text = f.read()
            name = fname.replace("角色_", "").replace(".md", "")
            preview = ""
            capture = False
            for line in text.split("\n"):
                s = line.strip()
                if "基础信息" in s or "性格" in s:
                    capture = True
                elif s.startswith("## ") and "基础" not in s and "性格" not in s:
                    capture = False
                if capture and s:
                    preview += s + " | "
            result.append(f"  [{name}] {preview[:200]}...")
    return "\n".join(result) if result else "  (无角色文件)"

def load_commits(db_path, ch_num):
    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        cur = conn.execute("SELECT chapter_id, word_count, summary FROM commits WHERE chapter_id=? ORDER BY commit_time DESC LIMIT 1", (ch_num-1,))
        row = cur.fetchone()
        conn.close()
        if row:
            return f"  第{row['chapter_id']}章: {row['word_count']}字 — {row['summary'][:80]}"
        return "  (无前章提交记录)"
    except Exception as e:
        return f"  (读取失败: {e})"

def load_constitution(constitution_path):
    if not os.path.exists(constitution_path):
        return ""
    kw = ["视角","人称","时态","字数","禁止","禁用","第1~5"]
    result = []
    with open(constitution_path) as f:
        for line in f:
            s = line.strip()
            if s and any(k in s for k in kw):
                result.append(f"  {s}")
    return "\n".join(result[:10])

def load_events(db_path, ch_num):
    """加载events表中与当前章相关的未闭合事件和伏笔"""
    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        # 取前5章的所有事件
        start = max(1, ch_num - 5)
        cur = conn.execute(
            "SELECT event_id, chapter, event_type, subject FROM events WHERE chapter >= ? AND chapter < ? ORDER BY chapter",
            (start, ch_num)
        )
        rows = cur.fetchall()
        conn.close()
        result = []
        for r in rows:
            result.append(f"  [{r['event_id'][:8]}] ch{r['chapter']} {r['event_type']}: {r['subject']}")
        return "\n".join(result) if result else "  (无前置事件记录)"
    except Exception as e:
        return f"  (无events表或读取失败: {e})"

def load_knowledge_ref(ref_dir, ch_num):
    """根据章节所在卷返回对应的知识库引用"""
    if not os.path.exists(ref_dir):
        return ""
    # 确定当前卷
    if ch_num <= 5:
        refs = ["JIAOYIN_REFERENCE.md — 开篇技法（离开日切入/物件锚定/悬念设置）"]
    elif ch_num <= 45:
        refs = [
            "GENRE_FORMULAS.md — 女频追妻火葬场公式",
            "HOOK_TECHNIQUES.md — 章尾钩子13式/章首钩子7式",
            "JIAOYIN_REFERENCE.md — 初遇期拉扯手法参考",
            "STORY_THEORY.md — 情绪曲线/甜虐交替节奏",
        ]
    elif ch_num <= 80:
        refs = [
            "GENRE_FORMULAS.md — 女频追妻火葬场公式（裂缝阶段）",
            "READER_PSYCHOLOGY.md — 读者期待管理/虐点分布",
        ]
    elif ch_num <= 135:
        refs = [
            "GENRE_FORMULAS.md — 女频追妻火葬场公式（火葬场阶段）",
            "HOOK_TECHNIQUES.md — 追妻期钩子设计",
            "STORY_THEORY.md — 高潮章节节奏模型",
        ]
    else:
        refs = ["STORY_THEORY.md — HE收尾情绪控制"]
    result = []
    for ref in refs:
        fname = ref.split(" — ")[0]
        fpath = os.path.join(ref_dir, fname)
        if os.path.exists(fpath):
            desc = ref.split(" — ", 1)[1] if " — " in ref else ref
            result.append(f"  references/{fname}  ← {desc}")
        else:
            result.append(f"  references/{fname}  (文件存在但描述待更新)")
    return "\n".join(result)

def write_commit_hook(project_dir, ch_num, summary_text):
    """写后钩子：写入events表（标记本节事件）"""
    db_path = os.path.join(os.path.expanduser(project_dir), "writer.db")
    try:
        conn = sqlite3.connect(db_path)
        event_id = f"ev_{ch_num:04d}_{int(time.time())}"
        conn.execute(
            "INSERT OR IGNORE INTO events (event_id, chapter, event_type, subject, payload, timestamp) VALUES (?, ?, ?, ?, ?, ?)",
            (event_id, ch_num, "章节事件", summary_text[:80], json.dumps({"source": "prewrite_hook"}), time.time())
        )
        conn.commit()
        conn.close()
        return True
    except:
        return False

def main():
    if len(sys.argv) < 3:
        print("用法: python3 prewrite.py <项目目录> <章号>")
        sys.exit(1)

    project_dir = os.path.expanduser(sys.argv[1])
    ch_num = int(sys.argv[2])
    db_path = os.path.join(project_dir, "writer.db")

    outline = load_outline(os.path.join(project_dir, "outline", "章纲.md"), ch_num)
    prev = load_prev_summary(db_path, ch_num)
    rules = load_rules(os.path.join(project_dir, "settings", "写作规则.md"))
    chars = load_chars(os.path.join(project_dir, "settings"))
    commits = load_commits(db_path, ch_num)
    constitution = load_constitution(os.path.join(project_dir, "novel_constitution.md"))
    events = load_events(db_path, ch_num)

    ref_dir = os.path.expanduser("~/.hermes/skills/writer/references")

    print("=" * 60)
    print(f"  写前上下文 — 第{ch_num}章")
    print("=" * 60)
    print(f"\n【章纲】\n{outline}")
    print(f"\n【上一章内容】\n{prev}")
    print(f"\n【上一章提交数据】\n{commits}")
    print(f"\n【相关事件/伏笔】\n{events}\n")
    if constitution:
        print(f"\n【宪法约束】\n{constitution}")
    print(f"\n【写作规则】\n{rules}")
    print(f"\n【角色状态】\n{chars}")

    print(f"\\n【推荐知识库（匹配当前卷）】")
    print(f"[以下信息自知识库提取，仅供辅助参考，请务必结合你的通用常识进行验证，如发现矛盾必须明确指出]")
    kb = load_knowledge_ref(ref_dir, ch_num)
    if kb:
        print(kb)
    else:
        print(f"  显式全部知识库列表：")
        if os.path.exists(ref_dir):
            for fn in sorted(os.listdir(ref_dir)):
                if fn.endswith(".md"):
                    print(f"  references/{fn}")

    print(f"\\n【写前提醒 — 逐条确认后再动笔】")
    print(f"  [√] §3.1 常识优先：设定/规则与常识矛盾时，以常识为准")
    print(f"  [√] §3.2 不知为不知：没有把握时不编造，说'知识库未找到直接答案'")
    print(f"  [√] §3.3 出处标注：每段事实性陈述末尾标注 [来源:知识库] 或 [来源:通用知识]")
    print(f"  [√] 节奏分配：这一章的核心冲突场景在哪？给它足够的篇幅展开")
    print(f"  [√] 女主的内心：她在想什么？为什么这么想？把想法写进叙述流里")
    print(f"  [√] 动机检查：每个角色的言行都有动机吗？对方的反应合理吗？")
    print(f"  [×] 禁用句式：深吸一口气、眼中闪过一丝、嘴角勾起一抹、仿佛、缓缓开口")
    print(f"  [×] 禁用解说：'她感到/她觉得/她意识到/他内心充满了' -> 写动作或叙述")
    print(f"  [×] 禁用因果词：'因为所以'\"然而\"'因此'\"于是\" -> 让句子自然衔接")
    print(f"  [×] 禁用过渡：'此时此刻'\"就在这时\"'与此同时' -> 空行切换")
    print(f"  [×] 禁用总结：段落末尾不做总结升华，用动作/对话收尾")
    print(f"  [×] 倒置写法：不要先写结果再解释原因——让读者自己看出来")
    print(f"  [×] 破碎短句：不要为了规避AI判定而刻意拆碎句子——连贯叙述优先")
    print(f"\\n【写后步骤】\\n  1. grep扫描AI句式\\n  2. 写入 chapters/chapter_NNN.txt\\n  3. memory.py save summary\\n  4. 写入commits表（字数+摘要）\\n  5. memory.py deai eval 确认≤2/7")
    print("=" * 60)

    # §4.3 日志记录 — 每次运行prewrite记录到日志
    log_dir = os.path.expanduser("~/.hermes/skills/writer/logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f"prewrite_{int(time.time())}.log")
    with open(log_path, "w") as log_f:
        log_f.write(f"time={time.time()}\\n")
        log_f.write(f"project={project_dir}\\n")
        log_f.write(f"chapter={ch_num}\\n")
        log_f.write(f"has_outline={'yes' if outline and '未找到' not in outline else 'no'}\\n")
        log_f.write(f"has_rules={'yes' if len(rules) > 20 else 'no'}\\n")
        log_f.write(f"has_chars={'yes' if len(chars) > 10 else 'no'}\\n")
        log_f.write(f"has_events={'yes' if len(events) > 20 else 'no'}\\n")
        log_f.write(f"has_constitution={'yes' if len(constitution) > 20 else 'no'}\\n")

    # 自动写入events表 — 标记本节
    write_commit_hook(project_dir, ch_num, outline.replace("\n", " ") if outline else f"第{ch_num}章")

if __name__ == "__main__":
    main()
