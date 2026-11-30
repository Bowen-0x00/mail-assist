"""集成与单元测试."""

import pytest
import os
import sys
import shutil
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from mail_assist.config import ConfigManager
from mail_assist.storage import Storage
from mail_assist.parser import EmailParser
from mail_assist.scholar import ScholarFetcher
from mail_assist.agent import TaskAgent, ScholarAgent
from mail_assist.llm_client import LLMClient


@pytest.fixture
def temp_env(tmp_path):
    db_file = str(tmp_path / "test.db")
    cache_dir = str(tmp_path / "cache")
    storage = Storage(db_file)
    return storage, cache_dir


def test_storage_deduplication(temp_env):
    storage, _ = temp_env
    msg_id = "test_unique_id_123"
    assert not storage.is_email_processed(msg_id)

    storage.record_email(
        message_id=msg_id,
        mailbox_name="test_box",
        subject="测试邮件",
        sender="sender@test.com",
        date_str="2026-09-14",
        category="task",
        importance_score=4,
        is_notified=True,
        summary="待处理"
    )

    assert storage.is_email_processed(msg_id)


def test_email_parser_normal():
    raw_email = """From: boss@company.com
To: user@company.com
Subject: =?utf-8?B?6YeN6KaB77ya5Lq65LqL5LyR5YGl5LyR5oGv5Yeg5aSp?=
Date: Mon, 14 Sep 2026 10:00:00 +0800
Message-ID: <msg_001@company.com>
Content-Type: text/plain; charset="utf-8"

请于本周五前完成系统人事审批，并回复确认。
""".encode("utf-8")

    parsed = EmailParser.parse_raw_email(raw_email)
    assert parsed.message_id == "msg_001@company.com"
    assert "重要" in parsed.subject
    assert "boss@company.com" in parsed.sender
    assert "人事审批" in parsed.text_content
    assert not parsed.is_academic


def test_email_parser_academic():
    raw_email = """From: no-reply@arxiv.org
To: user@company.com
Subject: cs.AI daily updates
Date: Mon, 14 Sep 2026 10:00:00 +0800
Message-ID: <arxiv_daily_001@arxiv.org>
Content-Type: text/plain; charset="utf-8"

Title: Large Language Models as Tool Users
arXiv:2403.12345
Authors: John Doe, Jane Smith
""".encode("utf-8")

    parsed = EmailParser.parse_raw_email(raw_email)
    assert parsed.is_academic
    assert len(parsed.papers) >= 1
    assert "2403.12345" in parsed.papers[0].paper_id


def test_task_agent_heuristic():
    cfg = ConfigManager()
    cfg.llm.api_key = ""
    llm = LLMClient(cfg.llm)
    agent = TaskAgent(llm, min_score_threshold=3)

    raw_urgent = """From: alert@system.com
Subject: =?utf-8?B?44CQ57Sn5oCl44CR5pyN5Yqh5Zmo5Y+R55Sf5pWF6Zqc77yM6K+356uL5Y2z5aSE55CG?=
Date: Mon, 14 Sep 2026 10:00:00 +0800

服务器CPU持续100%，请立即处理！
""".encode("utf-8")

    parsed = EmailParser.parse_raw_email(raw_urgent)
    result = agent.analyze(parsed)
    assert result.importance_score >= 4
    assert result.need_notify


