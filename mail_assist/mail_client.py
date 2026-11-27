"""IMAP 邮件客户端模块."""

import email
import re
import ssl
import imaplib
import urllib.parse
from typing import List, Optional, Tuple, Callable, Dict
from loguru import logger

try:
    import socks
except ImportError:
    socks = None

from .config import MailboxConfig
from .parser import EmailParser, ParsedEmail


class ProxiedIMAP4_SSL(imaplib.IMAP4_SSL):
    """支持 HTTP / SOCKS5 代理的 IMAP4_SSL 连接器."""

    def __init__(self, host: str, port: int, proxy_url: str, ssl_context: Optional[ssl.SSLContext] = None):
        self.proxy_url = proxy_url
        self.ssl_ctx = ssl_context or ssl.create_default_context()
        super().__init__(host, port, ssl_context=self.ssl_ctx)

    def _create_socket(self, timeout=None):
        if not socks:
            raise RuntimeError("使用代理需要安装 PySocks: pip install PySocks")
        p = urllib.parse.urlparse(self.proxy_url)
        ptype = socks.PROXY_TYPE_SOCKS5 if "socks" in (p.scheme or "").lower() else socks.PROXY_TYPE_HTTP
        sock = socks.socksocket()
        sock.set_proxy(ptype, p.hostname, p.port)
        sock.settimeout(timeout if timeout is not None else 20)
        sock.connect((self.host, self.port))
        return self.ssl_ctx.wrap_socket(sock, server_hostname=self.host)


