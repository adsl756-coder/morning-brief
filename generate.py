import json, time, datetime as dt
import yfinance as yf
import feedparser
from anthropic import Anthropic

KST = dt.timezone(dt.timedelta(hours=9))
now = dt.datetime.now(KST)

# ── 수집 구간: 전일 08:00 ~ 당일 07:00 (KST) ──
UPLOAD_DATE = now.date()
END = dt.datetime.combine(UPLOAD_DATE, dt.time(7, 0), tzinfo=KST)
START = END - dt.timedelta(hours=23)
WINDOW_TXT = f"{START:%m/%d %H:%M} ~ {END:%m/%d %H:%M} (KST)"

# 07:00 이전에 시작되면 마감 시각까지 대기 (최대 15분)
if now < END:
    wait = min((END - now).total_seconds(), 900)
    print(f"07:00까지 {wait:.0f}초 대기")
    time.sleep(wait)

# ── ① 주요 지표 ──
TICKERS = {
    "S&P500": "^GSPC", "나스닥": "^IXIC", "다우": "^DJI",
    "필라델피아 반도체": "^SOX", "VIX": "^VIX",
    "미 10년물 금리": "^TNX", "달러인덱스": "DX-Y.NYB",
    "원/달러": "KRW=X", "WTI": "CL=F", "브렌트": "BZ=F",
    "금": "GC=F", "비트코인": "BTC-USD",
    "코스피": "^KS11", "코스닥": "^KQ11",
}

def get_indicators():
    out = []
    for name, t in TICKERS.items():
        try:
            tk = yf.Ticker(t)
            h = tk.history(start=(START - dt.timedelta(days=4)).date(),
                           end=(END + dt.timedelta(days=1)).date(), interval="60m")
            if h.empty:
                continue
            h.index = h.index.tz_convert(KST)
            before = h[h.index < START]
            inside = h[(h.index >= START) & (h.index < END)]
            if inside.empty:
                out.append({"name": name, "value": "구간 내 거래 없음", "change": 0})
                continue
            base = before["Close"].iloc[-1] if len(before) else inside["Open"].iloc[0]
            last = inside["Close"].iloc[-1]
            d = tk.history(period="5d")["Close"].dropna()
            daily = round((d.iloc[-1] / d.iloc[-2] - 1) * 100, 2) if len(d) >= 2 else None
            out.append({
                "name": name, "value": f"{last:,.2f}",
                "change": round((last / base - 1) * 100, 2),
                "daily_change": daily,
                "high": f"{inside['High'].max():,.2f}",
                "low": f"{inside['Low'].min():,.2f}",
            })
        except Exception as e:
            print("지표 오류:", name, e)
    return out

# ── ② 뉴스 (발행 시각으로 구간 필터) ──
FEEDS = {
    "미국": [
        "https://www.cnbc.com/id/100003114/device/rss/rss.html",
        "https://www.cnbc.com/id/20910258/device/rss/rss.html",
        "https://feeds.content.dowjones.io/public/rss/mw_topstories",
    ],
    "한국": [
        "https://www.yna.co.kr/rss/economy.xml",
        "https://www.yna.co.kr/rss/international.xml",
        "https://www.hankyung.com/feed/finance",
        "https://www.mk.co.kr/rss/50200011/",
    ],
}

def published_kst(e):
    t = e.get("published_parsed") or e.get("updated_parsed")
    return dt.datetime(*t[:6], tzinfo=dt.timezone.utc).astimezone(KST) if t else None

def get_news(limit_per_region=40):
    result, stats = [], {}
    for region, urls in FEEDS.items():
        items, seen = [], set()
        for url in urls:
            try:
                for e in feedparser.parse(url).entries:
                    pub = published_kst(e)
                    if not pub or not (START <= pub < END) or e.title in seen:
                        continue
                    seen.add(e.title)
                    items.append((pub, f"- [{region} {pub:%m/%d %H:%M}] {e.title} | {e.get('summary', '')[:200]}"))
            except Exception as ex:
                print("뉴스 오류:", url, ex)
        items.sort(key=lambda x: x[0], reverse=True)
        stats[region] = len(items)
        result += [txt for _, txt in items[:limit_per_region]]
    return "\n".join(result), stats

# ── ③ VWAP 100일선 ──
def vwap_info(code):
    for suf in (".KS", ".KQ"):
        try:
            h = yf.Ticker(code + suf).history(period="8mo")
        except Exception:
            continue
        if len(h) >= 100:
            h = h.tail(100)
            tp = (h["High"] + h["Low"] + h["Close"]) / 3
            vwap = (tp * h["Volume"]).sum() / h["Volume"].sum()
            close = h["Close"].iloc[-1]
            return {
                "close": round(close), "vwap100": round(vwap),
                "gap_pct": round((close / vwap - 1) * 100, 2),
                "high100": round(h["High"].max()), "low100": round(h["Low"].min()),
                "vol_ratio_20_100": round(h["Volume"].tail(20).mean() / h["Volume"].mean(), 2),
            }
    return None