def test_email_parser_google_scholar_alert():
    """测试 Google Scholar Alert 邮件解析：精准提取具体论文，杜绝抓取学者主页与退订链接."""
    raw_html_email = """From: Google Scholar Alerts <scholaralerts-noreply@google.com>
To: user@example.com
Subject: Yakun Sophia Shao - new articles
Date: Sun, 04 Oct 2026 14:34:00 +0800
Message-ID: <scholar_alert_test_001@google.com>
MIME-Version: 1.0
Content-Type: text/html; charset="utf-8"

<html>
<body>
  <div>
    <h3>
      <a href="https://scholar.google.com/scholar_url?url=https://arxiv.org/pdf/2609.39131&hl=zh-CN&sa=X">[PDF]</a>
      <a href="https://scholar.google.com/scholar_url?url=https://arxiv.org/abs/2609.39131&hl=zh-CN&sa=X">Characterizing High Bandwidth Flash for LLM Serving</a>
    </h3>
    <div style="color: #006621;">Z Yu, C Wong, C Hooper, M Lee, W Kang, Y Cho... - arXiv preprint arXiv ..., 2026</div>
    <div>Large language model (LLM) serving requires substantial memory to store model weights and KV caches...</div>
    <br/>
    <div class="gsc_al_footer">
      This message was sent by Google Scholar because you're following new articles written by <a href="https://scholar.google.com/citations?user=ABCD1234efgh&hl=en">Yakun Sophia Shao</a>.
      <br/>
      <a href="https://scholar.google.com/scholar_alerts?view_op=list_alerts&hl=en">LIST ALERTS</a>
      <a href="https://scholar.google.com/scholar_alerts?view_op=cancel_alert&hl=en">CANCEL ALERT</a>
    </div>
  </div>
</body>
</html>
""".encode("utf-8")

    parsed = EmailParser.parse_raw_email(raw_html_email)
    assert parsed.is_academic
    # 核心断言 1：只能提取出具体的论文，绝对不能把底部学者主页与系统链接误当成论文！
    assert len(parsed.papers) == 1
    
    paper = parsed.papers[0]
    # 核心断言 2：标题干净，去除了 [PDF] 标记
    assert paper.title == "Characterizing High Bandwidth Flash for LLM Serving"
    # 核心断言 3：正确识别出 arXiv ID 并反解真实 URL
    assert "2609.39131" in paper.paper_id
    assert "https://arxiv.org/abs/2609.39131" in paper.url
    assert "https://arxiv.org/pdf/2609.39131" in paper.pdf_url
    # 核心断言 4：正确提取出作者与摘要
    assert "Z Yu" in paper.authors
    assert "Large language model" in paper.snippet
    # 核心断言 5：确保绝无以 Yakun Sophia Shao 命名的条目
    assert not any("Yakun" in p.title for p in parsed.papers)


def test_scholar_agent_profile_guard():
    """测试 ScholarAgent 对学者主页链接的安全拦截."""
    from mail_assist.config import UserProfile
    from mail_assist.scholar import PaperDetail
    
    cfg = ConfigManager()
    llm = LLMClient(cfg.llm)
    profile = UserProfile(
        research_topics=["计算机体系结构", "AI 加速器"],
        keywords=["Gemmini", "RISC-V", "Architecture"],
        exclude_topics=[]
    )
    agent = ScholarAgent(llm, profile, score_threshold=65)
    
    # 构造一个被误传为学者主页的 PaperDetail
    fake_profile_paper = PaperDetail(
        paper_id="scholar_b99e9ef816006be6",
        title="Yakun Sophia Shao",
        authors=[],
        source="scholar",
        abstract="",
        url="https://scholar.google.com/citations?user=ABCD1234efgh&hl=en"
    )
    
    res = agent.evaluate_paper(fake_profile_paper)
    # 必须打低分，且绝不推送
    assert res.relevance_score <= 15
    assert not res.need_notify
    assert "学者" in res.core_contribution or "拦截" in res.core_contribution

def test_paper_metadata_and_date_extraction():
    """测试学术邮件解析中对论文发布时间与日期的准确提取."""
    arxiv_raw = """From: no-reply@arxiv.org
Subject: cs.AR daily announcement
Date: Wed, 12 Oct 2026 09:00:00 +0800
Content-Type: text/plain; charset="utf-8"

------------------------------------------------------------------------------
\\\\
arXiv:2403.12345
Date: 2024-03-15
Title: Accelerator Design for Near-Memory Computing
Authors: John Smith, Alice Doe
Categories: cs.AR

This is the abstract text describing the accelerator.
\\\\
"""
    parsed = EmailParser.parse_raw_email(arxiv_raw.encode("utf-8"))
    assert parsed.is_academic
    assert len(parsed.papers) == 1
    paper = parsed.papers[0]
    assert paper.published_date == "2024-03-15"
    assert "John Smith" in paper.authors


