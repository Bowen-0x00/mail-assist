"""SQLite 数据持久化与去重模块."""

import json
import os
import sqlite3
from typing import Optional, Dict, Any, List, Tuple
from datetime import datetime, timedelta
from loguru import logger
from .parser import ParsedEmail, PaperItem


class Storage:
    """本地 SQLite 数据库管理，用于邮件处理记录与去重."""

    def __init__(self, db_path: str = "data/mail_assist.db"):
        self.db_path = db_path
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        self._init_db()

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=20.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        """初始化必要的数据表."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            
            # 1. 邮件处理记录表 (Message-ID 唯一约束，确保去重)
            cursor.execute("""
            CREATE TABLE IF NOT EXISTS processed_emails (
                message_id TEXT PRIMARY KEY,
                mailbox_name TEXT NOT NULL,
                subject TEXT,
                sender TEXT,
                date_str TEXT,
                category TEXT,             -- 'task', 'scholar', 'normal', 'spam'
                importance_score INTEGER,  -- 1-5 分
                is_notified INTEGER DEFAULT 0,
                summary TEXT,
                processed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """)

            # 2. 论文处理记录表 (论文标识唯一约束)
            cursor.execute("""
            CREATE TABLE IF NOT EXISTS processed_papers (
                paper_id TEXT PRIMARY KEY,   -- arXiv ID 或 标题哈希
                title TEXT NOT NULL,
                authors TEXT,
                source TEXT,                -- 'arxiv', 'scholar'
                abstract TEXT,
                url TEXT,
                pdf_url TEXT,
                relevance_score INTEGER,    -- 0-100 分
                is_notified INTEGER DEFAULT 0,
                analysis TEXT,
                published_date TEXT,
                organization TEXT,
                key_authors TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """)
            # 平滑升级迁移已有数据库的字段
            cursor.execute("PRAGMA table_info(processed_papers)")
            cols = {row["name"] for row in cursor.fetchall()}
            if "published_date" not in cols:
                cursor.execute("ALTER TABLE processed_papers ADD COLUMN published_date TEXT")
            if "organization" not in cols:
                cursor.execute("ALTER TABLE processed_papers ADD COLUMN organization TEXT")
            if "key_authors" not in cols:
                cursor.execute("ALTER TABLE processed_papers ADD COLUMN key_authors TEXT")
            # 3. 对话追问会话表
            cursor.execute("""
            CREATE TABLE IF NOT EXISTS email_chat_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email_id TEXT NOT NULL,
                from_user TEXT,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_email_chat_id ON email_chat_history(email_id)")

            # 4. 待重试邮件队列（LLM 故障期间保留普通邮件与论文邮件，恢复后自动补评）
            cursor.execute("""
            CREATE TABLE IF NOT EXISTS pending_emails (
                message_id TEXT PRIMARY KEY,
                mailbox_name TEXT NOT NULL,
                category TEXT NOT NULL,
                subject TEXT,
                sender TEXT,
                date_str TEXT,
                payload_json TEXT NOT NULL,
                retry_count INTEGER DEFAULT 0,
                last_error TEXT,
                next_retry_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_pending_emails_retry ON pending_emails(next_retry_at)")

            # 3. 索引优化
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_emails_date ON processed_emails(processed_at)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_papers_score ON processed_papers(relevance_score)")
            conn.commit()
            logger.debug(f"[Storage] SQLite 数据库就绪: {self.db_path}")

    def is_email_processed(self, message_id: str) -> bool:
        """检查邮件是否已被处理过."""
        if not message_id:
            return False
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT 1 FROM processed_emails WHERE message_id = ?", (message_id,))
            return cursor.fetchone() is not None

    def record_email(
        self,
        message_id: str,
        mailbox_name: str,
        subject: str,
        sender: str,
        date_str: str,
        category: str = "normal",
        importance_score: int = 0,
        is_notified: bool = False,
        summary: str = ""
    ):
        """记录已处理的邮件."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
            INSERT OR REPLACE INTO processed_emails 
            (message_id, mailbox_name, subject, sender, date_str, category, importance_score, is_notified, summary, processed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                message_id,
                mailbox_name,
                subject,
                sender,
                date_str,
                category,
                importance_score,
                1 if is_notified else 0,
                summary,
                datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            ))
            conn.commit()

    def is_paper_processed(self, paper_id: str) -> bool:
        """检查论文是否已被评估过."""
        if not paper_id:
            return False
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT 1 FROM processed_papers WHERE paper_id = ?", (paper_id,))
            return cursor.fetchone() is not None

    def record_paper(
        self,
        paper_id: str,
        title: str,
        authors: str,
        source: str,
        abstract: str,
        url: str,
        pdf_url: str = "",
        relevance_score: int = 0,
        is_notified: bool = False,
        analysis: str = "",
        published_date: str = "",
        organization: str = "",
        key_authors: str = ""
    ):
        """记录论文及其评估结果."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
            INSERT OR REPLACE INTO processed_papers
            (paper_id, title, authors, source, abstract, url, pdf_url, relevance_score, is_notified, analysis, published_date, organization, key_authors, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                paper_id,
                title,
                authors,
                source,
                abstract,
                url,
                pdf_url,
                relevance_score,
                1 if is_notified else 0,
                analysis,
                published_date,
                organization,
                key_authors,
                datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            ))
            conn.commit()
    def add_chat_message(self, email_id: str, from_user: str, role: str, content: str):
        """记录邮件追问历史."""
        with self._get_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
            INSERT INTO email_chat_history (email_id, from_user, role, content)
            VALUES (?, ?, ?, ?)
            """, (str(email_id), from_user, role, content))
            conn.commit()

    def get_chat_history(self, email_id: str, limit: int = 6) -> List[Dict[str, str]]:
        """获取指定邮件的追问历史."""
        with self._get_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
            SELECT role, content FROM email_chat_history
            WHERE email_id = ?
            ORDER BY id DESC
            LIMIT ?
            """, (str(email_id), limit))
            return [{"role": r["role"], "content": r["content"]} for r in reversed(cur.fetchall())]

    def is_email_pending(self, message_id: str) -> bool:
        """检查邮件是否已在待重试队列中."""
        if not message_id:
            return False
        with self._get_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT 1 FROM pending_emails WHERE message_id = ? LIMIT 1", (message_id,))
            return cur.fetchone() is not None

    def is_email_tracked(self, message_id: str) -> bool:
        """检查邮件是否已处理或已在待重试队列中（避免 IMAP 反复重拉失败邮件）."""
        return self.is_email_processed(message_id) or self.is_email_pending(message_id)

    def enqueue_pending_email(
        self,
        mailbox_name: str,
        email: ParsedEmail,
        category: str = "task",
        error: str = "",
        retry_delay_seconds: Optional[int] = None,
    ) -> int:
        """将 LLM 分析失败的邮件保留至待重试队列（带指数退避）."""
        now = datetime.now()
        now_str = now.strftime("%Y-%m-%d %H:%M:%S")
        payload = {
            "message_id": email.message_id,
            "subject": email.subject,
            "sender": email.sender,
            "date_str": email.date_str,
            "text_content": (email.text_content or "")[:20000],
            "attachments": list(email.attachments or []),
            "links": list(email.links or [])[:50],
            "is_academic": bool(email.is_academic),
            "papers": [
                {
                    "title": p.title,
                    "paper_id": p.paper_id,
                    "source": p.source,
                    "url": p.url,
                    "pdf_url": p.pdf_url,
                    "authors": p.authors,
                    "snippet": p.snippet,
                    "published_date": p.published_date,
                    "organization": p.organization,
                }
                for p in (email.papers or [])
            ],
        }
        payload_json = json.dumps(payload, ensure_ascii=False)
        with self._get_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT retry_count FROM pending_emails WHERE message_id = ?", (email.message_id,))
            row = cur.fetchone()
            new_retry = (int(row["retry_count"]) + 1) if row else 1
            delay = (
                retry_delay_seconds
                if retry_delay_seconds is not None
                else min(180 * (2 ** min(new_retry - 1, 5)), 3600)
            )
            next_retry_str = (now + timedelta(seconds=max(0, delay))).strftime("%Y-%m-%d %H:%M:%S")
            if row:
                cur.execute(
                    """
                    UPDATE pending_emails
                    SET mailbox_name = ?, category = ?, subject = ?, sender = ?, date_str = ?,
                        payload_json = ?, retry_count = ?, last_error = ?, next_retry_at = ?
                    WHERE message_id = ?
                    """,
                    (
                        mailbox_name,
                        category,
                        email.subject,
                        email.sender,
                        email.date_str,
                        payload_json,
                        new_retry,
                        (error or "")[:500],
                        next_retry_str,
                        email.message_id,
                    ),
                )
            else:
                cur.execute(
                    """
                    INSERT INTO pending_emails (
                        message_id, mailbox_name, category, subject, sender, date_str,
                        payload_json, retry_count, last_error, next_retry_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        email.message_id,
                        mailbox_name,
                        category,
                        email.subject,
                        email.sender,
                        email.date_str,
                        payload_json,
                        new_retry,
                        (error or "")[:500],
                        next_retry_str,
                        now_str,
                    ),
                )
            conn.commit()
            return new_retry

    def get_due_pending_emails(
        self,
        limit: int = 10,
        force: bool = False,
        max_age_days: int = 7,
    ) -> List[Tuple[str, ParsedEmail]]:
        """拉取到期可重试的待评估邮件（自动清理超过 max_age_days 天的过期项）."""
        now = datetime.now()
        now_str = now.strftime("%Y-%m-%d %H:%M:%S")
        expire_str = (now - timedelta(days=max_age_days)).strftime("%Y-%m-%d %H:%M:%S")
        with self._get_connection() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM pending_emails WHERE created_at < ?", (expire_str,))
            if cur.rowcount:
                logger.info(f"[Storage] 已清理 {cur.rowcount} 封超过 {max_age_days} 天的过期邮件待重试项")
            if force:
                cur.execute(
                    "SELECT mailbox_name, payload_json FROM pending_emails ORDER BY created_at ASC LIMIT ?",
                    (limit,),
                )
            else:
                cur.execute(
                    "SELECT mailbox_name, payload_json FROM pending_emails WHERE next_retry_at <= ? ORDER BY created_at ASC LIMIT ?",
                    (now_str, limit),
                )
            rows = cur.fetchall()
            conn.commit()

        items: List[Tuple[str, ParsedEmail]] = []
        for r in rows:
            try:
                data = json.loads(r["payload_json"])
                papers = [
                    PaperItem(
                        title=p.get("title", ""),
                        paper_id=p.get("paper_id", ""),
                        source=p.get("source", "other"),
                        url=p.get("url", ""),
                        pdf_url=p.get("pdf_url"),
                        authors=p.get("authors", ""),
                        snippet=p.get("snippet", ""),
                        published_date=p.get("published_date"),
                        organization=p.get("organization"),
                    )
                    for p in data.get("papers", [])
                ]
                parsed = ParsedEmail(
                    message_id=data["message_id"],
                    subject=data.get("subject", ""),
                    sender=data.get("sender", ""),
                    date_str=data.get("date_str", ""),
                    text_content=data.get("text_content", ""),
                    html_content="",
                    attachments=list(data.get("attachments", [])),
                    links=list(data.get("links", [])),
                    is_academic=bool(data.get("is_academic", False)),
                    papers=papers,
                )
                items.append((r["mailbox_name"], parsed))
            except Exception as e:
                logger.warning(f"[Storage] 解析待重试邮件 payload 失败: {e}")
        return items

    def remove_pending_email(self, message_id: str):
        """从待重试队列移除已完成的邮件."""
        with self._get_connection() as conn:
            conn.execute("DELETE FROM pending_emails WHERE message_id = ?", (message_id,))
            conn.commit()

    def get_pending_email_count(self) -> int:
        """获取待重试队列中的邮件数."""
        with self._get_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM pending_emails")
            return int(cur.fetchone()[0])
