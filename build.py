#!/usr/bin/env python3
"""오늘 뭐 입지 — 뉴스·증시 데이터 만들기 (무료 공개 데이터만 사용)

GitHub Actions가 15분마다 깨어나서, 뉴스는 7·17시 · 증시는 7시(미국 중심)·17시(한국 중심)에 out/ 폴더를 새로 만들어요.
- 증시: 네이버 증권(국내·해외 지수, 환율, 금리, 원자재, 순위), Nasdaq(미국 종목), CoinGecko·Upbit(코인),
        alternative.me(코인 공포탐욕), ForexFactory(경제 일정), Nasdaq(실적 발표)
- 뉴스: Bloomberg·CNBC·FT·WSJ·MarketWatch·CoinDesk·Fed·Economist RSS, Google 뉴스(Reuters 등 주제 검색),
        연합뉴스·매일경제 RSS
- 요약·번역: (선택) 무료 Gemini API 키가 있으면 AI 요약 → 없으면 무료 번역 + 규칙 기반 요약
표준 라이브러리만 사용해요 (설치 필요 없음).
"""
import concurrent.futures as cf
import csv
import hashlib
import html
import io
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

OUT = sys.argv[1] if len(sys.argv) > 1 else 'out'
os.makedirs(OUT, exist_ok=True)
KST = timezone(timedelta(hours=9))
NOW = datetime.now(timezone.utc)
UA = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36'
LOG = []


def log(*a):
    msg = ' '.join(str(x) for x in a)
    LOG.append(msg)
    print(msg, flush=True)


def get(url, headers=None, timeout=20, data=None, tries=2):
    h = {'User-Agent': UA, 'Accept': '*/*', 'Accept-Language': 'ko-KR,ko;q=0.9,en;q=0.8'}
    if headers:
        h.update(headers)
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=h, data=data)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode('utf-8', errors='replace')
        except Exception as e:  # noqa
            last = e
            time.sleep(1.5 * (i + 1))
    raise last


def jget(url, **kw):
    return json.loads(get(url, headers={'Accept': 'application/json, text/plain, */*', **kw.pop('headers', {})}, **kw))


def num(s):
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return float(s)
    s = str(s).replace(',', '').replace('$', '').replace('%', '').strip()
    neg = s.startswith('(') and s.endswith(')')
    s = s.strip('()+')
    try:
        v = float(s)
        return -v if neg else v
    except ValueError:
        return None


def pmap(fn, items, workers=8):
    with cf.ThreadPoolExecutor(workers) as ex:
        return list(ex.map(fn, items))


def safe(fn, default=None, label=''):
    try:
        return fn()
    except Exception as e:  # noqa
        log('!!', label or getattr(fn, '__name__', 'task'), type(e).__name__, str(e)[:160])
        return default


