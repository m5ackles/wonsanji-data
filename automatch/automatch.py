# -*- coding: utf-8 -*-
"""
원산지공방 · 쿠팡 자동 매칭 (GitHub Actions 에서 1시간마다 실행)

하는 일
1. 공개 저장소의 최신 데이터(origin.db)를 내려받아 제품 목록을 읽어요.
2. 아직 상품 페이지로 연결 안 된 제품을 우선순위대로 몇 개 골라
   쿠팡 상품 검색 API로 후보를 받아요 (시간당 한도 안에서만).
3. 이름·브랜드·용량 점수로 판정해 state.json 에 적어요.
   - sure : 같은 상품 → PC에서 '서버 결과 가져오기'를 누르면 상품 페이지로 바로 연결
   - maybe: 비슷함 → PC 데이터 관리에서 사람이 골라요
   - none : 쿠팡에 없는 것 같음 → 다시 검색하지 않음
4. (선택) 텔레그램으로 오류 알림 + 하루 한 번 요약

필요한 저장소 Secrets: CP_AK, CP_SK  (선택: TG_TOKEN, TG_CHAT)
"""
import json
import re
import os
import sqlite3
import sys
import tempfile
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import matcher  # noqa: E402
import shop  # noqa: E402

STATE = os.path.join(HERE, 'state.json')
REPO = os.environ.get('REPO', '')                      # 아이디/저장소
PER_RUN = int(os.environ.get('PER_RUN', '7'))           # 한 번에 검색할 제품 수
HOUR_LIMIT = int(os.environ.get('HOUR_LIMIT', '9'))     # 최근 1시간 호출 상한 (쿠팡 제한 10회)
CP_HOST = os.environ.get('CP_HOST', shop.COUPANG_HOST)
# 많이 찾는 분류부터
CAT_PRIORITY = ['라면/면', '과자/초콜릿/시리얼', '생수/음료', '커피/차', '간편식/밀키트', '유제품/아이스크림',
                '반찬/간편식/대용식', '빵/떡/디저트', '면/통조림/가공식품', '양념/소스/오일']


def now():
    return int(time.time())


def kst(ts=None):
    return time.strftime('%Y-%m-%d %H:%M', time.gmtime((ts or now()) + 9 * 3600))


def load_state():
    try:
        with open(STATE, encoding='utf-8') as f:
            s = json.load(f)
    except Exception:
        s = {}
    s.setdefault('version', 1)
    s.setdefault('items', {})
    s.setdefault('calls', [])
    s.setdefault('runs', [])
    # 예전 버전이 후보 없이 '쿠팡 없음'으로만 적은 것은 다시 검색 (원인 확인용 정보가 없어서)
    for k in [k for k, v in s['items'].items() if v.get('s') == 'none' and ('n' not in v or BAD_KW.search(v.get('kw', '')))]:
        del s['items'][k]
    return s


def save_state(s):
    s['runs'] = s['runs'][-48:]
    with open(STATE, 'w', encoding='utf-8') as f:
        json.dump(s, f, ensure_ascii=False, separators=(',', ':'))


def telegram(text):
    tok, chat = os.environ.get('TG_TOKEN', ''), os.environ.get('TG_CHAT', '')
    if not (tok and chat):
        return
    try:
        data = urllib.parse.urlencode({'chat_id': chat, 'text': text}).encode()
        urllib.request.urlopen('https://api.telegram.org/bot%s/sendMessage' % tok, data, timeout=20).read()
    except Exception as e:
        print('텔레그램 실패:', e)


def download_db():
    """공개 저장소 최신 릴리스의 version.json → origin.db"""
    vurl = os.environ.get('VERSION_URL') or 'https://github.com/%s/releases/latest/download/version.json' % REPO
    with urllib.request.urlopen(vurl, timeout=60) as r:
        man = json.loads(r.read().decode('utf-8'))
    durl = (man.get('data') or {}).get('url')
    if not durl:
        raise RuntimeError('version.json 에 데이터 주소가 없어요')
    path = os.path.join(tempfile.gettempdir(), 'origin.db')
    with urllib.request.urlopen(durl, timeout=300) as r, open(path, 'wb') as f:
        f.write(r.read())
    return path, man.get('updated', '')


