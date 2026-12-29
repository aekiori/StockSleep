"""Optional EDGAR metadata, fetched only for an explicit post-alarm request.

https://www.sec.gov/search-filings/edgar-application-programming-interfaces
https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data
Only a declared contact and public SEC identifiers leave the PC. Never send a
rule, phone identifier, alarm time, holdings, push token or a broker credential.
"""
from __future__ import annotations

import json
import re
from datetime import date, timedelta
from threading import Lock
import time

import httpx

from . import __version__

FORMS = {
    "10-K": "연간 사업보고서", "10-Q": "분기 사업보고서", "8-K": "주요 경영사항",
    "6-K": "해외 발행사 주요 공시", "20-F": "해외 발행사 연차보고서",
    "40-F": "캐나다 발행사 보고서", "S-1": "증권 등록신고서", "S-3": "증권 등록신고서",
}
ITEMS = {
    "1.01": "중요 계약 체결", "1.02": "중요 계약 종료", "1.03": "파산 또는 법정관리",
    "2.01": "자산 인수·처분 완료", "2.02": "경영 실적", "2.05": "사업 철수·처분 비용",
    "2.06": "중요 자산 손상", "3.01": "상장 유지 관련 통지", "5.02": "임원·이사 또는 보수 변경",
    "5.07": "주주 표결 결과", "7.01": "공정공시", "8.01": "기타 사건",
}
TICKERS = "https://www.sec.gov/files/company_tickers.json"


def summarize(document, cik: int, symbol: str, today: date):
    if int(document["cik"]) != cik or symbol not in document["tickers"]:
        return []
    recent = document["filings"]["recent"]
    result = []
    for i, form in enumerate(recent["form"]):
        base = form.removesuffix("/A")
        if base not in FORMS:
            continue
        filed = date.fromisoformat(recent["filingDate"][i])
        if not today - timedelta(days=30) <= filed <= today:
            continue
        number = recent["accessionNumber"][i]
        if not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", number):
            continue
        label = FORMS[base] + (" 정정" if base != form else "")
        if base == "8-K":
            parts = [ITEMS[x.strip()] for x in recent["items"][i].split(",") if x.strip() in ITEMS]
            if parts:
                label += " · " + ", ".join(parts[:3])
        result.append({"date": str(filed), "form": form, "summary": label,
                       "url": f"https://www.sec.gov/Archives/edgar/data/{cik}/{number}-index.html"})
        if len(result) == 3:
            break
    return result


class Filings:
    def __init__(self, contact: str, transport=None):
        self.contact = contact.strip()
        self.transport = transport
        self.lock = Lock()
        self.last = self.refresh_at = 0.0
        self.tickers = {}
        self.cache = {}

    def _read(self, client, url):
        time.sleep(max(0, self.last + 0.3 - time.monotonic()))
        self.last = time.monotonic()
        with client.stream("GET", url) as response:
            response.raise_for_status()
            data = bytearray()
            for block in response.iter_bytes(65536):
                data.extend(block)
                if len(data) > 8_000_000 or time.monotonic() - self.last > 5:
                    raise ValueError("SEC response limit")
            return json.loads(data)

    def lookup(self, symbol, today):
        if not re.fullmatch(r"[A-Za-z0-9._+%-]{1,100}@[A-Za-z0-9.-]{1,100}\.[A-Za-z]{2,24}", self.contact):
            return "not_configured", []
        if not self.lock.acquire(timeout=0.1):
            return "unavailable", []
        try:
            now = time.monotonic()
            if symbol in self.cache and now < self.cache[symbol][0]:
                return self.cache[symbol][1]
            with httpx.Client(headers={"User-Agent": f"StockSleep/{__version__} " + self.contact},
                              follow_redirects=False, trust_env=False, transport=self.transport, timeout=3) as client:
                if now >= self.refresh_at:
                    table = self._read(client, TICKERS)
                    mapping = {}
                    for row in table.values():
                        cik = int(row["cik_str"])
                        if 0 < cik < 10**10:
                            mapping.setdefault(row["ticker"], set()).add(cik)
                    if not mapping:
                        raise ValueError("No issuer mapping")
                    self.tickers, self.refresh_at = mapping, now + 12 * 3600
                cik_set = self.tickers.get(symbol, set())
                if len(cik_set) != 1:
                    return "no_match", []
                cik = next(iter(cik_set))
                source = self._read(client, f"https://data.sec.gov/submissions/CIK{cik:010d}.json")
                items = summarize(source, cik, symbol, today)
                outcome = ("ok" if items else "no_match", items)
                self.cache[symbol] = (now + 300, outcome)
                return outcome
        except (httpx.HTTPError, TypeError, ValueError, KeyError, IndexError, AttributeError, OverflowError):
            return "unavailable", []
        finally:
            self.lock.release()
