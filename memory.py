"""
Writer Memory — 小说知识库引擎（增强版）
融合 InkOS 真相文件 + webnovel-writer 合同系统/CQRS/事件溯源 设计精华

架构：
┌──────────────────────┐
│  memory.py            │  ← 统一入口
├──────────────────────┤
│  SQLite (真相源)      │  ← type+key 双索引持久化
├──────────────────────┤
│  合同系统              │  ← MasterSetting / VolumeBrief / ChapterBrief / ReviewContract
│  事件溯源              │  ← StoryEvent 链 + 事件投影
│  RAG 双索引            │  ← Vector (cosine) + BM25 混合检索
│  投影写入器            │  ← 从 commit 派生 read model
│  覆写账本              │  ← 审计追踪 + 修订提案
│  记忆三层              │  ← Working / Short-term / Long-term + 预算分配
└──────────────────────┘
"""
import sqlite3, json, os, time, hashlib, re, math, sys
from dataclasses import dataclass, field, asdict
from typing import Optional

DEFAULT_DB_PATH = os.path.expanduser("~/.hermes/skills/writer/writer.db")

__all__ = [
    "WriterMemory", "WriteWorkflow", "DeAIFy",
    "MasterSetting", "VolumeBrief", "ChapterBrief", "ReviewContract",
    "StoryEvent", "ChapterCommit", "DEFAULT_DB_PATH"
]


# ═══════════════════════════════════════════════
# 数据模型
# ═══════════════════════════════════════════════

@dataclass
class MasterSetting:
    """主设定书 — 全局不变的题材/调性/约束（InkOS: current_state.md）"""
    title: str = ""
    genre: str = "女频·都市"
    tone: str = "虐恋·爽文"
    pov: str = "女主主视角"
    tense: str = "过去式"
    constraints: list = field(default_factory=list)       # 必须遵循的规则
    forbidden: list = field(default_factory=list)          # 禁区
    core_premise: str = ""                                # 核心梗概
    override_policy: str = "strict"                       # strict / lenient / permissive


@dataclass
class VolumeBrief:
    """卷合同 — 每卷的目标、节奏、字数"""
    volume_id: int = 0
    title: str = ""
    goal_words: int = 100000
    pacing: str = "normal"         # fast / normal / slow
    selected_tropes: list = field(default_factory=list)
    focus: str = ""
    overrides: dict = field(default_factory=dict)


@dataclass
class ChapterBrief:
    """章合同 — 每章的具体约定（webnovel-writer: ChapterBrief schema）"""
    chapter_id: int = 0
    volume_id: int = 1
    title: str = ""
    goal_words_min: int = 2000
    goal_words_max: int = 3500
    summary: str = ""              # 本章梗概
    must_have: list = field(default_factory=list)        # 必须包含的元素
    must_avoid: list = field(default_factory=list)       # 必须避免的元素
    hooks: list = field(default_factory=list)            # 悬念/钩子
    reasoning: str = ""            # 写前推理 — 为什么要这么写


@dataclass
class ReviewContract:
    """审查合同 — 写后质量门控（InkOS 33维审计的轻量版）"""
    must_check: list = field(default_factory=lambda: [
        "角色一致性", "设定一致性", "伏笔回收", "字数合规", "叙事节奏"
    ])
    blocking_rules: list = field(default_factory=list)   # 一票否决项
    thresholds: dict = field(default_factory=lambda: {
        "min_words_ratio": 0.8,
        "max_words_ratio": 1.3,
        "consistency_score": 0.6
    })


@dataclass
class StoryEvent:
    """故事事件 — 事件溯源的核心单元（webnovel-writer: StoryEvent schema）"""
    event_id: str = ""
    chapter: int = 0
    event_type: str = ""   # character_state_changed / relationship_changed / world_rule_revealed / promise_created / promise_paid_off / open_loop_created / open_loop_closed
    subject: str = ""
    payload: dict = field(default_factory=dict)
    timestamp: float = 0.0


@dataclass
class ChapterCommit:
    """章节提交 — CQRS 写后真源"""
    chapter_id: int = 0
    status: str = "accepted"    # accepted / rejected / amended
    word_count: int = 0
    issues: list = field(default_factory=list)
    summary: str = ""
    commit_time: float = 0.0


# ═══════════════════════════════════════════════
# 核心引擎
# ═══════════════════════════════════════════════

def _sha256_id(*parts) -> str:
    """确定性 ID 生成 — 3 行代码实现幂等"""
    raw = "|".join(str(p) for p in parts)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _token_chunk(text: str, size: int = 500) -> list:
    """按 token 预算分块"""
    return [text[i:i+size] for i in range(0, len(text), size)]