def test_scholar_agent_does_not_issue_a_heuristic_score_after_model_failure():
    from mail_assist.config import UserProfile
    from mail_assist.scholar import PaperDetail

    class FailedModel:
        last_error = "provider unavailable"

        def is_configured(self):
            return True

        def chat_json(self, system_prompt, user_prompt, *, agent=False):
            return None

    agent = ScholarAgent(FailedModel(), UserProfile(research_topics=["CXL"], keywords=["CXL"], exclude_topics=[]))
    paper = PaperDetail(
        paper_id="arxiv_2405.12345", title="CXL Near-Memory Computing",
        authors=["Researcher"], source="arxiv", abstract="CXL accelerator",
        url="https://arxiv.org/abs/2405.12345",
    )
    with pytest.raises(RuntimeError, match="provider unavailable"):
        agent.evaluate_paper(paper)


def test_storage_paper_new_fields_and_persistence(temp_env):
    """测试 Storage 数据库对发文单位、领衔学者及发布时间的持久化读写."""
    storage, _ = temp_env
    paper_id = "test_paper_org_001"
    storage.record_paper(
        paper_id=paper_id,
        title="Transformer Acceleration on Chiplets",
        authors="Researcher A, Professor B",
        source="arxiv",
        abstract="Chiplet-based design for deep learning.",
        url="https://arxiv.org/abs/2401.99999",
        pdf_url="https://arxiv.org/pdf/2401.99999.pdf",
        relevance_score=88,
        is_notified=True,
        analysis="核心创新: Chiplet拓扑结构",
        published_date="2024-01-20",
        organization="清华大学 · PACMAN 课题组",
        key_authors="Professor B (体系结构权威)"
    )

    with storage._get_connection() as conn:
        cur = conn.execute("SELECT published_date, organization, key_authors FROM processed_papers WHERE paper_id = ?", (paper_id,))
        row = cur.fetchone()
        assert row is not None
        assert row["published_date"] == "2024-01-20"
        assert row["organization"] == "清华大学 · PACMAN 课题组"
        assert row["key_authors"] == "Professor B (体系结构权威)"


def test_scholar_fetcher_heuristics():
    """测试 ScholarFetcher 的域名机构反解与 arXiv 日期解析."""
    org1 = ScholarFetcher._extract_affiliation_from_text("Emails: user@tsinghua.edu.cn, user2@cs.stanford.edu")
    assert "清华大学" in org1
    assert "Stanford" in org1

    date_extracted = ScholarFetcher._extract_date_from_arxiv_id("2403.01234")
    assert date_extracted == "2024-03"


def test_send_alert_uses_dual_notification_and_cooldown():
    """测试 send_alert 走双通道推送，且仅在发送成功时锁定冷却期."""
    from mail_assist.notifier import BaseNotifier

    class DummyNotifier(BaseNotifier):
        def __init__(self, next_result: bool = True):
            self.next_result = next_result
            self.calls = []

        def send_dual_notification(self, title, summary, details, markdown_content, url=None, btntxt="查看详情"):
            self.calls.append({
                "title": title,
                "summary": summary,
                "details": details,
                "markdown_content": markdown_content,
            })
            return self.next_result

    notifier = DummyNotifier(next_result=False)
    ok1 = notifier.send_alert("k1", "⚠️ 测试告警", "错误: <EOF>\n下一行", cooldown_seconds=300, summary="测试摘要")
    assert ok1 is False
    assert len(notifier.calls) == 1
    assert "&lt;EOF&gt;<br/>" in notifier.calls[0]["details"]
    assert "错误: <EOF>" in notifier.calls[0]["markdown_content"]

    # 上次发送失败时不应进入冷却，允许立即重试
    notifier.next_result = True
    ok2 = notifier.send_alert("k1", "⚠️ 测试告警", "错误: <EOF>", cooldown_seconds=300)
    assert ok2 is True
    assert len(notifier.calls) == 2

    # 发送成功后冷却期内重复告警被抑制
    ok3 = notifier.send_alert("k1", "⚠️ 测试告警", "重复错误", cooldown_seconds=300)
    assert ok3 is False
    assert len(notifier.calls) == 2

    # 清除冷却后可再次发送
    notifier.clear_alert_cooldown("k1")
    ok4 = notifier.send_alert("k1", "⚠️ 测试告警", "新错误", cooldown_seconds=300)
    assert ok4 is True
    assert len(notifier.calls) == 3


