# -*- coding: utf-8 -*-
"""
원산지공방 - 구매 연결(제휴 링크)
- 기본은 꺼져 있음. PC 설정에서 켜고 키를 넣으면 그때부터 적용
- 쿠팡 파트너스: 제품 이름으로 쿠팡 검색 주소를 만들고, 쿠팡 파트너스 딥링크 API로 내 수익 링크로 바꿔 DB에 저장
  (키는 PC의 data/config.json 에만. 앱·GitHub로 나가지 않음)
- 네이버 등: '주소 틀' 방식 ({name} 자리에 제품 이름이 들어감). 앱이 그때그때 주소를 만듦
"""
import hashlib
import hmac
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

COUPANG_HOST = 'https://api-gateway.coupang.com'
COUPANG_DEEPLINK_PATH = '/v2/providers/affiliate_open_api/apis/openapi/v1/deeplink'
COUPANG_SEARCH_PATHS = ['/v2/providers/affiliate_open_api/apis/openapi/v1/products/search',
                        '/v2/providers/affiliate_open_api/apis/openapi/products/search']
COUPANG_BEST_PATH = '/v2/providers/affiliate_open_api/apis/openapi/v1/products/bestcategories/%d'
COUPANG_GOLDBOX_PATH = '/v2/providers/affiliate_open_api/apis/openapi/v1/products/goldbox'
FOOD_CATEGORIES = [(1012, '식품'), (1029, '반려동물용품')]   # 쿠팡 카테고리 번호
BATCH = 20          # 한 번에 바꿀 주소 수
PAUSE = 2.5         # 링크 만들기 호출 사이 쉬는 시간(초) — 분당 약 24회 (쿠팡 제한: 전체 API 분당 100회)
SEARCH_PER_HOUR = 9  # 상품 검색 API — 쿠팡 제한이 시간당 10회라 9회에서 멈춤 (넘기면 24시간 정지)

DEFAULT_DISCLOSURE = ('이 링크로 구매하시면 원산지공방 운영자가 쿠팡 파트너스 활동의 일환으로 '
                      '일정액의 수수료를 제공받습니다.')


class ShopError(Exception):
    pass


def ensure_table(con):
    con.execute('CREATE TABLE IF NOT EXISTS links(report_no TEXT, provider TEXT, url TEXT, '
                'PRIMARY KEY(report_no, provider))')


def coupang_search_url(name):
    return 'https://www.coupang.com/np/search?q=' + urllib.parse.quote(name or '')


_KW_TAIL = re.compile(r'\s*(?:[ⅠⅡⅢⅣⅤ]+|(?<![A-Za-z])(?:II|III|IV|V)|\(\s*\d+\s*\))\s*$')
_KW_PAREN = re.compile(r'\((?:[^)]*(?:수출|업소|내수|군납|급식|OEM|oem|단체|PB|pb|용)[^)]*)\)')


def clean_keyword(name):
    """정부 품목명 → 쿠팡 검색어 추천 (보고 구분용 꼬리표 정리)
    예: '고려홍삼제리II' → '고려홍삼제리', '맛김(수출용)' → '맛김'"""
    s = (name or '').strip()
    s = _KW_PAREN.sub(' ', s)
    for _ in range(2):
        s = _KW_TAIL.sub('', s)
    s = re.sub(r'\s+', ' ', s).strip(' -_/')
    return s or (name or '').strip()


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


_CO = ['농업회사법인', '영농조합법인', '유한회사', '주식회사', '(주)', '㈜', '(유)', '주)']
_TAILS = ['웰푸드', '에프앤비', '코리아', '식품', '푸드', '제과', '라면', '유업', '산업', '제약', '물산']


def brand_of(maker, seller='', full=False):
    """판매사(없으면 제조사) 이름에서 브랜드
    full=False(짧게): '(주)청우식품' → '청우',  full=True(회사 이름 그대로): → '청우식품'"""
    for c in (seller, maker):
        c = clean_company(c)
        for w in _CO:
            c = c.replace(w, '')
        c = re.sub(r'\s+', '', c)
        if not full:
            for t in _TAILS:
                if c.endswith(t) and len(c) - len(t) >= 2:
                    c = c[:-len(t)]
                    break
        if len(c) >= 2:
            return c
    return ''