class WriterMemory:
    """统一记忆引擎"""

    def __init__(self, db_path=None):
        self.db_path = db_path or DEFAULT_DB_PATH
        if not os.path.exists(os.path.dirname(self.db_path)):
            os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_db()

    def _init_db(self):
        """初始化所有表结构 — 兼容旧版 memories 表"""
        self.conn.executescript("""
            -- 1. 核心记忆表（兼容旧版）
            CREATE TABLE IF NOT EXISTS memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                type TEXT NOT NULL,
                key TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_memories_type ON memories(type);
            CREATE INDEX IF NOT EXISTS idx_memories_key ON memories(key);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_memories_type_key ON memories(type, key);

            -- 2. 合同表
            CREATE TABLE IF NOT EXISTS contracts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                contract_type TEXT NOT NULL,       -- master / volume / chapter / review
                ref_id TEXT NOT NULL,              -- volume_N / chapter_N / "global"
                content TEXT NOT NULL,
                version INTEGER DEFAULT 1,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                UNIQUE(contract_type, ref_id)
            );

            -- 3. 事件溯源表
            CREATE TABLE IF NOT EXISTS events (
                event_id TEXT PRIMARY KEY,
                chapter INTEGER NOT NULL,
                event_type TEXT NOT NULL,
                subject TEXT NOT NULL,
                payload TEXT NOT NULL DEFAULT '{}',
                timestamp REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_events_chapter ON events(chapter);
            CREATE INDEX IF NOT EXISTS idx_events_type ON events(event_type);

            -- 4. 章节提交表 (CQRS commit log)
            CREATE TABLE IF NOT EXISTS commits (
                chapter_id INTEGER PRIMARY KEY,
                status TEXT NOT NULL DEFAULT 'pending',
                word_count INTEGER DEFAULT 0,
                issues TEXT DEFAULT '[]',
                summary TEXT DEFAULT '',
                commit_time REAL NOT NULL
            );

            -- 5. 向量索引表 (RAG)
            CREATE TABLE IF NOT EXISTS vectors (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                doc_type TEXT NOT NULL,
                doc_key TEXT NOT NULL,
                chunk_index INTEGER NOT NULL,
                chunk_text TEXT NOT NULL,
                embedding BLOB,
                UNIQUE(doc_type, doc_key, chunk_index)
            );
            CREATE INDEX IF NOT EXISTS idx_vectors_type ON vectors(doc_type);

            -- 6. BM25 倒排索引表 (RAG)
            CREATE TABLE IF NOT EXISTS bm25_index (
                term TEXT NOT NULL,
                doc_id INTEGER NOT NULL,
                freq INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY(term, doc_id)
            );
            CREATE INDEX IF NOT EXISTS idx_bm25_term ON bm25_index(term);

            -- 7. 覆写账本 (Override Ledger)
            CREATE TABLE IF NOT EXISTS overrides (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                target_type TEXT NOT NULL,
                target_ref TEXT NOT NULL,
                field_name TEXT NOT NULL,
                old_value TEXT,
                new_value TEXT,
                reason TEXT DEFAULT '',
                timestamp REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_overrides_target ON overrides(target_type, target_ref);
        """)
        self.conn.commit()

    # ── 基础 CRUD（兼容旧版） ──

    def save(self, mtype, key, content):
        now = time.time()
        self.conn.execute("""
            INSERT INTO memories (type, key, content, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(type, key) DO UPDATE SET
                content = excluded.content,
                updated_at = excluded.updated_at
        """, (mtype, key, content, now, now))
        self.conn.commit()

    def get(self, mtype, key):
        cur = self.conn.execute(
            "SELECT content FROM memories WHERE type=? AND key=?",
            (mtype, key)
        )
        row = cur.fetchone()
        return row["content"] if row else None

    def delete(self, mtype, key):
        self.conn.execute("DELETE FROM memories WHERE type=? AND key=?", (mtype, key))
        self.conn.commit()

    def list_by_type(self, mtype, limit=100):
        cur = self.conn.execute(
            "SELECT key, content, created_at FROM memories WHERE type=? ORDER BY created_at LIMIT ?",
            (mtype, limit)
        )
        return [dict(row) for row in cur.fetchall()]

    def search(self, keyword, limit=20):
        """LIKE 全文搜索（兼容旧版）"""
        cur = self.conn.execute(
            "SELECT type, key, content FROM memories WHERE content LIKE ? LIMIT ?",
            (f"%{keyword}%", limit)
        )
        return [dict(row) for row in cur.fetchall()]

    def get_all(self, limit=200):
        cur = self.conn.execute(
            "SELECT type, key, substr(content,1,120) as preview, created_at FROM memories ORDER BY created_at DESC LIMIT ?",
            (limit,)
        )
        return [dict(row) for row in cur.fetchall()]

    # ── 合同系统 ──

    def save_contract(self, contract_type, ref_id, content_dict):
        """保存合同（自动版本递增）"""
        now = time.time()
        existing = self.conn.execute(
            "SELECT version FROM contracts WHERE contract_type=? AND ref_id=?",
            (contract_type, ref_id)
        ).fetchone()
        version = (existing["version"] + 1) if existing else 1
        self.conn.execute("""
            INSERT INTO contracts (contract_type, ref_id, content, version, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(contract_type, ref_id) DO UPDATE SET
                content=excluded.content, version=excluded.version, updated_at=excluded.updated_at
        """, (contract_type, ref_id, json.dumps(content_dict, ensure_ascii=False), version, now, now))
        self.conn.commit()
        return version

    def get_contract(self, contract_type, ref_id):
        cur = self.conn.execute(
            "SELECT content, version FROM contracts WHERE contract_type=? AND ref_id=?",
            (contract_type, ref_id)
        )
        row = cur.fetchone()
        if not row:
            return None
        return json.loads(row["content"])

    def list_contracts(self, contract_type=None):
        if contract_type:
            cur = self.conn.execute(
                "SELECT contract_type, ref_id, version, updated_at FROM contracts WHERE contract_type=? ORDER BY updated_at",
                (contract_type,)
            )
        else:
            cur = self.conn.execute(
                "SELECT contract_type, ref_id, version, updated_at FROM contracts ORDER BY contract_type, updated_at"
            )
        return [dict(row) for row in cur.fetchall()]

    # ── 事件溯源 ──

    def add_event(self, chapter, event_type, subject, payload=None):
        """添加一个故事事件"""
        event_id = _sha256_id(chapter, event_type, subject, time.time())
        now = time.time()
        self.conn.execute(
            "INSERT OR IGNORE INTO events (event_id, chapter, event_type, subject, payload, timestamp) VALUES (?, ?, ?, ?, ?, ?)",
            (event_id, chapter, event_type, subject, json.dumps(payload or {}, ensure_ascii=False), now)
        )
        self.conn.commit()
        return event_id

    def get_events(self, chapter=None, event_type=None, limit=100):
        sql = "SELECT * FROM events WHERE 1=1"
        params = []
        if chapter is not None:
            sql += " AND chapter=?"
            params.append(chapter)
        if event_type:
            sql += " AND event_type=?"
            params.append(event_type)
        sql += " ORDER BY timestamp LIMIT ?"
        params.append(limit)
        cur = self.conn.execute(sql, params)
        results = []
        for row in cur.fetchall():
            d = dict(row)
            d["payload"] = json.loads(d["payload"])
            results.append(d)
        return results

    def get_open_loops(self, limit=50):
        """获取所有未闭合的伏笔/环路"""
        cur = self.conn.execute(
            "SELECT * FROM events WHERE event_type IN ('promise_created','open_loop_created') AND event_id NOT IN "
            "(SELECT e2.event_id FROM events e2 WHERE e2.event_type IN ('promise_paid_off','open_loop_closed') AND e2.subject=events.subject)"
            " LIMIT ?", (limit,)
        )
        return [dict(row) for row in cur.fetchall()]

    def get_character_timeline(self, character_name, limit=50):
        """角色的完整事件时间线"""
        cur = self.conn.execute(
            "SELECT * FROM events WHERE subject=? ORDER BY chapter, timestamp LIMIT ?",
            (character_name, limit)
        )
        return [dict(row) for row in cur.fetchall()]

    # ── 章节提交 (CQRS commit) ──

    def commit_chapter(self, chapter_id, status="accepted", word_count=0, issues=None, summary=""):
        """提交章节 — CQRS 写后真源"""
        now = time.time()
        self.conn.execute("""
            INSERT INTO commits (chapter_id, status, word_count, issues, summary, commit_time)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(chapter_id) DO UPDATE SET
                status=excluded.status, word_count=excluded.word_count,
                issues=excluded.issues, summary=excluded.summary, commit_time=excluded.commit_time
        """, (chapter_id, status, word_count, json.dumps(issues or [], ensure_ascii=False), summary, now))
        self.conn.commit()

    def get_commit(self, chapter_id):
        cur = self.conn.execute("SELECT * FROM commits WHERE chapter_id=?", (chapter_id,))
        row = cur.fetchone()
        if not row:
            return None
        d = dict(row)
        d["issues"] = json.loads(d["issues"])
        return d

    def list_commits(self, limit=50):
        cur = self.conn.execute("SELECT * FROM commits ORDER BY chapter_id DESC LIMIT ?", (limit,))
        results = []
        for row in cur.fetchall():
            d = dict(row)
            d["issues"] = json.loads(d["issues"])
            results.append(d)
        return results

    # ── RAG 双索引（BM25 + 向量占位） ──

    def _tokenize(self, text):
        """简单中文分词（按字符 + 二元组）"""
        text = re.sub(r'[^\u4e00-\u9fff\w]', ' ', text)
        terms = []
        # 单字
        for ch in text:
            if '\u4e00' <= ch <= '\u9fff':
                terms.append(ch)
        # 二元组
        clean = re.sub(r'\s+', '', text)
        for i in range(len(clean) - 1):
            terms.append(clean[i:i+2])
        return terms

    def index_doc(self, doc_type, doc_key, content):
        """为文档建立 BM25 索引"""
        # 删除旧索引
        self.conn.execute("DELETE FROM vectors WHERE doc_type=? AND doc_key=?", (doc_type, doc_key))
        self.conn.execute("DELETE FROM bm25_index WHERE doc_id IN "
                          "(SELECT id FROM vectors WHERE doc_type=? AND doc_key=?)",
                          (doc_type, doc_key))

        chunks = _token_chunk(content, 500)
        for ci, chunk in enumerate(chunks):
            self.conn.execute(
                "INSERT OR IGNORE INTO vectors (doc_type, doc_key, chunk_index, chunk_text) VALUES (?, ?, ?, ?)",
                (doc_type, doc_key, ci, chunk)
            )
            doc_id = self.conn.execute(
                "SELECT id FROM vectors WHERE doc_type=? AND doc_key=? AND chunk_index=?",
                (doc_type, doc_key, ci)
            ).fetchone()["id"]

            terms = self._tokenize(chunk)
            term_freq = {}
            for t in terms:
                term_freq[t] = term_freq.get(t, 0) + 1
            for term, freq in term_freq.items():
                self.conn.execute(
                    "INSERT OR IGNORE INTO bm25_index (term, doc_id, freq) VALUES (?, ?, ?)",
                    (term, doc_id, freq)
                )
        self.conn.commit()

    def search_bm25(self, query, top_k=5):
        """BM25 关键词检索"""
        terms = self._tokenize(query)
        if not terms:
            return []

        # 统计文档数和文档频率
        total_docs = self.conn.execute("SELECT COUNT(*) as c FROM vectors").fetchone()["c"]
        if total_docs == 0:
            return []

        doc_scores = {}
        for term in set(terms):
            # 包含该 term 的文档数
            df = self.conn.execute(
                "SELECT COUNT(DISTINCT doc_id) as c FROM bm25_index WHERE term=?",
                (term,)
            ).fetchone()["c"]
            if df == 0:
                continue

            idf = math.log((total_docs - df + 0.5) / (df + 0.5) + 1.0)
            cur = self.conn.execute(
                "SELECT b.doc_id, b.freq, v.doc_type, v.doc_key, v.chunk_text "
                "FROM bm25_index b JOIN vectors v ON b.doc_id=v.id WHERE b.term=?",
                (term,)
            )
            for row in cur.fetchall():
                doc_id = row["doc_id"]
                freq = row["freq"]
                k1, b_param = 1.2, 0.75
                doc_len = self.conn.execute(
                    "SELECT LENGTH(chunk_text) as l FROM vectors WHERE id=?", (doc_id,)
                ).fetchone()["l"]
                avg_doc_len = self.conn.execute(
                    "SELECT AVG(LENGTH(chunk_text)) as avg FROM vectors"
                ).fetchone()["avg"] or 1
                tf = (freq * (k1 + 1)) / (freq + k1 * (1 - b_param + b_param * doc_len / avg_doc_len))
                score = tf * idf
                if doc_id not in doc_scores:
                    doc_scores[doc_id] = {"score": 0, "doc_type": row["doc_type"], "doc_key": row["doc_key"], "text": row["chunk_text"]}
                doc_scores[doc_id]["score"] += score

        results = sorted(doc_scores.values(), key=lambda x: x["score"], reverse=True)[:top_k]
        return results

    # ── 覆写账本 ──

    def log_override(self, target_type, target_ref, field_name, old_value, new_value, reason=""):
        """记录一次覆写操作"""
        now = time.time()
        self.conn.execute(
            "INSERT INTO overrides (target_type, target_ref, field_name, old_value, new_value, reason, timestamp) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (target_type, target_ref, field_name, str(old_value), str(new_value), reason, now)
        )
        self.conn.commit()

    def get_override_history(self, target_type=None, target_ref=None, limit=50):
        sql = "SELECT * FROM overrides WHERE 1=1"
        params = []
        if target_type:
            sql += " AND target_type=?"
            params.append(target_type)
        if target_ref:
            sql += " AND target_ref=?"
            params.append(target_ref)
        sql += " ORDER BY timestamp DESC LIMIT ?"
        params.append(limit)
        cur = self.conn.execute(sql, params)
        return [dict(row) for row in cur.fetchall()]

    # ── 记忆三层（Working / Short-term / Long-term）──

    def save_working_memory(self, key, content, ttl=3600):
        """工作记忆 — 带 TTL 的临时记忆（默认1小时）"""
        data = {"content": content, "ttl": ttl, "created": time.time()}
        self.save("_working", key, json.dumps(data, ensure_ascii=False))

    def get_working_memory(self, key):
        data = self.get("_working", key)
        if not data:
            return None
        data = json.loads(data)
        if time.time() - data["created"] > data["ttl"]:
            self.delete("_working", key)
            return None
        return data["content"]

    # ── 知识库归纳 ──

    def get_story_state_summary(self):
        """获取故事全局状态摘要 — 用于写前 context assembly"""
        parts = []
        # 已写章节数
        ch_count = self.conn.execute(
            "SELECT COUNT(*) as c FROM memories WHERE type='正文'"
        ).fetchone()["c"]
        parts.append(f"已写章节: {ch_count}")

        # 活跃角色
        char_count = self.conn.execute(
            "SELECT COUNT(*) as c FROM memories WHERE type='角色'"
        ).fetchone()["c"]
        parts.append(f"角色数: {char_count}")

        # 未闭合伏笔
        loops = self.get_open_loops(limit=10)
        if loops:
            parts.append(f"未闭合伏笔: {len(loops)}")
            for ev in loops[:3]:
                parts.append(f"  - [{ev['event_type']}] {ev['subject']}")
        else:
            parts.append("未闭合伏笔: 0")

        # 最近的提交
        last_commit = self.get_commit(ch_count) if ch_count else None
        if last_commit:
            parts.append(f"最后提交: 第{last_commit['chapter_id']}章 ({last_commit['status']}, {last_commit['word_count']}字)")

        # 合同状态
        contracts = self.list_contracts()
        parts.append(f"合同数: {len(contracts)}")

        return "\n".join(parts)

    def close(self):
        self.conn.close()