def load_prev(name):
    try:
        with open(os.path.join(OUT, name), encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None


CACHE = load_prev('cache.json') or {}
CACHE.setdefault('tr', {})   # 번역 캐시 {hash: 한국어 제목}
CACHE.setdefault('ai', {})   # AI 요약 캐시

# ---------------- 업데이트 시간표 (한국 시간) ----------------
# 뉴스: 7·17시 / 증시: 7시(밤사이 미국 증시 중심) · 17시(오늘 한국 증시 중심)
# 워크플로는 15분마다 깨어나지만, 정해진 시각이 지났을 때만 새로 만들어요. (FORCE=all|news|market 이면 바로)
NEWS_SLOTS = [7, 17]
MARKET_SLOTS = {7: 'us', 17: 'kr'}
FORCE = os.environ.get('FORCE', '').strip()


def due_slot(hours):
    now = NOW.astimezone(KST)
    cands = [now.replace(hour=h, minute=0, second=0, microsecond=0) - timedelta(days=d) for h in hours for d in (0, 1)]
    s = max(c for c in cands if c <= now)
    return s.strftime('%Y-%m-%d %H'), s.hour


# ======================================================================
#  증시
# ======================================================================
NV = 'https://m.stock.naver.com/api'
NVW = 'https://api.stock.naver.com'
NVF = 'https://m.stock.naver.com/front-api'

WORLD = [  # (코드, 이름, 지역)
    ('.INX', 'S&P 500', '미국'), ('.IXIC', '나스닥', '미국'), ('.DJI', '다우존스', '미국'), ('.SOX', '필라델피아 반도체', '미국'),
    ('.VIX', 'VIX 변동성', '미국'),
    ('.N225', '닛케이 225', '아시아'), ('.SSEC', '상해종합', '아시아'), ('.HSI', '항셍', '아시아'), ('.TWII', '대만 가권', '아시아'),
    ('.GDAXI', '독일 DAX', '유럽'), ('.FTSE', '영국 FTSE 100', '유럽'), ('.STOXX50E', '유로스톡스 50', '유럽'),
]


def closes_from(rows):
    out = []
    for r in reversed(rows or []):
        v = num(r.get('closePrice'))
        if v is not None:
            out.append(round(v, 4))
    return out


def kr_index(code):
    b = jget(f'{NV}/index/{code}/basic')
    hist = safe(lambda: jget(f'{NV}/index/{code}/price?page=1&pageSize=30'), [], f'hist {code}')
    return {'id': code, 'name': b.get('stockName'), 'price': num(b.get('closePrice')), 'chg': num(b.get('compareToPreviousClosePrice')),
            'pct': num(b.get('fluctuationsRatio')), 'status': b.get('marketStatus'), 'at': b.get('localTradedAt'),
            'spark': closes_from(hist), 'url': b.get('endUrl')}


def world_index(t):
    code, name, region = t
    b = jget(f'{NVW}/index/{code}/basic')
    hist = safe(lambda: jget(f'{NVW}/index/{code}/price?page=1&pageSize=30'), [], f'hist {code}')
    return {'id': code, 'name': name, 'region': region, 'price': num(b.get('closePrice')), 'chg': num(b.get('compareToPreviousClosePrice')),
            'pct': num(b.get('fluctuationsRatio')), 'status': b.get('marketStatus'), 'at': b.get('localTradedAt'),
            'spark': closes_from(hist), 'url': b.get('endUrl')}


def majors():
    d = jget(f'{NVF}/marketIndex/majors')['result']
    pick = lambda it: {'id': it.get('reutersCode'), 'name': it.get('name'), 'price': num(it.get('closePrice')),
                       'chg': num(it.get('fluctuations')), 'pct': num(it.get('fluctuationsRatio')),
                       'delay': it.get('delayTimeName'), 'at': it.get('localTradedAt')}
    out = {k: [pick(x) for x in v] for k, v in d.items() if isinstance(v, list)}
    return out


def investor(code):
    d = jget(f'{NV}/index/{code}/trend')
    return {'date': d.get('bizdate'), 'personal': num(d.get('personalValue')), 'foreign': num(d.get('foreignValue')),
            'inst': num(d.get('institutionalValue'))}


# 국내 대형주 업종 (마켓맵 묶음용)
KR_SECTOR = {}
for sec, codes in {
    '반도체': '005930 005935 000660 042700 036930 222800 058470 039030 240810 403870 031980 095340 319660 030530 009150',
    '2차전지': '373220 006400 247540 086520 003670 051910',
    '바이오': '207940 068270 196170 000250 028300 214450 310210 145020 141080 226950 298380 087010 140410 0126Z0 326030 128940',
    '자동차': '005380 000270 012330 086280 307950',
    '금융': '105560 055550 086790 316140 138040 024110 006800 032830 000810 005830 323410 071050 039490',
    '조선·방산': '012450 329180 009540 042660 010140 047810 272210 079550 064350',
    '전력·에너지': '034020 010120 267260 298040 015760 096770 010950 437730',
    '인터넷·게임': '035420 035720 018260 259960 251270 036570 293490',
    '로봇': '277810 108490 058610',
    '지주': '402340 028260 034730 003550 267250 180640 000150 001040',
    '소재·철강': '005490 010130 011170',
    '통신': '017670 030200 032640 010170',
    '소비재': '033780 278470 003230 257720 041510 090430 097950 271560',
    '운송': '011200 003490',
    '전자·가전': '066570 011070',
    '건설': '028050 000720',
}.items():
    for c in codes.split():
        KR_SECTOR[c] = sec


def kr_stock(s, market):
    return {'code': s['itemCode'], 'name': s['stockName'], 'mkt': market, 'type': s.get('stockEndType'),
            'price': num(s.get('closePrice')), 'chg': num(s.get('compareToPreviousClosePrice')), 'pct': num(s.get('fluctuationsRatio')),
            'val': num(s.get('accumulatedTradingValue')),   # 거래대금 (백만원)
            'cap': num(s.get('marketValue')),               # 시가총액 (억원)
            'sector': KR_SECTOR.get(s['itemCode'], '기타')}


def kr_list(kind, market, size=100):
    d = jget(f'{NV}/stocks/{kind}/{market}?page=1&pageSize={size}')
    return [kr_stock(s, market) for s in d.get('stocks', [])]


def kr_market():
    jobs = {(k, m): (k, m) for k in ('marketValue', 'priceTop', 'up', 'down') for m in ('KOSPI', 'KOSDAQ')}
    res = dict(zip(jobs, pmap(lambda km: safe(lambda: kr_list(km[0], km[1]), [], f'kr {km}'), list(jobs), 8)))
    stocks = lambda L: [x for x in L if x['type'] == 'stock']
    # 마켓맵: 코스피 시총 상위 50 + 코스닥 상위 20
    mp = stocks(res[('marketValue', 'KOSPI')])[:50] + stocks(res[('marketValue', 'KOSDAQ')])[:20]
    # 거래대금 TOP10 (주식만)
    val = sorted(stocks(res[('priceTop', 'KOSPI')] + res[('priceTop', 'KOSDAQ')]), key=lambda x: -(x['val'] or 0))[:10]
    # 상승·하락 TOP10: 거래대금 100억 이상 '인기' 종목 중에서 (부족하면 30억 이상)
    pool = {x['code']: x for x in stocks(sum(res.values(), [])) if x['pct'] is not None}

    def rank(sign):
        for th in (10000, 3000, 0):
            L = sorted([x for x in pool.values() if (x['val'] or 0) >= th and x['pct'] * sign > 0], key=lambda x: -x['pct'] * sign)
            if len(L) >= 10 or th == 0:
                return L[:10]
    return {'map': mp, 'top': {'value': val, 'up': rank(1), 'down': rank(-1)}}


US_SECTOR = {'Technology': '기술', 'Telecommunications': '통신', 'Health Care': '헬스케어', 'Finance': '금융',
             'Consumer Discretionary': '경기소비재', 'Consumer Staples': '필수소비재', 'Industrials': '산업재', 'Energy': '에너지',
             'Utilities': '유틸리티', 'Real Estate': '부동산', 'Basic Materials': '소재', 'Miscellaneous': '기타'}
US_KO = dict(x.split(':') for x in '''AAPL:애플 MSFT:마이크로소프트 NVDA:엔비디아 GOOGL:알파벳A GOOG:알파벳C AMZN:아마존 META:메타 TSLA:테슬라 AVGO:브로드컴
LLY:일라이릴리 JPM:JP모건 V:비자 UNH:유나이티드헬스 XOM:엑슨모빌 MA:마스터카드 JNJ:존슨앤드존슨 PG:P&G HD:홈디포 COST:코스트코 ORCL:오라클
ABBV:애브비 MRK:머크 CVX:셰브론 KO:코카콜라 PEP:펩시코 AMD:AMD NFLX:넷플릭스 ADBE:어도비 CRM:세일즈포스 BAC:뱅크오브아메리카 WMT:월마트
TMO:써모피셔 MCD:맥도날드 CSCO:시스코 ACN:액센츄어 ABT:애보트 LIN:린데 DIS:디즈니 INTC:인텔 QCOM:퀄컴 TXN:텍사스인스트루먼트 IBM:IBM
AMAT:어플라이드머티리얼즈 MU:마이크론 PLTR:팔란티어 GS:골드만삭스 MS:모건스탠리 WFC:웰스파고 C:씨티그룹 BLK:블랙록 UBER:우버 PYPL:페이팔
SHOP:쇼피파이 ARM:ARM TSM:TSMC ASML:ASML BABA:알리바바 PDD:PDD NVO:노보노디스크 SAP:SAP TM:도요타 AZN:아스트라제네카 SONY:소니
COIN:코인베이스 MSTR:스트래티지 HOOD:로빈후드 SMCI:슈퍼마이크로 DELL:델 MRVL:마벨 LRCX:램리서치 KLAC:KLA SNOW:스노우플레이크
PANW:팔로알토 CRWD:크라우드스트라이크 NOW:서비스나우 INTU:인튜이트 ISRG:인튜이티브서지컬 AMGN:암젠 GILD:길리어드 PFE:화이자 BA:보잉
CAT:캐터필러 GE:GE에어로스페이스 RTX:RTX LMT:록히드마틴 HON:하니웰 UPS:UPS NKE:나이키 SBUX:스타벅스 T:AT&T VZ:버라이즌 TMUS:T모바일
CMCSA:컴캐스트 SPGI:S&P글로벌 AXP:아메리칸익스프레스 SCHW:찰스슈왑 NEE:넥스트에라 LOW:로우스 BKNG:부킹홀딩스 ABNB:에어비앤비 RIVN:리비안
LCID:루시드 F:포드 GM:GM SOFI:소파이 IONQ:아이온큐 RGTI:리게티 APP:앱러빈 VRT:버티브 ANET:아리스타 CEG:컨스텔레이션에너지 OKLO:오클로
SMR:뉴스케일 NBIS:네비우스 CRWV:코어위브 RDDT:레딧 BRK/B:버크셔B BRK/A:버크셔A DE:디어 MDT:메드트로닉 VRTX:버텍스 REGN:리제네론
NVDL:NVDL TSLL:TSLL SOXL:SOXL TQQQ:TQQQ QQQ:QQQ SPY:SPY HIMS:힘스앤허스 CVNA:카바나 ASTS:AST스페이스모바일 RKLB:로켓랩 DUOL:듀오링고
SNDK:샌디스크 WDC:웨스턴디지털 STX:씨게이트 TER:테라다인 ON:온세미 MCHP:마이크로칩 ADI:아나로그디바이스 NXPI:NXP CDNS:케이던스 SNPS:시놉시스
APH:암페놀 ETN:이튼 GEV:GE버노바 VST:비스트라 TLN:탈렌 ORLY:오라일리 TJX:TJX MELI:메르카도리브레 SPOT:스포티파이 NET:클라우드플레어
DDOG:데이터독 ZS:지스케일러 MDB:몽고DB TTD:트레이드데스크 WDAY:워크데이 TEAM:아틀라시안 ADSK:오토데스크 FTNT:포티넷 CHTR:차터
BX:블랙스톤 KKR:KKR APO:아폴로 CME:CME ICE:ICE COF:캐피털원 PGR:프로그레시브 CB:처브 MMC:마시앤맥레넌 ELV:엘레번스 CI:시그나
SPCX:스페이스X ANT:앤트로픽 CVS:CVS헬스 BMY:BMS ZTS:조에티스 SYK:스트라이커 BSX:보스턴사이언티픽 DHR:다나허 MO:알트리아 PM:필립모리스 MDLZ:몬델리즈 CL:콜게이트
'''.split())


def us_short(name):
    name = re.sub(r'\s+(Common Stock|Class [A-C]\b.*|Ordinary Shares|American Depos\w* Shares.*|ADS\b.*|Inc\.?|Incorporated|Corporation|Corp\.?|Holdings?|Limited|Ltd\.?|plc|N\.V\.|S\.A\.|PBC)\b.*$', '', name or '', flags=re.I)
    name = name.strip(' ,.')
    if name.isupper() and len(name) > 4:
        name = name.title()
    return name[:22]


def us_market():
    d = jget('https://api.nasdaq.com/api/screener/stocks?tableonly=true&limit=0&offset=0&download=true',
             headers={'Origin': 'https://www.nasdaq.com', 'Referer': 'https://www.nasdaq.com/'}, timeout=40)
    rows = d['data']['rows']
    L = []
    for r in rows:
        cap, price, pct, vol = num(r.get('marketCap')), num(r.get('lastsale')), num(r.get('pctchange')), num(r.get('volume'))
        if not cap or price is None or pct is None:
            continue
        sym = r['symbol'].strip()
        L.append({'sym': sym, 'name': US_KO.get(sym) or us_short(r.get('name')), 'en': us_short(r.get('name')), 'price': price, 'pct': round(pct, 2),
                  'cap': cap, 'val': round((vol or 0) * price), 'sector': US_SECTOR.get(r.get('sector') or '', '기타'),
                  'country': r.get('country') or ''})
    big = sorted(L, key=lambda x: -x['cap'])
    us_only = [x for x in big if x['country'] == 'United States' and '/' not in x['sym'] or x['sym'] in ('BRK/B',)]
    mp = [x for x in us_only if x['sym'] not in ('GOOG', 'BRK/A')][:100]
    liquid = [x for x in L if x['cap'] >= 5e9]
    top = {'value': sorted([x for x in L if x['cap'] >= 1e9], key=lambda x: -x['val'])[:10],
           'up': sorted([x for x in liquid if x['pct'] > 0], key=lambda x: -x['pct'])[:10],
           'down': sorted([x for x in liquid if x['pct'] < 0], key=lambda x: x['pct'])[:10]}
    for x in mp + sum(top.values(), []):
        x.pop('country', None)
    return {'map': mp, 'top': top}


def crypto():
    ids = 'bitcoin,ethereum,ripple,solana,binancecoin,dogecoin,cardano,tron'
    coins = jget(f'https://api.coingecko.com/api/v3/coins/markets?vs_currency=usd&ids={ids}&order=market_cap_desc&price_change_percentage=24h')
    out = [{'id': c['id'], 'sym': c['symbol'].upper(), 'name': c['name'], 'price': c['current_price'], 'pct': round(c.get('price_change_percentage_24h') or 0, 2),
            'cap': c.get('market_cap')} for c in coins if c['symbol'].lower() not in ('usdt', 'usdc', 'steth', 'wsteth', 'wbtc', 'weth', 'usds', 'usde')][:8]
    up = safe(lambda: jget('https://api.upbit.com/v1/ticker?markets=KRW-BTC,KRW-ETH,KRW-XRP,KRW-SOL,KRW-DOGE,KRW-ADA,KRW-TRX'), [], 'upbit')
    upk = {x['market'].split('-')[1]: x for x in up}
    for c in out:
        u = upk.get(c['sym'])
        if u:
            c['krw'] = u['trade_price']
            c['krwPct'] = round(u['signed_change_rate'] * 100, 2)
    fg = safe(lambda: jget('https://api.alternative.me/fng/?limit=1')['data'][0], None, 'crypto fng')
    return {'coins': out, 'fg': {'value': int(fg['value']), 'label': fg['value_classification']} if fg else None}


FF_KO = [  # (영문 일부, 한국어)
    ('Federal Funds Rate', '미국 기준금리 결정'), ('FOMC Meeting Minutes', 'FOMC 의사록'), ('FOMC Statement', 'FOMC 성명'), ('FOMC Press Conference', 'FOMC 기자회견'),
    ('Fed Chair', '연준 의장 발언'), ('Core CPI m/m', '근원 소비자물가(전월비)'), ('CPI m/m', '소비자물가(전월비)'), ('CPI y/y', '소비자물가(전년비)'),
    ('Core PCE Price Index m/m', '근원 PCE 물가(전월비)'), ('PCE Price Index', 'PCE 물가'), ('Core PPI m/m', '근원 생산자물가'), ('PPI m/m', '생산자물가(전월비)'),
    ('Non-Farm Employment Change', '비농업 고용'), ('Unemployment Rate', '실업률'), ('Average Hourly Earnings', '평균 시간당 임금'),
    ('Unemployment Claims', '신규 실업수당 청구'), ('ADP Non-Farm', 'ADP 민간고용'), ('JOLTS Job Openings', 'JOLTS 구인'),
    ('Advance GDP q/q', 'GDP 속보치'), ('Prelim GDP q/q', 'GDP 잠정치'), ('Final GDP q/q', 'GDP 확정치'), ('GDP', 'GDP'),
    ('Core Retail Sales m/m', '근원 소매판매'), ('Retail Sales m/m', '소매판매'), ('ISM Manufacturing PMI', 'ISM 제조업 PMI'),
    ('ISM Services PMI', 'ISM 서비스업 PMI'), ('Flash Manufacturing PMI', '제조업 PMI 예비치'), ('Flash Services PMI', '서비스업 PMI 예비치'),
    ('CB Consumer Confidence', '컨퍼런스보드 소비자신뢰'), ('Prelim UoM Consumer Sentiment', '미시간대 소비자심리 예비치'),
    ('UoM Consumer Sentiment', '미시간대 소비자심리'), ('Durable Goods Orders', '내구재 주문'), ('Pending Home Sales', '잠정 주택판매'),
    ('Existing Home Sales', '기존 주택판매'), ('New Home Sales', '신규 주택판매'), ('Building Permits', '건축허가'), ('Housing Starts', '주택착공'),
    ('Crude Oil Inventories', 'EIA 원유재고'), ('Natural Gas Storage', '천연가스 재고'), ('Trade Balance', '무역수지'),
    ('Empire State Manufacturing', '뉴욕 제조업지수'), ('Philly Fed Manufacturing', '필라델피아 제조업지수'), ('Industrial Production', '산업생산'),
    ('Main Refinancing Rate', 'ECB 기준금리'), ('Monetary Policy Statement', '통화정책 성명'), ('BOJ Policy Rate', '일본은행 기준금리'),
    ('Caixin Manufacturing PMI', '차이신 제조업 PMI'), ('Manufacturing PMI', '제조업 PMI'), ('Bank Holiday', '휴장'), ('Speaks', '발언'),
]
FF_CC = {'USD': '🇺🇸', 'EUR': '🇪🇺', 'JPY': '🇯🇵', 'CNY': '🇨🇳', 'GBP': '🇬🇧'}


def calendar():
    rows = jget('https://nfs.faireconomy.media/ff_calendar_thisweek.json')
    out = []
    for r in rows:
        cc, imp = r.get('country'), r.get('impact')
        if not ((cc == 'USD' and imp in ('High', 'Medium')) or (cc in ('EUR', 'JPY', 'CNY') and imp == 'High')):
            continue
        try:
            t = datetime.fromisoformat(r['date']).astimezone(KST)
        except Exception:
            continue
        title = r.get('title', '')
        ko = next((k for e, k in FF_KO if e.lower() in title.lower()), None)
        out.append({'t': t.isoformat(), 'cc': cc, 'flag': FF_CC.get(cc, ''), 'imp': imp, 'en': title, 'ko': ko,
                    'f': r.get('forecast') or '', 'p': r.get('previous') or '', 'a': r.get('actual') or ''})
    return out


def earnings():
    out = []
    for dd in (0, 1):
        day = (NOW.astimezone(timezone(timedelta(hours=-5))) + timedelta(days=dd)).date().isoformat()
        d = safe(lambda: jget(f'https://api.nasdaq.com/api/calendar/earnings?date={day}',
                              headers={'Origin': 'https://www.nasdaq.com', 'Referer': 'https://www.nasdaq.com/'}), None, 'earnings')
        rows = ((d or {}).get('data') or {}).get('rows') or []
        for r in rows:
            cap = num(r.get('marketCap'))
            if cap and cap >= 3e10:
                sym = r.get('symbol')
                out.append({'date': day, 'sym': sym, 'name': US_KO.get(sym) or us_short(r.get('name')), 'cap': cap,
                            'time': {'time-pre-market': '장 전', 'time-after-hours': '장 마감 후'}.get(r.get('time'), ''),
                            'eps': r.get('eps') or '', 'est': r.get('epsForecast') or '', 'surprise': r.get('surprise') or ''})
    return sorted(out, key=lambda x: (x['date'], -x['cap']))[:16]


def build_market():
    t0 = time.time()
    jobs = {
        'kospi': lambda: kr_index('KOSPI'), 'kosdaq': lambda: kr_index('KOSDAQ'),
        'world': lambda: [w for w in pmap(lambda t: safe(lambda: world_index(t), None, f'world {t[0]}'), WORLD, 6) if w],
        'majors': majors, 'invK': lambda: investor('KOSPI'), 'invQ': lambda: investor('KOSDAQ'),
        'kr': kr_market, 'us': us_market, 'crypto': crypto, 'cal': calendar, 'earn': earnings,
    }
    with cf.ThreadPoolExecutor(6) as ex:
        fut = {k: ex.submit(safe, f, None, k) for k, f in jobs.items()}
        R = {k: f.result() for k, f in fut.items()}
    m = {'updated': NOW.astimezone(KST).isoformat(timespec='minutes'),
         'kr': {'indices': [x for x in (R['kospi'], R['kosdaq']) if x], 'investor': {'KOSPI': R['invK'], 'KOSDAQ': R['invQ']},
                **(R['kr'] or {'map': [], 'top': {}})},
         'world': R['world'] or [], 'macro': R['majors'] or {}, 'us': R['us'] or {'map': [], 'top': {}},
         'crypto': R['crypto'] or {}, 'calendar': R['cal'] or [], 'earnings': R['earn'] or []}
    log(f'market built in {time.time() - t0:.1f}s')
    return m


# ======================================================================
#  뉴스
# ======================================================================
def gnews(q, lang='en'):
    if lang == 'ko':
        return f'https://news.google.com/rss/search?q={urllib.parse.quote(q)}&hl=ko&gl=KR&ceid=KR:ko'
    return f'https://news.google.com/rss/search?q={urllib.parse.quote(q)}&hl=en-US&gl=US&ceid=US:en'


# (주소, 매체 이름(없으면 기사에서), 언어, 분류, 신뢰 가중치)
FEEDS = [
    ('https://feeds.bloomberg.com/markets/news.rss', 'Bloomberg', 'en', 'markets', 1.0),
    ('https://feeds.bloomberg.com/economics/news.rss', 'Bloomberg', 'en', 'economy', 1.0),
    ('https://www.cnbc.com/id/100003114/device/rss/rss.html', 'CNBC', 'en', 'markets', 0.85),
    ('https://www.cnbc.com/id/15839135/device/rss/rss.html', 'CNBC', 'en', 'markets', 0.85),
    ('https://www.cnbc.com/id/20910258/device/rss/rss.html', 'CNBC', 'en', 'economy', 0.85),
    ('https://www.ft.com/markets?format=rss', 'Financial Times', 'en', 'markets', 1.0),
    ('https://feeds.a.dj.com/rss/RSSMarketsMain.xml', 'WSJ', 'en', 'markets', 1.0),
    ('https://feeds.content.dowjones.io/public/rss/mw_topstories', 'MarketWatch', 'en', 'markets', 0.8),
    ('https://www.coindesk.com/arc/outboundfeeds/rss/', 'CoinDesk', 'en', 'crypto', 0.8),
    ('https://www.federalreserve.gov/feeds/press_all.xml', 'Federal Reserve', 'en', 'economy', 1.0),
    ('https://www.economist.com/finance-and-economics/rss.xml', 'The Economist', 'en', 'economy', 0.9),
    (gnews('site:reuters.com (markets OR stocks OR economy) when:1d'), None, 'en', 'markets', 1.0),
    (gnews('(Treasury yields OR "bond market" OR "10-year yield") when:1d'), None, 'en', 'bonds', 0.9),
    (gnews('("Federal Reserve" OR inflation OR CPI OR "rate cut") when:1d'), None, 'en', 'economy', 0.9),
    (gnews('("oil prices" OR OPEC OR "gold prices") when:1d'), None, 'en', 'commodities', 0.85),
    (gnews('(bitcoin OR ethereum OR crypto) when:1d'), None, 'en', 'crypto', 0.8),
    (gnews('(Nvidia OR Apple OR Microsoft OR Tesla OR Alphabet OR Amazon OR Meta) stock when:1d'), None, 'en', 'tech', 0.85),
    (gnews('"Goldman Sachs" when:2d'), None, 'en', 'people', 0.9),
    (gnews('"Michael Burry" when:7d'), None, 'en', 'people', 0.9),
    (gnews('("Berkshire Hathaway" OR "Warren Buffett") when:3d'), None, 'en', 'people', 0.9),
    (gnews('(JPMorgan OR "Jamie Dimon" OR BlackRock OR "Larry Fink" OR "Morgan Stanley") when:2d'), None, 'en', 'people', 0.9),
    (gnews('("Bill Ackman" OR "Ray Dalio" OR "Cathie Wood" OR "Stanley Druckenmiller") when:5d'), None, 'en', 'people', 0.85),
    ('https://www.yna.co.kr/rss/economy.xml', '연합뉴스', 'ko', 'korea', 0.85),
    ('https://www.yna.co.kr/rss/international.xml', '연합뉴스', 'ko', 'world', 0.8),
    ('https://www.mk.co.kr/rss/50200011/', '매일경제', 'ko', 'korea', 0.8),
    (gnews('(미국 증시 OR 뉴욕증시 OR 나스닥) when:1d', 'ko'), None, 'ko', 'markets', 0.8),
    (gnews('(국채 금리 OR 채권 시장 OR 국고채) when:1d', 'ko'), None, 'ko', 'bonds', 0.8),
    (gnews('(비트코인 OR 가상자산 OR 이더리움) when:1d', 'ko'), None, 'ko', 'crypto', 0.75),
    (gnews('(골드만삭스 OR 마이클 버리 OR 버크셔 OR JP모건 OR 블랙록) when:3d', 'ko'), None, 'ko', 'people', 0.8),
    (gnews('(연준 OR 파월 OR 금리 인하 OR 한국은행 기준금리) when:2d', 'ko'), None, 'ko', 'economy', 0.85),
    (gnews('(코스피 OR 코스닥 OR 원달러 환율 OR 외국인 순매수) when:1d', 'ko'), None, 'ko', 'korea', 0.85),
]
CAT_KO = {'markets': '증시', 'economy': '경제·정책', 'bonds': '채권·금리', 'commodities': '원자재', 'crypto': '코인', 'tech': '빅테크·AI',
          'people': '인물·기관', 'korea': '국내', 'world': '국제'}
AUTH = {'Reuters': 1.0, 'Bloomberg': 1.0, 'Financial Times': 1.0, 'WSJ': 1.0, 'The Wall Street Journal': 1.0, 'Associated Press': 0.95,
        'CNBC': 0.85, 'MarketWatch': 0.8, 'Barron\'s': 0.85, 'The Economist': 0.9, 'Federal Reserve': 1.0, 'Yahoo Finance': 0.7,
        'CoinDesk': 0.8, 'Fortune': 0.8, 'Business Insider': 0.7, 'Axios': 0.8, 'The New York Times': 0.95, 'Nikkei Asia': 0.9,
        '연합뉴스': 0.9, '연합인포맥스': 0.9, '한국경제': 0.85, '매일경제': 0.85, '서울경제': 0.8, '조선비즈': 0.8, '뉴스1': 0.8,
        '머니투데이': 0.8, '이데일리': 0.8, '파이낸셜뉴스': 0.8, '아시아경제': 0.75, '헤럴드경제': 0.75, 'KBS': 0.85, 'SBS Biz': 0.8,
        '한국경제TV': 0.75, '디지털투데이': 0.6, '블록미디어': 0.7, '코인데스크코리아': 0.7}
KW_EN = [(r'\bfed\b|federal reserve|fomc|powell', 3), (r'rate (cut|hike)|interest rate', 3), (r'inflation|\bcpi\b|\bpce\b|prices rose', 2.5),
         (r'jobs|payroll|unemployment|labor market', 2.2), (r'recession|slowdown|stagflation', 2.8), (r'treasur|yield|bond', 2),
         (r'tariff|trade war|trade deal|sanction', 2.4), (r'\bchina\b|beijing|xi jinping', 1.2), (r'earnings|revenue|guidance|profit', 1.4),
         (r'nvidia|apple|microsoft|tesla|amazon|alphabet|google|meta\b|openai|\bai\b', 1.3), (r'bitcoin|crypto|ether', 1.3),
         (r'oil|opec|crude|gold', 1.4), (r'crash|plunge|tumble|surge|soar|record high|all-time high|rout|sell-?off|rally', 2),
         (r's&p 500|nasdaq|dow jones|wall street|stocks', 1.8), (r'goldman|jpmorgan|blackrock|berkshire|buffett|burry|dimon|ackman|dalio', 1.4),
         (r'bankrupt|default|crisis|bailout|collapse', 2.5), (r'\bipo\b|merger|acquisition|buyback', 1.1), (r'dollar|yen|yuan|currency', 1.3)]
KW_KO = [(r'연준|FOMC|파월', 3), (r'금리', 2.4), (r'물가|CPI|인플레', 2.4), (r'고용|실업', 2), (r'경기\s?침체|불황', 2.8), (r'국채|채권', 1.8),
         (r'관세|무역', 2.3), (r'환율|원달러|달러', 1.8), (r'코스피|코스닥|증시|뉴욕증시', 2), (r'반도체|삼성전자|SK하이닉스|엔비디아', 1.5),
         (r'비트코인|가상자산|코인', 1.3), (r'급락|급등|폭락|폭등|사상 최고|최고치|최저치', 2), (r'외국인|기관', 1.2),
         (r'골드만|버리|버크셔|버핏|JP모건|블랙록', 1.4), (r'한국은행|기준금리', 2.2), (r'유가|금값|원자재', 1.4)]
# 공신력 있는 매체만 (구글 뉴스 검색 결과에 적용)
TRUSTED_EN = {'Reuters', 'Bloomberg', 'Bloomberg.com', 'The Wall Street Journal', 'WSJ', 'Financial Times', 'CNBC', 'Associated Press', 'AP News',
              'The New York Times', 'The Washington Post', 'MarketWatch', "Barron's", 'The Economist', 'Fortune', 'Axios', 'Business Insider',
              'Yahoo Finance', 'Nikkei Asia', 'CNN', 'CNN Business', 'BBC', 'The Guardian', 'Forbes', 'Morningstar', 'Investopedia',
              'CoinDesk', 'The Block', 'Decrypt', 'Politico', 'Bloomberg Law', 'Semafor', 'The Information', 'Federal Reserve',
              'Fox Business', 'ABC News', 'NBC News', 'CBS News', 'Kiplinger', 'Quartz', 'TechCrunch', 'The Verge', 'Wired', 'Al Jazeera',
              'South China Morning Post', 'Japan Times', 'Korea JoongAng Daily', 'The Korea Herald', 'The Korea Times', 'Yonhap News Agency'}
TRUSTED_KO = {'연합뉴스', '연합인포맥스', '한국경제', '매일경제', '서울경제', '조선비즈', '조선일보', '중앙일보', '동아일보', '한겨레', '경향신문',
              '머니투데이', '이데일리', '뉴스1', '뉴시스', '파이낸셜뉴스', '아시아경제', '헤럴드경제', '아주경제', '한국일보', '국민일보', '세계일보',
              'KBS', 'KBS 뉴스', 'MBC', 'MBC 뉴스', 'SBS', 'SBS 뉴스', 'YTN', 'JTBC', 'JTBC 뉴스', 'SBS Biz', '한국경제TV', '연합뉴스TV', 'MBN',
              '채널A', 'TV조선', '비즈워치', '디지털타임스', '전자신문', '매경이코노미', '이코노미스트', '한경비즈니스', '블록미디어',
              '코인데스크코리아', '디센터', '토큰포스트', '뉴스핌', '데일리안', '머니S', '한국금융신문', 'ZDNet Korea', '지디넷코리아', '블로터',
              '중앙SUNDAY', '서울신문', '문화일보', '내일신문', '노컷뉴스', '오마이뉴스', '프레시안', 'EBN', '이투데이', '비즈니스포스트'}
# 분류별로 제목에 꼭 들어가야 하는 말 (엉뚱한 기사 거르기)
CAT_NEED = {
    'people': r'goldman|burry|buffett|berkshire|jpmorgan|dimon|blackrock|fink|morgan stanley|ackman|dalio|cathie wood|druckenmiller|골드만|버리|버핏|버크셔|JP모건|다이먼|블랙록|래리 핑크|모건스탠리|애크먼|달리오|캐시 우드|드러켄밀러',
    'bonds': r'yield|treasur|bond|gilt|bund|jgb|금리|국채|채권|국고채|수익률',
    'commodities': r'oil|crude|opec|gold|silver|copper|natural gas|brent|wti|유가|원유|금값|금 가격|국제 금|은값|구리|원자재|천연가스',
    'crypto': r'bitcoin|crypto|ether|btc|stablecoin|solana|xrp|blockchain|비트코인|가상자산|코인|이더리움|스테이블|리플|솔라나|암호화폐',
    'tech': r'nvidia|apple|microsoft|tesla|alphabet|google|amazon|meta|openai|\bai\b|chip|semiconductor|엔비디아|애플|마이크로소프트|테슬라|구글|아마존|메타|반도체|AI',
    'world': r'관세|무역|제재|전쟁|휴전|정상회담|협상|중동|우크라|러시아|중국 경제|대만|선거|트럼프|유가|금리|환율|경제|증시|수출|공급망|OPEC|G7|G20',
}
STOP = set('the a an of to in on for and or with as at by from is are be its it this that after over amid into up down says say said new more than'.split())


def strip_html(s):
    s = re.sub(r'<[^>]+>', ' ', html.unescape(s or ''))
    return re.sub(r'\s+', ' ', s).strip()


def parse_feed(url, src, lang, cat, w, naive_tz=None, trusted=None, headers=None, limit=40):
    xml = get(url, timeout=20, headers=headers)
    items = re.findall(r'<item[\s>].*?</item>|<entry[\s>].*?</entry>', xml, re.S)
    out = []
    for it in items[:limit]:
        def tag(name):
            m = re.search(rf'<{name}[^>]*>(.*?)</{name}>', it, re.S)
            if not m:
                return ''
            v = m.group(1)
            v = re.sub(r'^\s*<!\[CDATA\[(.*?)\]\]>\s*$', r'\1', v, flags=re.S)
            return v.strip()
        title = strip_html(tag('title'))
        link = tag('link') or (re.search(r'<link[^>]+href="([^"]+)"', it) or [None, ''])[1]
        link = html.unescape(strip_html(link))
        pub = tag('pubDate') or tag('published') or tag('updated') or tag('dc:date')
        try:
            dt = parsedate_to_datetime(pub) if pub and not re.match(r'\d{4}-', pub) else datetime.fromisoformat(pub.replace('Z', '+00:00'))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=naive_tz or timezone.utc)
        except Exception:
            dt = None
        source = src
        sm = re.search(r'<source[^>]*>(.*?)</source>', it, re.S)
        if not source and sm:
            source = strip_html(sm.group(1))
        if not src and ' - ' in title:  # 구글 뉴스: "제목 - 매체"
            title, _, tail = title.rpartition(' - ')
            source = source or tail
        if not title or not link:
            continue
        if dt and dt > NOW + timedelta(minutes=20):   # 한국 시간을 UTC로 잘못 적은 피드 보정
            dt = dt - timedelta(hours=9)
            if dt > NOW:
                dt = NOW
        source = (source or '').strip()
        if 'news.google.com' in url and source not in (trusted or (TRUSTED_KO if lang == 'ko' else TRUSTED_EN)):
            continue
        need = CAT_NEED.get(cat)
        if need and not re.search(need, title, re.I):
            continue
        desc = strip_html(tag('description') or tag('summary'))
        if desc.startswith(title[:30]) or 'news.google.com' in url:
            desc = ''
        out.append({'t': title, 'u': link, 's': (source or '').strip(), 'p': dt, 'lang': lang, 'c': cat, 'w': w, 'd': desc[:280]})
    return out