def test_imap_consecutive_failure_alert_and_recovery(monkeypatch):
    """测试 IMAP 连续失败达阈值触发双通道告警，恢复后发送恢复通知."""
    from mail_assist.config import AppConfig, MailboxConfig
    from mail_assist.notifier import BaseNotifier
    from mail_assist.service import MailAssistService
    import mail_assist.service as service_mod

    class DummyNotifier(BaseNotifier):
        def __init__(self):
            self.dual_calls = []

        def send_dual_notification(self, title, summary, details, markdown_content, url=None, btntxt="查看详情"):
            self.dual_calls.append({"title": title, "summary": summary, "details": details, "md": markdown_content})
            return True

    class DummyCfg:
        app = AppConfig(max_fetch_emails_per_round=5, since_days=3)
        mailboxes = [
            MailboxConfig(
                name="Gmail",
                type="imap",
                host="imap.gmail.com",
                port=993,
                ssl=True,
                username="u@gmail.com",
                password="pwd",
                enabled=True,
                proxy="http://127.0.0.1:18889",
            )
        ]

    svc = MailAssistService.__new__(MailAssistService)
    import threading
    class DummyStorage:
        def is_email_processed(self, msg_id):
            return False

    svc.cfg = DummyCfg()
    svc.storage = DummyStorage()
    svc.notifier = DummyNotifier()
    svc._mailbox_fail_counts = {}
    svc._mailbox_last_errors = {}
    svc._mailbox_alerted = {}
    svc._imap_alert_threshold = 3
    svc._imap_alert_cooldown = 3600
    svc._check_lock = threading.Lock()

    scripted_errors = [
        "IMAP 连接异常: EOF",
        "IMAP 连接异常: EOF",
        "IMAP 连接异常: EOF",
        "IMAP 连接异常: EOF",
        None,
    ]

    class FakeIMAPClient:
        def __init__(self, m_cfg):
            self.last_error = None
            self.last_fetch_stats = {}

        def fetch_unseen_emails(self, max_count=10, since_days=7, is_processed_fn=None):
            self.last_error = scripted_errors.pop(0)
            return []

        def disconnect(self):
            pass

    monkeypatch.setattr(service_mod, "IMAPClient", FakeIMAPClient)

    # 第 1、2 次失败不告警
    svc.check_all_mailboxes()
    svc.check_all_mailboxes()
    assert svc._mailbox_fail_counts["Gmail"] == 2
    assert len(svc.notifier.dual_calls) == 0

    # 第 3 次失败触发断联告警
    svc.check_all_mailboxes()
    assert svc._mailbox_fail_counts["Gmail"] == 3
    assert svc._mailbox_alerted["Gmail"] is True
    assert len(svc.notifier.dual_calls) == 1
    assert "【邮箱断联告警】Gmail" in svc.notifier.dual_calls[0]["title"]

    # 第 4 次失败在冷却期内不重复告警
    svc.check_all_mailboxes()
    assert svc._mailbox_fail_counts["Gmail"] == 4
    assert len(svc.notifier.dual_calls) == 1

    # 恢复后重置计数并发送恢复通知
    svc.check_all_mailboxes()
    assert svc._mailbox_fail_counts["Gmail"] == 0
    assert "Gmail" not in svc._mailbox_alerted
    assert "Gmail" not in svc._mailbox_last_errors
    assert len(svc.notifier.dual_calls) == 2
    assert "【邮箱已恢复】Gmail" in svc.notifier.dual_calls[1]["title"]