# ═══════════════════════════════════════════════
# Workflows — 写作流水线
# ═══════════════════════════════════════════════

class WriteWorkflow:
    """写作流水线 — 编排多步写作流程"""

    def __init__(self, db: WriterMemory, book_dir: str):
        self.db = db
        self.book_dir = book_dir

    def preflight(self):
        """写前检查 — 加载所有合同和上下文"""
        state = self.db.get_story_state_summary()
        print(f"=== 写前检查 ===\n{state}\n")

    def write_chapter(self, chapter_id, title, content, volume_id=1):
        """写一章（含完整 commit 链）"""
        # 1. 保存正文
        key = f"第{['一','二','三','四','五','六','七','八','九','十'][min(chapter_id-1,9)]}章·{title}"
        self.db.save("正文", key, content)

        # 2. 写入文件
        ch_dir = os.path.join(self.book_dir, "chapters")
        os.makedirs(ch_dir, exist_ok=True)
        fname = f"第{['一','二','三','四','五','六','七','八','九','十'][min(chapter_id-1,9)]}章_{title}.txt"
        fpath = os.path.join(ch_dir, fname)
        with open(fpath, 'w', encoding='utf-8') as f:
            f.write(content)

        # 3. 摘要入库
        summary = content[:200].replace('\n', ' ') + "..."
        self.db.save("摘要", key, summary)

        # 4. 提交
        word_count = len(content)
        self.db.commit_chapter(chapter_id, "accepted", word_count, summary=summary)

        # 5. 索引（RAG）
        self.db.index_doc("正文", key, content)

        print(f"第{chapter_id}章「{title}」完成 — {word_count}字")
        return fpath

    def review_chapter(self, chapter_id):
        """审查一章 — 返回审查结果"""
        ch_names = ["一","二","三","四","五","六","七","八","九","十"]
        key = f"第{ch_names[min(chapter_id-1,9)]}章"
        # 在 memories 中查找
        cur = self.db.conn.execute(
            "SELECT key, content FROM memories WHERE type='正文' AND key LIKE ?",
            (f"{key}·%",)
        )
        row = cur.fetchone()
        if not row:
            return "章节未找到"

        content = row["content"]
        word_count = len(content)
        issues = []

        # 字数检查
        if word_count < 2000:
            issues.append(f"字数不足: {word_count}/2000")
        if word_count > 5000:
            issues.append(f"字数超限: {word_count}/5000")

        # 简单角色一致性检查
        chars = self.db.list_by_type("角色")
        for c in chars:
            name = c["key"]
            if name not in content and len(content) > 1000:
                issues.append(f"角色「{name}」在本章未出场")

        return {
            "chapter": row["key"],
            "word_count": word_count,
            "issues": issues,
            "passed": len(issues) == 0
        }