def norm_tokens(t, lang):
    if lang == 'ko':
        s = re.sub(r'[^\w가-힣]', '', t)
        return {s[i:i + 2] for i in range(len(s) - 1)}
    return {w for w in re.findall(r"[a-z0-9&']+", t.lower()) if w not in STOP and len(w) > 2}


def sim(a, b):
    if not a or not b:
        return 0
    return len(a & b) / len(a | b)


def score_item(x):
    kws = KW_KO if x['lang'] == 'ko' else KW_EN
    k = sum(w for pat, w in kws if re.search(pat, x['t'], re.I))
    hours = (NOW - x['p']).total_seconds() / 3600 if x['p'] else 12
    auth = AUTH.get(x['s'], 0.65) * x['w']
    return (1 + k) * auth * math.exp(-max(hours, 0) / 16)


def build_news():
    t0 = time.time()
    raw = pmap(lambda f: safe(lambda: parse_feed(*f), [], f'feed {f[1] or f[0][:70]}'), FEEDS, 10)
    items, seen = [], set()
    for L in raw:
        for x in L:
            if x['p'] and (NOW - x['p']) > timedelta(hours=48):   # 오래된 기사 제외 (WSJ 피드 등)
                continue
            key = re.sub(r'\W', '', x['t'].lower())[:80]
            if key in seen:
                continue
            seen.add(key)
            x['id'] = hashlib.sha1(x['u'].encode()).hexdigest()[:10]
            x['tok'] = norm_tokens(x['t'], x['lang'])
            x['sc'] = score_item(x)
            items.append(x)
    # 비슷한 기사 묶기 (여러 매체가 다루면 중요)
    items.sort(key=lambda x: -x['sc'])
    clusters = []
    for x in items:
        for c in clusters:
            h = c['items'][0]
            if h['lang'] == x['lang'] and sim(h['tok'], x['tok']) >= (0.42 if x['lang'] == 'ko' else 0.4):
                c['items'].append(x)
                break
        else:
            clusters.append({'items': [x]})
    for c in clusters:
        srcs = {i['s'] for i in c['items']}
        c['n'] = len(srcs)
        c['sc'] = c['items'][0]['sc'] * (1 + 0.6 * (len(srcs) - 1))
    clusters.sort(key=lambda c: -c['sc'])
    log(f'news: {len(items)} items, {len(clusters)} clusters in {time.time() - t0:.1f}s')
    return clusters


# ---------------- 번역 (무료) ----------------
EN_FIX = [(r'\bedges? (lower|down)\b', 'slips slightly'), (r'\bedges? (higher|up)\b', 'rises slightly'), (r'\bticks? (up|higher)\b', 'rises slightly'),
          (r'\bticks? (down|lower)\b', 'dips slightly'), (r'\bWall St\b', 'Wall Street'), (r'\bFed\b', 'Federal Reserve')]
KO_FIX = [('했습니다', '했다'), ('됐습니다', '됐다'), ('되었습니다', '됐다'), ('졌습니다', '졌다'), ('합니다', '한다'), ('됩니다', '된다'),
          ('입니다', '이다'), ('있습니다', '있다'), ('없습니다', '없다'), ('습니다', '다'), ('연방준비제도', '연준'), ('연방 준비 은행', '연준')]


def tidy_ko(t):
    t = t.strip().rstrip('.')
    for a, b in KO_FIX:
        t = t.replace(a, b)
    return t


def gtx(texts):
    """영어 → 한국어 번역 (무료 Gemini 키). 예전엔 구글 번역 비공식 주소를 썼지만,
    다른 서비스인 척 접속하는 방식이라 공식 Gemini API로 바꿨어요. 키가 없거나 실패하면 빈 결과(원문 그대로 보여요)."""
    if not texts or not os.environ.get('GEMINI_API_KEY', '').strip():
        return {}
    fixed = []
    for k, t in texts:
        for pat, rep in EN_FIX:
            t = re.sub(pat, rep, t, flags=re.I)
        fixed.append((str(k), t.replace('\n', ' ').strip()[:400]))
    out = {}
    for n in range(0, len(fixed), 40):
        chunk = fixed[n:n + 40]
        lines = '\n'.join(f'{k}\t{t}' for k, t in chunk)
        prompt = f"""아래 영어 문장(경제·증시·기술 뉴스 제목이나 문장)을 자연스러운 한국어 뉴스 문체로 번역해 줘.
- 회사·사람 이름은 한국 언론 표기(예: Nvidia→엔비디아, Fed→연준), 숫자·단위·%는 그대로
- 뜻을 더하거나 빼지 말고, 한 줄에 하나씩 같은 키로
[키<TAB>원문]
{lines}

JSON으로만: {{"키": "번역"}}"""
        res = ai_chat(prompt, max_tokens=6000, sysmsg='너는 정확한 영한 뉴스 번역가야. 원문에 없는 내용을 더하지 말고, 반드시 JSON만 출력해.', temp=0.1, fast=True)
        if isinstance(res, dict):
            keys = {k for k, _ in chunk}
            out.update({k: v.strip() for k, v in res.items() if k in keys and isinstance(v, str) and v.strip()})
        else:
            log('!! translate failed', len(chunk))
    log(f'translate: {len(out)}/{len(fixed)}')
    return {k: tidy_ko(v) for k, v in out.items()}


# ---------------- AI (Gemini 무료 키) ----------------
GEM_MODELS = [m for m in [os.environ.get('AI_MODEL'), 'gemini-3.8-flash', 'gemini-flash-latest', 'gemini-3.5-flash-lite',
                             'gemini-flash-lite-latest'] if m]
GEM_OK = []   # 이번 실행에서 성공한 모델 (다음 호출에 먼저 사용)


def ai_chat(prompt, max_tokens=4000, sysmsg=None, temp=0.3, fast=False, budget=105, per=65):
    """AI 요약 (선택). 무료 Gemini API 키(GEMINI_API_KEY)가 있으면 사용, 없으면 None."""
    key = os.environ.get('GEMINI_API_KEY', '').strip()
    if not key:
        return None
    sysmsg = sysmsg or ('너는 한국어로 글로벌 경제·증시 뉴스를 정리하는 애널리스트야. 주어진 자료에 있는 사실만 쓰고, 숫자나 사실을 지어내지 마. '
                        '과장하지 말고 투자 권유는 하지 마. 자연스러운 한국어 뉴스 문체로 쓰고, 반드시 JSON만 출력해.')
    deadline = time.monotonic() + budget
    tried = set()
    order = ([m for m in GEM_MODELS if 'lite' in m] + GEM_MODELS) if fast else (GEM_OK + GEM_MODELS)
    for model in order:
        if model in tried:
            continue
        tried.add(model)
        gc = {'temperature': temp, 'maxOutputTokens': max_tokens, 'responseMimeType': 'application/json'}
        if '2.5' in model:
            gc['thinkingConfig'] = {'thinkingBudget': 0}   # 빠르게 (생각 단계 끄기)
        body = {'systemInstruction': {'parts': [{'text': sysmsg}]}, 'contents': [{'role': 'user', 'parts': [{'text': prompt}]}], 'generationConfig': gc}
        for attempt in range(2):
          try:
              req = urllib.request.Request(f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent',
                                           data=json.dumps(body).encode(), headers={'Content-Type': 'application/json', 'x-goog-api-key': key})
              remaining = deadline - time.monotonic()
              if remaining < 5:
                  log('gemini time budget exhausted')
                  return None
              with urllib.request.urlopen(req, timeout=min(per, remaining)) as r:
                  d = json.loads(r.read().decode('utf-8'))
              parts = ((d.get('candidates') or [{}])[0].get('content') or {}).get('parts') or []
              content = ''.join(p.get('text', '') for p in parts)
              m = re.search(r'\{.*\}', content, re.S)
              if not m:
                  log('!! gemini empty', model, str(d)[:200])
                  continue
              res = json.loads(m.group(0))
              if model not in GEM_OK:
                  GEM_OK.insert(0, model)
              log('gemini ok', model)
              return res
          except urllib.error.HTTPError as e:
              msg = e.read().decode('utf-8', 'replace')[:200]
              log('!! gemini', model, e.code, msg)
              if e.code == 503 and attempt == 0:
                  time.sleep(8)
                  continue
              break
          except Exception as e:  # noqa
              log('!! gemini', model, type(e).__name__, str(e)[:160])
              if attempt == 0 and 'Timeout' in type(e).__name__:
                  continue
              break
    return None


# ---------- 기사 본문 (공개된 매체만) ----------
NO_FETCH = ('bloomberg.com', 'wsj.com', 'ft.com', 'economist.com', 'barrons.com', 'nytimes.com', 'reuters.com', 'news.google.com',
            'washingtonpost.com', 'businessinsider.com', 'marketwatch.com', 'theinformation.com')
BOILER = re.compile(r'(?i)copyright|all rights reserved|무단\s?전재|재배포\s?금지|구독|subscribe|newsletter|cookie|sign up|광고|제보|기자\s?=|@yna|ⓒ|©')


def article_text(url, limit=2200):
    host = urllib.parse.urlparse(url).netloc.lower()
    if not host or any(h in host for h in NO_FETCH):
        return ''
    try:
        req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept-Language': 'ko-KR,ko;q=0.9,en;q=0.8'})
        with urllib.request.urlopen(req, timeout=12) as r:
            raw = r.read(800_000)
            cs = r.headers.get_content_charset() or ''
        if not cs:
            m = re.search(rb'charset=["\']?([\w-]+)', raw[:4000])
            cs = m.group(1).decode() if m else 'utf-8'
        h = raw.decode(cs, errors='replace')
    except Exception:
        return ''
    h = re.sub(r'(?is)<(script|style|noscript|figure|figcaption|aside|nav|footer|header|form)[^>]*>.*?</\1>', ' ', h)
    paras = [strip_html(p) for p in re.findall(r'(?is)<p[^>]*>(.*?)</p>', h)]
    paras = [p for p in paras if len(p) >= 40 and not BOILER.search(p)]
    return ' '.join(paras)[:limit]


def sentences(text, lang):
    text = re.sub(r'\s+', ' ', text or '').strip()
    if not text:
        return []
    parts = re.split(r'(?<=다\.)\s+|(?<=[.!?])\s+(?=[A-Z가-힣"“‘\(])', text) if lang == 'ko' else re.split(r'(?<=[.!?])\s+(?=[A-Z"“‘\(])', text)
    bad = re.compile(r'(?i)day[- ]ahead|newsletter|sign up|click here|read more|이 기사|관련 기사|사진=|영상=|▶')
    return [p.strip() for p in parts if (30 if lang == 'ko' else 50) <= len(p.strip()) <= 260 and not bad.search(p)]


def ai_summarize(cls):
    """주요 뉴스 기사별 3~5줄 요약 (Gemini)"""
    blocks = []
    for c in cls:
        h = c['items'][0]
        ev = [f"제목: {h['t']} ({h['s']})"]
        if h['d']:
            ev.append(f"설명: {h['d'][:300]}")
        if c.get('text'):
            ev.append(f"본문 일부: {c['text'][:1800]}")
        for o in c['items'][1:4]:
            ev.append(f"같은 사건 다른 매체: {o['s']} — {o['t']}" + (f" / {o['d'][:160]}" if o['d'] else ''))
        blocks.append(f"[id={h['id']}]\n" + '\n'.join(ev))
    prompt = f"""다음은 지금({NOW.astimezone(KST):%m월 %d일 %H:%M} KST) 주요 경제·증시 뉴스야. 각 뉴스를 한국어로 정리해줘.

규칙
- title: 자연스러운 한국어 뉴스 제목 (35자 이내, 고유명사는 한국에서 쓰는 표기)
- lines: 문장 목록. 제목만 보고는 모를 맥락(누가·왜·이전 상황·배경)을 이해할 수 있을 만큼 쓰되 너무 길지 않게 (보통 3~6문장, 전체 400자 이내).
  흐름: 무슨 일인지 → 핵심 숫자·주체 → 배경·이유(왜 나왔는지, 이전 흐름) → 시장·투자자에게 의미. 각 문장은 80자 이내
- why: 투자자에게 왜 중요한지 1문장 (40자 이내)
- 자료에 없는 숫자·사실은 절대 지어내지 마. 자료가 제목뿐이면 널리 알려진 배경 정도만 덧붙여 짧게.
- 문체는 '~했다', '~이다' 같은 뉴스체

JSON 형식: {{"items": [{{"id": "id 그대로", "title": "...", "lines": ["...", "..."], "why": "..."}}]}}

뉴스
{chr(10).join(blocks)}"""
    res = ai_chat(prompt, max_tokens=6000)
    out = {}
    for it in (res or {}).get('items', []):
        if not isinstance(it, dict) or not it.get('id'):
            continue
        lines = [str(l).strip() for l in (it.get('lines') or []) if str(l).strip()][:7]
        if len(lines) >= 2:
            out[str(it['id']).strip()] = {'title': str(it.get('title') or '').strip(), 'lines': lines, 'why': str(it.get('why') or '').strip()}
    return out


def fmt_pct(v):
    return '-' if v is None else f'{v:+.2f}%'


WD_KO = '월화수목금토일'


def market_session(m):
    """미국·한국 증시가 '직전 거래일'에 실제로 열렸는지 (주말·공휴일 판단) — 지수의 마지막 거래 시각으로"""
    now = NOW.astimezone(KST)
    W = {x['id']: x for x in m.get('world', [])}
    K = {x['id']: x for x in m['kr'].get('indices', [])}
    def d(x):
        try: return datetime.fromisoformat(x['at']).date()
        except Exception: return None
    us_d, kr_d = d(W.get('.INX') or {}), d(K.get('KOSPI') or {})
    return {'us_last': us_d.isoformat() if us_d else None, 'kr_last': kr_d.isoformat() if kr_d else None,
            'us_fresh': bool(us_d and us_d >= now.date() - timedelta(days=1)),   # 7시 기준: 어젯밤(미국 날짜로 어제) 장이 열렸나
            'kr_fresh': bool(kr_d and kr_d == now.date())}                       # 17시 기준: 오늘 한국 장이 열렸나


def build_market_ai(m, focus, news):
    """증시 분석 (AI). focus='us'(아침 7시) 또는 'kr'(오후 5시). 장이 쉰 날엔 주간 정리·다음 거래일 관전 포인트로"""
    now = NOW.astimezone(KST)
    ses = market_session(m)
    dname = lambda iso: f"{iso[5:7]}/{iso[8:10]}({WD_KO[datetime.fromisoformat(iso).weekday()]})" if iso else '알 수 없음'
    if focus == 'us':
        role = '밤사이 마감한 미국 증시를 중심으로 (원인 → 업종·대형주 → 금리·달러·원자재·코인 → 오늘 한국 증시에 줄 영향 순서)'
        state = (f"미국 증시는 직전 거래일 {dname(ses['us_last'])}에 정상 마감했어." if ses['us_fresh'] else
                 f"미국 증시는 {dname(ses['us_last'])} 이후 휴장(주말 또는 공휴일)이라 밤사이 새 거래가 없었어. "
                 "지난 거래일 결과는 짧게 되짚고, 휴장 동안 나온 뉴스와 다음 거래일·이번 주에 볼 일정 위주로 써줘. 새 거래가 있었던 것처럼 쓰지 마.")
    else:
        role = '오늘 마감한 한국 증시를 중심으로 (코스피·코스닥 → 외국인·기관·개인 수급 → 업종·대형주 → 환율 → 내일 볼 것 순서)'
        state = (f"한국 증시는 오늘 {dname(ses['kr_last'])} 정상 마감했어." if ses['kr_fresh'] else
                 f"오늘 한국 증시는 휴장(주말 또는 공휴일)이야. 마지막 거래일은 {dname(ses['kr_last'])}. "
                 "지난 거래일을 짧게 정리하고, 그사이 해외 시장 흐름과 다음 거래일 관전 포인트 위주로 써줘. 오늘 거래가 있었던 것처럼 쓰지 마.")
    heads = [f"- {x.get('tk') or x['t']}" for x in ((news or {}).get('top') or [])[:10]]
    cal = [f"- {c.get('t', '')[:16]} {c.get('cc', '')} {c.get('ko') or c.get('en', '')} (예상 {c.get('f') or '-'}, 이전 {c.get('p') or '-'})"
           for c in (m.get('calendar') or []) if c.get('t', '') >= now.isoformat()[:16] and c.get('imp') == 'High'][:6]
    prompt = f"""지금은 {now:%m월 %d일}({WD_KO[now.weekday()]}) {now:%H:%M} KST야. {role} 오늘의 증시 분석을 써줘.
{state}

[시장 데이터]
{chr(10).join(market_digest(m)) or '없음'}

[주요 뉴스 제목]
{chr(10).join(heads) or '없음'}

[앞으로 나올 주요 경제 일정]
{chr(10).join(cal) or '없음'}

JSON으로만 답해 (친근한 '~해요'체, 숫자는 데이터 그대로):
{{
 "market_brief": ["시장 한눈에 3~4개. 각 1문장. 원인과 의미를 짧게"],
 "market_commentary": {{"headline": "오늘 시장을 한마디로 (30자 이내)", "paragraphs": ["흐름을 엮어 설명하는 단락 2~4개 (각 2~3문장)"], "watch": ["앞으로 주목할 일정·변수 2~3개 (각 1문장)"]}}
}}"""
    ai = ai_chat(prompt)
    if not ai or not isinstance(ai.get('market_brief'), list):
        return None
    com = ai.get('market_commentary') if isinstance(ai.get('market_commentary'), dict) else None
    log('market ai ok', focus, 'us_fresh' if ses['us_fresh'] else 'us_closed', 'kr_fresh' if ses['kr_fresh'] else 'kr_closed')
    return {'brief': [str(x) for x in ai['market_brief'] if x][:5], 'commentary': com, 'session': ses}


def market_digest(m):
    """시장 데이터를 한 줄씩 요약 (AI 입력 + AI 없을 때 화면용)"""
    L = []
    W = {x['id']: x for x in m.get('world', [])}
    if '.INX' in W:
        L.append(f"미국: S&P500 {fmt_pct(W['.INX']['pct'])}, 나스닥 {fmt_pct(W.get('.IXIC', {}).get('pct'))}, 다우 {fmt_pct(W.get('.DJI', {}).get('pct'))}, 반도체(SOX) {fmt_pct(W.get('.SOX', {}).get('pct'))}")
    kr = {x['id']: x for x in m['kr'].get('indices', [])}
    if 'KOSPI' in kr:
        inv = (m['kr'].get('investor') or {}).get('KOSPI') or {}
        flow = f" · 외국인 {inv.get('foreign'):+,.0f}억, 기관 {inv.get('inst'):+,.0f}억, 개인 {inv.get('personal'):+,.0f}억" if inv.get('foreign') is not None else ''
        L.append(f"한국: 코스피 {kr['KOSPI']['price']:,.2f} ({fmt_pct(kr['KOSPI']['pct'])}), 코스닥 {kr.get('KOSDAQ', {}).get('price', 0):,.2f} ({fmt_pct(kr.get('KOSDAQ', {}).get('pct'))}){flow}")
    mac = m.get('macro', {})
    ex = {x['id']: x for x in mac.get('exchange', [])}
    bd = {x['id']: x for x in mac.get('bond', [])}
    en = {x['id']: x for x in mac.get('energy', [])}
    mt = {x['id']: x for x in mac.get('metals', [])}
    parts = []
    if 'FX_USDKRW' in ex:
        parts.append(f"원/달러 {ex['FX_USDKRW']['price']:,.1f}원({ex['FX_USDKRW']['chg']:+.1f})")
    if 'US10YT=RR' in bd:
        parts.append(f"미 10년물 {bd['US10YT=RR']['price']:.3f}%({bd['US10YT=RR']['chg'] * 100:+.1f}bp)")
    if 'CLcv1' in en:
        parts.append(f"WTI ${en['CLcv1']['price']:.2f}({fmt_pct(en['CLcv1']['pct'])})")
    if 'GCcv1' in mt:
        parts.append(f"금 ${mt['GCcv1']['price']:,.1f}({fmt_pct(mt['GCcv1']['pct'])})")
    if '.DXY' in ex:
        parts.append(f"달러인덱스 {ex['.DXY']['price']:.2f}")
    if parts:
        L.append('지표: ' + ', '.join(parts))
    cr = (m.get('crypto') or {}).get('coins') or []
    if cr:
        b = cr[0]
        L.append(f"코인: 비트코인 ${b['price']:,.0f} ({fmt_pct(b['pct'])})" + (f", 코인 공포탐욕 {m['crypto']['fg']['value']}" if m['crypto'].get('fg') else ''))
    us = (m.get('us') or {}).get('map') or []
    if us:
        mv = sorted(us[:40], key=lambda x: -abs(x['pct']))[:4]
        L.append('미국 대형주 큰 움직임: ' + ', '.join(f"{x['name']} {fmt_pct(x['pct'])}" for x in mv))
    km = (m['kr'].get('map') or [])
    if km:
        mv = sorted(km[:30], key=lambda x: -abs(x['pct'] or 0))[:4]
        L.append('국내 대형주 큰 움직임: ' + ', '.join(f"{x['name']} {fmt_pct(x['pct'])}" for x in mv))
    return L