# ── ④ Claude 분석 ──
client = Anthropic()            # 환경변수 ANTHROPIC_API_KEY 사용
MODEL = "claude-sonnet-5-6"     # 사용 가능한 최신 모델명으로 교체 가능

def ask(prompt, max_tokens=8000):
    r = client.messages.create(model=MODEL, max_tokens=max_tokens,
                               messages=[{"role": "user", "content": prompt}])
    txt = next((b.text for b in r.content if getattr(b, "type", None) == "text"), "")
    return json.loads(txt[txt.find("{"): txt.rfind("}") + 1])

def main():
    ind = get_indicators()
    news, news_stats = get_news()

    step1 = ask(f"""당신은 한국 증권사의 시니어 애널리스트입니다.
[수집 구간] {WINDOW_TXT}
아래 지표와 뉴스는 모두 이 구간에서 수집되었습니다. 구간 밖의 사건은 언급하지 마세요.
참고: 2026-12-07부터 미국 주요 거래소는 하루 23시간 거래 중입니다.
'change'는 구간 등락률, 'daily_change'는 정규장 등락률입니다. 두 값이 다르면 그 차이를 해석하세요.
근거 없는 내용은 만들지 마세요.

[지표]
{json.dumps(ind, ensure_ascii=False)}

[뉴스] (미국 {news_stats.get('미국', 0)}건 / 한국 {news_stats.get('한국', 0)}건)
{news}

다음 JSON 형식으로만 답하세요:
{{"analysis": {{"us_market": "...", "macro": "...", "fx": "...", "oil": "...", "world": "..."}},
 "sectors": [{{"name": "섹터명", "reason": "오늘 호재인 이유",
   "stocks": [{{"name": "종목명", "code": "6자리코드"}}]}}]}}
조건: 한국증시에 호재인 섹터 2개, 섹터별 상장 종목 6개(검증 탈락 대비 예비 1개 포함). 실제 상장 종목만 선택하세요.""")

    for sec in step1["sectors"]:
        valid = []
        for st in sec["stocks"]:
            if len(valid) >= 5:
                break
            tech = vwap_info(st["code"])
            if tech is None:            # 존재하지 않거나 데이터가 부족한 종목은 제외
                print("제외:", st)
                continue
            try:
                st.update(ask(f"""종목: {st['name']}({st['code']}), 섹터: {sec['name']}
오늘의 섹터 호재: {sec['reason']}
실측 기술 데이터(VWAP 100일 등): {json.dumps(tech, ensure_ascii=False)}

다음 15개 항목을 분석하세요. 확실하지 않은 수치는 '확인 필요(DART 공시 참조)'라고 쓰고 절대 지어내지 마세요.
q14·q15는 위 실측 데이터를 반드시 활용하세요.

JSON으로만 답하세요:
{{"summary": "한 줄 요약(20자 이내)",
 "analysis": {{"q1": "", "q2": "", "q3": "", "q4": "", "q5": "", "q6": "", "q7": "", "q8": "",
  "q9": "", "q10": "", "q11": "", "q12": "", "q13": "", "q14": "", "q15": ""}},
 "strategy": "진입·분할매수·손절 기준을 포함한 종합 전략"}}
항목: q1 영업이익 파이프라인·매출비중 / q2 실적 추이·매출 인식 / q3 영업이익 변동 원인 /
q4 대기업·글로벌·정부향 수주 / q5 찌라시성 호재의 실체 / q6 대주주 지분·지배구조 /
q7 메자닌·오버행 / q8 현금 유동성·부채비율 / q9 사업 다각화 / q10 회계 투명성 /
q11 Key Edge / q12 수출·환율 영향 / q13 규제·컴플라이언스 수혜 / q14 수급·주가 위치 /
q15 VWAP 100일선 기반 투자 관점""", max_tokens=4000))
                st["tech"] = tech
                valid.append(st)
            except Exception as e:
                print("분석 오류:", st, e)
        sec["stocks"] = valid

    data = {"date": now.strftime("%Y-%m-%d (%a)"),
            "generated_at": dt.datetime.now(KST).strftime("%H:%M KST"),
            "window": WINDOW_TXT, "news_count": news_stats,
            "indicators": ind, **step1}
    with open("data.json", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print("✅ data.json 생성 완료")

if __name__ == "__main__":
    main()
