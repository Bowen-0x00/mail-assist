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


def test_scholar_agent_organization_and_key_authors_heuristic():
    """测试 ScholarAgent 启发式评估对发文单位、课题组、领衔学者/大佬及时间的识别与输出."""
    from mail_assist.config import UserProfile
    from mail_assist.scholar import PaperDetail

    cfg = ConfigManager()
    llm = LLMClient(cfg.llm)
    profile = UserProfile(
        research_topics=["计算机体系结构", "AI 加速器"],
        keywords=["Near-Memory", "Accelerator", "CXL"],
        exclude_topics=[]
    )
    agent = ScholarAgent(llm, profile, score_threshold=65)

    paper = PaperDetail(
        paper_id="arxiv_2405.12345",
        title="CXL Near-Memory Computing Accelerator for LLMs",
        authors=["Alex Chen", "Bob Wang", "David Patterson"],
        source="arxiv",
        abstract="We design a CXL accelerator for Near-Memory computing in AI systems.",
        url="https://arxiv.org/abs/2405.12345",
        published_date="2024-05",
        organization="UC Berkeley",
        research_group="RISELab"
    )
    res = agent._heuristic_evaluate(paper)
    assert res.relevance_score >= 65
    assert res.need_notify
    assert res.organization == "UC Berkeley"
    assert res.research_group == "RISELab"
    assert res.published_date == "2024-05"
    assert "David Patterson" in res.key_authors
    assert "Alex Chen" in res.key_authors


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
