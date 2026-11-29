"""Issuer/regulated-disclosure financial evidence with dated persistent caching.

Only explicitly parsed fields are numeric. No LLM-based extraction or currency
conversion is used. Missing valuation data remains missing.
"""
from __future__ import annotations

import calendar
import hashlib
import io
import json
import re
import time
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
from curl_cffi import requests

from src.config import get_config

_LI = {"HK02015", "HK2015", "02015.HK", "2015.HK", "LI"}
_VANKE = {"000002", "000002.SZ", "SZ000002"}


def _read(url, *, data=None):
    allowed = {"ir.lixiang.com", "www.cninfo.com.cn", "static.cninfo.com.cn"}
    if urlparse(url).scheme != "https" or urlparse(url).hostname not in allowed:
        raise ValueError("Unapproved disclosure origin")
    response = requests.request("POST" if data else "GET", url, data=data,
                                impersonate="chrome", timeout=8, allow_redirects=False)
    response.raise_for_status()
    if len(response.content) > 8 * 1024 * 1024:
        raise ValueError("Disclosure exceeds size limit")
    return response


def _money(text, label):
    match = re.search(label + r"\s+(?:was|were)\s+RMB\s*([\d,.]+)\s+(billion|million)", text, re.I)
    if not match:
        return None
    return float(match[1].replace(",", "")) * (1e9 if match[2].lower() == "billion" else 1e6)


def parse_li(text, url):
    period = re.search(r"quarter ended\s+(March|June|September|December)\s+(\d{1,2}),\s+(20\d{2})", text, re.I)
    if not period or "Li Auto" not in text:
        raise ValueError("Issuer identity or reporting period missing")
    month = {"march": 3, "june": 6, "september": 9, "december": 12}[period[1].lower()]
    end = date(int(period[3]), month, int(period[2]))
    if end > date.today() or end.day != calendar.monthrange(end.year, end.month)[1]:
        raise ValueError("Invalid reporting period")
    start = date(end.year, month - 2, 1)
    revenue = _money(text, r"Total revenues")
    profit = _money(text, r"(?<!non-GAAP )(?<!Non-GAAP )Net income")
    loss = _money(text, r"(?<!non-GAAP )(?<!Non-GAAP )Net loss")
    if profit is None and loss is not None:
        profit = -loss
    cash = _money(text, r"Net cash provided by operating activities")
    if cash is None:
        used = _money(text, r"Net cash used in operating activities")
        cash = -used if used is not None else None
    report = {"report_date": end.isoformat(), "period_start": start.isoformat(),
              "period_basis": "single_quarter", "currency": "CNY", "accounting_basis": "US_GAAP",
              "revenue": revenue, "net_profit": profit, "operating_cash_flow": cash,
              "source_url": url, "source": "issuer_official_release",
              "evidence_sha256": hashlib.sha256(text.encode()).hexdigest()}
    if revenue is None or profit is None:
        raise ValueError("Core financial figures missing")
    growth = {}
    margin = re.search(r"Vehicle margin was\s+([\d.]+)%", text)
    if margin:
        growth["vehicle_margin"] = float(margin[1])
        report["vehicle_margin"] = float(margin[1])
    revenue_growth = re.search(r"Total revenues were.{0,240}?representing an (increase|decrease) of ([\d.]+)%", text, re.I)
    if revenue_growth:
        growth["revenue_yoy"] = float(revenue_growth[2]) * (1 if revenue_growth[1].lower() == "increase" else -1)
    gross = re.search(r"Gross margin was\s+([\d.]+)%", text)
    if gross:
        growth["gross_margin"] = float(gross[1])
    return {"status": "partial", "growth": growth, "earnings": {"financial_report": report},
            "source_chain": ["issuer_official_release"], "errors": []}