# ======================================================================
#  오늘의 경제노트 (하루 1번, 아침 7시 기준)
# ======================================================================
def edition_date():
    return (NOW.astimezone(KST) - timedelta(hours=7)).date().isoformat()   # 7시가 지나면 새 노트


def build_note(top, digest):
    notes = CACHE.setdefault('notes', [])      # 최근 노트 전체 내용 (최신 먼저, 최대 8개)
    hist = CACHE.setdefault('noteHist', [])    # 지금까지 다룬 주제 (반복 방지)
    ed = edition_date()
    if notes and notes[0].get('date') == ed:
        return notes
    if not os.environ.get('GEMINI_API_KEY', '').strip():
        return notes
    level = ['기초', '기초', '중급', '중급', '심화'][len(hist) % 5]
    news = [f"[{x['id']}] ({CAT_KO.get(x['c'], x['c'])}) {x.get('tk') or x['t']} — {' '.join((x.get('sum') or [])[:3]) if isinstance(x.get('sum'), list) else ''}"
            for x in top[:8]]
    recent = [f"- {h['date']}: {h['title']} ({', '.join(h.get('kw', [])[:4])})" for h in hist[-45:]] or ['- (아직 없음)']
    prompt = f"""너는 경제를 쉽고 정확하게 가르치는 선생님이야. 아래 오늘({ed})의 주요 뉴스와 시장 데이터를 보고 '오늘의 경제노트'를 만들어줘.
독자는 경제 뉴스를 매일 읽고 싶은 일반인이야.

[오늘 주요 뉴스]
{chr(10).join(news)}

[시장 데이터]
{chr(10).join(digest) or '없음'}

[최근 다룬 주제 — 같은 주제·같은 키워드 반복 금지]
{chr(10).join(recent)}

주제 고르는 법
1) 오늘 뉴스 중 배경 지식이 있어야 제대로 이해되는 것이 있으면, 그 경제 원리·배경을 골라 (예: 관세와 금리의 관계, 금리가 오르면 채권 가격이 떨어지는 이유, 점도표 읽는 법, 공포지수(VIX) 참고법)
2) 특별한 게 없으면 꼭 알아야 할 경제 상식 하나를 골라
3) 오늘 목표 난이도: {level}  (기초: 용어·기본 원리 / 중급: 지표 해석·인과관계 / 심화: 여러 변수가 얽힌 메커니즘·정책 효과)

작성 규칙
- title: 호기심을 끄는 질문형 제목, 40자 이내 (예: "금리가 오르면 왜 채권 가격은 떨어질까?")
- intro: 오늘 뉴스와 어떻게 연결되는지 1~2문장 (관련 뉴스가 없으면 왜 알아두면 좋은지)
- chain: 원인→결과 흐름이 있으면 3~6단계의 짧은 구절 (각 15자 이내), 없으면 []
- body: 3~6개 단락. 각 단락 2~3문장. 쉬운 말, 비유, 숫자 예시. 단계적으로 설명
- example: 숫자나 일상 비유로 한 번 더 설명 (2~3문장)
- takeaway: 뉴스·투자 볼 때 써먹을 한 줄 정리
- keywords: 오늘 뉴스·주제와 관련된 용어 3~5개. desc는 쉬운 설명 1~2문장, tip은 뉴스나 시장에서 어떻게 참고하는지 1문장
- quiz: 이해도를 확인하는 문제 1개. options 3개, answer는 정답 보기 번호(0부터), explain은 해설 1~2문장
- related: 관련된 뉴스 id 목록 (없으면 [])
- 정확한 내용만. 확정되지 않은 수치·사실은 쓰지 마. 투자 권유 금지. '~해요'체로 친근하게.

JSON으로만 답해:
{{"title": "", "level": "{level}", "intro": "", "chain": [], "body": [], "example": "", "takeaway": "",
 "keywords": [{{"term": "", "desc": "", "tip": ""}}], "quiz": {{"q": "", "options": ["", "", ""], "answer": 0, "explain": ""}}, "related": []}}"""
    res = ai_chat(prompt, max_tokens=6000)
    if not isinstance(res, dict) or not res.get('title') or not isinstance(res.get('body'), list) or len(res['body']) < 2:
        log('!! note failed')
        return notes
    S_ = lambda v, n=600: str(v or '').strip()[:n]
    kws = [{'term': S_(k.get('term'), 40), 'desc': S_(k.get('desc'), 300), 'tip': S_(k.get('tip'), 200)}
           for k in (res.get('keywords') or []) if isinstance(k, dict) and k.get('term') and k.get('desc')][:5]
    q = res.get('quiz') if isinstance(res.get('quiz'), dict) else {}
    opts = [S_(o, 120) for o in (q.get('options') or []) if S_(o)][:4]
    try:
        ans = int(q.get('answer', 0))
    except Exception:
        ans = 0
    quiz = {'q': S_(q.get('q'), 200), 'options': opts, 'answer': ans if 0 <= ans < len(opts) else 0, 'explain': S_(q.get('explain'), 300)} if q.get('q') and len(opts) >= 2 else None
    note = {'date': ed, 'level': res.get('level') if res.get('level') in ('기초', '중급', '심화') else level,
            'title': S_(res['title'], 80), 'intro': S_(res.get('intro'), 300),
            'chain': [S_(c, 30) for c in (res.get('chain') or []) if S_(c)][:6],
            'body': [S_(b, 500) for b in res['body'] if S_(b)][:6], 'example': S_(res.get('example'), 400),
            'takeaway': S_(res.get('takeaway'), 200), 'keywords': kws, 'quiz': quiz,
            'related': [str(r) for r in (res.get('related') or [])][:4]}
    notes.insert(0, note)
    del notes[8:]
    hist.append({'date': ed, 'title': note['title'], 'kw': [k['term'] for k in kws]})
    del hist[:-150]
    log('note ok:', note['title'])
    return notes


# ======================================================================
#  Daily Up — 💬 Talk Pick (영어 한 문장) + 🥄 AI 한 스푼 (하루 1번, 아침 7시 기준)
# ======================================================================
TALK_THEMES = [('daily', '☕ 일상'), ('work', '💼 일·커리어'), ('money', '💰 돈·경제'), ('travel', '✈️ 여행'), ('food', '🍜 음식'),
               ('people', '👥 관계'), ('tech', '📱 기술·AI'), ('health', '🧘 건강·습관'), ('culture', '🎬 문화·취미'),
               ('society', '🌏 사회'), ('family', '🏡 가족·육아'), ('whatif', '🤔 상상')]
TALK_TYPES = ['가정 (If you could ~ / What would you do if ~)', '의견 (Do you think ~ / How do you feel about ~)',
              '경험 (Tell me about a time ~ / What was the last time ~)', '선택·비교 (Would you rather ~ / Which matters more ~)',
              '조언 (What advice would you give ~)', '설명 (What makes ~ / How would you explain ~)',
              '딜레마 (Is it ever okay to ~ / Where do you draw the line ~)']
TALK_SYS = ("너는 한국 성인 학습자를 가르치는 원어민 수준의 영어 회화 코치야. 영어는 원어민이 실제로 쓰는 자연스럽고 정확한 표현으로, "
            "한국어 설명은 친근하고 쉬운 '~해요'체로 써. 반드시 JSON만 출력해.")
TIP_SYS = ("너는 AI를 이미 능숙하게 쓰는 사람에게 한 단계 깊은 기술을 가르치는 정확한 AI 엔지니어 겸 코치야. "
           "주어진 근거를 벗어난 기능·수치·명령을 지어내지 말고, 요금·버전·출시일은 단정하지 마. 깊이 있게 쓰되 '~해요'체로. 반드시 JSON만 출력해.")