def auto_keyword(name, maker='', seller='', with_brand=False):
    """자동 검색어: 꼬리표 정리 + (선택) 앞에 브랜드
    with_brand: False/'' = 안 붙임, True/'short' = 짧게, 'full' = 회사 이름 그대로"""
    kw = clean_keyword(name)
    if with_brand:
        b = brand_of(maker, seller, full=(with_brand == 'full'))
        if b and b not in re.sub(r'\s+', '', kw):
            kw = b + ' ' + kw
    return kw


def _coupang_auth(method, path, query, ak, sk):
    dt = time.strftime('%y%m%dT%H%M%SZ', time.gmtime())
    msg = dt + method + path + (query or '')
    sig = hmac.new(sk.encode('utf-8'), msg.encode('utf-8'), hashlib.sha256).hexdigest()
    return 'CEA algorithm=HmacSHA256, access-key=%s, signed-date=%s, signature=%s' % (ak, dt, sig)


def coupang_deeplinks(ak, sk, urls, host=COUPANG_HOST):
    """쿠팡 주소들 → 내 파트너스 링크들 (같은 순서, 실패한 건 None)"""
    body = json.dumps({'coupangUrls': urls}).encode('utf-8')
    req = urllib.request.Request(host + COUPANG_DEEPLINK_PATH, data=body, method='POST', headers={
        'Authorization': _coupang_auth('POST', COUPANG_DEEPLINK_PATH, '', ak, sk),
        'Content-Type': 'application/json;charset=UTF-8'})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            d = json.loads(r.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        raise ShopError(_http_msg(e))
    except Exception as e:
        raise ShopError('쿠팡 연결 실패: %s' % e)
    if str(d.get('rCode', '0')) not in ('0', '200'):
        raise ShopError('쿠팡 오류: %s' % (d.get('rMessage') or d))
    by_orig = {}
    for it in d.get('data') or []:
        by_orig[it.get('originalUrl')] = it.get('shortenUrl') or it.get('landingUrl')
    return [by_orig.get(u) for u in urls]


def _http_msg(e):
    body = e.read().decode('utf-8', 'replace')[:200]
    if e.code in (429, 403) or 'limit' in body.lower():
        return '쿠팡 호출 한도에 걸렸어요 (%d). 바로 다시 누르지 말고 몇 시간 뒤에 이어서 하세요. %s' % (e.code, body)
    return '쿠팡 %d: %s' % (e.code, body)


def coupang_search(ak, sk, keyword, limit=5, host=COUPANG_HOST, paths=None, tried=None):
    """쿠팡 상품 검색 API → 후보 상품 목록. productUrl 은 이미 내 파트너스 링크."""
    query = 'keyword=%s&limit=%d' % (urllib.parse.quote(keyword), limit)
    last = None
    for path in (paths or COUPANG_SEARCH_PATHS):   # 쿠팡 문서 버전에 따라 주소가 달라서 차례로 시도
        if tried is not None:
            tried.append(path)   # 한 번 시도할 때마다 쿠팡은 1회로 셈
        req = urllib.request.Request(host + path + '?' + query, method='GET', headers={
            'Authorization': _coupang_auth('GET', path, query, ak, sk)})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                d = json.loads(r.read().decode('utf-8'))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                last = e
                continue
            raise ShopError(_http_msg(e))
        except Exception as e:
            raise ShopError('쿠팡 연결 실패: %s' % e)
        if str(d.get('rCode', '0')) not in ('0', '200'):
            raise ShopError('쿠팡 오류: %s' % (d.get('rMessage') or d))
        data = d.get('data') or {}
        items = data.get('productData') if isinstance(data, dict) else data
        out = []
        for it in items or []:
            if it.get('productUrl'):
                out.append({'productId': it.get('productId'), 'name': it.get('productName', ''),
                            'price': it.get('productPrice'), 'image': it.get('productImage', ''),
                            'rocket': bool(it.get('isRocket')), 'url': it.get('productUrl')})
        return out, path
    raise ShopError('쿠팡 상품 검색 주소를 찾지 못했어요 (%s)' % last)


def _item(it):
    return {'productId': it.get('productId'), 'name': it.get('productName', ''), 'price': it.get('productPrice'),
            'image': it.get('productImage', ''), 'rocket': bool(it.get('isRocket')),
            'rank': it.get('rank'), 'url': it.get('productUrl')}


def coupang_list(ak, sk, path, query, host=COUPANG_HOST):
    """카테고리 베스트·골드박스처럼 목록을 주는 API (productUrl 은 이미 내 파트너스 링크)"""
    req = urllib.request.Request(host + path + ('?' + query if query else ''), method='GET', headers={
        'Authorization': _coupang_auth('GET', path, query, ak, sk)})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            d = json.loads(r.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        raise ShopError(_http_msg(e))
    except Exception as e:
        raise ShopError('쿠팡 연결 실패: %s' % e)
    if str(d.get('rCode', '0')) not in ('0', '200'):
        raise ShopError('쿠팡 오류: %s' % (d.get('rMessage') or d))
    data = d.get('data') or []
    if isinstance(data, dict):
        data = data.get('productData') or []
    return [_item(it) for it in data if it.get('productUrl')]


# 일반 링크 (수수료 없음)
# 쿠팡은 외부에서 검색 결과 페이지로 바로 들어오는 것을 막음 → 쿠팡 홈을 열고 제품 이름을 복사해 둠
COUPANG_HOME = 'https://m.coupang.com/'
NAVER_PLAIN = 'https://msearch.shopping.naver.com/search/all?query={name}'


def public_config(cfg, coupang_count):
    """앱으로 내보내도 되는 설정만 (키 없음).
    제휴를 켜기 전에도 일반 링크(수수료 없음)로 네이버 검색·쿠팡 홈을 연결해 둠.
    제휴를 켜면 같은 버튼이 수익 링크로 바뀌고 광고 표시 문구가 붙음."""
    on = bool(cfg.get('shopEnabled'))
    # 쿠팡: 제휴 켜짐 + 링크 있음 → 제품별 수익 링크 (링크 없는 제품은 쿠팡 홈 + 이름 복사)
    if on and coupang_count > 0:
        coupang = {'id': 'coupang', 'label': cfg.get('coupangLabel') or '쿠팡에서 가격 보기',
                   'mode': 'link', 'fallback': COUPANG_HOME, 'fallbackCopy': True, 'ad': True}
    else:
        coupang = {'id': 'coupang', 'label': '쿠팡에서 찾기', 'mode': 'template',
                   'template': COUPANG_HOME, 'copy': True, 'ad': False}
    # 네이버: 제휴 켜짐 + 제휴 주소 틀 있음 → 그 틀, 아니면 일반 검색
    tpl = (cfg.get('naverTemplate') or '').strip()
    if on and tpl and '{name}' in tpl:
        naver = {'id': 'naver', 'label': cfg.get('naverLabel') or '네이버에서 가격 보기',
                 'mode': 'template', 'template': tpl, 'ad': True}
    else:
        naver = {'id': 'naver', 'label': '네이버에서 찾아보기', 'mode': 'template',
                 'template': NAVER_PLAIN, 'ad': False}
    # 사진을 눌렀을 때 가는 곳 = 첫 번째. 항상 쿠팡 먼저, 그다음 네이버
    providers = [coupang, naver]
    any_ad = any(p['ad'] for p in providers)
    return {'enabled': True, 'providers': providers, 'affiliate': any_ad,
            'disclosure': ((cfg.get('shopDisclosure') or DEFAULT_DISCLOSURE).strip() if any_ad else '')}