def test_imap_client_records_last_error_on_connect_failure(monkeypatch):
    """测试 IMAPClient 连接失败时记录 last_error 且 fetch_unseen_emails 返回空列表."""
    import imaplib
    from mail_assist.config import MailboxConfig
    from mail_assist.mail_client import IMAPClient

    def boom(*args, **kwargs):
        raise OSError("connection reset")

    monkeypatch.setattr(imaplib, "IMAP4_SSL", boom)
    client = IMAPClient(
        MailboxConfig(
            name="TestMail",
            type="imap",
            host="imap.example.com",
            port=993,
            ssl=True,
            username="u@example.com",
            password="pwd",
            enabled=True,
        )
    )
    assert client.connect() is False
    assert client.last_error and "connection reset" in client.last_error
    assert client.fetch_unseen_emails() == []
    assert client.last_error and "connection reset" in client.last_error


def test_imap_fetch_skips_processed_message_ids_and_tracks_remaining():
    """测试拉取未读时优先批量抓取 Message-ID 跳过已处理邮件，并准确统计剩余待扫数量."""
    from mail_assist.config import MailboxConfig
    from mail_assist.mail_client import IMAPClient

    def make_raw(msg_id: str, subject: str) -> bytes:
        return (
            f"From: sender@example.com\r\n"
            f"To: user@example.com\r\n"
            f"Subject: {subject}\r\n"
            f"Date: Fri, 27 Nov 2026 10:00:00 +0800\r\n"
            f"Message-ID: <{msg_id}>\r\n"
            f"Content-Type: text/plain; charset=\"utf-8\"\r\n\r\n"
            f"Body of {subject}\r\n"
        ).encode("utf-8")

    class FakeIMAPConn:
        def __init__(self):
            self.full_body_fetches = []

        def select(self, mailbox, readonly=True):
            return "OK", [b"5"]

        def search(self, charset, *criteria):
            return "OK", [b"1 2 3 4 5"]

        def fetch(self, msg_set, query):
            if "HEADER.FIELDS" in query:
                return "OK", [
                    (b"1 (BODY[HEADER.FIELDS (MESSAGE-ID)] {28}", b"Message-ID: <id_1@test>\r\n\r\n"),
                    b")",
                    (b"2 (BODY[HEADER.FIELDS (MESSAGE-ID)] {28}", b"Message-ID: <id_2@test>\r\n\r\n"),
                    b")",
                    (b"3 (BODY[HEADER.FIELDS (MESSAGE-ID)] {28}", b"Message-ID: <id_3@test>\r\n\r\n"),
                    b")",
                    (b"4 (BODY[HEADER.FIELDS (MESSAGE-ID)] {28}", b"Message-ID: <id_4@test>\r\n\r\n"),
                    b")",
                    (b"5 (BODY[HEADER.FIELDS (MESSAGE-ID)] {28}", b"Message-ID: <id_5@test>\r\n\r\n"),
                    b")",
                ]
            self.full_body_fetches.append(msg_set)
            seq = msg_set.decode()
            return "OK", [(b"%s (BODY[] {100}" % msg_set, make_raw(f"id_{seq}@test", f"Mail {seq}")), b")"]

        def close(self):
            pass

        def logout(self):
            pass

    client = IMAPClient(
        MailboxConfig(
            name="Gmail",
            type="imap",
            host="imap.gmail.com",
            port=993,
            ssl=True,
            username="u@gmail.com",
            password="pwd",
            enabled=True,
        )
    )
    fake_conn = FakeIMAPConn()
    client._conn = fake_conn

    processed_ids = {"id_4@test", "id_5@test"}
    emails = client.fetch_unseen_emails(
        max_count=2,
        since_days=7,
        is_processed_fn=lambda mid: mid in processed_ids,
    )

    assert fake_conn.full_body_fetches == [b"2", b"3"]
    assert [e.message_id for e in emails] == ["id_2@test", "id_3@test"]
    assert client.last_fetch_stats == {
        "total_unseen": 5,
        "skipped_processed": 2,
        "fetched_new": 2,
        "remaining_unprocessed": 1,
    }