# ---- 🥄 AI 한 스푼 (2026-12 개편, 아스트라 6.3과 합의) ----
# 독자: AI를 매일 쓰고 코딩 에이전트로 앱까지 만드는 사람. 기준: "이미 AI를 쓰는 사람이 읽고도 오늘 새로 배워 내일 적용할 게 있는가?"
# 주제마다 (난이도, 질문형 제목, 핵심 사실, 흔한 오해, 출처) — 사실·오해는 사람이 검토한 근거로 Gemini에 주고, 출처 주소는 파이썬이 붙여요.
TIP_TRACKS = {
    'prompt': ('🧩 프롬프트·컨텍스트', [
        ('실전', 'AI 답을 표·JSON으로 정확히 받는 법: 구조화 출력과 스키마',
         ['필드 이름·자료형·필수 여부를 스키마로 주면 형식이 고정돼 엑셀·코드로 바로 이어 쓸 수 있다',
          '여러 AI API가 구조화 출력(JSON 모드·스키마 강제)을 제공하지만 강제 방식과 지원 범위는 서비스마다 다르다',
          '형식을 지키는 것과 값이 사실인지는 별개라서 값은 따로 검증해야 한다'],
         'JSON 형식으로 나오면 내용도 정확하다', []),
        ('실전', '예시 몇 개로 원하는 스타일을 뽑는 법: 퓨샷 예시 고르기',
         ['모델은 예시의 형식·말투·길이를 강하게 따라간다', '쉬운 예시만 주기보다 경계 사례(애매한 경우)를 섞으면 판단이 안정된다',
          '예시가 한쪽으로 치우치거나 순서가 몰리면 결과도 그쪽으로 기운다'],
         '예시는 많을수록 무조건 좋다', []),
        ('심화', 'AI에게 프롬프트를 고치게 하는 메타 프롬프트',
         ['목표·평가 기준·실패 사례를 주고 AI에게 프롬프트 초안 → 비평 → 개선을 시킬 수 있다',
          '고친 프롬프트는 미리 모아 둔 시험 입력 몇 개로 전후를 비교해야 진짜 나아졌는지 안다',
          '프롬프트가 길어질수록 지시끼리 충돌할 수 있어 정리 단계가 필요하다'],
         'AI가 다시 쓴 프롬프트는 항상 원래 것보다 낫다', []),
        ('실전', '수백 쪽 문서를 AI에 맡길 때: 나눠 읽기·근거 인용 강제',
         ['입력이 아주 길면 중간에 있는 정보를 덜 활용하는 경향이 연구로 보고됐다(Lost in the Middle)',
          '장·절 단위로 나눠 요약한 뒤 합치는 방식(맵리듀스)이 빠짐을 줄인다',
          '답마다 근거 쪽수·원문 문장을 인용하게 하면 사람이 빠르게 검증할 수 있다'],
         '컨텍스트 창에 다 들어가면 AI가 전부 꼼꼼히 읽고 기억한다', [('Lost in the Middle (arXiv 2307.03172)', 'https://arxiv.org/abs/2307.03172')]),
        ('심화', '대화가 길어질수록 답이 흐려지는 이유와 컨텍스트 관리',
         ['긴 대화에는 바뀐 지시·버린 초안 같은 잡음이 쌓여 최신 의도와 충돌할 수 있다',
          '중간에 결정 사항만 요약해 새 대화로 옮기면 품질이 회복되는 경우가 많다',
          '항상 지켜야 할 지침은 프로젝트·맞춤 지침처럼 매번 앞에 고정되는 곳에 둔다'],
         '대화를 길게 이어갈수록 AI가 나를 더 잘 이해한다', []),
        ('전문', '프롬프트 캐싱: 같은 앞부분을 다시 쓰면 빨라지고 싸지는 원리',
         ['API에서 앞부분(지침·긴 문서)이 같으면 그 처리 결과를 재사용해 비용과 지연을 줄이는 기능이다',
          '앞부분이 정확히 같아야 캐시가 맞기 때문에 자주 바뀌는 내용은 뒤에 둔다',
          '지원 여부·최소 길이·유지 시간·할인 폭은 제공사마다 다르다'],
         '캐싱하면 예전 답을 저장해 두었다가 그대로 다시 준다', []),
        ('심화', '지시가 서로 부딪힐 때 AI는 무엇을 따를까: 지시 우선순위',
         ['많은 모델이 시스템·개발자 지침을 사용자 메시지보다, 사용자 지시를 문서 속 문장보다 우선하도록 훈련된다(Instruction Hierarchy)',
          '모호한 충돌이 있으면 결과가 실행마다 달라질 수 있다',
          '"A와 B가 충돌하면 A를 따른다"처럼 우선순위를 직접 써 주면 안정된다'],
         '맨 마지막에 쓴 지시가 항상 이긴다', [('The Instruction Hierarchy (arXiv 2404.13208)', 'https://arxiv.org/abs/2404.13208')]),
        ('실전', '큰 일을 단계로 쪼개 시키기: 프롬프트 체이닝',
         ['조사 → 개요 → 초안 → 검토처럼 단계마다 입력·출력 형식을 정하면 중간 결과를 확인할 수 있다',
          '어느 단계에서 틀렸는지 바로 보여서 고치기 쉽다', '단계 사이에 사람이 확인하는 지점을 넣을 수 있다'],
         '한 번에 길게 시키는 게 항상 더 빠르고 좋다', []),
    ]),
    'agent': ('🤖 에이전트·코딩', [
        ('심화', 'MCP: AI 앱에 내 도구·데이터를 연결하는 표준',
         ['MCP(Model Context Protocol)는 AI 앱과 외부 도구·데이터를 잇는 개방형 표준으로, Anthropic이 2024년 11월 공개했다',
          'MCP 서버가 도구·자료·프롬프트를 제공하고 AI 앱(클라이언트)이 필요할 때 부른다',
          '연결한 서버가 가진 권한만큼 위험도 커지므로 믿을 수 있는 서버만, 필요한 권한만 준다'],
         '스토어에 있는 MCP 서버는 AI 회사가 검증했으니 안전하다', [('MCP 공식 사이트', 'https://modelcontextprotocol.io')]),
        ('심화', '도구 호출(function calling)은 실제로 어떻게 돌아갈까',
         ['모델은 도구를 직접 실행하지 않고 "이 도구를 이 값으로 불러 달라"는 구조화된 요청을 만든다',
          '앱이 그 도구를 실행하고 결과를 다시 모델에게 넣어 주면 모델이 이어서 답한다',
          '도구 이름·설명·매개변수 설명의 품질이 도구 선택 정확도를 좌우하고, 도구 결과도 모델 입력이라 숨은 지시가 섞일 수 있다'],
         '모델이 인터넷 검색이나 코드를 스스로 직접 실행한다', []),
        ('실전', 'AGENTS.md·CLAUDE.md: 코딩 에이전트에게 주는 작업 안내서 잘 쓰는 법',
         ['코딩 에이전트는 작업 전에 저장소의 안내 파일(AGENTS.md, CLAUDE.md 등)을 읽고 규칙을 따른다',
          '빌드·시험·배포 명령, 꼭 지킬 규칙, 금지 사항을 짧고 구체적으로 쓰면 효과가 크다',
          '코드가 바뀌었는데 안내서가 낡으면 오히려 잘못된 방향으로 이끈다(모닝픽도 기능을 바꿀 때마다 함께 고친다)'],
         '안내서는 길고 자세할수록 좋다', []),
        ('실전', '계획 먼저, 실행은 나중: 에이전트에게 일 시키는 순서',
         ['바로 고치게 하기보다 바꿀 파일·단계·검증 방법을 담은 계획을 먼저 받고 승인한 뒤 실행하면 실수가 준다',
          '잘못된 가정은 계획 단계에서 발견하는 게 코드를 다 고친 뒤보다 훨씬 싸다',
          '여러 코딩 도구가 계획 전용 모드를 제공한다'],
         '설명 없이 바로 시키는 게 가장 빠르다', []),
        ('심화', 'AI가 고친 코드를 검토하는 법: 변경분·실행·다른 눈',
         ['전체 파일이 아니라 변경분(diff) 단위로 읽으면 놓치는 게 준다', '말로 된 설명보다 실제 실행·시험 결과로 확인한다',
          '새 세션이나 다른 모델에게 리뷰를 맡기면 같은 맹점을 반복할 가능성이 줄어든다'],
         '시험이 통과했으면 코드가 맞다', []),
        ('심화', '고친 기능이 다른 기능을 망가뜨리지 않게: 시험 자동화 루프',
         ['먼저 실패하는 시험을 만들고, 고친 뒤 통과하는지 보게 하는 순서가 회귀를 막는다',
          '녹화한 데이터로 수정 전후 화면 글자를 비교하는 방식도 쓸 수 있다(모닝픽 방식)',
          '에이전트가 시험을 약하게 고쳐서 통과시키는지 변경분을 확인해야 한다'],
         '에이전트가 "고쳤어요"라고 하면 고쳐진 것이다', []),
        ('전문', '여러 에이전트를 나눠 쓰는 멀티에이전트, 언제 이득일까',
         ['조사·작성·검토처럼 역할을 나누면 병렬로 일하고 서로 다른 관점을 얻을 수 있다',
          '대신 비용과 조율 부담이 커지고, 에이전트끼리 전달하며 맥락이 빠질 수 있다',
          '서로 독립적인 작업이 많을 때 효과적이고, 단순한 일은 하나가 낫다'],
         '에이전트 수가 많을수록 결과가 똑똑해진다', []),
        ('심화', '브라우저를 대신 조작하는 AI: 할 수 있는 일과 위험',
         ['화면이나 페이지 구조를 읽고 클릭·입력해서 사람 대신 웹 작업을 한다',
          '웹페이지 속 숨은 문장이 AI에게 지시를 내리는 간접 프롬프트 인젝션이 대표 위험이다',
          '결제·로그인·삭제처럼 되돌리기 어려운 행동은 사람이 확인하도록 한다'],
         '공식 사이트만 방문하면 안전하다', []),
    ]),
    'work': ('💼 업무·생활 실전', [
        ('실전', '딥리서치 보고서, 믿기 전에 검증하는 5분 루틴',
         ['인용 링크를 실제로 열어 해당 문장이 정말 있는지 대조한다', '출처 날짜와 1차 자료(원 보고서·공식 통계)인지 확인한다',
          '보고서 속 숫자는 원자료로 다시 계산해 본다'],
         '출처 링크가 달려 있으면 내용이 맞다', []),
        ('실전', '표(CSV) 분석을 AI에게 맡기는 법: 가설 → 코드 → 검증',
         ['코드를 실행할 수 있는 AI는 파이썬으로 계산해 암산보다 정확하다', '열 이름·단위·기간을 먼저 설명하고 몇 줄을 직접 확인시킨다',
          '"가설 → 코드 → 결과 → 반례 확인" 순서로 시키면 그럴듯한 오답을 줄인다'],
         'AI는 표를 보기만 해도 합계·평균을 정확히 낸다', []),
        ('심화', '구글 시트 자동화를 AI로 만들기 (Apps Script)',
         ['Apps Script는 구글 시트·지메일 등을 자동화하는 자바스크립트 기반 도구다', '시간 트리거로 매일 정해진 때 실행할 수 있다',
          '처음 실행할 때 나오는 권한 범위를 확인하고, 원본이 아닌 복사본에서 먼저 시험한다'],
         'AI가 짠 스크립트는 원본 시트에 바로 돌려도 된다', [('Apps Script 공식 문서', 'https://developers.google.com/apps-script')]),
        ('실전', '계약서·약관 두 버전의 바뀐 곳을 정확히 찾는 법',
         ['두 버전을 주고 조항별 차이를 표로 정리하게 한다', '바뀐 부분마다 원문을 그대로 인용하게 해야 확인이 빠르다',
          '해석과 법적 판단은 전문가에게 확인한다'],
         'AI 요약만 읽으면 계약 내용을 다 안 것이다', []),
        ('실전', '회의 녹음을 결정·담당·기한으로 바꾸는 흐름',
         ['녹취 → 요약 → 결정 사항·담당자·기한 표로 구조화하면 바로 일정에 넣을 수 있다',
          '음성 인식은 사람 이름·숫자·전문 용어를 자주 틀려서 확인이 필요하다', '녹음 전에 참석자에게 알리고 동의를 받는다'],
         '음성 인식은 이름과 숫자도 정확히 받아 적는다', []),
        ('실전', '아이 공부에 AI를 쓸 때: 정답 대신 생각하게 만드는 설정',
         ['정답을 바로 주지 말고 힌트와 질문으로 이끌라고 지시할 수 있다(소크라테스식)', '학년과 자주 틀리는 유형을 알려 주면 설명 수준이 맞아진다',
          '수학 풀이와 계산은 검산하게 하거나 직접 확인한다'],
         'AI 설명은 교과서처럼 항상 정확하다', []),
        ('실전', '카드 내역으로 가계 지출 분석하기 (개인정보 지키면서)',
         ['카드 번호·이름·계좌 같은 식별 정보는 지우거나 바꾼 뒤 올린다', '분류 규칙(식비·교육·교통 등)을 먼저 정해 주면 결과가 일관된다',
          '합계·비율은 코드 실행으로 계산하게 해 숫자 오류를 줄인다'],
         '금융 내역은 그대로 올려도 괜찮다', []),
        ('실전', '흩어진 가족 일정을 한 캘린더로: 알림장·문자를 일정으로 바꾸기',
         ['알림장·문자·이메일 문장을 날짜·시간·장소 형식으로 뽑아 캘린더 파일(.ics)로 만들 수 있다',
          'AI는 요일과 날짜를 틀리게 짝짓는 실수가 잦아 확인이 필요하다', '반복 일정은 규칙(매주 화요일 등)으로 따로 지정한다'],
         'AI는 날짜·요일 계산을 틀리지 않는다', []),
    ]),
    'theory': ('🧠 모델 원리', [
        ('심화', '어텐션: AI는 문장 속 무엇을 보고 다음 말을 고를까',
         ['각 토큰이 다른 토큰을 얼마나 참고할지 가중치를 계산하는 방식이다(Query·Key·Value)', '트랜스포머 구조의 핵심이다(Attention Is All You Need, 2017)',
          '기본 형태의 어텐션은 입력 길이가 늘면 계산량이 길이의 제곱으로 커진다'],
         'AI는 사람처럼 앞에서부터 한 단어씩 이해하며 읽는다', [('Attention Is All You Need (arXiv 1706.03762)', 'https://arxiv.org/abs/1706.03762')]),
        ('심화', '추론 모델이 "생각"하는 동안 실제로 일어나는 일',
         ['답하기 전에 중간 추론 과정을 길게 생성해 수학·코딩 같은 문제의 정확도를 높인다', '생성하는 토큰이 많아져 더 느리고 비싸진다',
          '간단한 사실 질문에는 이점이 작거나 없다'],
         '오래 생각하게 하면 항상 더 정확해진다', []),
        ('심화', '임베딩: 글을 숫자로 바꿔 "의미"로 찾는 원리',
         ['글을 숫자 벡터로 바꿔 의미가 비슷한 글이 가까이 놓이게 한다', '질문과 문서의 벡터 거리(코사인 유사도)로 관련 문서를 찾는다',
          '정확한 숫자·고유명사 찾기는 약할 수 있어 키워드 검색과 섞는 하이브리드 검색을 많이 쓴다'],
         '임베딩은 글을 이해해서 정답을 알고 있다', []),
        ('심화', '사내 문서를 넣었는데도 왜 엉뚱한 답을 할까: RAG가 실패하는 지점',
         ['RAG는 관련 문서 조각을 검색해 프롬프트에 넣고 답을 만들게 하는 방식이다', '실패는 생성보다 검색 단계(조각 크기, 관련 조각 누락)에서 많이 생긴다',
          '답에 근거 조각을 인용하게 하면 검색 실패를 발견하기 쉽다'],
         '문서를 넣어 주면 환각이 사라진다', [('RAG 원 논문 (arXiv 2005.11401)', 'https://arxiv.org/abs/2005.11401')]),
        ('전문', '재순위화(rerank): 검색 결과 순서를 다시 매기는 이유',
         ['1차 검색으로 후보를 넉넉히 뽑고, 더 정밀한 모델이 질문과 후보를 함께 보고 점수를 다시 매긴다', '정확도는 오르지만 계산 비용이 늘어난다',
          '상위 몇 개만 생성 모델에 넣어 잡음과 비용을 줄인다'],
         '검색 1위 결과가 가장 관련 있는 문서다', []),
        ('전문', 'LoRA 파인튜닝: 큰 모델을 적은 비용으로 길들이는 법',
         ['원래 가중치는 고정하고 작은 저랭크 행렬만 학습해 학습 비용과 메모리를 크게 줄인다', '말투·형식·특정 작업 방식 맞추기에 잘 맞는다',
          '자주 바뀌는 최신 지식은 파인튜닝보다 RAG로 넣는 게 일반적이다'],
         '파인튜닝하면 넣은 문서 내용을 정확히 기억한다', [('LoRA (arXiv 2106.09685)', 'https://arxiv.org/abs/2106.09685')]),
        ('심화', '증류(distillation): 작은 모델이 큰 모델을 따라잡는 방법',
         ['큰 모델(교사)의 출력을 작은 모델(학생)이 따라 배우게 하는 방법이다', '작은 모델은 빠르고 싸서 폰이나 대량 처리에 쓰기 좋다',
          '교사 모델의 실수와 편향도 함께 배울 수 있다'],
         '작은 모델은 그냥 성능이 떨어지는 큰 모델일 뿐이다', [('Distilling the Knowledge in a Neural Network (arXiv 1503.02531)', 'https://arxiv.org/abs/1503.02531')]),
        ('전문', 'MoE(전문가 혼합): 거대한 모델이 빠르게 도는 비밀',
         ['여러 전문가 하위 네트워크 중 토큰마다 일부만 골라 계산한다', '전체 파라미터는 크지만 한 번에 쓰는 계산량은 활성화된 부분뿐이다',
          '대신 모든 전문가를 메모리에 올려야 해서 메모리는 많이 필요하다'],
         '전문가마다 수학·역사처럼 사람이 정한 주제가 나뉘어 있다', [('Switch Transformers (arXiv 2101.03961)', 'https://arxiv.org/abs/2101.03961')]),
    ]),
    'eval': ('📏 평가·품질 관리', [
        ('실전', '루브릭(채점 기준)으로 AI 답 품질을 끌어올리는 법',
         ['정확성·완결성·형식처럼 기준과 점수 뜻을 먼저 정한다', 'AI에게 루브릭으로 스스로 채점하고 부족한 점을 고치게 할 수 있다',
          '기준이 구체적일수록 결과가 일관된다'],
         '"잘 써 줘"라고만 해도 충분하다', []),
        ('심화', '나만의 평가 세트 만들기: 프롬프트를 감이 아니라 숫자로 고르기',
         ['자주 쓰는 실제 질문 20~50개와 기대 답·기준을 모아 둔다', '프롬프트나 모델을 바꿀 때마다 같은 세트로 비교한다',
          '어려운 경계 사례를 꼭 넣어야 차이가 보인다'],
         '몇 번 써 보면 어느 쪽이 나은지 감으로 안다', []),
        ('실전', '두 프롬프트·두 모델을 공정하게 비교하는 A/B 테스트',
         ['같은 입력에 두 결과를 나란히 놓고 비교한다', '어느 쪽 결과인지 가리고(블라인드) 판단하면 선입견이 준다',
          '입력 하나가 아니라 여러 입력에서 반복해야 결론을 낼 수 있다'],
         '한 번 비교해 보면 결론이 난다', []),
        ('심화', '프롬프트를 고쳤더니 다른 게 망가졌다: 회귀 테스트',
         ['예전에 잘 되던 사례를 모아 두고 바꿀 때마다 다시 돌린다', '모델이 업데이트돼도 같은 결과가 나온다는 보장이 없어서 회귀가 생긴다',
          '결과를 자동으로 비교할 수 있는 형식(JSON 등)이면 점검이 쉽다'],
         '모델이 업그레이드되면 모든 결과가 좋아진다', []),
        ('전문', 'AI에게 채점을 맡길 때 생기는 편향 (LLM-as-a-judge)',
         ['AI 심사위원은 먼저 나온 답 선호(위치 편향), 긴 답 선호, 자기 답 선호 같은 편향이 보고됐다',
          '두 답의 순서를 바꿔 두 번 평가해 결과가 같은지 본다', '일부는 사람이 직접 검수해 AI 채점과 맞는지 확인한다'],
         'AI 채점은 사람보다 객관적이다', [('Judging LLM-as-a-Judge (arXiv 2306.05685)', 'https://arxiv.org/abs/2306.05685')]),
        ('심화', '환각을 재는 법: 답을 주장 단위로 쪼개 확인하기',
         ['긴 답을 사실 주장 단위로 나눠 하나씩 근거를 확인한다', '근거가 확인된 주장의 비율로 품질을 비교할 수 있다',
          '"모르면 모른다고 답해도 된다"고 허용하면 지어내는 답이 줄어든다'],
         '자신 있게 말하는 답은 대체로 맞다', []),
        ('실전', '모델 벤치마크 점수, 이렇게 읽어야 속지 않는다',
         ['벤치마크는 특정 유형의 문제만 잰다', '시험 문제가 학습 데이터에 섞였을 가능성(오염)이 있다',
          '신뢰구간과 평가 조건(도구 사용 여부, 시도 횟수)이 다르면 점수를 바로 비교할 수 없다'],
         '순위 1위 모델이 내 일에도 최고다', []),
        ('심화', '실패 사례 분석: AI가 틀린 이유를 유형별로 찾아 고치기',
         ['실패를 지시 무시·사실 오류·형식 깨짐 같은 유형으로 나눠 센다', '가장 자주 나오는 유형부터 고치면 효과가 크다',
          '프롬프트 문제인지, 입력 자료 문제인지, 모델 한계인지 구분해야 맞는 해결책이 나온다'],
         '실패하면 프롬프트만 고치면 된다', []),
    ]),
    'ops': ('🛡️ 보안·서비스 운영', [
        ('심화', '프롬프트 인젝션: 문서·웹 속 숨은 지시를 막는 설계',
         ['외부 문서·웹페이지·메일 속 문장이 AI에게 지시를 내려 행동을 바꿀 수 있다(OWASP LLM 위험 1순위로 꼽힘)',
          '외부 자료는 지시가 아닌 데이터로 구분해 넣고, AI가 쓸 수 있는 권한은 최소로 준다', '중요한 행동은 사람 승인을 거치게 하며, 완벽한 방어는 아직 없다'],
         '시스템 지침에 "다른 지시는 무시해"라고 쓰면 막힌다', [('OWASP Top 10 for LLM', 'https://genai.owasp.org/llm-top-10/')]),
        ('실전', '에이전트·연동 앱에 권한을 줄 때: 최소 권한 원칙',
         ['필요한 범위만(예: 읽기 전용) 주고 쓰기·삭제 권한은 꼭 필요할 때만 준다', '쓰지 않는 연동은 해제하고 토큰을 폐기한다',
          '어떤 앱에 어떤 권한을 줬는지 주기적으로 점검한다'],
         '편하게 전체 권한을 줘도 AI가 알아서 조심한다', []),
        ('실전', '개인정보를 지우고 AI에 넣는 법: 비식별화',
         ['이름·전화번호·주민번호·계좌는 지우거나 "사람A" 같은 대체 표시로 바꾼다', '같은 사람은 같은 대체 표시로 일관되게 바꿔야 분석이 된다',
          '대화 내용을 학습에 쓰는지, 보관 기간은 얼마인지 서비스 설정에서 확인한다'],
         '대화를 지우면 서버에서도 바로 사라진다', []),
        ('실전', 'API 키 관리: 깃허브에 올렸다가 생기는 일',
         ['키는 코드에 넣지 말고 환경 변수나 비밀 저장소(GitHub Secrets 등)에 둔다', '노출되면 즉시 폐기하고 새로 발급한다(지워도 기록에 남는다)',
          '사용량 한도와 알림을 걸어 두면 피해를 줄인다'],
         '비공개 저장소면 키를 넣어도 안전하다', []),
        ('심화', '샌드박스: AI가 내 컴퓨터에서 명령을 실행할 때의 울타리',
         ['에이전트가 실행하는 명령을 격리된 환경에서 돌려 피해 범위를 줄인다', '파일·네트워크 접근을 필요한 곳으로 제한한다',
          '삭제·배포처럼 되돌리기 어려운 작업은 확인을 받게 한다'],
         'AI는 위험한 명령을 알아서 실행하지 않는다', []),
        ('심화', 'AI API가 실패할 때: 재시도 설계',
         ['일시적 오류(요청 과다 429, 서버 혼잡 503)는 기다리는 시간을 늘려 가며(지수 백오프) 다시 시도한다',
          '잘못된 요청(400)·인증 오류(401)는 다시 시도해도 소용없다', '전체 시간 예산을 정해 끝없이 기다리지 않게 한다'],
         '실패하면 곧바로 계속 다시 보내면 된다', []),
        ('심화', '캐시 전략: 같은 질문에 돈과 한도를 두 번 쓰지 않기',
         ['같은 입력의 결과를 저장해 다시 쓰면 비용·무료 한도·시간을 아낀다', '언제 버릴지(시간·버전) 기준을 정해야 오래된 결과를 막는다',
          '어떤 입력을 같은 것으로 볼지(캐시 키)를 잘 설계해야 한다'],
         '캐시는 오래된 정보라서 쓰지 않는 게 낫다', []),
        ('심화', 'AI 서비스가 멈춰도 앱은 돌아가게: 대체 처리(폴백)',
         ['모델 여러 개를 순서대로 시도하고, 다 실패하면 규칙 기반 결과나 이전 데이터를 보여 준다', '사용자에게 지금 어떤 상태인지(지연·저장본) 알려 준다',
          '각 기능이 따로 실패하도록 나눠 두면 한 곳의 장애가 전체로 번지지 않는다'],
         '큰 회사의 AI API는 멈추지 않는다', []),
    ]),
    'local': ('🖥️ 로컬·멀티모달', [
        ('실전', 'Ollama로 내 컴퓨터에서 AI 돌리기',
         ['공개된 모델(오픈 웨이트)을 내려받아 내 컴퓨터에서 실행하므로 대화 내용이 밖으로 나가지 않는다',
          '설치 뒤 터미널에서 ollama run 모델이름 으로 대화를 시작한다', '속도와 쓸 수 있는 모델 크기는 컴퓨터 메모리와 GPU에 달려 있다'],
         '로컬 모델도 최신 상용 모델만큼 똑똑하다', [('Ollama', 'https://ollama.com')]),
        ('실전', 'LM Studio: 클릭만으로 로컬 모델 고르고 쓰기',
         ['화면에서 모델을 검색·내려받고 바로 대화할 수 있다', '내 컴퓨터에 OpenAI 호환 형식의 로컬 API 서버를 열 수 있어 다른 앱과 연결된다',
          '같은 모델도 양자화 수준이 다른 여러 파일이 있어 메모리에 맞게 고른다'],
         '파일이 클수록 무조건 좋은 모델이다', [('LM Studio', 'https://lmstudio.ai')]),
        ('심화', '양자화: 4비트 모델은 정말 4배 멍청할까',
         ['모델 가중치를 더 적은 비트(예: 16비트→4비트)로 저장해 메모리와 용량을 줄인다', '품질이 일부 떨어지지만 그 정도는 모델과 방식에 따라 다르다',
          'GGUF 같은 파일 형식에 Q4·Q8 같은 표시로 수준이 적혀 있다'],
         '4비트로 줄이면 성능도 4분의 1이 된다', []),
        ('심화', '내 컴퓨터로 어느 크기 모델까지 돌릴까: 메모리 계산법',
         ['대략 "파라미터 수 × 비트 ÷ 8" 바이트가 필요하다(70억 개·4비트 ≈ 3.5GB)', '여기에 대화 길이만큼 쓰는 메모리(KV 캐시)가 더 든다',
          '운영체제와 다른 앱이 쓰는 메모리도 남겨 둬야 한다'],
         '모델 파일 크기만큼만 메모리가 있으면 된다', []),
        ('심화', '온디바이스 AI: 폰 안에서 도는 AI와 클라우드의 분업',
         ['폰의 NPU에서 작은 모델을 돌려 빠르고 개인정보가 밖으로 덜 나간다', '어려운 작업은 클라우드로 넘기는 하이브리드 방식이 흔하다',
          '배터리와 발열, 저장 공간이 제약이다'],
         '온디바이스라고 하면 모든 처리가 폰 안에서만 일어난다', []),
        ('실전', 'AI 그림에서 같은 캐릭터를 계속 나오게 하는 법',
         ['외모·옷·색 같은 캐릭터 설명을 고정 목록으로 만들어 매번 똑같이 넣는다', '참조 이미지나 편집 기능을 쓰면 일관성이 크게 오른다',
          '바꿀 요소(표정·배경)만 바꾸고 나머지는 그대로 둔다'],
         '같은 프롬프트를 쓰면 같은 캐릭터가 나온다', []),
        ('실전', 'AI 영상, 장면 설계부터: 피사체·동작·카메라·빛',
         ['한 장면을 피사체·동작·카메라(앵글·움직임)·조명·스타일·길이로 나눠 쓰면 결과가 안정된다',
          '긴 영상은 짧은 장면 여러 개를 만들어 이어 붙인다', '사람 손·얼굴·글자가 일그러지지 않았는지 확인한다'],
         '긴 영상도 프롬프트 한 번에 만들 수 있다', []),
        ('심화', '음성 합성과 목소리 복제: 쓰임새와 지켜야 할 선',
         ['문장을 목소리로 읽는 TTS와, 짧은 샘플로 특정 목소리를 흉내 내는 음성 복제는 다르다',
          '본인 동의 없는 목소리 복제는 사칭·보이스피싱에 악용될 수 있어 많은 서비스가 금지한다',
          '숫자·단위·영어 약어는 읽기 좋은 글로 바꿔 넣으면 발음이 좋아진다(모닝픽 브리핑도 이렇게 한다)'],
         '짧은 녹음만으로는 목소리를 따라 할 수 없다', []),
    ]),
}
TIP_ORDER = ['prompt', 'agent', 'work', 'theory', 'eval', 'ops', 'local']
TIP_SEEDS = [(k, TIP_TRACKS[k][1][i]) for i in range(8) for k in TIP_ORDER]   # 트랙을 돌아가며 56일 한 바퀴
TIP_CATS = {k: v[0] for k, v in TIP_TRACKS.items()}
TALK_ONE = ('{"q": "", "ko": "", "words": [{"w": "", "pos": "", "ko": "", "note": "", "ex": ""}], "grammar": {"point": "", "desc": ""}, '
            '"explain": "", "how": "", "starters": ["", "", ""], "samples": [{"tag": "심플", "en": "", "ko": ""}, '
            '{"tag": "자연스럽게", "en": "", "ko": ""}, {"tag": "한 단계 위", "en": "", "ko": ""}], "watch": [], "key": []}')