def _fetch_li():
    base = "https://ir.lixiang.com"
    soup = BeautifulSoup(_read(base + "/news/").text, "html.parser")
    candidates = []
    for anchor in soup.select("a[href]"):
        title = anchor.get_text(" ", strip=True)
        url = urljoin(base, anchor["href"])
        if ("Announces Unaudited" in title and "Financial Results" in title
                and urlparse(url).hostname == "ir.lixiang.com" and "/news-release-details/" in url):
            candidates.append(url)
    if not candidates:
        raise ValueError("No official financial releases discovered")
    reports = []
    for url in list(dict.fromkeys(candidates))[:2]:
        page = BeautifulSoup(_read(url).text, "html.parser")
        article = page.select_one("article") or page.select_one("main")
        if article is None:
            continue
        for tag in article.select("script,style,nav,footer"):
            tag.decompose()
        reports.append(parse_li(article.get_text(" ", strip=True), url))
    if not reports:
        raise ValueError("No readable official financial release")
    return max(reports, key=lambda r: r["earnings"]["financial_report"]["report_date"])


def parse_vanke(text, end, url, title):
    """Parse only labelled yuan tables; retain quarter and YTD separately."""
    compact = re.sub(r"\s+", "", text)
    if "单位：元" not in compact or "本报告期" not in compact or "年初至报告期末" not in compact:
        raise ValueError("Financial table units or period columns missing")
    token = r"\(?-?[\d,]+\.\d+\)?"
    def number(value):
        return float(value.replace(",", "").replace("(", "-").replace(")", ""))
    def pair(label):
        match = re.search(label + "(" + token + r")-?[\d.]+%(" + token + ")", compact)
        return (number(match[1]), number(match[2])) if match else (None, None)
    revenue, revenue_ytd = pair("营业收入")
    profit, profit_ytd = pair("归属于上市公司股东的净利润")
    if revenue is None or profit is None:
        raise ValueError("Unrecognised primary financial table")
    report = {"report_date": end.isoformat(), "period_start": f"{end.year}-{end.month-2:02d}-01",
              "period_basis": "single_quarter", "currency": "CNY", "accounting_basis": "CAS",
              "revenue": revenue, "net_profit_parent": profit,
              "year_to_date": {"period_start": f"{end.year}-01-01", "period_end": end.isoformat(),
                               "revenue": revenue_ytd, "net_profit_parent": profit_ytd},
              "source": "cninfo_official_filing", "source_url": url, "title": title}
    cash = re.search("经营活动的现金流量净额(" + token + r")-?[\d.]+%基本每股收益", compact)
    if cash:
        report["year_to_date"]["operating_cash_flow"] = number(cash[1])
    # Balance sheet values are period-end stocks, never quarterly flows.
    balance = {}
    balance_text = text.split("合并资产负债表", 1)[-1] if "合并资产负债表" in text else ""
    balance_text = re.split(r"合并利润表|母公司资产负债表|合并现金流量表", balance_text)[0]
    if "单位：元" not in re.sub(r"\s+", "", balance_text):
        balance_text = ""
    for label, key in [("货币资金", "cash"), ("短期借款", "short_term_borrowings"),
                       ("长期借款", "long_term_borrowings"), ("一年内到期的非流动负债", "current_portion_noncurrent_liabilities")]:
        matches = re.findall(label + r"\s+(" + token + r")\s+(" + token + ")", balance_text)
        if matches:
            balance[key] = number(matches[-1][0])
    if balance:
        report["balance_sheet"] = {"as_of": end.isoformat(), "currency": "CNY", **balance}
    report["official_table_excerpt"] = text[:14000]
    return report