def pick_targets(db, s, n):
    con = sqlite3.connect(db)
    has_kw = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='coupang_kw'").fetchone()
    kws = dict(con.execute('SELECT report_no, keyword FROM coupang_kw')) if has_kw else {}
    has_links = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='links'").fetchone()
    direct = set()
    if has_links:   # 이미 상품 페이지로 연결된 제품 (검색 API·인기목록에서 받은 링크는 /re/ 형태)
        direct = set(r[0] for r in con.execute(
            "SELECT report_no FROM links WHERE provider='coupang' AND url LIKE '%/re/%'"))
    rows = con.execute('SELECT p.report_no, p.name, p.maker, p.seller, p.capacity, p.category, '
                       '(SELECT COUNT(*) FROM origins o WHERE o.report_no=p.report_no) FROM products p').fetchall()
    con.close()
    pri = {c: i for i, c in enumerate(CAT_PRIORITY)}
    # 앱에서 많이 눌린 제품 목록이 생기면 여기에 우선 반영 (clicks.json: {품목번호: 횟수})
    clicks = {}
    try:
        with open(os.path.join(HERE, 'clicks.json'), encoding='utf-8') as f:
            clicks = json.load(f)
    except Exception:
        pass
    cand = [r for r in rows if r[0] not in s['items'] and r[0] not in direct and (r[1] or '').strip()]
    cand.sort(key=lambda r: (-int(clicks.get(r[0], 0)), 0 if r[6] else 1, pri.get(r[5], 99), r[0]), reverse=False)
    out = []
    for r in cand[:n]:
        kw = kws.get(r[0]) or ''
        if not kw or BAD_KW.search(kw):   # 예전에 '알수없음'·전화번호가 붙어 만들어진 검색어는 새로
            kw = shop.auto_keyword(r[1], r[2], r[3], 'full')
        out.append({'id': r[0], 'name': r[1], 'maker': r[2] or '', 'seller': r[3] or '', 'cap': r[4] or '', 'kw': kw})
    return out, len(cand), len(rows), len(direct)


BAD_KW = re.compile(r'알수\s*없음|미상|해당없음|TEL|Tel|\d{2,4}-\d{3,4}-\d{4}')


def judge(t, items):
    it = matcher.prep(t['id'], shop.clean_keyword(t['name']), t['maker'], t['seller'], t['cap'])
    scored = []
    for x in items:
        sc = matcher.compare(it, x['name'])
        scored.append((sc, x))
    scored.sort(key=lambda z: -z[0]['score'])
    if not scored:
        return 'none', None, []
    sc, best = scored[0]
    if sc['nameRate'] >= 0.85 and sc['brand'] and sc['cap'] >= 0 and sc['score'] >= 80:
        level = 'sure'
    elif sc['score'] >= 55:
        level = 'maybe'
    else:
        level = 'none'
    cands = [{'name': x['name'], 'url': x['url'], 'pid': x['productId'], 'img': x.get('image', ''),
              'price': x.get('price'), 'score': s2['score']} for s2, x in scored[:5]]
    return level, (sc, best), cands


REPORT_CRON = '30 3,9,15,21 * * *'   # 한국 시간 12:30·18:30·00:30·06:30 (GitHub 시간은 UTC 라 9시간 빼서 적음)


def report():
    """하루 네 번 진행 상황 알림 (검색은 하지 않음)"""
    s = load_state()
    since = s.get('lastReport', '')
    runs = [r for r in s['runs'] if r.get('t', '') > since]
    add = {k: sum(r.get(k, 0) for r in runs) for k in ('searched', 'sure', 'maybe', 'none')}
    errs = [r['err'] for r in runs if r.get('err')]
    sm = s.get('summary') or {}
    st = {k: sum(1 for v in s['items'].values() if v['s'] == k) for k in ('sure', 'maybe', 'none')}
    text = ('[원산지공방 자동 매칭] %s 진행 상황\n'
            '지난 알림 뒤: 실행 %d번 · 검색 %d개 (연결 %d · 사람 확인 %d · 쿠팡 없음 %d)\n'
            '지금까지: 확인한 제품 %d개 (연결 %d · 사람 확인 %d · 쿠팡 없음 %d)\n'
            '남은 제품 약 %s개'
            % (kst(), len(runs), add['searched'], add['sure'], add['maybe'], add['none'],
               len(s['items']), st['sure'], st['maybe'], st['none'], sm.get('remaining', '?')))
    if not runs:
        text += '\n※ 지난 알림 뒤로 실행된 기록이 없어요. Actions 화면을 확인해 보세요.'
    if errs:
        text += '\n문제 %d번 (마지막: %s)' % (len(errs), errs[-1][:150])
    telegram(text)
    print(text)
    s['lastReport'] = kst()
    save_state(s)
    return 0