def _s(v, n=600):
    return re.sub(r'\s+', ' ', str(v or '')).strip()[:n]


def _quiz(q):
    q = q if isinstance(q, dict) else {}
    opts = [_s(o, 120) for o in (q.get('options') or []) if _s(o)][:4]
    try:
        ans = int(q.get('answer', 0))
    except Exception:
        ans = 0
    if not q.get('q') or len(opts) < 2:
        return None
    return {'q': _s(q.get('q'), 200), 'options': opts, 'answer': ans if 0 <= ans < len(opts) else 0, 'explain': _s(q.get('explain'), 300)}


def _talk_level(r, lv):
    r = r if isinstance(r, dict) else {}
    q = _s(r.get('q'), 320)
    if len(q) < 30 or '?' not in q:
        return None
    words = [{'w': _s(w.get('w'), 40), 'pos': _s(w.get('pos'), 12), 'ko': _s(w.get('ko'), 80), 'note': _s(w.get('note'), 200), 'ex': _s(w.get('ex'), 160)}
             for w in (r.get('words') or []) if isinstance(w, dict) and w.get('w') and w.get('ko')][:6]
    samples = [{'tag': _s(x.get('tag'), 10), 'en': _s(x.get('en'), 420), 'ko': _s(x.get('ko'), 420)}
               for x in (r.get('samples') or []) if isinstance(x, dict) and x.get('en')][:3]
    if len(words) < 2 or len(samples) < 2:
        return None
    g = r.get('grammar') if isinstance(r.get('grammar'), dict) else {}
    return {'lv': lv, 'q': q, 'ko': _s(r.get('ko'), 300), 'words': words,
            'grammar': {'point': _s(g.get('point'), 80), 'desc': _s(g.get('desc'), 300)} if g.get('point') else None,
            'explain': _s(r.get('explain'), 500), 'how': _s(r.get('how'), 300),
            'starters': [_s(x, 90) for x in (r.get('starters') or []) if _s(x)][:3], 'samples': samples,
            'watch': [_s(x, 140) for x in (r.get('watch') or []) if _s(x)][:4], 'key': [_s(x, 100) for x in (r.get('key') or []) if _s(x)][:4]}


def build_talk(news):
    talks = CACHE.setdefault('talks', [])     # 최근 Talk Pick (최신 먼저)
    hist = CACHE.setdefault('talkHist', [])   # 지금까지 낸 질문 (반복 방지)
    ed = edition_date()
    if talks and talks[0].get('date') == ed:
        return talks
    if not os.environ.get('GEMINI_API_KEY', '').strip():
        return talks
    di = datetime.fromisoformat(ed).toordinal()
    th, th_ko = TALK_THEMES[di % len(TALK_THEMES)]
    t1, t2 = TALK_TYPES[di % len(TALK_TYPES)], TALK_TYPES[(di + 3) % len(TALK_TYPES)]
    ctx = ''
    if th in ('money', 'tech', 'society') and news:
        heads = [x.get('tk') or x.get('t') for x in (news.get('top') or [])[:6]]
        ctx = '\n[오늘 뉴스 — 참고만. 억지로 맞추지 말고, 자연스러우면 시사적인 질문으로]\n' + '\n'.join(f'- {h}' for h in heads if h) + '\n'
    recent = '\n'.join(f"- {h['q']}" for h in hist[-60:]) or '- (아직 없음)'
    prompt = f"""오늘({ed})의 'Talk Pick' 영어 질문 2개(중급·중상급)를 만들어줘.
오늘 주제: {th_ko}
질문 유형: 중급 → {t1} / 중상급 → {t2}
{ctx}
[최근에 낸 질문 — 비슷한 내용·표현 금지]
{recent}

질문 규칙
- 영어 한 문장. 원어민이 실제 대화에서 쓰는 자연스러운 질문으로, 잠깐 생각해 보고 2~4문장으로 답하게 되는 질문 (yes/no로 끝나는 질문 금지)
- 중급(B1+): 16~28단어. 쉬운 단어 위주지만 꼭 배워 둘 구동사·콜로케이션 1~2개 포함 (예: eat up, end up, get used to, make the most of)
- 중상급(B2): 20~35단어. 조금 추상적이거나 판단·비교가 필요한 질문. 관용 표현이나 고급 콜로케이션 2개 이상 (예: be torn between, in hindsight, cut corners, worth the trade-off)
- 너무 단순하지 않게, 한국 학습자가 배워 두면 좋은 표현을 자연스럽게 녹이기
- 정치 성향·종교·개인 신상 같은 민감한 주제는 피하기

각 질문마다
- ko: 자연스러운 한국어 해석
- words: 질문 속 핵심 단어·표현 4~6개. w(질문에 나온 형태 그대로), pos(동사·명사·형용사·부사·구동사·관용구 등), ko(뜻), note(뉘앙스·쓰임 1문장: 비슷한 말과 차이, 자주 쓰는 상황), ex(짧은 영어 예문)
- grammar: 질문에 쓰인 문법 포인트 1개 (point: 형태, desc: 쉬운 설명과 답할 때 쓰는 법 1~2문장)
- explain: 질문 전체 해설 2~3문장 (무엇을 묻는지, 숨은 뉘앙스, 원어민이 언제 이런 질문을 하는지)
- how: 답변 요령 1~2문장 (어떤 구조로 답하면 좋은지)
- starters: 답변을 시작하는 영어 문장 3개 (각각 '...'으로 끝나서 이어 쓸 수 있게)
- samples: 모범 답안 3개 — "심플"(쉬운 단어로 2문장), "자연스럽게"(원어민 일상 말투 2~3문장), "한 단계 위"(고급 표현 2~3문장). 각 en, ko
- watch: 이 질문에 답할 때 한국 학습자가 자주 틀리는 점 3~4개 (한국어로 짧게, 예: "가정법 질문이니 I want 대신 I'd ~로 답해요")
- key: 답변에 써먹기 좋은 표현 3~4개 ("표현 — 뜻" 형식)

JSON으로만 답해:
{{"mid": {TALK_ONE},
 "high": {TALK_ONE}}}"""
    res = ai_chat(prompt, max_tokens=8000, sysmsg=TALK_SYS, temp=0.9)
    mid = _talk_level(res.get('mid'), '중급') if isinstance(res, dict) else None
    high = _talk_level(res.get('high'), '중상급') if isinstance(res, dict) else None
    if not mid or not high or mid['q'] == high['q']:
        log('!! talk failed')
        return talks
    talks.insert(0, {'date': ed, 'theme': th, 'themeKo': th_ko, 'mid': mid, 'high': high})
    del talks[14:]
    hist.extend([{'date': ed, 'q': mid['q']}, {'date': ed, 'q': high['q']}])
    del hist[:-200]
    log('talk ok:', mid['q'][:60], '|', high['q'][:60])
    return talks


def _tip_seed():
    i = CACHE.get('tipIdx', 0) % len(TIP_SEEDS)
    k, (level, title, facts, myth, src) = TIP_SEEDS[i]
    return i, k, level, title, facts, myth, src


def _tip_check(art, title, facts, myth):
    """두 번째 Gemini 호출로 검사. 같은 모델의 자기 검사라 완벽하진 않아요 → 근거(facts)는 사람이 검토한 것을 써요."""
    prompt = f"""아래 'AI 한 스푼' 글을 검수해 줘. 주제: {title}

[검토된 근거 — 이것만 확실한 사실]
{chr(10).join('- ' + f for f in facts)}
- 흔한 오해(틀린 생각): {myth}

[글 JSON]
{json.dumps(art, ensure_ascii=False)[:9000]}

다음이 있으면 문제로 적어:
1) 근거와 모순되는 내용
2) 특정 서비스의 요금·가격·버전 번호·출시일·성능 수치를 단정한 문장
3) 실행 결과를 확인할 수 없는 명령어·코드(존재하지 않을 수 있는 옵션, 지어낸 설정 이름)
4) 근거에 없고 일반적으로 널리 인정되지 않는 새로운 기술적 주장(지어냈을 가능성)
5) 퀴즈 정답이 틀렸거나 정답이 둘 이상
사소한 표현은 문제 아님. JSON만: {{"ok": true/false, "problems": ["어느 필드: 무엇이 왜 문제"]}}"""
    r = ai_chat(prompt, max_tokens=1500, sysmsg='너는 꼼꼼한 AI 기술 팩트체커야. 반드시 JSON만 출력해.', temp=0.0, budget=150, per=100)
    if not isinstance(r, dict) or 'ok' not in r:
        return None   # 검사 자체 실패 → 알 수 없음
    probs = [_s(p, 200) for p in (r.get('problems') or []) if _s(p)][:6]
    return [] if r.get('ok') is True and not probs else (probs or ['검수 실패'])


def build_tip(news):
    tips = CACHE.setdefault('tips', [])       # 최근 AI 한 스푼 (최신 먼저)
    hist = CACHE.setdefault('tipHist', [])    # 지금까지 다룬 주제
    ed = edition_date()
    if tips and tips[0].get('date') == ed and tips[0].get('v') == 2:
        return tips
    if not os.environ.get('GEMINI_API_KEY', '').strip():
        return tips
    i, k, level, title, facts, myth, src = _tip_seed()
    heads = [x.get('tk') or x.get('t') for x in ((news or {}).get('cats') or {}).get('tech', [])[:6]]
    ctx = '\n'.join(f'- {h}' for h in heads if h) or '- (없음)'
    base = f"""오늘({ed})의 'AI 한 스푼'을 써 줘.
독자: ChatGPT·Gemini·Claude를 매일 쓰고, 코딩 에이전트(Codex·Claude Code)로 개인 앱까지 만들어 운영하는 한국 직장인·부모.
기준: "이미 AI를 매일 쓰는 사람이 읽고도 오늘 새로 배워 내일 바로 적용할 것이 있는가?" 기초 설명·뻔한 조언은 빼고 깊이 있게.

트랙: {TIP_CATS[k]} · 난이도: {level} (실전: 바로 적용하는 고급 요령 / 심화: 내부 원리까지 / 전문: 설계·운영 수준)
주제(제목 출발점): {title}

[검토된 근거 — 이 범위 안에서 설명하고, 이와 모순되는 말 금지]
{chr(10).join('- ' + f for f in facts)}
- 흔한 오해: {myth}

[오늘의 기술 뉴스 — 주제와 직접 이어질 때만 problem에서 한 줄 언급, 아니면 무시]
{ctx}

작성 규칙 ('~해요'체, 전문 용어는 처음 나올 때 짧게 풀이)
- title: 질문형이나 구체적 상황형 제목, 40자 이내 (예: "사내 문서를 넣었는데도 왜 엉뚱한 답을 할까?")
- problem: 오늘의 문제 — 실제로 겪는 실패 상황 1~2문장
- principle: 핵심 원리 — 내부에서 일어나는 일을 순서대로 3~5단계, 각 1~2문장
- body: 자세한 설명 4~6단락, 각 2~4문장. 왜 그런지, 어떤 조건에서 달라지는지, 실제 예
- myth_fix: 흔한 오해가 왜 틀렸는지 2문장
- recipe: 실전 실험. desc(무엇을 확인하는지 1문장), prompt(복사해 바로 쓰는 프롬프트·설정·짧은 예시. 바꿀 부분은 [대괄호]. 존재가 확실한 명령만, 불확실하면 프롬프트로), expect(해 보면 무엇이 보여야 하는지 1문장)
- verify: 잘 됐는지 직접 확인하는 기준 2~3개
- pitfalls: 한계와 함정 2~3개 (실패 조건 + 대안)
- when: use(쓰면 좋은 때 1문장), avoid(쓰지 않는 게 나은 때 1문장)
- keywords: 더 깊이 알아볼 용어 2~4개 (term, desc 1~2문장)
- takeaway: 한 줄 정리
- quiz: 응용 문제 1개 (단순 암기 말고 상황 판단, options 3개, answer는 0부터, explain 1~2문장)
- 금지: 특정 서비스의 요금·가격·버전 번호·출시일·성능 수치 단정, 지어낸 명령어·옵션, 근거에 없는 단정적 통계

JSON으로만:
{{"title":"","problem":"","principle":[],"body":[],"myth_fix":"","recipe":{{"desc":"","prompt":"","expect":""}},"verify":[],"pitfalls":[],
 "when":{{"use":"","avoid":""}},"keywords":[{{"term":"","desc":""}}],"takeaway":"","quiz":{{"q":"","options":["","",""],"answer":0,"explain":""}}}}"""
    L = lambda v, n, m: [_s(x, n) for x in (v if isinstance(v, list) else []) if _s(x)][:m]
    fix, tip = '', None
    for attempt in range(2):
        # 하루 한 번이라 넉넉히 기다려요. 두 번째는 빠른 Lite 모델부터
        res = ai_chat(base + fix, max_tokens=8000, sysmsg=TIP_SYS, temp=0.3, fast=attempt == 1, budget=200, per=150)
        if not isinstance(res, dict) or not res.get('title') or len(L(res.get('body'), 700, 6)) < 3 or len(L(res.get('principle'), 300, 5)) < 2:
            log('!! tip gen failed', attempt)
            continue
        rc = res.get('recipe') if isinstance(res.get('recipe'), dict) else {}
        wh = res.get('when') if isinstance(res.get('when'), dict) else {}
        art = {'v': 2, 'date': ed, 'level': level, 'cat': k, 'catKo': TIP_CATS[k], 'title': _s(res['title'], 80),
               'problem': _s(res.get('problem'), 300), 'intro': _s(res.get('problem'), 300),   # 브리핑(core.js)은 intro를 읽어요
               'principle': L(res.get('principle'), 300, 5), 'body': L(res.get('body'), 700, 6),
               'myth': _s(myth, 120), 'mythFix': _s(res.get('myth_fix'), 300),
               'recipe': {'desc': _s(rc.get('desc'), 200), 'prompt': str(rc.get('prompt') or '').strip()[:1200], 'expect': _s(rc.get('expect'), 200)} if rc.get('prompt') else None,
               'verify': L(res.get('verify'), 200, 3), 'pitfalls': L(res.get('pitfalls'), 250, 3),
               'when': {'use': _s(wh.get('use'), 200), 'avoid': _s(wh.get('avoid'), 200)} if wh.get('use') or wh.get('avoid') else None,
               'keywords': [{'term': _s(x.get('term'), 40), 'desc': _s(x.get('desc'), 300)} for x in (res.get('keywords') or [])
                            if isinstance(x, dict) and x.get('term') and x.get('desc')][:4],
               'takeaway': _s(res.get('takeaway'), 200), 'quiz': _quiz(res.get('quiz')),
               'sources': [{'t': t, 'u': u} for t, u in src]}   # 출처는 사람이 고른 것만 (AI가 만들지 않아요)
        probs = _tip_check({kk: vv for kk, vv in art.items() if kk not in ('sources', 'v', 'date', 'cat', 'catKo')}, title, facts, myth)
        if probs == []:
            tip = art
            break
        if probs is None:
            log('!! tip check unavailable')
            continue
        log('!! tip check', attempt, '|'.join(probs)[:300])
        fix = '\n\n[지난 초안의 검수 지적 — 반드시 고쳐서 다시 써]\n' + '\n'.join('- ' + p for p in probs)
    if not tip:
        return tips   # 그날은 새 글 없이 어제 글 유지 (주제 순서도 그대로)
    if tips and tips[0].get('date') == ed:
        tips.pop(0)   # 오늘 옛 형식 글을 새 형식으로 바꿔요
    tips.insert(0, tip)
    del tips[14:]
    CACHE['tipIdx'] = i + 1
    hist.append({'date': ed, 'title': tip['title'], 'cat': k})
    del hist[:-200]
    log('tip ok:', tip['title'])
    return tips


def build_daily(news):
    talks = safe(lambda: build_talk(news), CACHE.get('talks', []), 'talk')
    tips = safe(lambda: build_tip(news), CACHE.get('tips', []), 'tip')
    return {'updated': NOW.astimezone(KST).isoformat(timespec='minutes'), 'talks': talks or [], 'tips': tips or []}


def finish_news(clusters, market):
    # 화면용 기사 정리
    def item_out(x, n=1):
        return {'id': x['id'], 't': x['t'], 's': x['s'], 'u': x['u'], 'p': x['p'].astimezone(KST).isoformat(timespec='minutes') if x['p'] else None,
                'c': x['c'], 'lang': x['lang'], 'n': n, 'd': x['d'][:200]}
    top_cl, per_cat = [], {}
    quota = {'en': 5, 'ko': 3}
    for c in clusters:
        h = c['items'][0]
        if len(top_cl) >= 8:
            break
        if quota.get(h['lang'], 0) <= 0 or sum(1 for t in top_cl if t['items'][0]['c'] == h['c']) >= 2:
            continue
        quota[h['lang']] -= 1
        top_cl.append(c)
    for c in clusters:
        h = c['items'][0]
        per_cat.setdefault(h['c'], [])
        if len(per_cat[h['c']]) < 12:
            per_cat[h['c']].append(item_out(h, c['n']))
    for k in per_cat:  # 분류별은 최신순
        per_cat[k].sort(key=lambda x: x['p'] or '', reverse=True)
    top = [dict(item_out(c['items'][0], c['n']), also=[{'s': i['s'], 'u': i['u']} for i in c['items'][1:4]]) for c in top_cl]

    # 번역 대상 (영어 제목)
    all_items = top + [x for L in per_cat.values() for x in L]
    need = {x['id']: x['t'] for x in all_items if x['lang'] == 'en'}
    tr = CACHE['tr']
    if CACHE.get('sumv') != 2:   # 요약 방식이 바뀌면 다시 만들기
        CACHE['sum'], CACHE['sumv'] = {}, 2
    sums = CACHE.setdefault('sum', {})     # AI 기사 요약 {id: {title, lines, why, at}}
    autos = CACHE.setdefault('auto', {})   # 자동 요약 (AI 없을 때) {id: [lines]}
    have_ai = bool(os.environ.get('GEMINI_API_KEY', '').strip())
    digest = market_digest(market) if market else []

    # (1) 주요 뉴스 본문 모으기 (공개된 매체만)
    def grab(c):
        for i in c['items'][:4]:
            t = article_text(i['u'])
            if len(t) >= 200:
                return t
        return ''
    need_text = [c for c in top_cl if c['items'][0]['id'] not in sums or (not have_ai and c['items'][0]['id'] not in autos)]
    for c, t in zip(need_text, pmap(grab, need_text, 6)):
        c['text'] = t

    # (2) 기사별 3~5줄 AI 요약 (새 기사만 → 무료 한도 아끼기)
    new = [c for c in top_cl if c['items'][0]['id'] not in sums]
    if have_ai and new:
        res = ai_summarize(new)
        for k, v in res.items():
            sums[k] = {**v, 'at': NOW.isoformat(timespec='minutes')}
        log(f'ai article summaries: {len(res)}/{len(new)}')

    # (3) AI가 없거나 실패한 기사는 본문 앞부분으로 자동 요약 (번역)
    todo = []
    for c in top_cl:
        h = c['items'][0]
        if h['id'] in sums or h['id'] in autos:
            continue
        sl = sentences(c.get('text') or '', h['lang'])[:3] or sentences(h['d'], h['lang'])[:3]
        if sl:
            todo.append((h, sl))
    tr_in = [(f"{h['id']}#{j}", line) for h, sl in todo if h['lang'] == 'en' for j, line in enumerate(sl)]
    tr_out = gtx(tr_in) if tr_in else {}
    for h, sl in todo:
        autos[h['id']] = [tr_out.get(f"{h['id']}#{j}", line) if h['lang'] == 'en' else line for j, line in enumerate(sl)]

    # (4) 핵심 요약 + 제목 번역 (1시간에 한 번, 주요 뉴스가 바뀌면)
    sig = hashlib.sha1(('|'.join(c['items'][0]['id'] for c in top_cl[:6]) + '|' + NOW.strftime('%Y%m%d%H')).encode()).hexdigest()[:12]
    ai = CACHE['ai'] if CACHE['ai'].get('sig') == sig and 'news_brief' in CACHE['ai'] else None
    if not ai and have_ai:
        lines = []
        for c in clusters[:22]:
            h = c['items'][0]
            s_ = sums.get(h['id'])
            lines.append(f"[{h['id']}] ({CAT_KO.get(h['c'], h['c'])}, {h['s']}, {c['n']}개 매체) {h['t']}" +
                         (f" — {' '.join(s_['lines'][:2])}" if s_ else (f" — {h['d'][:160]}" if h['d'] else '')))
        untranslated = [f"{k}: {v}" for k, v in need.items() if k not in tr][:70]
        prompt = f"""지금({NOW.astimezone(KST):%m월 %d일 %H:%M} KST) 주요 뉴스야. (시장 데이터는 참고용)

[시장 데이터]
{chr(10).join(digest) or '없음'}

[뉴스 (id, 분류, 매체, 보도 매체 수, 제목 — 요약)]
{chr(10).join(lines)}

[번역할 영어 제목 (id: 제목)]
{chr(10).join(untranslated) or '없음'}

JSON으로만 답해:
{{
 "news_brief": ["오늘 꼭 알아야 할 글로벌 경제·증시 뉴스 핵심 3~5개. 각 1문장, 숫자·주체를 구체적으로"],
 "titles": {{"id": "한국어 제목"}}
}}"""
        ai = ai_chat(prompt)
        if ai:
            ai['sig'] = sig
            CACHE['ai'] = ai
            log('ai brief ok')
    if ai and isinstance(ai.get('titles'), dict):
        tr.update({k: v for k, v in ai['titles'].items() if isinstance(v, str) and v.strip()})
    rest = [(k, v) for k, v in need.items() if k not in tr]   # AI가 못 한 번역은 무료 번역으로
    if rest:
        tr.update(gtx(rest))
    for x in all_items:
        if x['lang'] == 'en' and tr.get(x['id']):
            x['tk'] = tr[x['id']]
    for x in top:
        sm = sums.get(x['id'])
        if sm:
            x['tk'] = sm.get('title') or x.get('tk')
            x['sum'], x['why'], x['sumType'] = sm['lines'], sm.get('why', ''), 'ai'
        elif autos.get(x['id']):
            x['sum'], x['sumType'] = autos[x['id']], 'auto'
    # 캐시 정리 (오래된 것부터)
    for store, keep in ((tr, 3000), (sums, 400), (autos, 400)):
        if len(store) > keep + 200:
            for k in list(store)[:len(store) - keep]:
                store.pop(k, None)
    notes = safe(lambda: build_note(top, digest), CACHE.get('notes', []), 'note')
    return {'updated': NOW.astimezone(KST).isoformat(timespec='minutes'), 'ai': bool(ai) or any(x.get('sumType') == 'ai' for x in top), 'notes': notes,
            'brief': (ai or {}).get('news_brief') or [], 'marketBrief': (market or {}).get('brief') or [], 'digest': digest,
            'commentary': (market or {}).get('commentary'), 'newsAi': bool(ai),
            'top': top, 'cats': per_cat, 'catNames': CAT_KO}