# ═══════════════════════════════════════════════
class DeAIFy:
    """AI 文本去味引擎 v2 — 反模板引擎
    
    核心思路：识别AI的7个固有模式 → 反向干扰 → 针对性修正
    
    v1 的教训：
    - 简单地替换AI词为口语词，反而制造了新的不自然感
    - 注入人味的方式太机械（随机插入），检测工具一测就露馅
    - 正确的思路：让AI在生成时就无法产出AI味的文本
    
    v2 策略：
    - 前向：在prompt中嵌入反模板指令
    - 后向：检测7维AI模式，定点修正
    """

    # ── 7 个 AI 固有模式定义 ──

    PATTERNS = [
        {
            "id": 1,
            "name": "过度因果链",
            "description": "每句话都出现因果/转折连接词",
            "words": ["因为", "所以", "因此", "于是", "然而", "不过", "虽然", "但是", "却", "尽管", "虽然...但"],
            "detect_method": "检测因果/转折词密度"
        },
        {
            "id": 2,
            "name": "对称描写癖",
            "description": "XX的脸上浮现XX的笑容 / 眼中闪过一丝XX / 嘴角勾起一抹XX",
            "patterns": [
                r"(?:的脸上|的嘴角|的眼中|的眼睛里|的唇边)(?:浮现|露出|勾起|闪过|漾起|扬起)",
                r"(?:一丝|一抹|一缕|一阵|一股)[\u4e00-\u9fff]{1,4}的",
                r"[\u4e00-\u9fff]{2,4}的脸上[\u4e00-\u9fff]着[\u4e00-\u9fff]{1,4}的[\u4e00-\u9fff]",
            ],
            "detect_method": "检测对称描写模板"
        },
        {
            "id": 3,
            "name": "均衡分段律",
            "description": "段落长度高度均匀，没有长短错落",
            "detect_method": "计算段落长度标准差（变异系数 < 0.5 为异常）"
        },
        {
            "id": 4,
            "name": "副词堆砌症",
            "description": "程度副词高频出现",
            "words": ["非常", "极其", "十分", "相当", "完全", "格外", "颇为", "较为", "无比", "极度", "万分"],
            "per_500_limit": 1,
            "detect_method": "每500字副词密度检测"
        },
        {
            "id": 5,
            "name": "完美过渡强迫",
            "description": "场景转换必有过渡句",
            "patterns": [
                r"就在这时",
                r"与此同时",
                r"另一边",
                r"与此同时",
                r"让我们把目光转向",
            ],
            "detect_method": "过渡句模板匹配"
        },
        {
            "id": 6,
            "name": "情绪解说病",
            "description": "角色情绪不是用动作对话表现，而是直接解说",
            "patterns": [
                r"(?:她|他|它|我)(?:感到|觉得|感觉)(?:一阵)?[\u4e00-\u9fff]{1,6}(?:涌上|袭来)?",
                r"(?:内心|心里)(?:充满|涌起|升起)",
                r"一阵[\u4e00-\u9fff]{1,4}(?:涌上|袭来)",
                r"(?:不由得|忍不住|不禁|情不自禁)",
            ],
            "detect_method": "情绪解说句式检测"
        },
        {
            "id": 7,
            "name": "宏观总结癖",
            "description": "段落末或章节末出现总结性评论",
            "patterns": [
                r"这就是",
                r"也许这就是",
                r"或许这就是",
                r"的残酷之处",
                r"的命运安排",
                r"的生存法则",
                r"这就是生活",
            ],
            "detect_method": "总结句式模板匹配（关注段落末句）"
        }
    ]

    @classmethod
    def get_anti_pattern_prompt(cls) -> str:
        """生成可嵌入写前prompt的反模板指令"""
        return "\n".join(cls.ANTI_PATTERN_RULES)

    # ── 7维模式检测（核心API）──

    @classmethod
    def evaluate_v2(cls, text: str) -> dict:
        """7维AI模式检测 — 返回完整的检测报告

        Returns:
            {
                "pattern_hits": [{num, name, detail, status}],
                "hit_count": int,
                "details": dict
            }
        """
        paragraphs = [p for p in text.split('\n') if p.strip()]
        total_length = len(text)

        pattern_results = []
        hit_count = 0

        # 1. 过度因果链
        causal_words = cls.PATTERNS[0]["words"]
        causal_count = sum(text.count(w) for w in causal_words)
        causal_density = causal_count / max(total_length / 1000, 0.1)
        causal_detail = f"{causal_count}处 ({causal_density:.1f}次/千字)"
        if causal_density > 2.0:
            pattern_results.append({"num": "①", "name": "过度因果链", "detail": causal_detail, "status": "🚫"})
            hit_count += 1
        elif causal_density > 1.0:
            pattern_results.append({"num": "①", "name": "过度因果链", "detail": causal_detail, "status": "⚠️"})
            hit_count += 1
        else:
            pattern_results.append({"num": "①", "name": "过度因果链", "detail": causal_detail, "status": "✅"})

        # 2. 对称描写癖
        symmetry_count = 0
        for pat in cls.PATTERNS[1]["patterns"]:
            symmetry_count += len(re.findall(pat, text))
        sym_detail = f"{symmetry_count}处"
        if symmetry_count >= 4:
            pattern_results.append({"num": "②", "name": "对称描写癖", "detail": sym_detail, "status": "🚫"})
            hit_count += 1
        elif symmetry_count >= 2:
            pattern_results.append({"num": "②", "name": "对称描写癖", "detail": sym_detail, "status": "⚠️"})
            hit_count += 1
        else:
            pattern_results.append({"num": "②", "name": "对称描写癖", "detail": sym_detail, "status": "✅"})

        # 3. 均衡分段律
        para_lengths = [len(p) for p in paragraphs if len(p) > 10]
        if len(para_lengths) >= 3:
            mean_len = sum(para_lengths) / len(para_lengths)
            variance = sum((l - mean_len) ** 2 for l in para_lengths) / len(para_lengths)
            std_dev = variance ** 0.5
            cv = std_dev / mean_len if mean_len > 0 else 0
            para_detail = f"变异系数={cv:.2f}"
            if cv < 0.4:
                pattern_results.append({"num": "③", "name": "均衡分段律", "detail": para_detail, "status": "🚫"})
                hit_count += 1
            elif cv < 0.6:
                pattern_results.append({"num": "③", "name": "均衡分段律", "detail": para_detail, "status": "⚠️"})
                hit_count += 1
            else:
                pattern_results.append({"num": "③", "name": "均衡分段律", "detail": para_detail, "status": "✅"})
        else:
            pattern_results.append({"num": "③", "name": "均衡分段律", "detail": "段落太少(无法评估)", "status": "✅"})

        # 4. 副词堆砌症
        adv_words = cls.PATTERNS[3]["words"]
        adv_count = sum(text.count(w) for w in adv_words)
        adv_per_500 = adv_count / max(total_length / 500, 0.5)
        adv_detail = f"{adv_count}个 (每500字{adv_per_500:.1f}个)"
        if adv_per_500 > 3:
            pattern_results.append({"num": "④", "name": "副词堆砌症", "detail": adv_detail, "status": "🚫"})
            hit_count += 1
        elif adv_per_500 > 1:
            pattern_results.append({"num": "④", "name": "副词堆砌症", "detail": adv_detail, "status": "⚠️"})
            hit_count += 1
        else:
            pattern_results.append({"num": "④", "name": "副词堆砌症", "detail": adv_detail, "status": "✅"})

        # 5. 完美过渡强迫
        transition_count = 0
        for pat in cls.PATTERNS[4]["patterns"]:
            transition_count += len(re.findall(pat, text))
        trans_detail = f"{transition_count}处"
        if transition_count >= 3:
            pattern_results.append({"num": "⑤", "name": "完美过渡强迫", "detail": trans_detail, "status": "🚫"})
            hit_count += 1
        elif transition_count >= 1:
            pattern_results.append({"num": "⑤", "name": "完美过渡强迫", "detail": trans_detail, "status": "⚠️"})
            hit_count += 1
        else:
            pattern_results.append({"num": "⑤", "name": "完美过渡强迫", "detail": trans_detail, "status": "✅"})

        # 6. 情绪解说病
        emotion_explain_count = 0
        for pat in cls.PATTERNS[5]["patterns"]:
            emotion_explain_count += len(re.findall(pat, text))
        emo_detail = f"{emotion_explain_count}处"
        if emotion_explain_count >= 5:
            pattern_results.append({"num": "⑥", "name": "情绪解说病", "detail": emo_detail, "status": "🚫"})
            hit_count += 1
        elif emotion_explain_count >= 2:
            pattern_results.append({"num": "⑥", "name": "情绪解说病", "detail": emo_detail, "status": "⚠️"})
            hit_count += 1
        else:
            pattern_results.append({"num": "⑥", "name": "情绪解说病", "detail": emo_detail, "status": "✅"})

        # 7. 宏观总结癖
        summary_count = 0
        for pat in cls.PATTERNS[6]["patterns"]:
            summary_count += len(re.findall(pat, text))
        sum_detail = f"{summary_count}处"
        if summary_count >= 3:
            pattern_results.append({"num": "⑦", "name": "宏观总结癖", "detail": sum_detail, "status": "🚫"})
            hit_count += 1
        elif summary_count >= 1:
            pattern_results.append({"num": "⑦", "name": "宏观总结癖", "detail": sum_detail, "status": "⚠️"})
            hit_count += 1
        else:
            pattern_results.append({"num": "⑦", "name": "宏观总结癖", "detail": sum_detail, "status": "✅"})

        return {
            "pattern_hits": pattern_results,
            "hit_count": hit_count,
            "details": {
                "paragraph_count": len(paragraphs),
                "total_length": total_length,
            }
        }

    # ── 针对性修正 ──

    @classmethod
    def fix_v2(cls, text: str) -> str:
        """v2 针对性修正 — 只动问题部分

        不做全局词替换，而是找出"有明显AI模式"的句子定点修正
        """
        lines = text.split('\n')
        result_lines = []

        for line in lines:
            modified = line

            # 修正 ① 过度因果：把"因此/于是/然而"替换或删除
            modified = modified.replace('因此，', '').replace('因此,', '')
            modified = modified.replace('因此', '')
            modified = modified.replace('于是，', '').replace('于是,', '')
            modified = modified.replace('于是', '')
            modified = re.sub(r'(^|，)然而', '但', modified)
            modified = re.sub(r'(^|，)不过', '可', modified)

            # 修正 ② 对称描写
            modified = re.sub(
                r"(?:她的|他的|它的)[的脸上|的嘴角|的眼中][浮现|露出|勾起][一丝|一抹|一缕][\w]{1,6}的[\w]{1,4}",
                '', modified
            )

            # 修正 ⑥ 情绪解说
            modified = re.sub(r'[她他][感到觉得感觉]', '', modified)
            modified = re.sub(r'[一阵][\u4e00-\u9fff]{2,6}[涌上袭来]', '', modified)
            modified = modified.replace('她心里', '').replace('他内心', '')

            # 修正 ⑦ 宏观总结
            if re.search(r'(这就是|也许这就是|这就是生活|命运的安排)', modified):
                if len(modified) < 30:
                    modified = ''

            result_lines.append(modified)

        result = '\n'.join(l for l in result_lines if l is not None)
        return result