def test_cmd_check_sends_completion_summary_with_remaining_count():
    """测试 /check 执行完毕后会推送包含剩余待扫数量与切回 /days 提示的汇总."""
    import time
    from mail_assist.command_handler import CommandHandler
    from mail_assist.notifier import BaseNotifier

    class DummyNotifier(BaseNotifier):
        def __init__(self):
            self.dual_calls = []

        def send_dual_notification(self, title, summary, details, markdown_content, url=None, btntxt="查看详情"):
            self.dual_calls.append({
                "title": title,
                "summary": summary,
                "details": details,
                "markdown": markdown_content,
            })
            return True

    class DummyService:
        def __init__(self, scripted_results):
            self.notifier = DummyNotifier()
            self._scripted = scripted_results

        def check_all_mailboxes(self):
            return self._scripted.pop(0)

    scripted = [
        [{
            "mailbox": "Gmail",
            "since_days": 11,
            "total_unseen": 128,
            "skipped_processed": 103,
            "fetched_new": 10,
            "processed_new": 10,
            "notified": 2,
            "remaining_unprocessed": 15,
            "error": None,
            "elapsed_sec": 4.2,
        }],
        [{
            "mailbox": "Gmail",
            "since_days": 11,
            "total_unseen": 128,
            "skipped_processed": 113,
            "fetched_new": 15,
            "processed_new": 15,
            "notified": 1,
            "remaining_unprocessed": 0,
            "error": None,
            "elapsed_sec": 3.1,
        }],
    ]
    svc = DummyService(scripted)
    handler = CommandHandler(svc)

    ack1 = handler._cmd_check()
    assert "已立即触发邮箱检查" in ack1
    for _ in range(50):
        if len(svc.notifier.dual_calls) >= 1:
            break
        time.sleep(0.02)
    assert len(svc.notifier.dual_calls) == 1
    assert "还有 15 封历史未读待补扫" in svc.notifier.dual_calls[0]["markdown"]

    handler._cmd_check()
    for _ in range(50):
        if len(svc.notifier.dual_calls) >= 2:
            break
        time.sleep(0.02)
    assert len(svc.notifier.dual_calls) == 2
    assert "已全部扫描完毕" in svc.notifier.dual_calls[1]["markdown"]
    assert "/days" in svc.notifier.dual_calls[1]["markdown"]