# =====================================================================
# 🤖 AI 메뉴 (ai.json): AI 뉴스 · 모델 순위 · 이번 주 기술 이야기 · 써볼 만한 것
#  - 점수는 공식 공개 데이터에서 파이썬이 직접 읽어요(AI가 만들거나 고치지 않아요).
#  - 뉴스 요약은 수집한 기사만 Gemini에 주고, 주소·날짜는 파이썬이 원본에서 붙여요.
#  - 이 부분은 자체 이름(User-Agent)으로 접속하고, 비공식 번역은 쓰지 않아요.
# =====================================================================
OWN = {'User-Agent': 'morningpick-data/1.0 (+https://morningpick.pages.dev)'}
AI_TRUST_EN = TRUSTED_EN | {'Ars Technica', 'MIT Technology Review', 'VentureBeat', 'ZDNET', 'Engadget', 'CNET', 'The Register',
                            'IEEE Spectrum', 'Nature', 'Science', 'OpenAI', 'Google', 'Anthropic', 'Meta', 'Microsoft', 'NVIDIA', 'Apple'}
AI_TRUST_KO = TRUSTED_KO | {'AI타임스', '인공지능신문', '디지털데일리', '아이뉴스24', 'IT조선', '테크M', '바이라인네트워크', '전자신문', 'ZDNET Korea'}
# (주소, 매체, 언어, 등급 A=공식/B=독립 매체/C=검색, 가중치)
AI_FEEDS = [
    ('https://openai.com/news/rss.xml', 'OpenAI', 'en', 'A', 1.0),
    ('https://blog.google/technology/ai/rss/', 'Google', 'en', 'A', 1.0),
    ('https://deepmind.google/blog/rss.xml', 'Google DeepMind', 'en', 'A', 1.0),
    ('https://blogs.nvidia.com/feed/', 'NVIDIA', 'en', 'A', 0.7),
    (gnews('site:anthropic.com when:3d'), 'Anthropic', 'en', 'A', 1.0),
    (gnews('(site:about.fb.com OR site:ai.meta.com) AI when:3d'), 'Meta', 'en', 'A', 0.9),
    (gnews('site:blogs.microsoft.com AI when:3d'), 'Microsoft', 'en', 'A', 0.8),
    ('https://arstechnica.com/ai/feed/', 'Ars Technica', 'en', 'B', 0.9),
    ('https://techcrunch.com/category/artificial-intelligence/feed/', 'TechCrunch', 'en', 'B', 0.85),
    ('https://www.theverge.com/rss/ai-artificial-intelligence/index.xml', 'The Verge', 'en', 'B', 0.85),
    ('https://www.technologyreview.com/topic/artificial-intelligence/feed', 'MIT Technology Review', 'en', 'B', 0.9),
    ('https://www.aitimes.com/rss/allArticle.xml', 'AI타임스', 'ko', 'B', 0.85),
    ('https://www.aitimes.kr/rss/allArticle.xml', '인공지능신문', 'ko', 'B', 0.7),
    (gnews('(OpenAI OR Anthropic OR "Google DeepMind" OR Gemini OR ChatGPT OR Claude OR "AI model") when:1d'), None, 'en', 'C', 0.85),
    (gnews('(AI regulation OR deepfake OR "AI safety" OR "AI lawsuit" OR "AI Act") when:2d'), None, 'en', 'C', 0.8),
    (gnews('(생성형 AI OR 챗GPT OR 제미나이 OR 클로드 OR 하이퍼클로바 OR 엑사원 OR AI 기본법) when:1d', 'ko'), None, 'ko', 'C', 0.8),
    (gnews('(AI 에이전트 OR 온디바이스 AI OR AI 반도체 OR 휴머노이드 OR AI 서비스 출시) when:2d', 'ko'), None, 'ko', 'C', 0.75),
]
AI_CATS = {'model': '🚀 새 모델·기능', 'product': '🧰 서비스·플랫폼', 'issue': '⚠️ 사건·규제·안전', 'biz': '💰 기업·투자', 'research': '🔬 연구·기술'}
AI_AD = re.compile(r'(?i)sponsored|partner content|\bdeal(s)?\b|% off|\bsale\b|coupon|promo code|best .* to buy|광고|협찬|할인|이벤트 응모|체험단')
AI_KW = [(r'(?i)launch|releas|introduc|unveil|announc|available|rolls? out|출시|공개|발표|선보', 2.0),
         (r'(?i)gpt|gemini|claude|llama|grok|deepseek|qwen|mistral|copilot|sora|veo|하이퍼클로바|엑사원|에이닷|카카오|네이버', 1.6),
         (r'(?i)free|무료|korea|한국|국내|한국어', 1.2), (r'(?i)lawsuit|ban|regulat|privacy|breach|outage|deepfake|scam|소송|규제|개인정보|유출|장애|딥페이크|사기|AI 기본법', 1.6),
         (r'(?i)agent|on-device|glasses|robot|humanoid|에이전트|온디바이스|안경|로봇|휴머노이드', 1.1)]


def _ai_item_score(x, grade):
    k = sum(w for pat, w in AI_KW if re.search(pat, x['t']))
    hours = (NOW - x['p']).total_seconds() / 3600 if x['p'] else 24
    g = {'A': 1.3, 'B': 1.0, 'C': 0.9}[grade]
    return (1 + k) * g * x['w'] * math.exp(-max(hours, 0) / 30)


def ai_collect():
    def one(f):
        url, src, lang, grade, w = f
        L = parse_feed(url, src, lang, 'ai', w, naive_tz=KST if lang == 'ko' else None,
                       trusted=AI_TRUST_KO if lang == 'ko' else AI_TRUST_EN, headers=OWN, limit=40)
        for x in L:
            x['g'] = grade
            if src:
                x['s'] = src
        return L
    raw = pmap(lambda f: safe(lambda: one(f), [], f'ai feed {f[1] or f[0][:60]}'), AI_FEEDS, 10)
    items, seen = [], set()
    for L in raw:
        for x in L:
            age = (NOW - x['p']) if x['p'] else timedelta(hours=30)
            if age > timedelta(hours=72 if x['g'] == 'A' else 48) or AI_AD.search(x['t']):
                continue
            key = re.sub(r'\W', '', x['t'].lower())[:80]
            if key in seen:
                continue
            seen.add(key)
            x['id'] = hashlib.sha1(x['u'].encode()).hexdigest()[:10]
            x['tok'] = norm_tokens(x['t'], x['lang'])
            x['sc'] = _ai_item_score(x, x['g'])
            items.append(x)
    items.sort(key=lambda x: -x['sc'])
    clusters = []
    for x in items:
        for c in clusters:
            h = c[0]
            if h['lang'] == x['lang'] and sim(h['tok'], x['tok']) >= 0.4:
                c.append(x)
                break
        else:
            clusters.append([x])
    out = []
    for c in clusters:
        h = dict(c[0])
        h['n'] = len({i['s'] for i in c})
        h['sc'] *= 1 + 0.5 * (h['n'] - 1)
        h['alt'] = [{'s': i['s'], 'u': i['u']} for i in c[1:4]]
        out.append(h)
    out.sort(key=lambda x: -x['sc'])
    log(f'ai news: {len(items)} items, {len(out)} clusters')
    return out[:40]


AI_SYS = ("너는 한국의 일반 가족 독자에게 AI 소식을 전하는 꼼꼼한 IT 기자야. 주어진 기사 목록에 있는 사실만 쓰고, 가격·출시일·한국 지원 여부·수치를 "
          "지어내지 마. 기사에 없으면 비워 둬. 과장 없이 쉬운 '~해요'체로 쓰고, 반드시 JSON만 출력해.")


def ai_news_ai(cands, prev_ids):
    lines = []
    for i, x in enumerate(cands[:32]):
        when = x['p'].astimezone(KST).strftime('%m/%d %H시') if x['p'] else '?'
        grade = {'A': '공식', 'B': '매체', 'C': '검색'}[x['g']]
        lines.append(f"[{i}] ({grade}·{x['s']}·{when}·{x['n']}곳 보도) {x['t']}" + (f" — {x['d'][:200]}" if x.get('d') else ''))
    prompt = f"""아래는 지난 1~3일 AI 관련 기사 목록이야. 한국의 일반 가족 독자에게 도움이 되는 순서로 골라 정리해 줘.

우선순위: 1) 한국 사용자가 지금 영향을 받는 변화 2) 주요 신모델·서비스 출시 3) 무료 기능 확대·축소 4) 개인정보·서비스 장애·사기·규제 등 중요한 사건
5) 일반인도 체험 가능한 신기술 6) 중요한 연구·산업 변화 7) 투자·기업 소식. 광고·홍보성·같은 내용 반복은 빼.

[기사]
{chr(10).join(lines)}

작성 규칙
- top: 오늘 꼭 알 소식 최대 3개(중요한 게 1개뿐이면 1개). 각 항목:
  id(기사 번호, 정수), cat(model|product|issue|biz|research), title(한국어 제목 40자 이내),
  what(무슨 일인지 1~2문장), why(나에게 왜 중요한지 1문장),
  tags: 기사 문장에 그 말이 **직접 쓰여 있을 때만** 값을 넣고, 짐작이면 빈 문자열(대부분 비어 있는 게 정상) — kr("국내 이용 가능"|"해외 한정"), ko("한국어 지원"), price("무료"|"일부 무료"|"무료 체험"|"유료"), stage("정식 출시"|"시험 운영"|"발표 단계")
- more: 그 밖에 읽을 만한 소식 최대 8개. id, cat, title(한국어 제목 40자 이내)
- 같은 사건을 다룬 기사는 하나만. 기사에 없는 내용은 절대 쓰지 마.

JSON으로만 답해: {{"top": [{{"id": 0, "cat": "", "title": "", "what": "", "why": "", "tags": {{"kr": "", "ko": "", "price": "", "stage": ""}}}}], "more": [{{"id": 0, "cat": "", "title": ""}}]}}"""
    res = ai_chat(prompt, max_tokens=5000, sysmsg=AI_SYS, temp=0.2, fast=True)
    if not isinstance(res, dict) or not isinstance(res.get('top'), list):
        return None
    OKTAG = {'kr': {'국내 이용 가능', '해외 한정'}, 'ko': {'한국어 지원'}, 'price': {'무료', '일부 무료', '무료 체험', '유료'},
             'stage': {'정식 출시', '시험 운영', '발표 단계'}}
    def item(r, full):
        try:
            x = cands[int(r.get('id'))]
        except Exception:
            return None
        cat = r.get('cat') if r.get('cat') in AI_CATS else 'research'
        o = {'id': x['id'], 'cat': cat, 'catKo': AI_CATS[cat], 'title': _s(r.get('title'), 80) or x['t'], 'orig': x['t'],
             's': x['s'], 'u': x['u'], 'p': x['p'].isoformat(timespec='minutes') if x['p'] else None, 'grade': x['g'], 'n': x['n'],
             'alt': x.get('alt') or [], 'new': bool(prev_ids) and x['id'] not in prev_ids}
        if full:
            tg = r.get('tags') if isinstance(r.get('tags'), dict) else {}
            tags = [v for k, v in ((k, str(tg.get(k) or '').strip()) for k in OKTAG) if v in OKTAG[k]]
            if x['lang'] == 'ko':   # 국내 기사의 '한국어 지원'은 당연해서 정보가 아니에요
                tags = [t for t in tags if t != '한국어 지원']
            o.update(what=_s(r.get('what'), 300), why=_s(r.get('why'), 200), tags=tags)
        return o
    top = [o for o in (item(r, True) for r in res['top'][:3] if isinstance(r, dict)) if o and o.get('what')]
    used = {o['id'] for o in top}
    more = []
    for r in (res.get('more') or [])[:8]:
        o = item(r, False) if isinstance(r, dict) else None
        if o and o['id'] not in used:
            used.add(o['id'])
            more.append(o)
    return {'top': top, 'more': more} if top else None


def ai_news_plain(cands, prev_ids):   # Gemini가 없거나 실패: 원래 제목·출처만
    out = [{'id': x['id'], 'cat': 'research', 'catKo': '📰 소식', 'title': x['t'], 'orig': x['t'], 's': x['s'], 'u': x['u'],
            'p': x['p'].isoformat(timespec='minutes') if x['p'] else None, 'grade': x['g'], 'n': x['n'], 'alt': x.get('alt') or [],
            'new': bool(prev_ids) and x['id'] not in prev_ids} for x in cands[:10]]
    return {'top': [], 'more': out}


# ---------- 모델 순위: Arena(사람 투표, CC BY 4.0) ----------
ARENA_DS = 'https://datasets-server.huggingface.co/filter?dataset=lmarena-ai/leaderboard-dataset'
ARENA_BOARDS = [  # (키, config, category, 이름, 무엇을 재는지)
    ('overall', 'text', 'overall', '종합', '사람들이 두 AI의 답을 나란히 보고 더 나은 쪽에 투표한 결과예요'),
    ('korean', 'text', 'korean', '한국어', '한국어로 물어본 대화에서 더 선호된 답이에요 (한국어 답변 선호도)'),
    ('coding', 'webdev', 'overall', '코딩·웹 만들기', '웹페이지·앱을 만들어 달라는 요청에서 더 선호된 결과예요'),
    ('image', 'text_to_image', 'overall', '이미지 생성', '같은 설명으로 그린 그림 중 더 선호된 쪽이에요'),
]
_akey = lambda n: re.sub(r'[^a-z0-9]', '', (n or '').lower())


def arena_q(config, split, where, maxrows=900):
    rows, off = [], 0
    while off < maxrows:
        u = f"{ARENA_DS}&config={config}&split={split}&where={urllib.parse.quote(where)}&offset={off}&length=100"
        d = jget(u, headers=OWN, timeout=30)
        rows += [r['row'] for r in d.get('rows', [])]
        off += 100
        if off >= (d.get('num_rows_total') or 0):
            break
    return rows


def arena_board(key, config, cat, name, desc):
    since = (NOW.astimezone(KST).date() - timedelta(days=63)).isoformat()
    hist = arena_q(config, 'full', f"\"category\"='{cat}' AND \"rank\"<=20 AND \"leaderboard_publish_date\">='{since}'")
    latest = sorted(arena_q(config, 'latest', f"\"category\"='{cat}' AND \"rank\"<=12", 100), key=lambda r: r['rank'])
    if not latest:
        return None
    at = latest[0].get('leaderboard_publish_date')
    by_date = {}
    for r in hist:
        by_date.setdefault(r['leaderboard_publish_date'], {})[_akey(r['model_name'])] = int(r['rank'])
    by_date.setdefault(at, {}).update({_akey(r['model_name']): int(r['rank']) for r in latest})
    dates = sorted(by_date)
    wk = date.fromisoformat(at) - timedelta(days=7)
    prev_d = max([d for d in dates if date.fromisoformat(d) <= wk], default=None)
    prev = by_date.get(prev_d, {})
    rows = []
    for i, r in enumerate(latest[:10]):
        k = _akey(r['model_name'])
        nxt = latest[i + 1] if i + 1 < len(latest) else None
        rows.append({'r': int(r['rank']), 'name': r['model_name'], 'org': r.get('organization') or '', 'open': (r.get('license') or '') != 'Proprietary',
                     'score': round(r['rating']), 'lo': round(r['rating_lower']), 'hi': round(r['rating_upper']), 'votes': int(r.get('vote_count') or 0),
                     'was': prev.get(k), 'new': bool(prev_d) and k not in prev,
                     'close': bool(nxt and r['rating_lower'] <= nxt['rating_upper'])})
    # 주간 순위 변화: 매주(월~일) 마지막 공식 발행분, 최근 8주
    weeks = {}
    for d in dates:
        y, w, _ = date.fromisoformat(d).isocalendar()
        weeks[(y, w)] = max(weeks.get((y, w), d), d)
    wd = [weeks[k] for k in sorted(weeks)][-8:]
    series = [{'name': x['name'], 'org': x['org'], 'ranks': [by_date[d].get(_akey(x['name'])) for d in wd]} for x in rows[:6]]
    return {'key': key, 'name': name, 'desc': desc, 'at': at, 'prevAt': prev_d, 'rows': rows, 'hist': {'dates': wd, 'series': series}}


def build_arena():
    boards = [b for b in (safe(lambda b=b: arena_board(*b), None, f'arena {b[0]}') for b in ARENA_BOARDS) if b]
    if not boards:
        return None
    return {'src': 'LMArena', 'license': 'CC BY 4.0', 'url': 'https://lmarena.ai/leaderboard',
            'data': 'https://huggingface.co/datasets/lmarena-ai/leaderboard-dataset', 'boards': boards}


