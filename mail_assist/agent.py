"""双轨智能分析 Agent (事务待办评估 + 学术论文阅读筛选)."""

import json
from typing import Dict, Any, Optional, List
from dataclasses import dataclass
from loguru import logger
from .config import UserProfile
from .llm_client import LLMClient
from .parser import ParsedEmail
from .scholar import PaperDetail


@dataclass
class TaskAnalysisResult:
    """普通邮件事务分析结果."""
    importance_score: int       # 1-5 分
    urgency: str                # low, medium, high
    action_required: bool       # 是否需要用户处理
    action_summary: str         # 需要用户做的具体动作
    deadline: Optional[str]     # 截止时间
    reason: str                 # 判定理由
    need_notify: bool           # 是否应当推送到微信


@dataclass
class ScholarAnalysisResult:
    """学术论文阅读评估结果."""
    paper_id: str
    title: str
    relevance_score: int        # 0-100 分
    core_contribution: str      # 核心贡献与创新点
    method_highlight: str       # 方法或架构亮点
    relevance_reason: str       # 与用户研究的关联或启发点
    tags: List[str]             # 核心标签
    need_notify: bool           # 是否应当推送到微信
    url: str
    pdf_url: Optional[str]
    published_date: str = ""    # 论文发表/发布时间 (如 2024-03-15)
    organization: str = ""      # 发文单位/机构 (如 清华大学 / 斯坦福大学 / Google DeepMind)
    research_group: str = ""    # 课题组/实验室 (如 PACMAN / DAWN Lab / CSAIL)
    key_authors: str = ""       # 核心领衔学者/大佬/通讯作者/导师

class TaskAgent:
    """日常与工作邮件事务分析 Agent."""

    def __init__(self, llm_client: LLMClient, min_score_threshold: int = 3):
        self.llm = llm_client
        self.min_score_threshold = min_score_threshold

    def analyze(self, email: ParsedEmail) -> TaskAnalysisResult:
        """分析邮件的重要度、时效性与待办事项."""
        # 1. 尝试大模型分析
        if self.llm.is_configured():
            res = self._analyze_with_llm(email)
            if res:
                return res

        # 2. 启发式规则兜底 (无大模型或大模型超时)
        return self._heuristic_analysis(email)

    def _analyze_with_llm(self, email: ParsedEmail) -> Optional[TaskAnalysisResult]:
        system_prompt = """你是一个顶级的高管与科研学者私人邮件助理。你的职责是帮用户过滤无关邮件，精准识别出【真正需要用户关注、决策或回复】的邮件。

请仔细阅读邮件发件人、主题与正文，按以下标准严格打分评估：
- 1分：纯垃圾、广告、营销推广、无效系统通知（绝不打扰用户）
- 2分：常规订阅、每周新闻快讯、一般知会（无需处理）
- 3分：正常业务沟通、日常工作协作、需要稍后浏览的常规信件
- 4分：重要待办、领导/导师/合作者邮件、会议邀请、账号账单待付款
- 5分：紧急突发事件、临近截止日的催促、涉及权限/安全的重大事务

请输出标准 JSON 格式，字段要求如下：
{
  "importance_score": 1到5的整数,
  "urgency": "low" 或 "medium" 或 "high",
  "action_required": true 或 false,
  "action_summary": "明确需要用户采取的一句话行动指南 (若无则填空字符串)",
  "deadline": "明确提取出的截止时间 (若无则为 null)",
  "reason": "简明扼要的判定理由",
  "need_notify": true 或 false (当 importance_score >= 3 且确实需要用户处理或知晓时为 true)
}"""

        # 截断正文，保留前 3000 字
        truncated_body = email.text_content[:3000] if email.text_content else "[无正文]"
        user_prompt = f"""发件人: {email.sender}
主题: {email.subject}
日期: {email.date_str}
附件列表: {', '.join(email.attachments) if email.attachments else '无'}

邮件正文内容:
{truncated_body}"""

        data = self.llm.chat_json(system_prompt, user_prompt)
        if not data:
            return None

        score = int(data.get("importance_score", 2))
        need_notify = bool(data.get("need_notify", score >= self.min_score_threshold))

        return TaskAnalysisResult(
            importance_score=score,
            urgency=str(data.get("urgency", "low")),
            action_required=bool(data.get("action_required", False)),
            action_summary=str(data.get("action_summary", "")),
            deadline=data.get("deadline"),
            reason=str(data.get("reason", "")),
            need_notify=need_notify
        )

    def _heuristic_analysis(self, email: ParsedEmail) -> TaskAnalysisResult:
        """基于关键词的简单规则分析 (兜底机制)."""
        combined = f"{email.subject} {email.text_content[:500]}".lower()
        urgent_words = ["紧急", "urgent", "asap", "催", "尽快", "逾期", "立即处理"]
        action_words = ["请确认", "请回复", "待审批", "签字", "会议邀请", "deadline", "截止时间", "验证码", "账单"]
        spam_words = ["unsubscribe", "退订", "促销", "双11", "特价", "优惠券", "广告"]

        if any(w in combined for w in spam_words) and not any(w in combined for w in action_words):
            return TaskAnalysisResult(1, "low", False, "", None, "检测为营销广告邮件", False)

        is_urgent = any(w in combined for w in urgent_words)
        has_action = any(w in combined for w in action_words)

        if is_urgent:
            return TaskAnalysisResult(5, "high", True, "邮件包含紧急字样，请及时查阅处理", None, "规则触发：包含高优先级紧急词", True)
        elif has_action:
            return TaskAnalysisResult(4, "medium", True, "邮件包含待办/会议/截止日提醒", None, "规则触发：包含待办操作词", True)

        return TaskAnalysisResult(2, "low", False, "", None, "常规通知，无需即时处理", False)


