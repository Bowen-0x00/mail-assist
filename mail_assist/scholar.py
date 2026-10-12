"""学术论文检索、元数据获取与 PDF 智能速读模块."""

import os
import re
import urllib.parse
import xml.etree.ElementTree as ET
import requests
import fitz  # PyMuPDF
from typing import Optional, Dict, Any, List
from dataclasses import dataclass
from loguru import logger


@dataclass
class PaperDetail:
    paper_id: str
    title: str
    authors: List[str]
    source: str
    abstract: str
    url: str
    pdf_url: Optional[str] = None
    pdf_snippet: str = ""  # 从 PDF 抽取的核心文本 (Intro + Conclusion)
    published_date: Optional[str] = None  # 论文发布/发表时间 (如 2024-03-15)
    organization: Optional[str] = None    # 发文单位/机构 (如 清华大学 / Stanford / Google DeepMind)
    research_group: Optional[str] = None  # 课题组/实验室 (如 PACMAN / DAWN / RISELab)
    key_authors: Optional[str] = None     # 核心作者/大佬/通讯作者/PI

class ScholarFetcher:
    """学术论文内容与 PDF 阅读抽取器."""

    def __init__(self, cache_dir: str = "data/cache", proxy: Optional[str] = None):
        self.cache_dir = cache_dir
        os.makedirs(cache_dir, exist_ok=True)
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "MailAssist-Bot/1.0 (academic paper assistant)"
        })
        if proxy:
            self.session.proxies = {"http": proxy, "https": proxy}
            logger.info(f"[Scholar] 启用代理抓取论文: {proxy}")

    @classmethod
    def _extract_date_from_arxiv_id(cls, aid: str) -> Optional[str]:
        """从 arXiv ID (如 2403.12345) 提取年月 (2024-03)."""
        m = re.search(r'(?:^|[^\d])(2[0-9])([0-1][0-9])\.[0-9]{4,5}', aid)
        if m:
            return f"20{m.group(1)}-{m.group(2)}"
        return None

    @classmethod
    def _extract_affiliation_from_text(cls, text: str) -> Optional[str]:
        """从论文前两页正文、邮箱后缀或机构关键词中启发式识别发文单位."""
        if not text:
            return None
        lower = text.lower()
        domain_map = [
            ("google.com", "Google / DeepMind"),
            ("deepmind.com", "Google DeepMind"),
            ("meta.com", "Meta FAIR"),
            ("microsoft.com", "Microsoft Research"),
            ("nvidia.com", "NVIDIA Research"),
            ("openai.com", "OpenAI"),
            ("apple.com", "Apple"),
            ("amazon.com", "Amazon AWS"),
            ("intel.com", "Intel Labs"),
            ("amd.com", "AMD Research"),
            ("tsinghua.edu.cn", "清华大学"),
            ("pku.edu.cn", "北京大学"),
            ("sjtu.edu.cn", "上海交通大学"),
            ("zju.edu.cn", "浙江大学"),
            ("fudan.edu.cn", "复旦大学"),
            ("ustc.edu.cn", "中国科学技术大学"),
            ("ict.ac.cn", "中科院计算所"),
            ("iscas.ac.cn", "中科院软件所"),
            ("stanford.edu", "Stanford University"),
            ("berkeley.edu", "UC Berkeley"),
            ("mit.edu", "MIT"),
            ("cmu.edu", "Carnegie Mellon University"),
            ("ethz.ch", "ETH Zurich"),
            ("epfl.ch", "EPFL"),
            ("illinois.edu", "UIUC"),
            ("utexas.edu", "UT Austin"),
            ("umich.edu", "University of Michigan"),
            ("cornell.edu", "Cornell University"),
            ("princeton.edu", "Princeton University"),
            ("harvard.edu", "Harvard University"),
            ("washington.edu", "University of Washington"),
            ("uw.edu", "University of Washington"),
            ("ucsd.edu", "UC San Diego"),
            ("ucla.edu", "UCLA"),
            ("gatech.edu", "Georgia Tech"),
            ("purdue.edu", "Purdue University"),
            ("wisc.edu", "UW-Madison"),
            ("columbia.edu", "Columbia University"),
            ("yale.edu", "Yale University"),
        ]
        found_orgs = []
        for domain, org_name in domain_map:
            if domain in lower:
                found_orgs.append(org_name)
        if found_orgs:
            return " / ".join(list(dict.fromkeys(found_orgs))[:2])
        return None

    def get_paper_detail(
        self,
        paper_id: str,
        title: str,
        source: str,
        url: str,
        pdf_url: Optional[str] = None,
        snippet: str = "",
        authors: str = "",
        published_date: Optional[str] = None,
        organization: Optional[str] = None
    ) -> PaperDetail:
        """根据论文标识或来源综合抓取论文详情与核心正文."""
        # 快速防护：若识别出学者主页链接，直接标记拦截，不发起昂贵的外部检索
        lower_url = (url or "").lower()
        if "citations?user=" in lower_url or "/citations?" in lower_url:
            return PaperDetail(
                paper_id=paper_id,
                title=title,
                authors=[],
                source="profile",
                abstract="[系统拦截] 该条目为学者个人主页，非学术论文。",
                url=url,
                pdf_url=None
            )

        clean_aid = self._clean_arxiv_id(paper_id)
        if clean_aid:
            detail = self.fetch_arxiv_metadata(clean_aid)
            if detail:
                if not detail.published_date and published_date:
                    detail.published_date = published_date
                if not detail.organization and organization:
                    detail.organization = organization
                if detail.pdf_url:
                    pdf_snip = self.download_and_extract_pdf_sections(detail.pdf_url, f"arxiv_{clean_aid}")
                    detail.pdf_snippet = pdf_snip
                    if not detail.organization:
                        inferred_org = self._extract_affiliation_from_text(pdf_snip)
                        if inferred_org:
                            detail.organization = inferred_org
                return detail

        # 清洗可能存在的 [PDF] / [HTML] 标记后检索 Semantic Scholar
        clean_title = re.sub(r'^\[(PDF|HTML)\]\s*', '', title, flags=re.IGNORECASE).strip()
        detail = self.fetch_semantic_scholar_metadata(clean_title)
        if detail:
            # 若 Semantic Scholar 摘要为空，回退使用邮件自带的 snippet
            if not detail.abstract and snippet:
                detail.abstract = snippet
            if not detail.published_date and published_date:
                detail.published_date = published_date
            if not detail.organization and organization:
                detail.organization = organization
            if detail.pdf_url:
                pdf_snip = self.download_and_extract_pdf_sections(detail.pdf_url, f"scholar_{paper_id}")
                detail.pdf_snippet = pdf_snip
                if not detail.organization:
                    inferred_org = self._extract_affiliation_from_text(pdf_snip)
                    if inferred_org:
                        detail.organization = inferred_org
            return detail

        # 最低兜底：保留邮件内自带的 authors 与 snippet
        parsed_authors = [a.strip() for a in authors.split(",") if a.strip()] if isinstance(authors, str) and authors else []
        fallback_date = published_date or (self._extract_date_from_arxiv_id(paper_id) if "arxiv" in paper_id.lower() else None)
        fallback_org = organization or self._extract_affiliation_from_text(snippet)
        return PaperDetail(
            paper_id=paper_id,
            title=clean_title,
            authors=parsed_authors,
            source=source,
            abstract=snippet or "",
            url=url,
            pdf_url=pdf_url,
            published_date=fallback_date,
            organization=fallback_org
        )
    def _clean_arxiv_id(self, raw_id: str) -> Optional[str]:
        """清洗提取标准 arXiv ID (如 2403.12345)."""
        m = re.search(r'(2[0-9]{3}\.[0-9]{4,5}(?:v[0-9]+)?)', raw_id)
        return m.group(1) if m else None

    def fetch_arxiv_metadata(self, arxiv_id: str) -> Optional[PaperDetail]:
        """调用 arXiv 官方 API 获取标准元数据、发布时间与机构."""
        # 移除版本号 (如 v1, v2) 请求更准确
        clean_id = re.sub(r'v[0-9]+$', '', arxiv_id)
        api_url = f"http://export.arxiv.org/api/query?id_list={clean_id}"

        try:
            resp = self.session.get(api_url, timeout=6)
            if resp.status_code != 200:
                logger.warning(f"[arXiv API] 请求失败 (HTTP {resp.status_code}): {clean_id}")
                return None

            root = ET.fromstring(resp.content)
            # Atom & arXiv namespaces
            ns = {
                "atom": "http://www.w3.org/2005/Atom",
                "arxiv": "http://arxiv.org/schemas/atom"
            }
            entry = root.find("atom:entry", ns)
            if entry is None:
                return None

            title_elem = entry.find("atom:title", ns)
            summary_elem = entry.find("atom:summary", ns)
            pub_elem = entry.find("atom:published", ns)
            
            title = re.sub(r'\s+', ' ', title_elem.text).strip() if title_elem is not None and title_elem.text else f"arXiv:{arxiv_id}"
            abstract = re.sub(r'\s+', ' ', summary_elem.text).strip() if summary_elem is not None and summary_elem.text else ""
            
            published_date = None
            if pub_elem is not None and pub_elem.text:
                published_date = pub_elem.text.strip()[:10]
            if not published_date:
                published_date = self._extract_date_from_arxiv_id(arxiv_id)

            authors = []
            affils = []
            for a in entry.findall("atom:author", ns):
                name_elem = a.find("atom:name", ns)
                if name_elem is not None and name_elem.text:
                    authors.append(name_elem.text.strip())
                aff_elem = a.find("arxiv:affiliation", ns)
                if aff_elem is None:
                    for child in a:
                        if child.tag.endswith("affiliation") and child.text:
                            affils.append(child.text.strip())
                elif aff_elem.text:
                    affils.append(aff_elem.text.strip())

            organization = " / ".join(dict.fromkeys(affils)) if affils else None

            pdf_url = f"https://arxiv.org/pdf/{arxiv_id}.pdf"
            abs_url = f"https://arxiv.org/abs/{arxiv_id}"

            logger.info(f"[Scholar] 成功获取 arXiv 论文: {title[:50]}... (时间: {published_date})")
            return PaperDetail(
                paper_id=f"arxiv_{arxiv_id}",
                title=title,
                authors=authors,
                source="arxiv",
                abstract=abstract,
                url=abs_url,
                pdf_url=pdf_url,
                published_date=published_date,
                organization=organization
            )
        except Exception as e:
            logger.warning(f"[Scholar] 抓取 arXiv 元数据异常 ({arxiv_id}): {e}")
            return None

    def fetch_semantic_scholar_metadata(self, title: str) -> Optional[PaperDetail]:
        """通过 Semantic Scholar 免费 API 检索论文摘要、发布时间与机构."""
        if not title or len(title) < 10:
            return None

        # 过滤 arXiv: 前缀
        clean_title = re.sub(r'^arxiv:\S+\s*', '', title, flags=re.IGNORECASE).strip()
        url = "https://api.semanticscholar.org/graph/v1/paper/search"
        params = {
            "query": clean_title,
            "limit": 1,
            "fields": "title,abstract,authors,url,openAccessPdf,tldr,publicationDate,year,venue,authors.affiliations"
        }

        try:
            resp = self.session.get(url, params=params, timeout=12)
            if resp.status_code != 200:
                return None

            data = resp.json()
            papers = data.get("data", [])
            if not papers:
                return None

            p = papers[0]
            matched_title = p.get("title", clean_title)
            abstract = p.get("abstract") or ""
            tldr = (p.get("tldr") or {}).get("text")
            if tldr:
                abstract = f"[TLDR]: {tldr}\n\n{abstract}"

            authors = [a.get("name", "") for a in p.get("authors", []) if a.get("name")]
            
            affils = []
            for a in p.get("authors", []):
                for aff in a.get("affiliations", []):
                    if isinstance(aff, str) and aff.strip():
                        affils.append(aff.strip())
                    elif isinstance(aff, dict) and aff.get("name"):
                        affils.append(aff.get("name").strip())
            organization = " / ".join(dict.fromkeys(affils)) if affils else None

            published_date = p.get("publicationDate") or (str(p.get("year")) if p.get("year") else None)
            paper_url = p.get("url") or f"https://scholar.google.com/scholar?q={urllib.parse.quote(clean_title)}"
            
            oa = p.get("openAccessPdf") or {}
            pdf_url = oa.get("url")

            return PaperDetail(
                paper_id=f"s2_{hash(clean_title)}",
                title=matched_title,
                authors=authors,
                source="scholar",
                abstract=abstract,
                url=paper_url,
                pdf_url=pdf_url,
                published_date=published_date,
                organization=organization
            )
        except Exception as e:
            logger.debug(f"[Scholar] Semantic Scholar 查询跳过 ({clean_title[:30]}): {e}")
            return None

    def download_and_extract_pdf_sections(self, pdf_url: str, cache_key: str) -> str:
        """下载开源 PDF 并提取前 2 页 (Intro) 和最后 1 页 (Conclusion)，供大模型精读."""
        safe_key = re.sub(r'[^\w\-_\.]', '_', cache_key)
        pdf_path = os.path.join(self.cache_dir, f"{safe_key}.pdf")

        # 1. 下载 (若未缓存)
        if not os.path.exists(pdf_path):
            try:
                logger.debug(f"[Scholar] 正在下载 PDF 导读: {pdf_url}")
                r = self.session.get(pdf_url, timeout=20, stream=True)
                if r.status_code == 200:
                    with open(pdf_path, "wb") as f:
                        for chunk in r.iter_content(chunk_size=65536):
                            f.write(chunk)
                else:
                    return ""
            except Exception as e:
                logger.debug(f"[Scholar] PDF 下载跳过 ({pdf_url}): {e}")
                return ""

        # 2. PyMuPDF 截取提取
        try:
            doc = fitz.open(pdf_path)
            total_pages = len(doc)
            if total_pages == 0:
                doc.close()
                return ""

            extracted_chunks = []
            # 提取前两页
            for pno in range(min(2, total_pages)):
                extracted_chunks.append(f"--- Page {pno+1} ---\n" + doc[pno].get_text("text"))

            # 如果页面较多，提取最后一页或倒数第二页的 Conclusion
            if total_pages > 3:
                last_pno = total_pages - 1
                extracted_chunks.append(f"--- Conclusion Page {last_pno+1} ---\n" + doc[last_pno].get_text("text"))

            doc.close()
            full_snippet = "\n".join(extracted_chunks)
            # 限制总长度不超过 5000 字符，保留最精华信息，避免 LLM 上下文超标
            return full_snippet[:5000]
        except Exception as e:
            logger.warning(f"[Scholar] PyMuPDF 解析 PDF 异常: {e}")
            return ""