class IMAPClient:
    """单个邮箱的 IMAP 连接与拉取器."""

    def __init__(self, config: MailboxConfig):
        self.config = config
        self._conn: Optional[imaplib.IMAP4] = None
        self.last_error: Optional[str] = None
        self.last_fetch_stats: Dict[str, int] = {}

    def connect(self) -> bool:
        """建立与 IMAP 服务器的连接并完成登录."""
        self.last_error = None
        try:
            if self.config.proxy:
                logger.info(f"[{self.config.name}] 通过指定代理连接: {self.config.proxy}")
                ctx = ssl.create_default_context()
                self._conn = ProxiedIMAP4_SSL(self.config.host, self.config.port, self.config.proxy, ssl_context=ctx)
            elif self.config.ssl:
                ctx = ssl.create_default_context()
                self._conn = imaplib.IMAP4_SSL(self.config.host, self.config.port, ssl_context=ctx)
            else:
                self._conn = imaplib.IMAP4(self.config.host, self.config.port)

            typ, data = self._conn.login(self.config.username, self.config.password)
            if typ != "OK":
                self.last_error = f"IMAP 登录失败: {data}"
                logger.error(f"[{self.config.name}] {self.last_error}")
                return False

            logger.info(f"[{self.config.name}] IMAP 连接并登录成功 ({self.config.username})")
            return True
        except Exception as e:
            self.last_error = f"IMAP 连接异常: {e}"
            logger.error(f"[{self.config.name}] {self.last_error}")
            self._conn = None
            return False

    def disconnect(self):
        """安全断开连接."""
        if self._conn:
            try:
                self._conn.close()
            except Exception:
                pass
            try:
                self._conn.logout()
            except Exception:
                pass
            self._conn = None

    def _fetch_message_id_map(self, msg_ids: List[bytes], chunk_size: int = 100) -> Dict[bytes, str]:
        """批量仅拉取 Message-ID 请求头，用于在下载正文前跳过已处理邮件."""
        result: Dict[bytes, str] = {}
        if not msg_ids or not self._conn:
            return result
        try:
            for i in range(0, len(msg_ids), chunk_size):
                chunk = msg_ids[i:i + chunk_size]
                id_set = b",".join(chunk)
                res_type, res_data = self._conn.fetch(id_set, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
                if res_type != "OK" or not res_data:
                    continue
                for item in res_data:
                    if not isinstance(item, tuple) or len(item) < 2:
                        continue
                    meta, hdr_bytes = item[0], item[1]
                    if not isinstance(meta, bytes) or not isinstance(hdr_bytes, bytes):
                        continue
                    m_seq = re.match(rb"^\s*(\d+)\b", meta)
                    if not m_seq:
                        continue
                    seq_bytes = m_seq.group(1)
                    raw_id = email.message_from_bytes(hdr_bytes).get("Message-ID")
                    if raw_id:
                        norm_id = raw_id.strip("<> \r\n\t")
                        if norm_id:
                            result[seq_bytes] = norm_id
        except Exception as e:
            logger.warning(f"[{self.config.name}] 批量拉取 Message-ID 头部失败，回退常规拉取: {e}")
            return {}
        return result

    def fetch_unseen_emails(
        self,
        max_count: int = 10,
        since_days: Optional[int] = 7,
        is_processed_fn: Optional[Callable[[str], bool]] = None
    ) -> List[ParsedEmail]:
        """拉取收件箱中的未读邮件 (支持配置最近 N 天与跳过已处理邮件)."""
        self.last_error = None
        self.last_fetch_stats = {
            "total_unseen": 0,
            "skipped_processed": 0,
            "fetched_new": 0,
            "remaining_unprocessed": 0,
        }
        if not self._conn:
            if not self.connect():
                return []

        parsed_list: List[ParsedEmail] = []
        try:
            # 选择收件箱 (采用 readonly=True 只读模式，严防修改邮件已读/未读状态)
            status, _ = self._conn.select("INBOX", readonly=True)
            if status != "OK":
                self.last_error = f"无法打开 INBOX: {status}"
                logger.warning(f"[{self.config.name}] {self.last_error}")
                return []

            # 检索未读邮件 (支持按天数范围过滤，大幅提升速度并忽略远古未读)
            if since_days and since_days > 0:
                from datetime import datetime, timedelta
                since_dt = datetime.now() - timedelta(days=since_days)
                months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
                since_str = f"{since_dt.day:02d}-{months[since_dt.month - 1]}-{since_dt.year}"
                typ, data = self._conn.search(None, "UNSEEN", f"SINCE {since_str}")
                date_hint = f"(最近 {since_days} 天内)"
            else:
                typ, data = self._conn.search(None, "UNSEEN")
                date_hint = "(全量未读)"

            if typ != "OK" or not data or not data[0]:
                logger.debug(f"[{self.config.name}] 没有新的未读邮件 {date_hint}")
                return []

            msg_ids = data[0].split()
            total_unseen = len(msg_ids)
            scan_ids = msg_ids[-500:]
            if is_processed_fn is not None:
                mid_to_msgid = self._fetch_message_id_map(scan_ids)
                skipped_processed = 0
                unprocessed_newest_first: List[bytes] = []
                for mid in reversed(scan_ids):
                    norm_id = mid_to_msgid.get(mid)
                    if norm_id and is_processed_fn(norm_id):
                        skipped_processed += 1
                        continue
                    unprocessed_newest_first.append(mid)
                selected = unprocessed_newest_first[:max_count]
                target_ids = list(reversed(selected))
                remaining_unprocessed = max(0, len(unprocessed_newest_first) - len(target_ids))
            else:
                target_ids = msg_ids[-max_count:]
                skipped_processed = 0
                remaining_unprocessed = max(0, total_unseen - len(target_ids))

            self.last_fetch_stats = {
                "total_unseen": total_unseen,
                "skipped_processed": skipped_processed,
                "fetched_new": len(target_ids),
                "remaining_unprocessed": remaining_unprocessed,
            }

            if not target_ids:
                logger.info(f"[{self.config.name}] 发现 {total_unseen} 封未读 {date_hint}，全部已处理过 (跳过 {skipped_processed} 封)")
                return []

            logger.info(
                f"[{self.config.name}] 发现 {total_unseen} 封未读 {date_hint} "
                f"(已处理跳过 {skipped_processed} 封)，拉取 {len(target_ids)} 封新邮件 (剩余待扫 {remaining_unprocessed} 封)"
            )
            for mid in target_ids:
                try:
                    # 使用 BODY.PEEK[] 静默探查正文，绝对不影响 Gmail / QQ 上的未读 (Seen) 状态
                    res_type, res_data = self._conn.fetch(mid, "(BODY.PEEK[])")
                    if res_type != "OK" or not res_data or not res_data[0]:
                        continue

                    raw_bytes = res_data[0][1]
                    parsed = EmailParser.parse_raw_email(raw_bytes)
                    parsed_list.append(parsed)
                except Exception as e:
                    logger.error(f"[{self.config.name}] 解析邮件 #{mid} 出错: {e}")
                    continue

        except (imaplib.IMAP4.abort, imaplib.IMAP4.error, OSError) as e:
            self.last_error = f"连接断开或操作超时: {e}"
            logger.warning(f"[{self.config.name}] {self.last_error}，将在下次循环重试")
            self.disconnect()
        except Exception as e:
            self.last_error = f"拉取未读邮件未预期异常: {e}"
            logger.error(f"[{self.config.name}] {self.last_error}")

        return parsed_list