class ScholarAgent:
    """学术论文深度阅读与画像匹配 Agent."""

    def __init__(self, llm_client: LLMClient, user_profile: UserProfile, score_threshold: int = 65):
        self.llm = llm_client
        self.profile = user_profile
        self.score_threshold = score_threshold

    def evaluate_paper(self, paper: PaperDetail) -> ScholarAnalysisResult:
        """阅读并评估论文相关度与核心亮点."""
        # 强安全前置拦截：若为学者个人主页链接，直接静默拦截不打高分
        lower_url = (paper.url or "").lower()
        if paper.source == "profile" or "citations?user=" in lower_url or "/citations?" in lower_url:
            logger.info(f"[ScholarAgent] 拦截学者个人主页条目: {paper.title}")
            return ScholarAnalysisResult(
                paper_id=paper.paper_id,
                title=paper.title,
                relevance_score=10,
                core_contribution="该条目为学者个人主页或系统链接，非具体学术论文，已拦截。",
                method_highlight="无",
                relevance_reason="非学术论文，不予推送",
                tags=["学者主页", "已过滤"],
                need_notify=False,
                url=paper.url,
                pdf_url=paper.pdf_url
            )

        if self.llm.is_configured():
            res = self._evaluate_with_llm(paper)
            if res:
                return res

        return self._heuristic_evaluate(paper)
    def _evaluate_with_llm(self, paper: PaperDetail) -> Optional[ScholarAnalysisResult]:
        topics_desc = "\n".join([f"- {t}" for t in self.profile.research_topics])
        keywords_desc = ", ".join(self.profile.keywords)
        exclude_desc = "\n".join([f"- {e}" for e in self.profile.exclude_topics])

        system_prompt = f"""你是一位敏锐的顶尖科研导师与学术助手。请根据用户的研究兴趣画像，深度评估待选学术论文的相关度，并生成包含【单位、课题组、领衔大佬、时间】的精炼导读卡片。

【用户的核心研究方向】
{topics_desc}

【用户关注的关键词】
{keywords_desc}

【用户希望过滤/排除的方向】
{exclude_desc}

【打分与评估标准】
- 80-100分：与用户的核心方向高度契合，方法或思路对当前课题有直接启发，必读！
- 65-79分：相关领域前沿，存在技术借鉴意义或值得泛读。
- 0-64分：边缘相关或属于排除领域，无需打扰用户。

【过滤红线规范】
- 评估对象必须是【具体的学术研究论文】。
- 严禁向用户推荐【学者个人主页 / 导师主页 / 机构主页】！只要该条目为学者个人主页、主页链接 (包含 citations?user=)、会议征稿通知或快讯，必须一律判定为非论文：relevance_score 必须给出 0 到 15 分，need_notify 强制为 false。

请以严格的 JSON 格式输出如下字段：
{{
  "relevance_score": 0到100的整数分,
  "organization": "发文组织/高校/企业机构名称，如：清华大学、斯坦福大学、Google DeepMind、UC Berkeley、MIT 等（根据元数据、作者或正文首页推断）",
  "research_group": "发文课题组/实验室/团队名称，如：PACMAN 课题组、DAWN Lab、CSAIL、体系结构与系统实验室（若无法确定可简写所在院系或填无）",
  "key_authors": "核心作者/领衔学者/通讯作者/知名大佬（重点指出谁是业界或学界领军人物/PI/导师，并附带其学术头衔或知名贡献，如：Onur Mutlu (IEEE/ACM Fellow, 体系结构权威)、陈天奇 (CMU / TVM 作者)、David Patterson (图灵奖得主)、一作 xxx 等）",
  "published_date": "论文发布或发表日期，如 2024-03-15 或 2024年3月（优先提取标准发布时间）",
  "core_contribution": "1-2句话精炼提炼论文解决了什么新问题、提出了什么核心贡献",
  "method_highlight": "1句话概括核心技术方法、架构或数学机制",
  "relevance_reason": "说明为什么这篇论文与用户的研究方向相关，对用户有何启发",
  "tags": ["标签1", "标签2"],
  "need_notify": true 或 false (当 relevance_score >= {self.score_threshold} 时为 true)
}}"""

        text_to_read = paper.abstract
        if paper.pdf_snippet:
            text_to_read += f"\n\n【论文正文摘要导读 (Intro/Conclusion)】:\n{paper.pdf_snippet}"

        user_prompt = f"""论文标题: {paper.title}
作者列表: {', '.join(paper.authors) if paper.authors else '未指定'}
已知发布时间: {paper.published_date or '未知'}
已知发文机构: {paper.organization or '未在元数据中提供，请从正文首页/作者推断'}
来源: {paper.source}
链接: {paper.url}

论文摘要与正文导读 (包含首页作者单位与机构信息):
{text_to_read[:3800]}"""

        data = self.llm.chat_json(system_prompt, user_prompt)
        if not data:
            return None

        score = int(data.get("relevance_score", 50))
        need_notify = bool(data.get("need_notify", score >= self.score_threshold))

        org = str(data.get("organization", "")).strip() or (paper.organization or "未知机构")
        group = str(data.get("research_group", "")).strip() or (paper.research_group or "")
        pub_date = str(data.get("published_date", "")).strip() or (paper.published_date or "")
        
        key_authors = str(data.get("key_authors", "")).strip()
        if not key_authors:
            key_authors = paper.key_authors or (", ".join(paper.authors[:3]) if paper.authors else "未指定")

        return ScholarAnalysisResult(
            paper_id=paper.paper_id,
            title=paper.title,
            relevance_score=score,
            core_contribution=str(data.get("core_contribution", "")),
            method_highlight=str(data.get("method_highlight", "")),
            relevance_reason=str(data.get("relevance_reason", "")),
            tags=list(data.get("tags", [])),
            need_notify=need_notify,
            url=paper.url,
            pdf_url=paper.pdf_url,
            published_date=pub_date,
            organization=org,
            research_group=group,
            key_authors=key_authors
        )

    def _heuristic_evaluate(self, paper: PaperDetail) -> ScholarAnalysisResult:
        """基于关键词交集的启发式匹配兜底."""
        lower_url = (paper.url or "").lower()
        if paper.source == "profile" or "citations?user=" in lower_url:
            return ScholarAnalysisResult(
                paper_id=paper.paper_id,
                title=paper.title,
                relevance_score=10,
                core_contribution="学者个人主页，已拦截。",
                method_highlight="无",
                relevance_reason="非具体论文",
                tags=["学者主页", "已过滤"],
                need_notify=False,
                url=paper.url,
                pdf_url=paper.pdf_url,
                published_date="",
                organization="",
                research_group="",
                key_authors=""
            )

        content = f"{paper.title} {paper.abstract}".lower()
        matched_topics = [tp for tp in self.profile.research_topics if any(k.lower() in content for k in tp.split())]
        matched_keywords = [kw for kw in self.profile.keywords if kw.lower() in content]

        score = 40
        if matched_topics:
            score += 30
        if matched_keywords:
            score += min(len(matched_keywords) * 10, 30)

        need_notify = score >= self.score_threshold

        key_authors = paper.key_authors or ""
        if not key_authors and paper.authors:
            if len(paper.authors) == 1:
                key_authors = paper.authors[0]
            elif len(paper.authors) == 2:
                key_authors = f"{paper.authors[0]}, {paper.authors[1]}"
            else:
                key_authors = f"一作: {paper.authors[0]}, 资深作者/PI: {paper.authors[-1]}"

        return ScholarAnalysisResult(
            paper_id=paper.paper_id,
            title=paper.title,
            relevance_score=score,
            core_contribution=paper.abstract[:150] + ("..." if len(paper.abstract) > 150 else ""),
            method_highlight="基于关键词自动匹配",
            relevance_reason=f"匹配到关键词: {', '.join(matched_keywords)}" if matched_keywords else "常规学术推荐",
            tags=matched_keywords[:3],
            need_notify=need_notify,
            url=paper.url,
            pdf_url=paper.pdf_url,
            published_date=paper.published_date or "",
            organization=paper.organization or "未知机构",
            research_group=paper.research_group or "",
            key_authors=key_authors
        )