def _fetch_vanke():
    from pypdf import PdfReader
    stocks = _read("https://www.cninfo.com.cn/new/data/szse_stock.json").json()["stockList"]
    issuer = next(x for x in stocks if x["code"] == "000002")
    today = date.today()
    response = _read("https://www.cninfo.com.cn/new/hisAnnouncement/query", data={
        "pageNum": "1", "pageSize": "30", "column": "szse", "tabName": "fulltext",
        "stock": "000002," + issuer["orgId"], "searchkey": "报告", "isHLtitle": "false",
        "seDate": f"{today - timedelta(days=550)}~{today}",
        "category": "category_ndbg_szsh;category_bndbg_szsh;category_yjdbg_szsh;category_sjdbg_szsh;",
    }).json()
    for item in response.get("announcements") or []:
        title = BeautifulSoup(item.get("announcementTitle", ""), "html.parser").get_text()
        if str(item.get("secCode")) != "000002" or "摘要" in title or "英文" in title:
            continue
        match = re.search(r"(20\d{2})年?(?:第?([一三123])季度|半年度|年度)报告", title.replace(" ", ""))
        if not match:
            continue
        url = urljoin("https://static.cninfo.com.cn/", item["adjunctUrl"])
        raw = _read(url).content
        document = PdfReader(io.BytesIO(raw))
        text = "\n".join(page.extract_text() or "" for page in document.pages[:30])
        if "万科" not in text or "000002" not in text:
            raise ValueError("Disclosure issuer verification failed")
        year = int(match[1]); quarter = match[2]
        month = 3 if quarter in {"一", "1"} else 9 if quarter in {"三", "3"} else 6 if "半年度" in title else 12
        end = date(year, month, calendar.monthrange(year, month)[1])
        if end > today:
            raise ValueError("Future financial period")
        # Keep the original table and its quarter/YTD column labels together.
        # Do not guess column meanings or silently turn YTD into a quarter.
        if month in {3, 9}:
            report = parse_vanke(text, end, url, title)
        else:
            report = {"report_date": end.isoformat(), "currency": "CNY", "accounting_basis": "CAS",
                      "period_basis": "original_annual_or_interim_table", "source": "cninfo_official_filing",
                      "source_url": url, "title": title, "official_table_excerpt": text[:14000]}
        report["document_sha256"] = hashlib.sha256(raw).hexdigest()
        return {"status": "partial", "growth": {}, "earnings": {"financial_report": report},
                "source_chain": ["cninfo_official_filing"], "errors": []}
    raise ValueError("No recent official Vanke financial report discovered")


class OfficialFinancialAdapter:
    """Daily discovery, 30-minute failure cooldown, last-good cache retained."""
    def get_fundamental_bundle(self, code):
        code = code.upper()
        issuer = "li" if code in _LI else "vanke" if code in _VANKE else None
        if issuer is None:
            return {}
        folder = Path(get_config().database_path).expanduser().resolve().parent / "official_financials"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / (issuer + ".json")
        cached = {}
        try:
            cached = json.loads(path.read_text())
        except (OSError, ValueError):
            pass
        now = time.time()
        if cached.get("bundle") and now - cached.get("checked_at", 0) < 86400:
            return cached["bundle"]
        if now - cached.get("failed_at", 0) < 1800:
            bundle = json.loads(json.dumps(cached.get("bundle") or {}))
            if bundle:
                bundle["cache_refresh_failed"] = True
                bundle["errors"] = list(bundle.get("errors", [])) + ["official_refresh_failed_using_last_verified_report"]
            return bundle
        try:
            bundle = _fetch_li() if issuer == "li" else _fetch_vanke()
            bundle["checked_at"] = datetime.now(timezone.utc).isoformat()
            payload = {"checked_at": now, "bundle": bundle}
        except Exception as exc:
            payload = {**cached, "failed_at": now, "last_error": type(exc).__name__}
            bundle = json.loads(json.dumps(cached.get("bundle") or {}))
            if bundle:
                bundle["errors"] = list(bundle.get("errors", [])) + ["official_refresh_failed_using_last_verified_report"]
                bundle["cache_refresh_failed"] = True
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=folder, delete=False) as stream:
            json.dump(payload, stream, ensure_ascii=False)
            temporary = Path(stream.name)
        temporary.replace(path)
        return bundle
