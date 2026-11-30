"""邮件监控与通知核心业务编排服务."""

import threading
import time
from typing import List, Optional, Dict, Any
from loguru import logger

from .config import ConfigManager, MailboxConfig
from .storage import Storage
from .notifier import WeChatNotifier, PushPlusNotifier, BaseNotifier
from .llm_client import LLMClient
from .mail_client import IMAPClient
from .scholar import ScholarFetcher
from .agent import TaskAgent, ScholarAgent, TaskAnalysisResult, ScholarAnalysisResult
from .parser import ParsedEmail, PaperItem
from .command_handler import CommandHandler

class MailAssistService:
    """系统业务主控制器."""

    def __init__(self, config_manager: ConfigManager):
        self.cfg = config_manager
        self.storage = Storage(self.cfg.app.db_path)
        
        if self.cfg.notify.channel == "pushplus":
            self.notifier = PushPlusNotifier(token=self.cfg.notify.pushplus_token)
        else:
            self.notifier = WeChatNotifier(
                corp_id=self.cfg.notify.corp_id,
                agent_id=self.cfg.notify.agent_id,
                corp_secret=self.cfg.notify.corp_secret,
                default_to_user=self.cfg.notify.to_user
            )

        self.llm = LLMClient(self.cfg.llm)
        self.task_agent = TaskAgent(self.llm, min_score_threshold=self.cfg.app.task_importance_threshold)
        self.scholar_agent = ScholarAgent(
            self.llm,
            self.cfg.user_profile,
            score_threshold=self.cfg.app.scholar_score_threshold
        )
        self.scholar_fetcher = ScholarFetcher(cache_dir=self.cfg.app.cache_dir, proxy=self.cfg.app.proxy)
        self._mailbox_fail_counts: Dict[str, int] = {}
        self._mailbox_last_errors: Dict[str, str] = {}
        self._mailbox_alerted: Dict[str, bool] = {}
        self._imap_alert_threshold: int = 3
        self._imap_alert_cooldown: int = 3600
        self._last_process_failed: bool = False
        self._check_lock = threading.Lock()
        self.cmd_handler = CommandHandler(self)
        self._start_command_server(port=8087)
    def process_email(self, mailbox_name: str, email: ParsedEmail, *, from_retry: bool = False) -> bool:
        """处理单封邮件的完整生命周期，返回是否发送了通知."""
        self._last_process_failed = False
        msg_id = email.message_id
        if self.storage.is_email_processed(msg_id):
            if from_retry and hasattr(self.storage, "remove_pending_email"):
                self.storage.remove_pending_email(msg_id)
            logger.debug(f"[{mailbox_name}] 邮件已处理过，跳过: {msg_id}")
            return False

        logger.info(f"[{mailbox_name}] 开始处理{'待重试' if from_retry else '新'}邮件: {email.subject[:40]} (发件人: {email.sender[:30]})")

        # 分流处理：学术推送 vs 日常事务
        if email.is_academic and email.papers:
            return self._handle_academic_email(mailbox_name, email)
        else:
            return self._handle_task_email(mailbox_name, email)

    def _handle_task_email(self, mailbox_name: str, email: ParsedEmail) -> bool:
        """处理日常事务/工作/通知邮件（LLM 失败时保留至待重试队列，不记为已处理）."""
        try:
            result: TaskAnalysisResult = self.task_agent.analyze(email)
        except Exception as error:
            self._last_process_failed = True
            logger.error(f"[{mailbox_name}] 事务邮件大模型分析失败，保留至待重试队列: {error}")
            retry_cnt = (
                self.storage.enqueue_pending_email(mailbox_name, email, category="task", error=str(error))
                if hasattr(self.storage, "enqueue_pending_email")
                else 1
            )
            pending_total = (
                self.storage.get_pending_email_count()
                if hasattr(self.storage, "get_pending_email_count")
                else 1
            )
            llm_info = self.llm.get_runtime_model_info() if hasattr(self.llm, "get_runtime_model_info") else None
            model_desc = llm_info["model_display"] if llm_info else f"`{self.llm.config.model}`"
            effort_desc = llm_info["effort_display"] if llm_info else "未知"
            self.notifier.send_alert(
                alert_key="mail_assist_llm_alert",
                title="⚠️ 【邮件助手 - 大模型异常告警】",
                content=(
                    f"🤖 实际模型: {model_desc}\n"
                    f"🧠 推理深度 (Effort): {effort_desc}\n"
                    f"❌ 错误详情: {error}\n\n"
                    f"📌 处理: 该封邮件未记入已处理，已保留至待重试队列（当前待重试: {pending_total} 封，第 {retry_cnt} 次记录），大模型恢复后将自动重新分析！\n"
                    "💡 建议: 在微信回复 `/llm model` 检查模型连通性，或回复 `/llm model <新模型>` 切换可用模型！"
                )
            )
            return False

        logger.info(f"[{mailbox_name}] 事务分析完成: 重要度 {result.importance_score}/5, 需通知={result.need_notify}")


        notified = False
        if result.need_notify:
            from .config import is_in_quiet_hours
            if is_in_quiet_hours(self.cfg.app.quiet_hours):
                logger.info(f"[{mailbox_name}] 当前处于夜间休眠免打扰时段 ({self.cfg.app.quiet_hours})，静默记录不发微信推送: {email.subject[:30]}")
            else:
                stars = "⭐" * result.importance_score
                urgency_txt = f"【{result.urgency.upper()}】" if result.urgency in ("high", "medium") else ""
                title = f"🔔 {urgency_txt}{email.subject[:35]}"
                summary = f"来源: {mailbox_name} | 时间: {email.date_str or '刚刚'}"
                
                # 1. 微信原生卡片内容 (HTML 格式)
                details = f"<b>发件人</b>: {email.sender[:45]}<br/>" \
                          f"<b>重要度</b>: {stars} ({result.importance_score}/5)<br/>"
                if result.deadline:
                    details += f"⏰ <b>截止时间</b>: {result.deadline}<br/>"
                if result.action_summary:
                    details += f"👉 <b>建议行动</b>: {result.action_summary}<br/>"
                details += f"<div class=\"highlight\">理由: {result.reason}</div>"

                # 2. 企微 Markdown 富文本内容 (Markdown 格式)
                deadline_info = f"\n> **⏰ 截止时间**: {result.deadline}" if result.deadline else ""
                action_info = f"\n> **👉 行动建议**: {result.action_summary}" if result.action_summary else ""
                # 记录数据库以获取唯一编号 ID
                email_id = self.storage.record_email(
                    message_id=email.message_id,
                    mailbox_name=mailbox_name,
                    subject=email.subject,
                    sender=email.sender,
                    date_str=email.date_str,
                    category="task",
                    importance_score=result.importance_score,
                    is_notified=False,
                    summary=result.action_summary or result.reason
                )

                md_content = f"""### 🔔 发现重要邮件待处理 [ID: {email_id}] {urgency_txt}
**来源**: {mailbox_name}
**发件人**: {email.sender}
**主　题**: {email.subject}
**重要度**: {stars} ({result.importance_score}/5)
{deadline_info}{action_info}
**判定理由**: {result.reason}
**时间**: {email.date_str or '刚刚'}

💬 追问提示: 回复 `/llm {email_id} 您的提问` 或 `/llm 您的提问` 展开多轮咨询"""

                mail_url = "https://mail.google.com" if "gmail" in mailbox_name.lower() else "https://mail.qq.com"
                notified = self.notifier.send_dual_notification(
                    title=f"🔔 邮件提醒 [ID:{email_id}]: {email.subject[:25]}",
                    summary=summary,
                    details=details + f"<br/><div class=\"gray\">💬 追问提示: 回复 /llm {email_id} 您的提问</div>",
                    markdown_content=md_content,
                    url=mail_url,
                    btntxt="打开邮箱"
                )
                if notified:
                    with self.storage._get_connection() as conn:
                        conn.execute("UPDATE processed_emails SET is_notified = 1 WHERE message_id = ?", (email.message_id,))
                        conn.commit()
            if hasattr(self.storage, "remove_pending_email"):
                self.storage.remove_pending_email(email.message_id)
            return notified
        # 写入数据库记录去重
        self.storage.record_email(
            message_id=email.message_id,
            mailbox_name=mailbox_name,
            subject=email.subject,
            sender=email.sender,
            date_str=email.date_str,
            category="task",
            importance_score=result.importance_score,
            is_notified=notified,
            summary=result.action_summary or result.reason
        )
        if hasattr(self.storage, "remove_pending_email"):
            self.storage.remove_pending_email(email.message_id)
        return notified

    def _handle_academic_email(self, mailbox_name: str, email: ParsedEmail) -> bool:
        """处理包含学术论文（Scholar / arXiv）的推送邮件."""
        logger.info(f"[{mailbox_name}] 检测到学术论文邮件，包含 {len(email.papers)} 篇待阅论文")
        
        notified_any = False
        failed_any = False
        last_paper_err = ""
        # 逐篇获取并阅读评估 (限制每次最多深度评估 5 篇，避免过载)
        for p_item in email.papers[:5]:
            if self.storage.is_paper_processed(p_item.paper_id):
                continue

            # 抓取详情与 PDF 导读
            detail = self.scholar_fetcher.get_paper_detail(
                paper_id=p_item.paper_id,
                title=p_item.title,
                source=p_item.source,
                url=p_item.url,
                pdf_url=p_item.pdf_url,
                snippet=p_item.snippet,
                authors=p_item.authors,
                published_date=p_item.published_date,
                organization=p_item.organization
            )
            # Agent 智能评估
            try:
                res: ScholarAnalysisResult = self.scholar_agent.evaluate_paper(detail)
            except Exception as error:
                failed_any = True
                last_paper_err = str(error)
                logger.error(f"[Paper] agent 分析失败，保留论文待重试: {error}")
                llm_info = self.llm.get_runtime_model_info() if hasattr(self.llm, "get_runtime_model_info") else None
                model_desc = llm_info["model_display"] if llm_info else f"`{self.llm.config.model}`"
                effort_desc = llm_info["effort_display"] if llm_info else "未知"
                self.notifier.send_alert(
                    alert_key="mail_assist_llm_alert",
                    title="⚠️ 【论文 agent 分析失败】",
                    content=f"🤖 实际模型: {model_desc}\n🧠 推理深度 (Effort): {effort_desc}\n❌ 错误: {error}\n📌 本轮未生成降级评分或推送，已保留至本地待重试队列，LLM 恢复后将自动补评！",
                )
                break
            logger.info(f"[Paper] 《{res.title[:30]}...》相关度评分: {res.relevance_score} (阈值: {self.cfg.app.scholar_score_threshold})")


            paper_notified = False
            org_display = res.organization or "未知机构"
            if res.research_group and res.research_group not in ("无", "未知", "未知课题组"):
                org_display = f"{org_display} · {res.research_group}"
            big_names = res.key_authors or (", ".join(detail.authors[:3]) if detail.authors else "未指定")
            pub_date = res.published_date or "近期"

            if res.need_notify:
                from .config import is_in_quiet_hours
                if is_in_quiet_hours(self.cfg.app.quiet_hours):
                    logger.info(f"[Paper] 当前处于夜间休眠免打扰时段 ({self.cfg.app.quiet_hours})，静默记录不发微信推送: {res.title[:30]}")
                else:
                    # 先记录入库以获得该论文在库中的唯一标识与记录
                    self.storage.record_paper(
                        paper_id=res.paper_id,
                        title=res.title,
                        authors=", ".join(detail.authors),
                        source=detail.source,
                        abstract=detail.abstract,
                        url=res.url,
                        pdf_url=res.pdf_url or "",
                        relevance_score=res.relevance_score,
                        is_notified=False,
                        analysis=f"{res.core_contribution} | {res.relevance_reason}",
                        published_date=pub_date,
                        organization=org_display,
                        key_authors=big_names
                    )

                    paper_ref = res.paper_id[:12]
                    title = f"📚 论文推荐({res.relevance_score}分) [ID:{paper_ref}]: {res.title[:25]}"
                    summary = f"🔥 {res.relevance_score}分 | {org_display} | {pub_date}"
                    details = (
                        f"<b>🏛️ 发文单位</b>: {org_display}<br/>"
                        f"<b>👑 领衔学者</b>: {big_names}<br/>"
                        f"<b>📅 发布时间</b>: {pub_date}<br/>"
                        f"<b>💡 核心贡献</b>: {res.core_contribution}<br/>"
                        f"<b>🛠️ 方法亮点</b>: {res.method_highlight}<br/>"
                        f"<b>🎯 启发价值</b>: {res.relevance_reason}"
                    )
                    if res.tags:
                        details += f"<br/><div class=\"gray\">标签: {' '.join(res.tags)}</div>"
                    details += f"<br/><div class=\"gray\">💬 追问提示: 回复 /llm {paper_ref} 您的提问 或 /llm 提问</div>"

                    tags_str = " ".join([f"`{t}`" for t in res.tags]) if res.tags else ""
                    links = f"[🔗 查看论文]({res.url})"
                    if res.pdf_url:
                        links += f" | [📄 下载 PDF]({res.pdf_url})"

                    md_content = f"""### 📚 发现高相关学术论文推荐 [ID: {paper_ref}]
**论文**: {res.title}
**匹配度**: 🔥 **{res.relevance_score} 分** {tags_str}
**发文单位**: 🏛️ {org_display}
**领衔学者**: 👑 {big_names}
**发布时间**: 📅 {pub_date}
> **💡 核心创新**: {res.core_contribution}
> **🛠️ 方法亮点**: {res.method_highlight}
> **🎯 与我启发**: {res.relevance_reason}

{links}

💬 追问提示: 回复 `/llm {paper_ref} 您的提问` 或 `/llm 您的提问` 展开深度探讨"""

                    target_url = res.pdf_url or res.url
                    paper_notified = self.notifier.send_dual_notification(
                        title=title,
                        summary=summary,
                        details=details,
                        markdown_content=md_content,
                        url=target_url,
                        btntxt="查阅论文"
                    )
                    if paper_notified:
                        notified_any = True
                        with self.storage._get_connection() as conn:
                            conn.execute("UPDATE processed_papers SET is_notified = 1 WHERE paper_id = ?", (res.paper_id,))
                            conn.commit()

            self.storage.record_paper(
                paper_id=res.paper_id,
                title=res.title,
                authors=", ".join(detail.authors),
                source=detail.source,
                abstract=detail.abstract,
                url=res.url,
                pdf_url=res.pdf_url or "",
                relevance_score=res.relevance_score,
                is_notified=paper_notified,
                analysis=f"{res.core_contribution} | {res.relevance_reason}",
                published_date=pub_date,
                organization=org_display,
                key_authors=big_names
            )

        # 记录邮件本身（若有论文分析失败则持久化至待重试队列，不标记邮件为已处理）
        if failed_any:
            self._last_process_failed = True
            if hasattr(self.storage, "enqueue_pending_email"):
                self.storage.enqueue_pending_email(mailbox_name, email, category="scholar", error=last_paper_err)
            return notified_any

        self.storage.record_email(
            message_id=email.message_id,
            mailbox_name=mailbox_name,
            subject=email.subject,
            sender=email.sender,
            date_str=email.date_str,
            category="scholar",
            importance_score=4 if notified_any else 2,
            is_notified=notified_any,
            summary=f"已阅读分析 {len(email.papers)} 篇论文"
        )
        if hasattr(self.storage, "remove_pending_email"):
            self.storage.remove_pending_email(email.message_id)
        return notified_any

    def _record_mailbox_check_result(self, m_cfg: MailboxConfig, error: Optional[str]):
        """追踪各邮箱连续连接/拉取状态，达阈值触发断联告警并在恢复时发送通知."""
        if error:
            count = self._mailbox_fail_counts.get(m_cfg.name, 0) + 1
            self._mailbox_fail_counts[m_cfg.name] = count
            self._mailbox_last_errors[m_cfg.name] = error
            if count >= self._imap_alert_threshold:
                proxy_desc = m_cfg.proxy or "直连"
                sent = self.notifier.send_alert(
                    alert_key=f"mail_assist_imap_alert:{m_cfg.name}",
                    title=f"⚠️ 【邮箱断联告警】{m_cfg.name}",
                    content=(
                        f"📬 邮箱: {m_cfg.name} ({m_cfg.host})\n"
                        f"🌐 代理: {proxy_desc}\n"
                        f"🔁 连续失败: {count} 次\n"
                        f"❌ 错误详情: {error}\n\n"
                        "💡 排查建议: 请检查本地代理节点 (mihomo) 是否可用，或确认邮箱 IMAP 授权码是否有效。"
                    ),
                    cooldown_seconds=self._imap_alert_cooldown,
                    summary=f"{m_cfg.name} 连续 {count} 次拉取失败"
                )
                if sent:
                    self._mailbox_alerted[m_cfg.name] = True
            return

        prev_count = self._mailbox_fail_counts.get(m_cfg.name, 0)
        was_alerted = self._mailbox_alerted.pop(m_cfg.name, False)
        self._mailbox_fail_counts[m_cfg.name] = 0
        self._mailbox_last_errors.pop(m_cfg.name, None)
        self.notifier.clear_alert_cooldown(f"mail_assist_imap_alert:{m_cfg.name}")
        if was_alerted:
            self.notifier.send_dual_notification(
                title=f"✅ 【邮箱已恢复】{m_cfg.name}",
                summary=f"已从连续 {prev_count} 次连接失败中恢复正常",
                details=(
                    f"<b>邮箱</b>: {m_cfg.name} ({m_cfg.host})<br/>"
                    "<b>状态</b>: IMAP 连接已恢复，继续正常监控未读邮件。"
                ),
                markdown_content=(
                    f"### ✅ 【邮箱连接已恢复】{m_cfg.name}\n"
                    f"**邮箱**: {m_cfg.name} (`{m_cfg.host}`)\n"
                    f"**状态**: 已从连续 {prev_count} 次连接异常中恢复，现已继续正常监控未读邮件。"
                ),
                url="https://mail.google.com",
                btntxt="打开邮箱"
            )

    def retry_pending_emails(self, force: bool = False, limit: int = 10) -> Dict[str, int]:
        """自动重试因 LLM 故障保留的待评估邮件（普通邮件与论文邮件统一处理，首次失败即熔断）."""
        if not hasattr(self.storage, "get_due_pending_emails"):
            return {"attempted": 0, "succeeded": 0, "failed": 0, "remaining": 0}
        pending = self.storage.get_due_pending_emails(limit=limit, force=force)
        if not pending:
            return {"attempted": 0, "succeeded": 0, "failed": 0, "remaining": self.storage.get_pending_email_count()}

        logger.info(f"[MailAssist] 开始自动重试 {len(pending)} 封待补评邮件...")
        attempted = 0
        succeeded = 0
        failed = 0
        for mailbox_name, mail in pending:
            attempted += 1
            self.process_email(mailbox_name, mail, from_retry=True)
            if self._last_process_failed:
                failed += 1
                logger.warning("[MailAssist] 待重试邮件依然遇到 LLM 异常，本轮熔断剩余队列，等待下轮恢复")
                break
            succeeded += 1
        remaining = self.storage.get_pending_email_count()
        if succeeded > 0:
            logger.info(f"[MailAssist] 自动补评完成: 成功 {succeeded}/{attempted} 封，队列剩余 {remaining} 封")
        return {"attempted": attempted, "succeeded": succeeded, "failed": failed, "remaining": remaining}

    def check_all_mailboxes(self, override_since_days: Optional[int] = None) -> List[Dict[str, Any]]:
        """遍历所有已启用的邮箱并拉取未读邮件，返回各邮箱执行统计."""
        active_boxes = [m for m in self.cfg.mailboxes if m.enabled]
        if not active_boxes:
            logger.warning("[MailAssist] 当前未启用任何邮箱，请在 config/config.yaml 中将 enabled 改为 true 并配置账号密码")
            return []

        results: List[Dict[str, Any]] = []
        with self._check_lock:
            retry_res = self.retry_pending_emails()
            llm_down_this_round = retry_res.get("failed", 0) > 0
            llm_obj = getattr(self, "llm", None)
            last_err = getattr(llm_obj, "last_error", None) or "LLM 通道暂不可用"
            is_tracked_fn = (
                self.storage.is_email_tracked
                if hasattr(self.storage, "is_email_tracked")
                else self.storage.is_email_processed
            )
            for m_cfg in active_boxes:
                since_days = override_since_days if override_since_days is not None else (
                    m_cfg.since_days if m_cfg.since_days is not None else self.cfg.app.since_days
                )
                date_desc = f"最近 {since_days} 天" if since_days else "全量历史"
                logger.info(f"[{m_cfg.name}] 正在检查未读邮件 (检索范围: {date_desc})...")
                t0 = time.monotonic()
                client = IMAPClient(m_cfg)
                try:
                    emails = client.fetch_unseen_emails(
                        max_count=self.cfg.app.max_fetch_emails_per_round,
                        since_days=since_days,
                        is_processed_fn=is_tracked_fn
                    )
                    self._record_mailbox_check_result(m_cfg, client.last_error)
                    processed_new = 0
                    notified_count = 0
                    for mail in emails:
                        if llm_down_this_round:
                            if not is_tracked_fn(mail.message_id) and hasattr(self.storage, "enqueue_pending_email"):
                                cat = "scholar" if (mail.is_academic and mail.papers) else "task"
                                self.storage.enqueue_pending_email(m_cfg.name, mail, category=cat, error=str(last_err))
                            continue
                        if not self.storage.is_email_processed(mail.message_id):
                            processed_new += 1
                        if self.process_email(m_cfg.name, mail):
                            notified_count += 1
                        if getattr(self, "_last_process_failed", False):
                            llm_down_this_round = True
                            last_err = getattr(getattr(self, "llm", None), "last_error", None) or last_err
                    stats = client.last_fetch_stats or {}
                    results.append({
                        "mailbox": m_cfg.name,
                        "since_days": since_days,
                        "total_unseen": stats.get("total_unseen", 0),
                        "skipped_processed": stats.get("skipped_processed", 0),
                        "fetched_new": len(emails),
                        "processed_new": processed_new,
                        "notified": notified_count,
                        "remaining_unprocessed": stats.get("remaining_unprocessed", 0),
                        "error": client.last_error,
                        "elapsed_sec": round(time.monotonic() - t0, 1),
                    })
                except Exception as e:
                    logger.error(f"[{m_cfg.name}] 检查邮箱流程异常: {e}")
                    self._record_mailbox_check_result(m_cfg, str(e))
                    results.append({
                        "mailbox": m_cfg.name,
                        "since_days": since_days,
                        "total_unseen": 0,
                        "skipped_processed": 0,
                        "fetched_new": 0,
                        "processed_new": 0,
                        "notified": 0,
                        "remaining_unprocessed": 0,
                        "error": str(e),
                        "elapsed_sec": round(time.monotonic() - t0, 1),
                    })
                finally:
                    client.disconnect()
        return results

    def send_startup_message(self):
        """发送服务启动与指令手册通知到微信."""
        active_boxes = [m.name for m in self.cfg.mailboxes if m.enabled]
        title = "🚀 MailAssist 邮件监控服务已就绪"
        summary = f"状态: 正常运行 (24/7 守护) | 活跃邮箱: {', '.join(active_boxes) or '无'}"
        
        llm_info = self.llm.get_runtime_model_info() if hasattr(self.llm, "get_runtime_model_info") else None
        model_label = llm_info["model_display"] if llm_info else f"`{self.cfg.llm.model}`"
        effort_label = llm_info["effort_display"] if llm_info else "未知"
        details_model = f"{llm_info['effective_model']} ({llm_info['effort_short']})" if llm_info else self.cfg.llm.model

        details = f"<b>检索范围</b>: 最近 {self.cfg.app.since_days} 天未读邮件<br/>" \
                  f"<b>免打扰时段</b>: {self.cfg.app.quiet_hours} (夜间静默不打扰)<br/>" \
                  f"<b>轮询周期</b>: 每 {self.cfg.app.poll_interval} 秒 (约 {self.cfg.app.poll_interval // 60} 分钟)<br/>" \
                  f"<b>论文阈值</b>: {self.cfg.app.scholar_score_threshold} 分及以上推送<br/>" \
                  f"<b>实际模型</b>: {details_model}<br/>" \
                  f"<div class=\"highlight\">💡 <b>微信快捷指令支持</b>:<br/>" \
                  f"• <code>/check</code> : 立即触发一次邮箱检查<br/>" \
                  f"• <code>/status</code> : 查看当前运行状态与配置<br/>" \
                  f"• <code>/quiet 23:00-09:00</code> : 设置夜间免打扰休眠时段<br/>" \
                  f"• <code>/quiet off</code> : 关闭免打扰，全天候即时推送<br/>" \
                  f"• <code>/days 3</code> : 修改全局抓取天数范围<br/>" \
                  f"• <code>/days Gmail 3</code> : 为单个邮箱单独设置天数<br/>" \
                  f"• <code>/interval 60</code> : 动态修改轮询频率(秒)<br/>" \
                  f"• <code>/score 75</code> : 动态修改论文推荐阈值<br/>" \
                  f"• <code>/help</code> : 查看完整指令手册</div>"

        md_content = f"""### 🚀 MailAssist 邮件监控服务已就绪！
**状态**: 🟢 正常运行中 (24/7 后台守护)
**活跃邮箱**: {', '.join(active_boxes) or '无'}
**检索范围**: 最近 {self.cfg.app.since_days} 天未读邮件
**免打扰时段**: `{self.cfg.app.quiet_hours}` (夜间静默不推送)
**轮询周期**: 每 {self.cfg.app.poll_interval} 秒 (约 {self.cfg.app.poll_interval // 60} 分钟)
**论文阈值**: {self.cfg.app.scholar_score_threshold} 分及以上推送
**实际模型**: {model_label}
**推理深度 (Effort)**: {effort_label}

> 💡 **微信快捷指令支持**：在此对话框回复以下命令可实时调参：
> - `/check` 或 `查邮件`：立即触发一次邮箱检查
> - `/status` 或 `状态`：查看当前配置与运行状态
> - `/quiet 23:00-09:00`：设置夜间免打扰休眠时段 (在此期间不弹窗)
> - `/quiet off`：关闭免打扰休眠时段
> - `/days <天数>`：动态调整抓取天数 (如 `/days 3` 或 `/days 30`)
> - `/days <邮箱名> <天数>`：单独为指定邮箱设置天数 (如 `/days Gmail 3`)
> - `/interval <秒数>`：动态调整检查频率 (如 `/interval 60`)
> - `/score <分数>`：动态调整论文推荐阈值 (如 `/score 75`)
> - `/help`：获取完整指令手册"""
        self.notifier.send_dual_notification(
            title=title,
            summary=summary,
            details=details,
            markdown_content=md_content,
            url="https://mail.google.com",
            btntxt="进入邮箱"
        )

    def _start_command_server(self, port: int = 8087):
        """在本地监听轻量 HTTP 端口以接收微信回调命令并执行."""
        import threading, json
        from urllib.parse import urlparse, parse_qs
        from http.server import HTTPServer, BaseHTTPRequestHandler

        service_ref = self

        class CmdHTTPHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                parsed = urlparse(self.path)
                params = parse_qs(parsed.query)
                cmd_text = params.get("cmd", [""])[0]
                if cmd_text:
                    reply = service_ref.cmd_handler.handle_command(cmd_text)
                    service_ref.notifier.send_dual_notification(
                        title="⚙️ MailAssist 指令执行结果",
                        summary="来自指令热调参",
                        details=reply.replace("\n", "<br/>"),
                        markdown_content=reply,
                        url="https://mail.google.com",
                        btntxt="查看状态"
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(reply.encode("utf-8"))
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"MailAssist Command Server Running")

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length).decode("utf-8", errors="replace")
                try:
                    data = json.loads(body)
                    cmd_text = data.get("command", "")
                    from_user = data.get("from_user", "@all")
                    reply = service_ref.cmd_handler.handle_command(cmd_text, from_user)
                    service_ref.notifier.send_dual_notification(
                        title="⚙️ MailAssist 指令执行结果",
                        summary="来自微信指令交互",
                        details=reply.replace("\n", "<br/>"),
                        markdown_content=reply,
                        url="https://mail.google.com",
                        btntxt="查看状态"
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({"code": 0, "reply": reply}, ensure_ascii=False).encode("utf-8"))
                except Exception as e:
                    self.send_response(500)
                    self.end_headers()
                    self.wfile.write(str(e).encode("utf-8"))

            def log_message(self, format, *args):
                pass

        def run_server():
            try:
                httpd = HTTPServer(("127.0.0.1", port), CmdHTTPHandler)
                logger.info(f"[Command] 本地指令交互服务已就绪: http://127.0.0.1:{port}")
                httpd.serve_forever()
            except Exception as e:
                logger.debug(f"[Command] 本地指令服务未启动 (可能已在运行): {e}")

        t = threading.Thread(target=run_server, daemon=True)
        t.start()

    def run_forever(self, interval_seconds: Optional[int] = None):
        """主循环调度服务."""
        # 启动时发送一次就绪通知与快捷指令提示
        try:
            self.send_startup_message()
        except Exception as e:
            logger.warning(f"[MailAssist] 发送启动提示失败: {e}")

        poll_interval = interval_seconds or self.cfg.app.poll_interval
        logger.info(f"[MailAssist] 启动后台监控守护服务 (全局轮询周期: {poll_interval} 秒)...")
        while True:
            try:
                self.check_all_mailboxes()
            except Exception as e:
                logger.error(f"[MailAssist] 轮询异常: {e}")
                self.notifier.send_alert(
                    alert_key="mail_assist_loop_alert",
                    title="⚠️ 【邮件助手轮询异常】",
                    content=f"❌ 主循环出现未预期异常: {e}\n📌 系统将在下一轮自动重试。",
                    cooldown_seconds=1800,
                    summary="MailAssist 主循环异常"
                )
            time.sleep(poll_interval)