def test_llm_model_status_displays_resolved_model_and_dual_efforts(monkeypatch):
    """测试 MailAssist 的 /llm model 与 /status 显示实际模型及邮件直连/论文 Agent 双推理深度."""
    from types import SimpleNamespace
    from mail_assist.command_handler import CommandHandler
    from mail_assist.config import LLMConfig
    from mail_assist.llm_client import LLMClient

    gw_settings = {
        "backend": "openai-compatible",
        "base_url": "https://api.example.com/v1",
        "default_model": "gemini-4-hydrogen",
        "direct_effort": "medium",
        "agent_effort": "high",
        "models": ["gemini-4-hydrogen", "gemini-3.8-flash"],
    }
    llm_cfg = LLMConfig(
        base_url="http://127.0.0.1:18890/v1",
        agent_base_url="http://127.0.0.1:18890/agent/v1",
        api_key="test-key",
        model="default",
    )
    client = LLMClient(llm_cfg)
    monkeypatch.setattr(client, "fetch_gateway_settings", lambda: gw_settings)
    monkeypatch.setattr(client, "test_model", lambda m: (True, "0.39s"))

    svc = SimpleNamespace(
        llm=client,
        cfg=SimpleNamespace(
            app=SimpleNamespace(quiet_hours="off", poll_interval=180, since_days=7, scholar_score_threshold=65),
            mailboxes=[],
            user_profile=SimpleNamespace(keywords=["CXL", "PIM"]),
        ),
    )
    handler = CommandHandler(svc)

    board = handler.handle_command("/llm model")
    assert "OpenAI 兼容 API (`api.example.com`)" in board
    assert "`gemini-4-hydrogen` (跟随全局 `default`)" in board
    assert "邮件直连 `medium` (`/v1`) · 论文研读 `high` (Agent `/agent/v1`)" in board
    assert "http://127.0.0.1:18890/agent/v1" in board
    assert "• `gemini-4-hydrogen` (当前)" in board

    status = handler.handle_command("/status")
    assert "`gemini-4-hydrogen` (跟随全局 `default`)" in status
    assert "Effort: 邮件 `medium` / 论文 `high`" in status


def test_task_email_failure_retains_pending_and_retries_on_recovery(tmp_path):
    """测试普通事务邮件在 LLM 异常时不记为已处理、写入待重试队列，LLM 恢复后自动补评推送."""
    from types import SimpleNamespace
    from mail_assist.agent import TaskAgent, TaskAnalysisResult
    from mail_assist.parser import ParsedEmail
    from mail_assist.service import MailAssistService
    from mail_assist.storage import Storage

    storage = Storage(str(tmp_path / "retry_mail.db"))
    pushed = []
    alerts = []

    class FlakyLLM:
        def __init__(self):
            self.fail = True
            self.last_error = None
            self.config = SimpleNamespace(model="default")

        def is_configured(self):
            return True

        def chat_json(self, system_prompt, user_prompt, *, agent=False):
            if self.fail:
                self.last_error = "502 gateway down"
                return None
            self.last_error = None
            return {
                "importance_score": 4,
                "urgency": "high",
                "action_required": True,
                "action_summary": "请在周五前确认审稿意见",
                "deadline": "2026-12-04",
                "reason": "导师转发的重要事务",
                "need_notify": True,
            }

    class DummyNotifier:
        def send_dual_notification(self, **kwargs):
            pushed.append(kwargs["title"])
            return True

        def send_alert(self, **kwargs):
            alerts.append(kwargs["title"])
            return True

    flaky_llm = FlakyLLM()
    svc = MailAssistService.__new__(MailAssistService)
    svc.storage = storage
    svc.llm = flaky_llm
    svc.task_agent = TaskAgent(flaky_llm, min_score_threshold=3)
    svc.notifier = DummyNotifier()
    svc.cfg = SimpleNamespace(app=SimpleNamespace(quiet_hours="off"))
    svc._last_process_failed = False

    email = ParsedEmail(
        message_id="<msg-retry-001@example.com>",
        subject="项目进度确认",
        sender="advisor@uni.edu",
        date_str="2026-11-30 17:00:00",
        text_content="请在周五前反馈实验结果。",
        html_content="",
    )

    # 1. LLM 异常：不写入 processed_emails、进入 pending_emails、发送告警
    assert svc.process_email("Gmail", email) is False
    assert svc._last_process_failed is True
    assert not storage.is_email_processed(email.message_id)
    assert storage.is_email_tracked(email.message_id)
    assert storage.get_pending_email_count() == 1
    assert len(pushed) == 0
    assert len(alerts) == 1

    # 2. LLM 恢复：自动重试成功、推送通知、写入 processed_emails 并清空 pending_emails
    flaky_llm.fail = False
    res = svc.retry_pending_emails(force=True)
    assert res["succeeded"] == 1
    assert res["remaining"] == 0
    assert storage.is_email_processed(email.message_id)
    assert len(pushed) == 1