# ═══════════════════════════════════════════════
# CLI 入口
# ═══════════════════════════════════════════════
# CLI
# ═══════════════════════════════════════════════

def _get_db_path(project_dir=None):
    """根据项目路径获取数据库文件路径"""
    if project_dir:
        return os.path.join(project_dir, "writer.db")
    return None  # 使用默认 DEFAULT_DB_PATH

def main():
    # 解析 --project 参数（如果有的话）
    project_dir = None
    clean_args = []
    skip_next = False
    for i, a in enumerate(sys.argv[1:]):
        if skip_next:
            skip_next = False
            continue
        if a == "--project" and i + 1 < len(sys.argv[1:]):
            project_dir = sys.argv[2 + i]
            skip_next = True
        elif a.startswith("--project="):
            project_dir = a.split("=", 1)[1]
        else:
            clean_args.append(a)

    db_path = _get_db_path(project_dir)
    db = WriterMemory(db_path=db_path)

    if len(clean_args) < 1:
        print("用法: python3 memory.py [--project <项目目录>] <命令> [参数]")
        print("")
        print("选项:")
        print("  --project <目录>    指定项目目录（在该目录下创建独立的 writer.db）")
        print("")
        print("基础命令:")
        print("  save <类型> <key> <内容>   保存/更新记忆")
        print("  get  <类型> <key>          读取记忆")
        print("  list <类型>                按类型列出")
        print("  search <关键词>            全文搜索")
        print("  all                        浏览所有")
        print("  delete <类型> <key>        删除记忆")
        print("")
        print("合同系统:")
        print("  contract save <类型> <ref_id> '<JSON>'  保存合同")
        print("  contract get <类型> <ref_id>            查看合同")
        print("  contract list [类型]                    列出合同")
        print("")
        print("事件溯源:")
        print("  event add <章号> <类型> <主体> [payload_JSON]  添加事件")
        print("  event list [章号] [类型]                       列出事件")
        print("  event loops                                    未闭合伏笔")
        print("")
        print("其他:")
        print("  commit list         提交记录")
        print("  override list       覆写历史")
        print("  state               故事全局状态")
        print("  index               重建 BM25 索引")
        print("")
        print("世界观设定 (World Building):")
        print("  world save <维度> <节点key> <内容> [tags_json] [relations_json]")
        print("  world get <节点key>")
        print("  world list [维度]")
        print("  world tag <标签>")
        print("  world rel <节点key>")
        print("  world check <key1,key2,...>")
        print("  world delete <节点key>")
        print("")
        print("去味模块 (DeAIFy v2 — 反模板引擎):")
        print("  deai [章节号/文本]      7维AI模式检测报告")
        print("  deai eval <章节/文本>   模式命中数评估")
        print("  deai fix <章节/文本>    针对性修正（按模式定点修）")
        print("  deai pattern            显示AI模式检查清单 + 反模板指令")
        return

    cmd = clean_args[0]

    if cmd == "save":
        db.save(clean_args[1], clean_args[2], clean_args[3])
        print(f"已保存: [{clean_args[1]}] {clean_args[2]}")

    elif cmd == "get":
        val = db.get(clean_args[1], clean_args[2])
        print(val or "未找到")

    elif cmd == "list":
        items = db.list_by_type(clean_args[1])
        for item in items:
            preview = item["content"][:100].replace('\n', ' ')
            print(f"  [{item['key']}] {preview}...")

    elif cmd == "search":
        items = db.search(clean_args[1])
        for item in items:
            preview = item["content"][:120].replace('\n', ' ')
            print(f"  [{item['type']}/{item['key']}] {preview}")

    elif cmd == "all":
        items = db.get_all()
        print(f"共 {len(items)} 条记忆:")
        for item in items:
            print(f"  [{item['type']}] {item['key']} — {item['preview']}")

    elif cmd == "delete":
        db.delete(clean_args[1], clean_args[2])
        print(f"已删除: [{clean_args[1]}] {clean_args[2]}")

    elif cmd == "contract":
        sub = clean_args[1]
        if sub == "save":
            content_dict = json.loads(clean_args[4])
            version = db.save_contract(clean_args[2], clean_args[3], content_dict)
            print(f"合同已保存: [{clean_args[2]}] {clean_args[3]} (v{version})")
        elif sub == "get":
            c = db.get_contract(clean_args[2], clean_args[3])
            print(json.dumps(c, ensure_ascii=False, indent=2) if c else "未找到")
        elif sub == "list":
            ct = clean_args[2] if len(clean_args) > 2 else None
            for item in db.list_contracts(ct):
                print(f"  [{item['contract_type']}] {item['ref_id']} v{item['version']}")

    elif cmd == "event":
        sub = clean_args[1]
        if sub == "add":
            if len(clean_args) < 5:
                print("用法: event add <章号> <类型> <主体> [payload_JSON]")
            else:
                chapter = int(clean_args[2])
                event_type = clean_args[3]
                subject = clean_args[4]
                payload = json.loads(clean_args[5]) if len(clean_args) > 5 else None
                eid = db.add_event(chapter, event_type, subject, payload)
                print(f"事件已添加: {eid}")
        elif sub == "list":
            ch = int(clean_args[2]) if len(clean_args) > 2 else None
            et = clean_args[3] if len(clean_args) > 3 else None
            for ev in db.get_events(ch, et):
                print(f"  [{ev['event_id'][:8]}] ch{ev['chapter']} {ev['event_type']}: {ev['subject']}")
        elif sub == "loops":
            for ev in db.get_open_loops():
                print(f"  [{ev['event_id'][:8]}] ch{ev['chapter']} {ev['event_type']}: {ev['subject']}")

    elif cmd == "commit":
        sub = clean_args[1] if len(clean_args) > 1 else "list"
        if sub == "list":
            for c in db.list_commits():
                print(f"  第{c['chapter_id']}章: {c['status']} ({c['word_count']}字) — {c['summary'][:60]}")

    elif cmd == "override":
        sub = clean_args[1] if len(clean_args) > 1 else "list"
        if sub == "list":
            for o in db.get_override_history():
                print(f"  [{o['target_type']}] {o['target_ref']}.{o['field_name']}: {o['old_value']} → {o['new_value']} ({o['reason']})")

    elif cmd == "state":
        print(db.get_story_state_summary())

    elif cmd == "index":
        cur = db.conn.execute("SELECT type, key, content FROM memories WHERE type='正文' OR type='世界观' OR type='角色'")
        count = 0
        for row in cur.fetchall():
            db.index_doc(row["type"], row["key"], row["content"])
            count += 1
        print(f"已索引 {count} 条文档")

    elif cmd == "bm25":
        results = db.search_bm25(clean_args[1] if len(clean_args) > 1 else "")
        for r in results:
            print(f"  [{r['doc_type']}/{r['doc_key']}] score={r['score']:.3f}")
            print(f"    {r['text'][:120]}")

    elif cmd == "world":
        sub = clean_args[1] if len(clean_args) > 1 else "list"
        if sub == "save":
            if len(clean_args) < 4:
                print("用法: world save <维度> <节点key> <内容> [tags_json] [relations_json]")
            else:
                dimension = clean_args[2]
                node_key = clean_args[3]
                content = clean_args[4]
                tags = json.loads(clean_args[5]) if len(clean_args) > 5 else None
                relations = json.loads(clean_args[6]) if len(clean_args) > 6 else None
                ver = db.world_save_node(dimension, node_key, content, tags, relations)
                print(f"设定节点已保存: [{dimension}] {node_key} (v{ver})")
        elif sub == "get":
            if len(clean_args) < 3:
                print("用法: world get <节点key>")
            else:
                node = db.world_get_node(clean_args[2])
                if node:
                    print(f"维度: {node['dimension']}")
                    print(f"节点: {node['node_key']}")
                    print(f"标签: {', '.join(node['tags'])}")
                    print(f"内容: {node['content']}")
                    print(f"关系链:")
                    for r in node['relations']:
                        print(f"  ──{r['type']}── {r['target']}")
                else:
                    print("未找到")
        elif sub == "list":
            dim = clean_args[2] if len(clean_args) > 2 else None
            if dim:
                items = db.world_list_by_dimension(dim)
            else:
                items = db.world_list_all()
            print(f"共 {len(items)} 个设定节点:")
            for item in items:
                tag_str = ', '.join(item['tags'][:3]) if item['tags'] else '-'
                print(f"  [{item['dimension']}] {item['node_key']} ({tag_str})")
                rel_count = len(item['relations'])
                if rel_count:
                    print(f"    关联: {rel_count} 条")
                if 'preview' in item:
                    print(f"    {item['preview']}")
        elif sub == "tag":
            if len(clean_args) < 3:
                print("用法: world tag <标签名>")
            else:
                items = db.world_search_by_tag(clean_args[2])
                print(f"标签「{clean_args[2]}」命中 {len(items)} 个节点:")
                for item in items:
                    print(f"  [{item['dimension']}] {item['node_key']}")
        elif sub == "rel":
            if len(clean_args) < 3:
                print("用法: world rel <节点key>")
            else:
                rels = db.world_get_relations(clean_args[2])
                if not rels:
                    print("无关联")
                else:
                    print(f"「{clean_args[2]}」的关系网:")
                    for r in rels:
                        print(f"  {r['source']} ──{r['relation_type']}── {r['target']}")
        elif sub == "check":
            nodes = clean_args[2].split(',') if len(clean_args) > 2 else []
            if not nodes:
                print("用法: world check <节点key1,节点key2,...>")
            else:
                result = db.world_check_consistency(nodes)
                if result['passed']:
                    print("✅ 一致性检查通过")
                if result['warnings']:
                    print("⚠️ 警告:")
                    for w in result['warnings']:
                        print(f"  {w}")
                if result['blockers']:
                    print("🚫 阻塞:")
                    for b in result['blockers']:
                        print(f"  {b}")
        elif sub == "delete":
            if len(clean_args) < 3:
                print("用法: world delete <节点key>")
            else:
                db.world_delete_node(clean_args[2])
                print(f"已删除: {clean_args[2]}")
        else:
            print("world 子命令: save / get / list / tag / rel / check / delete")

    elif cmd == "deai":
        sub = clean_args[1] if len(clean_args) > 1 else ""

        if sub == "pattern":
            patterns = DeAIFy.PATTERNS
            print("═" * 50)
            print("AI 7维模式检查清单")
            print("═" * 50)
            for i, p in enumerate(patterns, 1):
                print(f"\n{i}. {p['name']}")
                print(f"   表现: {p['description']}")
                print(f"   检测: {p['detect_method']}")
            print("═" * 50)
            print("\n反模板指令（写入生成prompt）:")
            for rule in DeAIFy.ANTI_PATTERN_RULES:
                print(f"  {rule}")

        elif sub == "eval" and len(clean_args) > 2:
            text = None
            arg = clean_args[2]
            if '章' in arg or arg.isdigit():
                ch_names = ["一","二","三","四","五","六","七","八","九","十"]
                search_key = arg
                if arg.isdigit():
                    idx = int(arg) - 1
                    if 0 <= idx < len(ch_names):
                        search_key = f"第{ch_names[idx]}章"
                cur = db.conn.execute(
                    "SELECT content FROM memories WHERE type='正文' AND key LIKE ?",
                    (f"{search_key}%",)
                )
                row = cur.fetchone()
                if row:
                    text = row["content"]
            if not text:
                text = arg
            if text and len(text) > 50:
                result = DeAIFy.evaluate_v2(text)
                print("═" * 50)
                print(f"  AI 7维模式检测报告")
                print("═" * 50)
                for item in result["pattern_hits"]:
                    icon = {"✅": "✓", "⚠️": "⚠", "🚫": "✗"}.get(item["status"], "?")
                    print(f"  {item['num']}. {item['name']}: {item['detail']} ({icon})")
                print(f"  {'─' * 40}")
                print(f"  命中 {result['hit_count']}/7 项模式")
                if result['hit_count'] <= 2:
                    print(f"  总体评价: ✅ 文本自然（{result['hit_count']}/7 模式命中，达标≤2）")
                elif result['hit_count'] <= 4:
                    print(f"  总体评价: ⚠️ 中度AI特征，建议修正")
                else:
                    print(f"  总体评价: 🚫 重度AI特征，建议重写或深度修改")
            else:
                print("文本不够长（<50字）或未找到")

        elif sub == "fix" and len(clean_args) > 2:
            text = None
            arg = clean_args[2]
            if '章' in arg or arg.isdigit():
                ch_names = ["一","二","三","四","五","六","七","八","九","十"]
                search_key = arg
                if arg.isdigit():
                    idx = int(arg) - 1
                    if 0 <= idx < len(ch_names):
                        search_key = f"第{ch_names[idx]}章"
                cur = db.conn.execute(
                    "SELECT content FROM memories WHERE type='正文' AND key LIKE ?",
                    (f"{search_key}%",)
                )
                row = cur.fetchone()
                if row:
                    text = row["content"]
            if not text:
                text = arg
            if text and len(text) > 50:
                modified = DeAIFy.fix_v2(text)
                print(modified)
                original_score = DeAIFy.evaluate_v2(text)
                new_score = DeAIFy.evaluate_v2(modified)
                print(f"\n{'─' * 40}")
                print(f"修正前: 命中 {original_score['hit_count']}/7 项模式")
                print(f"修正后: 命中 {new_score['hit_count']}/7 项模式")
            else:
                print("文本不够长或未找到")

        else:
            arg = clean_args[1] if len(clean_args) > 1 else ""
            text = None
            if arg.isdigit() or "第" in arg:
                ch_names = ["一","二","三","四","五","六","七","八","九","十"]
                search_key = arg
                if arg.isdigit():
                    idx = int(arg) - 1
                    if 0 <= idx < len(ch_names):
                        search_key = f"第{ch_names[idx]}章"
                cur = db.conn.execute(
                    "SELECT content FROM memories WHERE type='正文' AND key LIKE ?",
                    (f"{search_key}%",)
                )
                row = cur.fetchone()
                if row:
                    text = row["content"]
            if not text and len(arg) > 10:
                text = arg
            if text and len(text) > 50:
                result = DeAIFy.evaluate_v2(text)
                print(f"字数: {len(text)} | 段落: {len(text.split(chr(10)))}")
                print("═" * 50)
                print(f"  AI 7维模式检测报告")
                print("═" * 50)
                for item in result["pattern_hits"]:
                    print(f"  {item['num']}. {item['name']}: {item['detail']} ({item['status']})")
                print(f"  {'─' * 40}")
                print(f"  命中 {result['hit_count']}/7 项模式")
                if result['hit_count'] <= 2:
                    print(f"  总体评价: ✅ 文本自然")
                elif result['hit_count'] <= 4:
                    print(f"  总体评价: ⚠️ 中度AI特征")
                else:
                    print(f"  总体评价: 🚫 重度AI特征")
            else:
                print("未找到章节或文本过短" if not text else "文本不够长（<50字）")

    db.close()


if __name__ == "__main__":
    main()