def main():
    if os.environ.get('SCHEDULE') == REPORT_CRON:
        return report()
    ak, sk = os.environ.get('CP_AK', ''), os.environ.get('CP_SK', '')
    if not (ak and sk and REPO):
        print('CP_AK / CP_SK / REPO 가 필요해요 (저장소 Settings → Secrets)')
        return 1
    s = load_state()
    t0 = now()
    s['calls'] = [c for c in s['calls'] if t0 - c < 3600]
    budget = min(PER_RUN, HOUR_LIMIT - len(s['calls']))
    run = {'t': kst(t0), 'searched': 0, 'sure': 0, 'maybe': 0, 'none': 0, 'err': ''}
    if budget <= 0:
        run['err'] = '최근 1시간 호출 한도가 차서 이번엔 쉬어요'
        s['runs'].append(run)
        save_state(s)
        print(run['err'])
        if os.environ.get('GITHUB_EVENT_NAME') == 'workflow_dispatch':
            telegram('[원산지공방 자동 매칭] 연결 확인됨. ' + run['err'] + ' (1시간 안에 다시 돌아요)')
        return 0
    try:
        db, data_ver = download_db()
        targets, left, total, direct = pick_targets(db, s, budget)
    except Exception as e:
        run['err'] = '데이터 받기 실패: %s' % e
        s['runs'].append(run)
        save_state(s)
        telegram('[원산지공방 자동 매칭] ' + run['err'])
        return 0
    path = s.get('path')
    found = []
    for t in targets:
        s['calls'].append(now())
        try:
            items, used = shop.coupang_search(ak, sk, t['kw'], 5, CP_HOST, [path] if path else None)
            s['path'] = path = used
        except shop.ShopError as e:
            run['err'] = str(e)[:200]
            telegram('[원산지공방 자동 매칭] 멈춤: ' + run['err'])
            break
        level, best, cands = judge(t, items)
        print('[%s] 검색어 "%s" → 결과 %d개, 판정 %s%s' % (
            t['id'], t['kw'], len(items), level,
            (' · 1위 %s점 %s' % (best[0]['score'], best[1]['name'][:40])) if best else ''))
        rec = {'s': level, 't': kst(), 'kw': t['kw'], 'n': len(items)}
        if level == 'sure':
            sc, x = best
            rec.update({'url': x['url'], 'name': x['name'], 'pid': x['productId'], 'score': sc['score']})
        else:
            rec['cands'] = cands   # '쿠팡 없음'도 후보를 남겨서 데이터 관리에서 직접 고를 수 있게
        found.append((t['id'], rec))
        run['searched'] += 1
        run[level] += 1
        time.sleep(2)
    # 검색한 게 모두 빈 결과면 쿠팡이 서버(해외 IP)를 막았을 수 있음 → 저장하지 않고 다음에 다시
    if len(found) >= 3 and all(r['n'] == 0 for _, r in found):
        run['err'] = '쿠팡 검색 결과가 모두 비어 있어요 (GitHub 서버에서의 검색이 막혔을 수 있음). 이번 결과는 저장하지 않았어요.'
        run['searched'] = run['sure'] = run['maybe'] = run['none'] = 0
        found = []
        print(run['err'])
        telegram('[원산지공방 자동 매칭] ' + run['err'])
    for k, rec in found:
        s['items'][k] = rec
    done = sum(1 for v in s['items'].values())
    st = {k: sum(1 for v in s['items'].values() if v['s'] == k) for k in ('sure', 'maybe', 'none')}
    s['summary'] = {'updated': kst(), 'dataVersion': data_ver, 'total': total, 'directBefore': direct,
                    'checked': done, 'remaining': max(0, left - run['searched']), **st}
    s['runs'].append(run)
    # Actions 화면에서 직접 'Run workflow' 를 누른 경우엔 이번 실행 결과를 바로 알림 (텔레그램 연결 확인용)
    if os.environ.get('GITHUB_EVENT_NAME') == 'workflow_dispatch':
        telegram('[원산지공방 자동 매칭] 직접 실행 결과\n검색 %d개 (연결 %d · 사람 확인 %d · 쿠팡 없음 %d)%s\n남은 제품 약 %d개'
                 % (run['searched'], run['sure'], run['maybe'], run['none'],
                    ('\n문제: ' + run['err']) if run['err'] else '', s['summary']['remaining']))
    save_state(s)
    print(json.dumps(run, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