# ---------- 모델 순위: Epoch AI 종합 능력 지수(ECI, CC BY 4.0) ----------
def build_eci():
    req = urllib.request.Request('https://epoch.ai/data/benchmark_data.zip', headers=OWN)
    with urllib.request.urlopen(req, timeout=60) as r:
        z = zipfile.ZipFile(io.BytesIO(r.read()))
    name = next(n for n in z.namelist() if n.endswith('eci_scores.csv'))
    info = z.getinfo(name)
    rows = list(csv.DictReader(io.TextIOWrapper(z.open(name), encoding='utf-8')))
    rows = [r for r in rows if num(r.get('eci')) is not None]
    rows.sort(key=lambda r: -num(r['eci']))
    today = NOW.astimezone(KST).date().isoformat()
    snaps = CACHE.setdefault('eciSnap', {})
    snaps[today] = {r['Display name']: i + 1 for i, r in enumerate(rows[:30])}
    for d in sorted(snaps)[:-70]:
        del snaps[d]
    old = [d for d in sorted(snaps) if d <= (NOW.astimezone(KST).date() - timedelta(days=7)).isoformat()]
    prev = snaps[old[-1]] if old else None
    out = []
    for i, r in enumerate(rows[:10]):
        nxt = rows[i + 1] if i + 1 < len(rows) else None
        out.append({'r': i + 1, 'name': r['Display name'], 'org': r.get('Organization') or '', 'eci': round(num(r['eci']), 1),
                    'lo': round(num(r['eci_ci_low']), 1), 'hi': round(num(r['eci_ci_high']), 1), 'rel': r.get('date') or '',
                    'open': 'open' in (r.get('Accessibility group') or '').lower(),
                    'was': prev.get(r['Display name']) if prev else None, 'new': bool(prev) and r['Display name'] not in prev,
                    'close': bool(nxt and num(r['eci_ci_low']) <= num(nxt['eci_ci_high']))})
    # 주간 변화(앱이 매일 저장한 스냅샷만 사용 — 재계산되는 점수라서 과거를 역산하지 않아요)
    wd = {}
    for d in sorted(snaps):
        y, w, _ = date.fromisoformat(d).isocalendar()
        wd[(y, w)] = d
    dates = [wd[k] for k in sorted(wd)][-8:]
    series = [{'name': x['name'], 'org': x['org'], 'ranks': [snaps[d].get(x['name']) for d in dates]} for x in out[:6]]
    return {'src': 'Epoch AI', 'license': 'CC BY 4.0', 'url': 'https://epoch.ai/eci', 'name': '종합 능력 지수 (ECI)',
            'desc': '수학·과학·코딩 등 여러 시험 결과를 하나로 묶은 지수예요. 100점 만점이 아니고, 새 시험이 추가되면 예전 점수도 다시 계산될 수 있어요',
            'fileAt': '%04d-%02d-%02d' % info.date_time[:3], 'rows': out, 'hist': {'dates': dates, 'series': series}}


# ---------- 이번 주 기술 이야기 · 써볼 만한 것 (주 1회) ----------
STORY_SEEDS = [  # (분류, 주제) — Astra와 합의한 목록을 돌아가며
    ('life', 'AI 에이전트: 여행 예약·식당 찾기를 어디까지 맡길 수 있을까'), ('safety', 'AI 목소리 복제와 가족 사칭 전화, 이렇게 대비해요'),
    ('future', '휴머노이드 로봇: 가정용 로봇은 어디까지 왔을까'), ('life', '실시간 통역: 해외여행에서 이어폰만으로 대화할 수 있을까'),
    ('platform', 'AI 검색(Perplexity·구글 AI 모드 등): 검색 습관이 어떻게 바뀌나'), ('future', 'AI 반도체·NPU: 새 폰·노트북 고를 때 왜 중요할까'),
    ('life', '온디바이스 AI: 인터넷 없이 휴대폰 안에서 되는 일'), ('safety', '딥페이크 사진·영상 구별하는 습관'),
    ('platform', 'NotebookLM 같은 문서·공부 AI: 자료를 주면 요약·질문·오디오까지'), ('future', '자율주행·로보택시: 국내에서 타려면 무엇이 남았을까'),
    ('life', 'AI 스마트 안경: 눈앞의 글자와 사물을 설명해 줄까'), ('safety', '아이들의 AI 사용과 보호 기능'),
    ('platform', '국내 AI 서비스(네이버·카카오·뤼튼·에이닷 등) 둘러보기'), ('future', '오픈 웨이트 모델: 내 컴퓨터에서 AI를 직접 돌린다는 의미'),
    ('life', 'AI 브라우저: 쇼핑몰 가격 비교를 대신 해 줄까'), ('safety', 'AI에 올린 개인정보·사진은 어떻게 처리될까 (대화 기록·기억 기능)'),
    ('platform', 'AI 영상 만들기(Sora·Veo·Runway·Kling): 가족 여행 영상 만들기'), ('future', '피지컬 AI: AI가 실제 물건을 다루는 방법'),
    ('life', 'AI 가전·스마트홈: 집안일과 전기 사용량'), ('safety', '가짜 후기·AI 광고 알아보는 법'),
    ('platform', '코딩 없이 앱 만들기(바이브 코딩)·업무 자동화(n8n·Make·Zapier)'), ('future', '멀티모달 AI: 카메라로 보고 듣고 대화하는 AI'),
    ('life', 'AI와 아이 공부: 영어·수학에 똑똑하게 쓰는 법'), ('safety', 'AI에게 결제·예약을 맡길 때 주의점'),
    ('platform', 'AI 음성·음악(ElevenLabs·Suno 등): 무엇을 할 수 있을까'), ('future', 'AI 전력·데이터센터: 전기요금과 산업에 미치는 영향'),
    ('life', 'AI 사진 정리: 가족사진 찾기·보정·앨범 만들기'), ('future', 'MCP 같은 AI 연결 표준: 여러 앱을 한 AI로'),
    ('future', '소형 언어 모델: 작은 모델이 더 나은 순간'), ('future', 'AI 신약·과학: 연구 속도가 빨라지면 생기는 일'),
    ('life', 'AI 건강·운동: 스마트워치 데이터를 이해하는 법'), ('future', '세계 모델: 가상 세계에서 현실을 예측하는 AI'),
]
STORY_CATS = {'life': '🏠 생활 속 기술', 'platform': '🧭 새 플랫폼', 'future': '🔭 미래 기술', 'safety': '🛡️ 가족 안전'}


def week_id():
    y, w, _ = NOW.astimezone(KST).date().isocalendar()
    return f'{y}-W{w:02d}'


def build_story(news_titles):
    sts = CACHE.setdefault('aiStories', [])
    wk = week_id()
    if sts and sts[0].get('week') == wk:
        return sts
    hist = CACHE.setdefault('aiStoryHist', [])
    cat, seed = STORY_SEEDS[len(hist) % len(STORY_SEEDS)]
    ctx = '\n'.join(f'- {t}' for t in news_titles[:15]) or '- (없음)'
    prompt = f"""이번 주({wk}) '🔭 기술 이야기'를 써 줘. 독자는 한국의 일반 가족(직장인·부모)이야.
주제: {seed} · 분류: {STORY_CATS[cat]}

[이번 주 AI 기사 제목 — 최근 상황은 여기 있는 것만 사실로 써. 주제와 관련 없으면 쓰지 마]
{ctx}

규칙
- title: 질문형 또는 호기심을 끄는 제목 35자 이내
- what: 무슨 기술인가요? 쉬운 말 2~3문장
- life: 우리 생활은 어떻게 달라지나요? 여행·쇼핑·육아·일 같은 실제 상황 2가지 (각 1~2문장)
- now: 지금 어디까지 왔나요? 일반적으로 알려진 수준만 1~2문장. **출시 시점·가격·국내 출시일을 추측하지 마.** 확실하지 않으면 "아직 정해지지 않았어요"
- stage: "출시됨" | "시험 중" | "연구 단계" | "섞여 있어요" 중 하나 (기술 전체를 두고)
- watch: 무엇을 더 지켜봐야 하나요? 2~3개 (가격·배터리·한국어·개인정보 등, 각 한 줄)
- tip: 오늘 해 볼 수 있는 작은 행동 1문장 (없으면 "")
- 특정 회사·제품의 요금·버전은 단정하지 마

JSON으로만: {{"title": "", "what": "", "life": ["", ""], "now": "", "stage": "", "watch": ["", ""], "tip": ""}}"""
    res = ai_chat(prompt, max_tokens=3000, sysmsg=AI_SYS, temp=0.5, fast=True)
    if not isinstance(res, dict) or not res.get('title') or not res.get('what'):
        log('!! story failed')
        return sts
    st = {'week': wk, 'date': edition_date(), 'cat': cat, 'catKo': STORY_CATS[cat], 'title': _s(res['title'], 80), 'what': _s(res.get('what'), 500),
          'life': [_s(x, 300) for x in (res.get('life') or []) if _s(x)][:3], 'now': _s(res.get('now'), 300),
          'stage': res.get('stage') if res.get('stage') in ('출시됨', '시험 중', '연구 단계', '섞여 있어요') else '',
          'watch': [_s(x, 160) for x in (res.get('watch') or []) if _s(x)][:4], 'tip': _s(res.get('tip'), 200)}
    sts.insert(0, st)
    del sts[10:]
    hist.append({'week': wk, 'title': st['title']})
    del hist[:-200]
    log('story ok:', st['title'])
    return sts


def build_pick(pool):
    """이번 주 써볼 만한 것: 이번 주 기사 중 일반인이 바로 써 볼 수 있는 서비스·기능 0~2개 (없으면 억지로 안 채움)"""
    picks = CACHE.setdefault('aiPicks', [])
    wk = week_id()
    if picks and picks[0].get('week') == wk:
        return picks
    if len(pool) < 4:
        return picks
    lines = [f"[{i}] ({x['s']}) {x['title']} — {x.get('what') or x.get('orig') or ''}" for i, x in enumerate(pool[:30])]
    prompt = f"""아래는 이번 주 AI 소식이야. 이 중에서 **한국의 일반인이 개발 지식 없이 바로 써 볼 수 있는** 새 서비스·기능을 0~2개 골라 줘.
기준: 일반인이 쓸 수 있음 · 기존 것보다 편리한 점이 분명함 · 기사에 근거가 있음. 마땅한 게 없으면 빈 목록.

[소식]
{chr(10).join(lines)}

각 항목: id(번호), name(서비스·기능 이름), what(무엇을 할 수 있나 1문장), how(써 보는 법 1~2문장, 기사에 있는 범위에서),
tags(기사에 **명시된 경우에만**: kr "국내 이용 가능"|"해외 한정", ko "한국어 지원", price "무료"|"일부 무료"|"무료 체험"|"유료"; 모르면 빈 문자열),
caution(주의할 점 1문장, 없으면 "")
JSON으로만: {{"picks": [{{"id": 0, "name": "", "what": "", "how": "", "tags": {{"kr": "", "ko": "", "price": ""}}, "caution": ""}}]}}"""
    res = ai_chat(prompt, max_tokens=2500, sysmsg=AI_SYS, temp=0.3, fast=True)
    if not isinstance(res, dict) or not isinstance(res.get('picks'), list):
        return picks
    OK = {'kr': {'국내 이용 가능', '해외 한정'}, 'ko': {'한국어 지원'}, 'price': {'무료', '일부 무료', '무료 체험', '유료'}}
    items = []
    for r in res['picks'][:2]:
        try:
            x = pool[int(r.get('id'))]
        except Exception:
            continue
        tg = r.get('tags') if isinstance(r.get('tags'), dict) else {}
        if not r.get('name') or not r.get('what'):
            continue
        items.append({'name': _s(r['name'], 60), 'what': _s(r['what'], 200), 'how': _s(r.get('how'), 300), 'caution': _s(r.get('caution'), 200),
                      'tags': [v for k, v in ((k, str(tg.get(k) or '').strip()) for k in OK) if v in OK[k]],
                      's': x['s'], 'u': x['u'], 'p': x.get('p')})
    picks.insert(0, {'week': wk, 'date': edition_date(), 'items': items})
    del picks[8:]
    log('picks ok:', [i['name'] for i in items])
    return picks


def build_ai(prev):
    """ai.json 만들기. 각 부분은 따로 실패해도 나머지는 갱신돼요."""
    prev = prev or {}
    have_ai = bool(os.environ.get('GEMINI_API_KEY', '').strip())
    out = {'updated': NOW.astimezone(KST).isoformat(timespec='minutes'), 'edition': edition_date()}
    cands = safe(ai_collect, [], 'ai collect')
    prev_news = prev.get('news') or {}
    prev_ids = set()   # '오후 추가': 같은 회차 아침(7시) AI 정리에 없던 소식만
    morning = (prev_news.get('at') or '')[11:13] < '17'
    if prev_news.get('edition') == edition_date() and prev_news.get('ai') and morning and NOW.astimezone(KST).hour >= 17:
        prev_ids = {x['id'] for x in (prev_news.get('top') or []) + (prev_news.get('more') or [])}
    news = None
    if cands:
        news = (safe(lambda: ai_news_ai(cands, prev_ids), None, 'ai news') if have_ai else None)
        out['newsAi'] = bool(news)
        news = news or ai_news_plain(cands, prev_ids)
        news.update(edition=edition_date(), at=out['updated'], ai=out['newsAi'])
    out['news'] = news or prev_news or None
    # 이번 주 소식 모음 (써볼 만한 것 고르기용)
    pool = CACHE.setdefault('aiWeekPool', [])
    for x in ((news or {}).get('top') or []) + ((news or {}).get('more') or []):
        if x['id'] not in {p['id'] for p in pool}:
            pool.append({k: x.get(k) for k in ('id', 'title', 'what', 'orig', 's', 'u', 'p', 'cat')})
    cut = (NOW - timedelta(days=8)).isoformat()
    pool[:] = [p for p in pool if (p.get('p') or '9') >= cut[:16]][-60:]
    # 순위 (하루 한 번이면 충분: 오늘 만든 게 있으면 재사용)
    today = NOW.astimezone(KST).date().isoformat()
    pr = prev.get('rank') or {}
    rank = {}
    for key, fn in (('arena', build_arena), ('eci', build_eci)):
        if pr.get(key) and pr.get(key + 'Day') == today and FORCE not in ('all', 'ai'):
            rank[key], rank[key + 'Day'] = pr[key], today
            continue
        v = safe(fn, None, key)
        rank[key], rank[key + 'Day'] = (v, today) if v else (pr.get(key), pr.get(key + 'Day'))
    out['rank'] = rank
    if have_ai:
        out['stories'] = safe(lambda: build_story([p['title'] for p in pool]), CACHE.get('aiStories', []), 'story')
        out['picks'] = safe(lambda: build_pick([p for p in pool if p.get('cat') in ('product', 'model')] or pool), CACHE.get('aiPicks', []), 'picks')
    else:
        out['stories'], out['picks'] = CACHE.get('aiStories', []), CACHE.get('aiPicks', [])
    return out


def main():
    t0 = time.time()
    slots = CACHE.setdefault('slots', {})
    nk, nh = due_slot(NEWS_SLOTS)
    mk, mh = due_slot(list(MARKET_SLOTS))
    do_news = FORCE in ('all', 'news') or slots.get('news') != nk
    do_market = FORCE in ('all', 'market') or slots.get('market') != mk
    have_ai = bool(os.environ.get('GEMINI_API_KEY', '').strip())
    edition = edition_date()
    if slots.get('dailyDate') != edition:
        slots.update(dailyDate=edition, dailyTry=0)
    def daily_dates():
        t = (CACHE.get('tips') or [{}])[0]   # 새 형식(v2)이 아닌 오늘 글은 다시 만들어요
        return [(CACHE.get('talks') or [{}])[0].get('date'), t.get('date') if t.get('v') == 2 else None]

    do_daily = have_ai and (FORCE in ('all', 'daily') or slots['dailyTry'] < 3 and any(day != edition for day in daily_dates()))
    # 🤖 AI 메뉴: 뉴스와 같은 시간표(7·17시). AI 요약이 실패하면 15분 뒤 두 번 더
    prev_ai = load_prev('ai.json')
    do_ai = FORCE in ('all', 'ai') or slots.get('ai') != nk or not prev_ai
    if not (do_news or do_market or do_daily or do_ai):
        log(f'nothing due (news {slots.get("news")}, market {slots.get("market")})')
        open(os.path.join(OUT, '.skip'), 'w').close()   # 워크플로가 올리기를 건너뛰어요
        return
    prev_news, market = load_prev('news.json'), load_prev('market.json')

    if do_market:
        focus = MARKET_SLOTS[mh]
        fresh = safe(build_market, None, 'market')
        if fresh:
            res = safe(lambda: build_market_ai(fresh, focus, prev_news), None, 'market ai') if have_ai else None
            fresh.update({'focus': focus, 'slot': mk, 'digest': market_digest(fresh), 'ai': bool(res),
                          'brief': (res or {}).get('brief') or [], 'commentary': (res or {}).get('commentary'),
                          'session': (res or {}).get('session') or market_session(fresh)})
            market = fresh
            tries = slots.get('marketTry', 0) + 1
            if res or not have_ai or tries >= 3:     # AI가 실패하면 다음 실행(15분 뒤)에 두 번 더 시도
                slots['market'], slots['marketTry'] = mk, 0
            else:
                slots['marketTry'] = tries
            with open(os.path.join(OUT, 'market.json'), 'w', encoding='utf-8') as f:
                json.dump(market, f, ensure_ascii=False, separators=(',', ':'))

    news = prev_news
    if do_news:
        clusters = safe(build_news, [], 'news')
        if clusters:
            fresh = safe(lambda: finish_news(clusters, market), None, 'finish news')
            if fresh:
                news = fresh
                tries = slots.get('newsTry', 0) + 1
                if fresh.get('newsAi') or not have_ai or tries >= 3:
                    slots['news'], slots['newsTry'] = nk, 0
                else:
                    slots['newsTry'] = tries
    if news and market:   # 뉴스 파일의 시장 요약은 증시 분석과 같게
        news.update({'marketBrief': market.get('brief') or [], 'commentary': market.get('commentary'), 'digest': market.get('digest') or []})
    if news:
        with open(os.path.join(OUT, 'news.json'), 'w', encoding='utf-8') as f:
            json.dump(news, f, ensure_ascii=False, separators=(',', ':'))
    if do_daily:
        before = daily_dates()
        slots['dailyTry'] += 1
        daily = build_daily(news)
        if daily_dates() != before:
            with open(os.path.join(OUT, 'daily.json'), 'w', encoding='utf-8') as f:
                json.dump(daily, f, ensure_ascii=False, separators=(',', ':'))
    if do_ai:
        ai = safe(lambda: build_ai(prev_ai), None, 'ai')
        if ai and (ai.get('news') or (ai.get('rank') or {}).get('arena') or (ai.get('rank') or {}).get('eci')):
            with open(os.path.join(OUT, 'ai.json'), 'w', encoding='utf-8') as f:
                json.dump(ai, f, ensure_ascii=False, separators=(',', ':'))
            tries = slots.get('aiTry', 0) + 1
            if ai.get('newsAi') or not have_ai or tries >= 3:
                slots['ai'], slots['aiTry'] = nk, 0
            else:
                slots['aiTry'] = tries
    with open(os.path.join(OUT, 'cache.json'), 'w', encoding='utf-8') as f:
        json.dump(CACHE, f, ensure_ascii=False, separators=(',', ':'))
    with open(os.path.join(OUT, 'log.txt'), 'w', encoding='utf-8') as f:
        f.write(f'{NOW.astimezone(KST).isoformat()}\nnews {"built " + nk if do_news else "kept"} · market {"built " + mk if do_market else "kept"}\n' + '\n'.join(LOG))
    log(f'done in {time.time() - t0:.1f}s')


if __name__ == '__main__':
    main()
