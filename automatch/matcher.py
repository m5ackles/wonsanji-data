# -*- coding: utf-8 -*-
"""
쿠팡 상품 ↔ 정부(HACCP) 제품 자동 대조
- 제품명(띄어쓰기·괄호 무시), 제조사·판매사 브랜드, 용량(g·ml) 을 함께 보고 점수를 매김
- 점수가 높으면 '확실', 중간이면 '확인 필요', 낮으면 연결하지 않음
"""
import re

SURE = 85     # 이 점수 이상이면 확실 (모두 연결 대상)
MAYBE = 60    # 이 점수 이상이면 사람이 확인

_JUNK_CO = {'알수없음', '알수 없음', '없음', '미상', '해당없음', '해당사항없음', '모름', '기타', '-', '.', 'none', 'null'}
_CO_CUT = re.compile(r'(?:TEL|Tel|tel|전화|FAX|Fax|팩스|\(?\d{2,4}[-.)]\s*\d{3,4}[-.]\d{4}|'
                     r'(?:충청북도|충청남도|전라북도|전라남도|경상북도|경상남도|서울|부산|대구|인천|광주|대전|울산|세종|경기|강원|충북|충남|충청|전북|전남|전라|경북|경남|경상|제주)'
                     r'(?:(?:특별시|광역시|특별자치시|특별자치도|도|시)?\s*\S*(?:시|군|구)(?:\s|$)|'
                     r'(?:특별시|광역시|특별자치시|특별자치도|도|시)\S{1,6}?(?:시|군|구)))')


def clean_company(c):
    """회사 칸 정리: '_' 뒤 주소, 'TEL.02-…', 이어 붙은 주소, '알수없음' 같은 빈 값 제거"""
    c = (c or '').split('_')[0]
    m = _CO_CUT.search(c)
    if m:
        c = c[:m.start()]
    c = c.strip(' ,/·-')
    return '' if c.replace(' ', '').lower() in _JUNK_CO else c


_COMPANY_WORDS = ['농업회사법인', '영농조합법인', '유한회사', '주식회사', '(주)', '㈜', '(유)', '주)']
_BRAND_TAILS = ['웰푸드', '에프앤비', '코리아', '식품', '푸드', '제과', '라면', '유업', '산업', '제약', '주류', '물산', 'f&b', 'fnb']
_UNIT = re.compile(r'(\d+(?:\.\d+)?)\s*(kg|g|ml|l)(?![a-z])', re.I)


def norm(s):
    """소문자 + 한글·영문·숫자만 (띄어쓰기·괄호·기호 제거)"""
    return re.sub(r'[^0-9a-z가-힣]', '', (s or '').lower())


def bigrams(s):
    return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) > 1 else ({s} if s else set())


def brand_of(company):
    """'오뚜기라면주식회사_경기…' → ['오뚜기라면', '오뚜기']"""
    c = clean_company(company)
    for w in _COMPANY_WORDS:
        c = c.replace(w, '')
    c = norm(c)
    out = [c] if len(c) >= 2 else []
    for t in _BRAND_TAILS:
        if c.endswith(t) and len(c) - len(t) >= 2:
            out.append(c[:-len(t)])
    return out


def capacity_of(text):
    """첫 번째 용량을 g 또는 ml 로 (없으면 None)"""
    m = _UNIT.search(text or '')
    if not m:
        return None
    v, u = float(m.group(1)), m.group(2).lower()
    if u == 'kg':
        return v * 1000, 'g'
    if u == 'l':
        return v * 1000, 'ml'
    return v, u


class Index:
    """정부 제품 목록을 한 번 읽어 두고 빠르게 후보를 찾음"""

    def __init__(self, rows):
        # rows: (report_no, name, maker, seller, capacity)
        self.items = []
        self.inv = {}
        for r in rows:
            n = norm(r[1])
            if len(n) < 2:
                continue
            bg = bigrams(n)
            it = {'report_no': r[0], 'name': r[1], 'maker': r[2] or '', 'seller': r[3] or '',
                  'capacity': r[4] or '', 'n': n, 'bg': bg,
                  'brands': brand_of(r[2]) + brand_of(r[3]), 'cap': capacity_of(r[4]) or capacity_of(r[1])}
            k = len(self.items)
            self.items.append(it)
            for b in bg:
                self.inv.setdefault(b, []).append(k)

    def match(self, coupang_name, top=3):
        """쿠팡 상품명 → 점수 높은 정부 제품 후보들"""
        c = norm(coupang_name)
        cbg = bigrams(c)
        ccap = capacity_of(coupang_name)
        hits = {}
        for b in cbg:
            for k in self.inv.get(b, ()):
                hits[k] = hits.get(k, 0) + 1
        # 겹치는 글자쌍이 많은 순으로 40개만 자세히 점수
        best = sorted(hits.items(), key=lambda x: -x[1] / max(1, len(self.items[x[0]]['bg'])))[:40]
        out = []
        for k, _ in best:
            it = self.items[k]
            s = score(it, c, cbg, ccap)
            if s['score'] >= MAYBE - 15:
                out.append(dict(s, report_no=it['report_no'], name=it['name'], maker=it['maker'].split('_')[0],
                                capacity=it['capacity']))
        out.sort(key=lambda x: -x['score'])
        return out[:top]


def score(it, c, cbg, ccap):
    # 제품명: 우리 이름이 쿠팡 이름 안에 통째로 있으면 1.0, 아니면 글자쌍 포함 비율
    name = 1.0 if it['n'] in c else len(it['bg'] & cbg) / max(1, len(it['bg']))
    brand = any(b and b in c for b in it['brands'])
    cap = 0
    if it['cap'] and ccap and it['cap'][1] == ccap[1]:
        a, b = it['cap'][0], ccap[0]
        if abs(a - b) <= max(1.0, a * 0.01):
            cap = 1
        elif a > 0 and 2 <= b / a <= 200 and abs(b / a - round(b / a)) < 0.02:
            cap = 0.5   # 묶음 (예: 39g × 12개 = 468g) → 사람이 확인
        else:
            cap = -1
    elif it['cap'] and ccap:
        cap = -1
    s = 50 * name + (25 if brand else 0) + 25 * cap
    level = 'sure' if s >= SURE and name >= 0.9 and brand and cap == 1 else ('maybe' if s >= MAYBE else 'no')
    return {'score': int(round(s)), 'level': level, 'nameRate': round(name, 2), 'brand': brand, 'cap': cap}


def prep(report_no, name, maker, seller, capacity):
    """정부 제품 하나를 비교용으로 준비"""
    n = norm(name)
    return {'report_no': report_no, 'name': name, 'n': n, 'bg': bigrams(n),
            'brands': brand_of(maker) + brand_of(seller), 'cap': capacity_of(capacity) or capacity_of(name)}


def compare(it, title, extra=''):
    """정부 제품 ↔ 쇼핑몰 상품명(+브랜드·제조사) 점수"""
    c = norm(title + ' ' + extra)
    return score(it, c, bigrams(c), capacity_of(title))
