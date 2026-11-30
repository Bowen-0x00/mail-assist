"""微信交互指令处理器与动态配置热调整模块."""

import re
import threading
import yaml
from typing import Dict, Any, Optional, Tuple
from loguru import logger
from .config import is_in_quiet_hours


class CommandHandler:
    """处理用户在微信对话框中输入的控制指令并执行热调参."""

    def __init__(self, service):
        self.service = service

    def handle_command(self, text: str, from_user: str = "@all") -> str:
        """解析并执行微信指令，返回回复文本."""
        cmd = text.strip()
        logger.info(f"[Command] 收到微信控制指令: {cmd}")

        # 1. 帮助指令
        if cmd.lower() in ("/help", "help", "帮助", "?", "？"):
            return self._cmd_help()

        # 2. 状态查询
        if cmd.lower() in ("/status", "status", "状态"):
            return self._cmd_status()

        # 2.5 AI 深度追问: /llm <问题> 或 /llm last <问题> 或 /llm history
        if cmd.lower().startswith(("/llm", "／llm")):
            llm_text = cmd[4:].strip() if len(cmd) > 4 else ""
            return self._cmd_chat_llm(llm_text, from_user)

        # 2.8 热更新知乎 Cookie (跨应用同步): /cookie <新Cookie>
        m_cookie = re.match(r'^(?:/cookie|cookie|更新知乎)\s*(.+)$', cmd, re.IGNORECASE | re.DOTALL)
        if m_cookie:
            return self._cmd_update_cookie(m_cookie.group(1).strip())
        # 3. 立即检查邮件
        if cmd.lower() in ("/check", "check", "查邮件", "立即检查"):
            return self._cmd_check()

        # 4. 免打扰/夜间休眠时段设置: /quiet 23:00-09:00 或 /quiet off 或 休眠 23:00-09:00
        m_quiet = re.match(r'^(?:/quiet|quiet|/sleep|sleep|休眠)\s*(.+)$', cmd, re.IGNORECASE)
        if m_quiet:
            val = m_quiet.group(1).strip()
            return self._cmd_set_quiet_hours(val)

        # 5. 指定单个邮箱的抓取天数: /days Gmail 3 或 范围 QQ 7
        m_days_spec = re.match(r'^(?:/days|days|范围)\s+([\w\u4e00-\u9fa5]+)\s+(\d+)$', cmd, re.IGNORECASE)
        if m_days_spec:
            box_name = m_days_spec.group(1).strip()
            days = int(m_days_spec.group(2))
            return self._cmd_set_mailbox_days(box_name, days)

        # 6. 全局调整抓取天数范围: /days 3 或 范围 3
        m_days = re.match(r'^(?:/days|days|范围)\s*(\d+)$', cmd, re.IGNORECASE)
        if m_days:
            days = int(m_days.group(1))
            return self._cmd_set_days(days)

        # 7. 调整轮询频率: /interval 60 或 频率 60
        m_interval = re.match(r'^(?:/interval|interval|频率)\s*(\d+)$', cmd, re.IGNORECASE)
        if m_interval:
            interval = int(m_interval.group(1))
            return self._cmd_set_interval(interval)

        # 8. 调整论文阈值: /score 75 或 阈值 75
        m_score = re.match(r'^(?:/score|score|阈值)\s*(\d+)$', cmd, re.IGNORECASE)
        if m_score:
            score = int(m_score.group(1))
            return self._cmd_set_score(score)

        # 9. 添加学术关键词: /addkw 关键词 或 添加关键词 关键词
        m_addkw = re.match(r'^(?:/addkw|addkw|添加关键词)\s*(.+)$', cmd, re.IGNORECASE)
        if m_addkw:
            kw = m_addkw.group(1).strip()
            return self._cmd_add_keyword(kw)

        # 10. 删除学术关键词: /delkw 关键词 或 删除关键词 关键词
        m_delkw = re.match(r'^(?:/delkw|delkw|删除关键词)\s*(.+)$', cmd, re.IGNORECASE)
        if m_delkw:
            kw = m_delkw.group(1).strip()
            return self._cmd_del_keyword(kw)

        # 未识别指令
        return (
            f"❓ 未识别的指令: `{cmd}`\n\n"
            f"输入 `/help` 查看支持的快捷调参指令，如 `/check`、`/quiet 23:00-09:00`、`/days Gmail 3`。"
        )

    def _cmd_help(self) -> str:
        return """📖 **MailAssist 快捷指令手册**
━━━━━━━━━━━━━━━━━━
🔹 **AI 深度追问与多轮对话**:
• `/llm <问题>`: 对最新收到的重要邮件/学术论文展开深度追问
• `/llm last <问题>`: 追问最新一条邮件
• `/llm <ID> <问题>`: 追问指定 ID 邮件 (如 `/llm 5 ...`)
• `/llm history`: 查看最新邮件概况与已有追问历史
• `/llm model`: 查看大模型连接状态与推荐模型列表
• `/llm model <模型名称>`: 切换当前大模型 (如 `/llm model gemini-3.8-flash`)
🔹 **服务与检查**:
• `/check` 或 `查邮件`: 立即触发一次全邮箱检查
• `/status` 或 `状态`: 查看当前配置、免打扰与各邮箱范围

🔹 **免打扰休眠设置 (夜间不打扰)**:
• `/quiet 23:00-09:00`: 设置夜间休眠时段 (在此期间静默不推送)
• `/quiet off`: 关闭免打扰，全天候实时推送

🔹 **抓取范围与频率调参**:
• `/days <天数>`: 全局修改抓取天数 (如 `/days 7`)
• `/days <邮箱名> <天数>`: 单独为指定邮箱设置天数 (如 `/days Gmail 3` 或 `/days QQ 7`)
• `/interval <秒数>`: 修改轮询频率 (如 `/interval 60`)
• `/score <分数>`: 修改学术论文推荐阈值 (如 `/score 75`)

🔹 **研究画像管理**:
• `/addkw <关键词>`: 新增关注关键词
• `/delkw <关键词>`: 移除关注关键词

🔹 **知乎爬虫凭据热更新 (跨应用共享)**:
• `/cookie <新Cookie>`: 微信直接热更新知乎 Cookie，免登服务器！"""
    def _cmd_status(self) -> str:
        cfg = self.service.cfg
        quiet_status = "休眠静默中 🌙" if is_in_quiet_hours(cfg.app.quiet_hours) else "活跃监控中 🟢"

        # 组装各邮箱状态与抓取范围
        box_lines = []
        fail_counts = getattr(self.service, "_mailbox_fail_counts", {})
        last_errors = getattr(self.service, "_mailbox_last_errors", {})
        for m in cfg.mailboxes:
            fail_cnt = fail_counts.get(m.name, 0)
            last_err = last_errors.get(m.name, "")
            if m.enabled and fail_cnt > 0:
                status_tag = f"🔴异常(连续{fail_cnt}次): {last_err[:45]}"
            else:
                status_tag = "✅已启用" if m.enabled else "⚪未启用"
            days_tag = f"最近 {m.since_days} 天" if m.since_days else f"默认 {cfg.app.since_days} 天"
            box_lines.append(f"  • {m.name}: {days_tag} ({status_tag})")
        boxes_text = "\n".join(box_lines) or "无"

        keywords_preview = "、".join(cfg.user_profile.keywords[:6])
        if len(cfg.user_profile.keywords) > 6:
            keywords_preview += f" 等共 {len(cfg.user_profile.keywords)} 个"

        # 1. 实时探测大模型健康状态
        llm_model = self.service.llm.config.model
        llm_ok, llm_cost = self.service.llm.test_model(llm_model)
        llm_info = self._get_llm_runtime_info(llm_model)
        llm_badge = f"🟢 连通正常 (耗时: {llm_cost})" if llm_ok else f"🔴 异常 ({llm_cost})"

        # 2. 实时探测知乎 Cookie 状态 (跨应用检查)
        cookie_desc = "⚪ 未配置"
        import requests
        import os
        for cp in ["../social_radar/config/config.yaml", "/root/social_radar/config/config.yaml"]:
            if os.path.exists(cp):
                try:
                    with open(cp, "r", encoding="utf-8") as f:
                        cand_cfg = yaml.safe_load(f) or {}
                    c_val = cand_cfg.get("zhihu", {}).get("cookie", "")
                    if c_val:
                        headers = {
                            "accept": "*/*",
                            "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                            "cookie": c_val
                        }
                        r = requests.get("https://www.zhihu.com/api/v4/me?include=is_realname", headers=headers, timeout=5)
                        if r.status_code == 200:
                            u_name = r.json().get("name", "")
                            cookie_desc = f"🟢 正常生效 (账号: {u_name or '已登录'})"
                        else:
                            cookie_desc = f"🔴 凭据失效 (HTTP {r.status_code})"
                        break
                except Exception as e:
                    cookie_desc = f"⚠️ 探测超时 ({str(e)[:30]})"

        storage = getattr(self.service, "storage", None)
        pending_cnt = storage.get_pending_email_count() if (storage and hasattr(storage, "get_pending_email_count")) else 0
        pending_desc = f"**{pending_cnt}** 封 (等待 LLM 恢复自动补评)" if pending_cnt else "0 封 (队列清空)"

        return f"""📊 **MailAssist 当前运行状态看板**
━━━━━━━━━━━━━━━━━━
🟢 **服务状态**: 24/7 守护运行中
🤖 **大模型引擎**: {llm_info['model_display']} ({llm_info['effort_short']}) -> {llm_badge}
⏳ **待重试队列**: {pending_desc}
🍪 **知乎抓取凭据**: {cookie_desc}
🌙 **免打扰时段**: `{cfg.app.quiet_hours}` ({quiet_status})
⏰ **全局轮询周期**: 每 {cfg.app.poll_interval} 秒 (约 {cfg.app.poll_interval // 60} 分钟)
🎯 **论文推送阈值**: {cfg.app.scholar_score_threshold} 分

📬 **各邮箱监控与检索范围**:
{boxes_text}

🏷️ **核心关键词**: {keywords_preview}
💡 提示:
• 发送 `/llm model` 可切换/测试其他模型
• 发送 `/cookie <新Cookie>` 可热更知乎凭据"""
    def _cmd_chat_llm(self, llm_text: str, from_user: str) -> str:
        """处理针对邮件/学术论文的 /llm 追问."""
        parts = llm_text.split(maxsplit=1)
        if not parts:
            return (
                "💡 **MailAssist AI 深度追问指南**\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "• `/llm <问题>`: 对最新收到的重要邮件/学术论文展开深度追问\n"
                "• `/llm last <问题>`: 追问最新一条邮件\n"
                "• `/llm <ID> <问题>`: 追问指定邮件/论文\n"
                "• `/llm history`: 查看最新邮件概况与已有追问历史"
            )

        first_token = parts[0].strip().lower()
        if first_token in ("model", "models", "模型"):
            model_arg = parts[1].strip() if len(parts) > 1 else ""
            return self._cmd_llm_model(model_arg)

        is_id_token = (
            bool(re.match(r'^[a-zA-Z0-9_\.\-]+$', first_token))
            and len(first_token) >= 6
            and not any('\u4e00' <= c <= '\u9fff' for c in first_token)
        )
        if first_token in ("last", "latest") or is_id_token:
            target = first_token
            question = parts[1].strip() if len(parts) > 1 else ""
        else:
            target = "last"
            question = llm_text

        # 查找邮件/论文
        with self.service.storage._get_connection() as conn:
            row = None
            if target in ("last", "latest"):
                cur = conn.execute("SELECT 'papers' as item_source, paper_id as id, title as subject, authors as sender, relevance_score as score, analysis as summary, abstract as body_text, published_date, organization, key_authors, created_at FROM processed_papers WHERE is_notified = 1 ORDER BY created_at DESC LIMIT 1")
                row = cur.fetchone()
                if not row:
                    cur = conn.execute("SELECT 'papers' as item_source, paper_id as id, title as subject, authors as sender, relevance_score as score, analysis as summary, abstract as body_text, published_date, organization, key_authors, created_at FROM processed_papers ORDER BY created_at DESC LIMIT 1")
                    row = cur.fetchone()
                if not row:
                    cur = conn.execute("SELECT 'mail' as item_source, message_id as id, subject, sender, importance_score as score, summary, '' as body_text, date_str as published_date, '' as organization, '' as key_authors, processed_at as created_at FROM processed_emails WHERE is_notified = 1 ORDER BY processed_at DESC LIMIT 1")
                    row = cur.fetchone()
            else:
                cur = conn.execute("SELECT 'papers' as item_source, paper_id as id, title as subject, authors as sender, relevance_score as score, analysis as summary, abstract as body_text, published_date, organization, key_authors, created_at FROM processed_papers WHERE paper_id = ? OR paper_id LIKE ? OR title LIKE ? ORDER BY created_at DESC LIMIT 1", (target, f"%{target}%", f"%{target}%"))
                row = cur.fetchone()
                if not row:
                    cur = conn.execute("SELECT 'mail' as item_source, message_id as id, subject, sender, importance_score as score, summary, '' as body_text, date_str as published_date, '' as organization, '' as key_authors, processed_at as created_at FROM processed_emails WHERE message_id = ? OR message_id LIKE ? OR subject LIKE ? ORDER BY processed_at DESC LIMIT 1", (target, f"%{target}%", f"%{target}%"))
                    row = cur.fetchone()
        if not row:
            return f"❌ 未在邮件/论文库中找到相关记录 (查询目标: `{target}`)。\n请确认是否有已推送的重要邮件/论文，或发送 `/check` 立即检查！"

        item = dict(row)
        item_id = item["id"]
        subject = item.get("subject", "无主题邮件")
        sender = item.get("sender", "未知发件人/作者")
        score = item.get("score", 0)
        ai_summary = item.get("summary", "")
        org = item.get("organization") or ""
        key_authors = item.get("key_authors") or ""
        pub_date = item.get("published_date") or ""

        # 查看概况
        if not question or question.lower() == "history":
            hist = self.service.storage.get_chat_history(item_id) if hasattr(self.service.storage, "get_chat_history") else []
            extra_meta = []
            if org:
                extra_meta.append(f"🏛️ 单位/组: {org}")
            if key_authors:
                extra_meta.append(f"👑 领衔学者/大佬: {key_authors}")
            if pub_date:
                extra_meta.append(f"📅 时间: {pub_date}")
            meta_str = ("\n" + "\n".join(extra_meta)) if extra_meta else ""
            return (
                f"📬 **当前选中邮件/论文**\n"
                f"📌 《{subject}》\n"
                f"👤 来源: {sender} | 🔥 评分: {score}分{meta_str}\n"
                f"💡 AI摘要: {ai_summary}\n\n"
                f"💬 已有追问历史: {len(hist)} 条消息。\n"
                f"您可以发送：`/llm 您的追问问题` 与 AI 针对论文/邮件展开深入探讨！"
            )

        # 调用大模型执行对话
        hist = self.service.storage.get_chat_history(item_id) if hasattr(self.service.storage, "get_chat_history") else []
        context_parts = [
            f"【邮件/论文主题】: {subject}",
            f"【发件人/作者】: {sender}",
        ]
        if org:
            context_parts.append(f"【发文单位与课题组】: {org}")
        if key_authors:
            context_parts.append(f"【领衔学者/核心作者/大佬】: {key_authors}")
        if pub_date:
            context_parts.append(f"【发表/发布时间】: {pub_date}")
        context_parts.extend([
            f"【重要度/学术价值评分】: {score}分",
            f"【前期AI摘要与分析】:\n{ai_summary}",
            f"【邮件正文/论文摘要片段】:\n{item.get('body_text', '')[:5000]}"
        ])
        doc_context = "\n".join(context_parts)
        system_prompt = f"""你是一位专业的学术论文研读与邮件助理。
请基于以下由【MailAssist】分析的重要邮件或前沿学术论文内容，回答用户的追问。

--- 邮件/论文上下文 ---
{doc_context}
--- 结束 ---

回答要求：
1. 严格依据上述邮件/论文事实作答，深度分析技术创新点、实验结论或核心事项。
2. 语言条理清晰，层次分明，逻辑严密，适合企业微信或手机端阅读。
3. 控制在 500 字以内，避免冗长废话，突出要点。"""

        messages = [{"role": "system", "content": system_prompt}]
        for h in hist[-6:]:
            r = h.get("role", "user")
            c = h.get("content", "")
            if r in ("user", "assistant") and c:
                messages.append({"role": r, "content": c})
        messages.append({"role": "user", "content": question})

        try:
            ans = self.service.llm.chat_text(messages, agent=item["item_source"] == "papers")
            if hasattr(self.service.storage, "add_chat_message"):
                self.service.storage.add_chat_message(item_id, from_user, "user", question)
                self.service.storage.add_chat_message(item_id, from_user, "assistant", ans)
            return (
                f"🤖 **【MailAssist·学术与邮件答疑】**\n"
                f"📄 《{subject}》\n"
                f"❓ 问: {question}\n\n"
                f"💡 答:\n{ans}"
            )
        except Exception as e:
            return f"⚠️ 追问回答生成失败: {e}"
    def _get_llm_runtime_info(self, configured_model=None, gateway_settings=None):
        getter = getattr(self.service.llm, "get_runtime_model_info", None)
        if callable(getter):
            return getter(configured_model=configured_model, gateway_settings=gateway_settings)
        cfg_model = configured_model if configured_model is not None else getattr(self.service.llm.config, "model", "default")
        base_url = getattr(self.service.llm.config, "base_url", "")
        agent_base_url = getattr(self.service.llm.config, "agent_base_url", "")
        route = f"`{base_url}` (邮件直连) · `{agent_base_url}` (论文 Agent)" if agent_base_url else f"`{base_url}`"
        return {
            "configured_model": cfg_model,
            "effective_model": cfg_model,
            "gateway_default_model": None,
            "follows_default": cfg_model == "default",
            "channel_label": "共享网关 (未读取到上游通道)",
            "model_display": f"`{cfg_model}`",
            "effort_display": "未知 (网关未返回)",
            "effort_short": "Effort: 未知",
            "route_display": route,
            "models": [],
        }

    def _cmd_llm_model(self, model_arg: str) -> str:
        """处理 /llm model 查看状态或切换大模型指令."""
        if not model_arg or model_arg.lower() in ("status", "check", "list", "状态"):
            ok, cost_or_err = self.service.llm.test_model(self.service.llm.config.model)
            status_badge = f"🟢 连通正常 (响应耗时: {cost_or_err})" if ok else f"🔴 异常 ({cost_or_err})"
            info = self._get_llm_runtime_info(self.service.llm.config.model)
            models = info.get("models") or []
            if not models:
                try:
                    models = sorted(self.service.llm.available_models())
                except Exception:
                    models = []
            if models:
                effective = info.get("effective_model")
                model_list = "\n".join(
                    f"• `{name}` (当前)" if name == effective else f"• `{name}`"
                    for name in models
                )
            else:
                model_list = "模型目录暂不可用"

            return (
                "🤖 **MailAssist 大模型状态看板**\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"📡 当前通道: {info['channel_label']}\n"
                f"🤖 实际模型: {info['model_display']}\n"
                f"🧠 推理深度 (Effort): {info['effort_display']}\n"
                f"⚡ 实时连通性: {status_badge}\n"
                f"🌐 网关路由: {info['route_display']}\n\n"
                f"📋 **可用模型目录**:\n{model_list}\n\n"
                "💡 **切换模型命令**:\n"
                "• 独立指定：`/llm model <模型名称>`（如 `/llm model gemini-3.8-flash`）\n"
                "• 跟随全局：`/llm model default`"
            )

        target_model = model_arg.strip()
        logger.info(f"[MailAssist] 用户请求切换大模型至: {target_model}")

        ok, cost_or_err = self.service.llm.test_model(target_model)
        fetch_gw = getattr(self.service.llm, "fetch_gateway_settings", None)
        gw = fetch_gw() if callable(fetch_gw) else None
        if ok:
            old_model = self.service.llm.config.model
            old_info = self._get_llm_runtime_info(old_model, gateway_settings=gw)
            self.service.llm.config.model = target_model
            self._update_yaml_field("config/config.yaml", ["llm", "model"], target_model)
            new_info = self._get_llm_runtime_info(target_model, gateway_settings=gw)
            storage = getattr(self.service, "storage", None)
            pending_cnt = storage.get_pending_email_count() if (storage and hasattr(storage, "get_pending_email_count")) else 0
            retry_tip = ""
            if pending_cnt > 0 and hasattr(self.service, "retry_pending_emails"):
                threading.Thread(target=self.service.retry_pending_emails, kwargs={"force": True}, daemon=True).start()
                retry_tip = f"\n🔁 检测到 {pending_cnt} 封历史待补评邮件，已在后台自动触发重试！"
            return (
                "✅ **大模型切换成功！**\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"📡 当前通道: {new_info['channel_label']}\n"
                f"🔄 原模型: {old_info['model_display']}\n"
                f"🤖 新模型: {new_info['model_display']}\n"
                f"🧠 推理深度 (Effort): {new_info['effort_display']}\n"
                f"⚡ 连通性测试: 🟢 通过 (耗时: {cost_or_err})\n"
                f"💾 配置文件已持久化保存，后续邮件与论文分析将自动使用新模型！{retry_tip}"
            )
        else:
            cur_info = self._get_llm_runtime_info(self.service.llm.config.model, gateway_settings=gw)
            target_info = self._get_llm_runtime_info(target_model, gateway_settings=gw)
            return (
                "⚠️ **模型连通性测试失败！**\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"🎯 目标模型: {target_info['model_display']}\n"
                f"❌ 失败原因: {cost_or_err}\n\n"
                f"🛡️ 为保障邮件监控不中断，系统仍保持当前模型: {cur_info['model_display']}\n"
                "💡 建议：发送 `/llm model` 查看可用模型列表。"
            )

    def _cmd_update_cookie(self, new_cookie: str) -> str:
        """跨应用更新知乎 Cookie (同步更新 social_radar 与 wechat_obsidian)."""
        if len(new_cookie) < 30 or "z_c0" not in new_cookie:
            return "⚠️ Cookie 格式似乎不完整，请完整复制后重试。"

        import requests
        import os
        for p in ["../social_radar/config/config.yaml", "/root/social_radar/config/config.yaml", "../wechat_obsidian/config.yaml", "/root/wechat_obsidian/config.yaml"]:
            if os.path.exists(p):
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        c = yaml.safe_load(f) or {}
                    c.setdefault("zhihu", {})["cookie"] = new_cookie
                    with open(p, "w", encoding="utf-8") as f:
                        yaml.dump(c, f, allow_unicode=True, sort_keys=False)
                except Exception as e:
                    logger.warning(f"[MailAssist] 更新 {p} 异常: {e}")

        test_url = "https://www.zhihu.com/api/v4/me?include=is_realname"
        headers = {
            "accept": "*/*",
            "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "cookie": new_cookie
        }
        try:
            r = requests.get(test_url, headers=headers, timeout=10)
            if r.status_code == 200:
                name = r.json().get("name", "用户")
                return f"🎉 **知乎 Cookie 热更新成功！**\n\n- 账号: `{name}` (HTTP 200 OK)\n- 各系统凭据已同步更新。"
            return f"⚠️ Cookie 已写入，但知乎服务端验证返回 HTTP {r.status_code}，可能触发了滑块验证码。"
        except Exception as e:
            return f"⚠️ Cookie 已保存，但验证异常: {e}"

    def _cmd_check(self) -> str:
        import html
        import threading

        def _run_and_report():
            try:
                results = self.service.check_all_mailboxes()
                if not results:
                    self.service.notifier.send_dual_notification(
                        title="ℹ️ MailAssist 手动检查完成",
                        summary="当前未启用任何监控邮箱",
                        details="当前配置中没有已启用的邮箱，请检查 config/config.yaml。",
                        markdown_content="### ℹ️ MailAssist 手动检查完成\n当前配置中没有已启用的邮箱。",
                        url="https://mail.google.com",
                        btntxt="查看详情"
                    )
                    return

                total_new = sum(r.get("processed_new", 0) for r in results)
                total_notified = sum(r.get("notified", 0) for r in results)
                total_remaining = sum(r.get("remaining_unprocessed", 0) for r in results)
                total_elapsed = round(sum(r.get("elapsed_sec", 0.0) for r in results), 1)
                has_error = any(bool(r.get("error")) for r in results)

                md_lines = []
                detail_lines = []
                for r in results:
                    box = r.get("mailbox", "未知邮箱")
                    days = r.get("since_days")
                    days_txt = f"{days}天" if days else "全量"
                    if r.get("error"):
                        md_lines.append(f"- **{box}** ({days_txt}): 🔴 异常 `{r['error']}`")
                        detail_lines.append(
                            f"<b>{html.escape(box)}</b> ({days_txt}): 🔴 {html.escape(str(r['error'])[:80])}"
                        )
                    else:
                        md_lines.append(
                            f"- **{box}** ({days_txt}): 未读 {r.get('total_unseen', 0)} | "
                            f"跳过已处理 {r.get('skipped_processed', 0)} | "
                            f"新分析 {r.get('processed_new', 0)} | "
                            f"推送 {r.get('notified', 0)} | "
                            f"剩余待扫 {r.get('remaining_unprocessed', 0)}"
                        )
                        detail_lines.append(
                            f"<b>{html.escape(box)}</b> ({days_txt}): "
                            f"新分析 {r.get('processed_new', 0)} / 推送 {r.get('notified', 0)} / "
                            f"剩余 {r.get('remaining_unprocessed', 0)}"
                        )

                if has_error:
                    footer_md = "⚠️ 本轮存在异常邮箱，请查看上方错误详情。"
                    footer_html = "⚠️ 本轮存在异常，请检查邮箱/代理状态。"
                    title = "⚠️ MailAssist 手动检查完成(有异常)"
                elif total_remaining == 0:
                    footer_md = "✅ **当前检索范围内的未读邮件已全部扫描完毕，可以放心调整或切回 `/days`！**"
                    footer_html = "✅ 检索范围内已全部扫描完毕，可以放心切回 /days！"
                    title = "✅ MailAssist 手动检查完成"
                else:
                    footer_md = (
                        f"⏳ **当前范围内还有 {total_remaining} 封历史未读待补扫**，"
                        "后台轮询会自动继续推进，或可再次发送 `/check` 立即扫下一批。"
                    )
                    footer_html = f"⏳ 还有 {total_remaining} 封待补扫，后台将自动继续或再发 /check。"
                    title = "⏳ MailAssist 本批检查完成"

                md_content = (
                    f"### {title}\n"
                    f"**本轮耗时**: {total_elapsed}s | **新处理**: {total_new} 封 | **推送**: {total_notified} 条\n\n"
                    + "\n".join(md_lines)
                    + f"\n\n{footer_md}"
                )
                details = "<br/>".join(detail_lines) + f"<br/>{footer_html}"
                summary = f"新处理 {total_new} 封 | 推送 {total_notified} 条 | 剩余待扫 {total_remaining} 封"

                self.service.notifier.send_dual_notification(
                    title=title,
                    summary=summary,
                    details=details,
                    markdown_content=md_content,
                    url="https://mail.google.com",
                    btntxt="打开邮箱"
                )
            except Exception as e:
                logger.error(f"[Command] 手动 /check 后台执行异常: {e}")
                self.service.notifier.send_alert(
                    alert_key="mail_assist_manual_check_alert",
                    title="⚠️ 【手动 /check 执行异常】",
                    content=f"❌ 后台检查执行失败: {e}",
                    cooldown_seconds=60,
                    summary="手动 /check 执行失败"
                )

        threading.Thread(target=_run_and_report, daemon=True).start()
        return "🔍 **已立即触发邮箱检查**\n\n正在后台拉取并跳过已处理邮件，本轮全部完成后会立即推送统计结果与是否可切回 `/days` 的提示！"

    def _cmd_set_quiet_hours(self, val: str) -> str:
        clean_val = val.strip()
        if clean_val.lower() in ("off", "none", "false", "0", "关闭"):
            self.service.cfg.app.quiet_hours = "off"
            self._update_yaml_field("config/config.yaml", ["app", "quiet_hours"], "off")
            logger.info("[Command] 免打扰时段已关闭")
            return "✅ **免打扰休眠已关闭**\n\n系统将恢复全天候 24 小时即时推送。"

        # 简单校验格式 HH:MM-HH:MM
        if not re.match(r'^\d{1,2}:\d{2}\s*-\s*\d{1,2}:\d{2}$', clean_val):
            return "⚠️ 格式不正确！请使用 `HH:MM-HH:MM` 格式，例如 `/quiet 23:00-09:00`，或发送 `/quiet off` 关闭。"

        clean_val = re.sub(r'\s+', '', clean_val)
        old_val = self.service.cfg.app.quiet_hours
        self.service.cfg.app.quiet_hours = clean_val
        self._update_yaml_field("config/config.yaml", ["app", "quiet_hours"], clean_val)
        logger.info(f"[Command] 免打扰时段已更新: {old_val} -> {clean_val}")

        return (
            f"🌙 **夜间免打扰休眠时段已生效！**\n\n"
            f"时段: **{clean_val}**\n"
            f"在该时段内系统将静默记录邮件，绝不向您的手机发送任何弹窗提醒，保护您的休息！"
        )

    def _cmd_set_mailbox_days(self, box_name: str, days: int) -> str:
        matched = False
        target_m = None
        for m in self.service.cfg.mailboxes:
            if box_name.lower() in m.name.lower():
                m.since_days = days
                matched = True
                target_m = m
                break

        if not matched:
            valid_names = [m.name for m in self.service.cfg.mailboxes]
            return f"⚠️ 未找到名为 `{box_name}` 的邮箱。当前可用邮箱: {', '.join(valid_names)}"

        # 保存至 config.yaml
        self._update_mailbox_yaml(target_m.name, "since_days", days)
        logger.info(f"[Command] 邮箱 [{target_m.name}] 检索范围已设为: {days} 天")
        return f"✅ **邮箱 [{target_m.name}] 检索范围已更新**\n\n该邮箱将仅检索最近 **{days}** 天内的未读邮件 (已持久化保存)。"

    def _cmd_set_days(self, days: int) -> str:
        old_days = self.service.cfg.app.since_days
        self.service.cfg.app.since_days = days
        self._update_yaml_field("config/config.yaml", ["app", "since_days"], days)
        logger.info(f"[Command] 全局抓取范围已热调整: {old_days}天 -> {days}天")
        return f"✅ **全局抓取时间范围已修改**\n\n默认范围: 最近 **{days}** 天内的未读邮件 (配置已自动持久化保存)。"

    def _cmd_set_interval(self, interval: int) -> str:
        if interval < 10:
            return "⚠️ 轮询周期不能小于 10 秒，以防触发邮件服务商频控限制。"
        old_val = self.service.cfg.app.poll_interval
        self.service.cfg.app.poll_interval = interval
        self._update_yaml_field("config/config.yaml", ["app", "poll_interval"], interval)
        logger.info(f"[Command] 轮询周期已热调整: {old_val}秒 -> {interval}秒")
        return f"✅ **轮询周期已修改**\n\n新周期: 每 **{interval}** 秒检查一次邮箱 (配置已自动持久化保存)。"

    def _cmd_set_score(self, score: int) -> str:
        if not (0 <= score <= 100):
            return "⚠️ 论文评分阈值范围必须在 0 到 100 之间。"
        old_val = self.service.cfg.app.scholar_score_threshold
        self.service.cfg.app.scholar_score_threshold = score
        self.service.scholar_agent.score_threshold = score
        self._update_yaml_field("config/config.yaml", ["app", "scholar_score_threshold"], score)
        logger.info(f"[Command] 论文阈值已热调整: {old_val}分 -> {score}分")
        return f"✅ **学术论文推送阈值已修改**\n\n新阈值: **{score}** 分 (高于此分的论文才会推送到微信)。"

    def _cmd_add_keyword(self, kw: str) -> str:
        if not kw:
            return "⚠️ 关键词不能为空。"
        profile = self.service.cfg.user_profile
        if kw in profile.keywords:
            return f"ℹ️ 关键词 `{kw}` 已在关注列表中。"
        profile.keywords.append(kw)
        self._save_profile_keywords(profile.keywords)
        logger.info(f"[Command] 新增研究关键词: {kw}")
        return f"✅ **成功添加关键词**: `{kw}`\n\n当前关注关键词共 {len(profile.keywords)} 个。"

    def _cmd_del_keyword(self, kw: str) -> str:
        profile = self.service.cfg.user_profile
        if kw not in profile.keywords:
            return f"⚠️ 关键词 `{kw}` 不在现有列表中。"
        profile.keywords.remove(kw)
        self._save_profile_keywords(profile.keywords)
        logger.info(f"[Command] 删除研究关键词: {kw}")
        return f"✅ **成功移除关键词**: `{kw}`\n\n当前关注关键词共 {len(profile.keywords)} 个。"

    def _update_yaml_field(self, file_path: str, keys: list, value: Any):
        """持久化保存更新字段到 YAML 配置文件."""
        import os
        if not os.path.exists(file_path):
            return
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}

            cur = data
            for k in keys[:-1]:
                cur = cur.setdefault(k, {})
            cur[keys[-1]] = value

            with open(file_path, "w", encoding="utf-8") as f:
                yaml.dump(data, f, allow_unicode=True, sort_keys=False)
        except Exception as e:
            logger.error(f"[Command] 持久化更新配置异常 ({file_path}): {e}")

    def _update_mailbox_yaml(self, mailbox_name: str, key: str, value: Any):
        """更新指定邮箱的配置项到 config.yaml."""
        p = "config/config.yaml"
        import os
        if not os.path.exists(p):
            return
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            for m in data.get("mailboxes", []):
                if m.get("name") == mailbox_name:
                    m[key] = value
                    break
            with open(p, "w", encoding="utf-8") as f:
                yaml.dump(data, f, allow_unicode=True, sort_keys=False)
        except Exception as e:
            logger.error(f"[Command] 更新邮箱配置异常: {e}")

    def _save_profile_keywords(self, keywords: list):
        """持久化保存关键词到 user_profile.yaml."""
        p_path = "config/user_profile.yaml"
        import os
        if not os.path.exists(p_path):
            return
        try:
            with open(p_path, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            data["keywords"] = keywords
            with open(p_path, "w", encoding="utf-8") as f:
                yaml.dump(data, f, allow_unicode=True, sort_keys=False)
        except Exception as e:
            logger.error(f"[Command] 持久化更新用户画像异常: {e}")
