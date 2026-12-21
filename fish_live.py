"""Two-phase Ozon FBS priority sync. Default is dry-run; stock writes require --live.

State is a small compare-and-swap JSON file in this repository. No supplier
prices, articles, passwords or quantities are committed to state or logs.
"""
import argparse
import base64
import copy
import email
import hashlib
import html
import imaplib
import io
import json
import os
import re
import ssl
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP, ROUND_CEILING
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, unquote, urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler
from email import policy
from email.utils import parseaddr

import build_feed as legacy

MAX = 50 * 1024 * 1024
MOSCOW = timezone(timedelta(hours=3))
STATE_FILE = 'fish_sync_state.json'
SENDER = 'opt@fish-sport.ru'
FOLDER_RE = re.compile(r'https://cloud\.mail\.ru/public/([A-Za-z0-9]+/[A-Za-z0-9]+)')


class ValidationError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise ValidationError(message)


def norm(value):
    return str(value if value is not None else '').strip().casefold()


def article(value):
    return str(value).strip().strip(chr(34) + chr(39))


def stock(value):
    s = norm(value)
    if s == 'есть':
        return 1
    if s in ('мало', 'нет', ''):
        return 0
    n = Decimal(s.replace(',', '.'))
    require(n.is_finite() and n >= 0 and n == n.to_integral_value(), 'invalid stock')
    return int(n)


def fish_price(value):
    p = Decimal(str(value).replace(',', '.'))
    require(p.is_finite() and p > 0, 'invalid wholesale price')
    base = (p * Decimal('1.05')).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
    raw = (base + max(base * Decimal('.20'), Decimal('250')) + Decimal('546.20')) / Decimal('.47')
    return int((raw / 10).to_integral_value(rounding=ROUND_CEILING) * 10)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class CloudRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        require(cloud_url(newurl), 'unexpected cloud redirect')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def cloud_url(url):
    u = urlsplit(url)
    h = u.hostname or ''
    return u.scheme == 'https' and not u.username and not u.password and u.port in (None, 443) and (h == 'cloud.mail.ru' or h.endswith('.cloud.mail.ru') or h.endswith('.datacloudmail.ru'))


def cloud_read(url, limit):
    require(cloud_url(url), 'unexpected cloud host')
    with build_opener(CloudRedirect()).open(Request(url, headers={'User-Agent': 'StockFeed/1.0', 'Accept': '*/*'}), timeout=45) as response:
        data = response.read(limit + 1)
    require(len(data) <= limit, 'cloud response too large')
    return data


def cloud_api(path, **params):
    params.update({'api': 2, 'email': 'anonym', 'x-email': 'anonym'})
    return json.loads(cloud_read('https://cloud.mail.ru/api/v2/' + path + '?' + urlencode(params), 4 * 1024 * 1024))['body']


def newest_folder():
    forward = os.environ['MAIL_FORWARD_FROM'].strip().lower()
    require(re.fullmatch(r'[a-z0-9._+%-]+@[a-z0-9.-]+', forward), 'invalid mail configuration')
    allowed = {SENDER, forward}
    with imaplib.IMAP4_SSL('imap.mail.ru', 993, ssl_context=ssl.create_default_context(), timeout=45) as mail:
        mail.login(os.environ['MAIL_USER'], os.environ['MAIL_APP_PASSWORD'])
        try:
            status, _ = mail.select('INBOX', readonly=True)
        except imaplib.IMAP4.error:
            status = 'NO'
        if status != 'OK':
            try:
                status, _ = mail.select('INBOX')
            except imaplib.IMAP4.readonly:
                require(mail.state == 'SELECTED', 'cannot select inbox')
                mail.is_readonly = True
                status = 'OK'
        require(status == 'OK', 'cannot select inbox')
        ids = set()
        for sender in allowed:
            status, data = mail.uid('SEARCH', None, 'FROM', '"' + sender + '"')
            require(status == 'OK', 'mail search failed')
            ids.update((data[0] or b'').split())
        for uid in sorted(ids, key=int, reverse=True)[:30]:
            status, sizes = mail.uid('FETCH', uid, '(RFC822.SIZE)')
            size = re.search(rb'RFC822.SIZE (\d+)', b' '.join(x for x in sizes if isinstance(x, bytes)))
            if status != 'OK' or not size or int(size[1]) > MAX:
                continue
            status, parts = mail.uid('FETCH', uid, '(BODY.PEEK[])')
            raw = next((x[1] for x in parts if isinstance(x, tuple)), None)
            if status != 'OK' or not raw:
                continue
            msg = email.message_from_bytes(raw, policy=policy.default)
            if parseaddr(str(msg.get('From', '')))[1].lower() not in allowed or 'бланк заказа' not in str(msg.get('Subject', '')).casefold():
                continue
            links = set()
            for part in msg.walk():
                if part.get_content_type() in ('text/plain', 'text/html'):
                    body = html.unescape((part.get_payload(decode=True) or b'').decode(part.get_content_charset() or 'utf-8', errors='replace'))
                    for _ in range(2):
                        body = unquote(body)
                    links.update(FOLDER_RE.findall(body))
            require(len(links) == 1, 'newest supplier email does not have unique link')
            return links.pop()
    raise ValueError('no supplier price email')


def download_excel(folder):
    listing = cloud_api('folder', weblink=folder, offset=0, limit=100, sort=json.dumps({'type': 'name', 'order': 'asc'}))
    matches = [i for i in listing['list'] if i.get('kind') == 'file' and 'бланк заказа' in norm(i.get('name')) and 'рыболов' in norm(i.get('name')) and norm(i.get('name')).endswith(('.xls', '.xlsx'))]
    require(len(matches) == 1, 'no unique supplier Excel')
    item = matches[0]
    size = item['size']
    path = item['weblink']
    require(isinstance(size, int) and 0 < size <= MAX and path.startswith(folder + '/') and '..' not in path.split('/'), 'invalid Excel path or size')
    base = cloud_api('dispatcher')['weblink_get'][0]['url']
    require(cloud_url(base), 'invalid dispatcher host')
    payload = cloud_read(base.rstrip('/') + '/' + quote(path, safe='/'), MAX)
    name = norm(item['name'])
    require(len(payload) == size and ((name.endswith('.xls') and payload.startswith(bytes.fromhex('D0CF11E0A1B11AE1'))) or (name.endswith('.xlsx') and payload.startswith(b'PK\x03\x04'))), 'bad Excel download')
    return payload, name


def workbook_rows(data, name):
    if name.endswith('.xls'):
        import xlrd
        book = xlrd.open_workbook(file_contents=data, on_demand=True)
        try:
            for s in book.sheets():
                yield (s.row_values(i)[:9] for i in range(s.nrows))
        finally:
            book.release_resources()
    else:
        import openpyxl
        book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True, keep_links=False)
        try:
            for s in book.worksheets:
                yield s.iter_rows(max_col=9, values_only=True)
        finally:
            book.close()


def read_snapshot(mapping, extra):
    data, name = download_excel(newest_folder())
    found, date, headers = {}, None, 0
    for rows in workbook_rows(data, name):
        active = False
        for row in rows:
            if len(row) > 1:
                m = re.fullmatch(r'Цены на (\d{2}\.\d{2}\.\d{2,4})', str(row[1]).strip(), re.I)
                if m:
                    v = m[1]
                    d = datetime.strptime(v, '%d.%m.%y' if len(v) == 8 else '%d.%m.%Y').date()
                    require(date is None or date == d, 'inconsistent price list date')
                    date = d
            if len(row) < 6:
                continue
            if norm(row[1]) == 'наименование товаров' and norm(row[3]) == 'цена, руб.' and norm(row[5]) == 'наличие':
                active = True
                headers += 1
                continue
            if not active:
                continue
            m = re.search(r',\s*(\d+)\s*$', str(row[1] or ''))
            if not m or m[1] not in mapping:
                continue
            a = mapping[m[1]]
            require(a not in found, 'duplicate supplier article')
            q = stock(row[5])
            p = fish_price(row[3]) if q > 0 or norm(row[3]) not in ('', '0', '0.0') else None
            found[a] = (q, p)
    require(headers == 5 and date and date <= datetime.now(MOSCOW).date(), 'invalid workbook layout or date')
    # Partial/missing matches are deliberately blocked from auto-activation rather
    # than silently treating a broken worksheet as a real zero-stock snapshot.
    require(set(found) == set(mapping.values()), 'approved supplier article missing; review required')
    def digest_for(items):
        return hashlib.sha256(json.dumps([date.isoformat(), sorted(items.items())], separators=(',', ':')).encode()).hexdigest()
    digest = digest_for({a: item for a, item in found.items() if a not in extra})
    extra_digest = digest_for({a: item for a, item in found.items() if a in extra})
    print('Price list validated:', date.isoformat(), 'available articles:', sum(q > 0 for q, _ in found.values()), flush=True)
    return date, digest, extra_digest, found


def request_json(url, body, headers, method='POST'):
    req = Request(url, data=None if body is None else json.dumps(body).encode(), headers=headers, method=method)
    try:
        with build_opener(NoRedirect()).open(req, timeout=45) as response:
            return json.loads(response.read(20 * 1024 * 1024))
    except HTTPError as exc:
        raise RuntimeError('HTTP ' + str(exc.code)) from None


class Ozon:
    READ = {'/v2/warehouse/list', '/v3/product/list', '/v2/product/info/stocks-by-warehouse/fbs', '/v5/product/info/prices', '/v4/posting/fbs/list'}

    def __init__(self, live=False):
        self.live = live
        self.headers = {'Client-Id': os.environ['OZON_CLIENT_ID'].strip(), 'Api-Key': os.environ['OZON_API_KEY'].strip(), 'Content-Type': 'application/json'}
        require(self.headers['Client-Id'].isdigit() and self.headers['Api-Key'], 'missing Ozon credentials')

    def api(self, path, body):
        require(path in self.READ or (self.live and path == '/v2/products/stocks'), 'forbidden API method')
        return request_json('https://api-seller.ozon.ru' + path, body, self.headers)

    def pages(self, path, body, field, max_pages=40):
        cursor, rows = '', []
        fields = (field,) if isinstance(field, str) else field
        for _ in range(max_pages):
            data = self.api(path, dict(body, cursor=cursor))
            result = data.get('result', data)
            if isinstance(result, list):
                rows.extend(result)
                return rows
            require(isinstance(result, dict), 'unexpected response structure')
            page = next((result[k] for k in fields if isinstance(result.get(k), list)), None)
            require(page is not None, 'unexpected response list')
            rows.extend(page)
            more = result.get('has_next', bool(result.get('cursor')) and len(page) >= body['limit'])
            if not more:
                return rows
            nxt = result.get('cursor')
            require(nxt and nxt != cursor, 'invalid pagination')
            cursor = nxt
        raise ValueError('API pagination limit')

    def resolve(self, approved, extra):
        warehouses = self.pages('/v2/warehouse/list', {'limit': 100}, ('warehouses','items'))
        targets = {}
        for name in ('2Рыб', '2'):
            matches = [w for w in warehouses if norm(w.get('name')).replace(' ', '') == norm(name).replace(' ', '')]
            require(len(matches) == 1, 'warehouse not uniquely identified')
            targets[name] = int(matches[0]['warehouse_id'])
        require(targets['2Рыб'] != targets['2'], 'warehouse collision')
        variants = sorted({v for a in approved for v in (a, '"'+a+'"', "'"+a+"'", "'"+a)})
        data = self.api('/v3/product/list', {'filter': {'offer_id': variants, 'visibility': 'ALL'}, 'limit': 1000, 'last_id': ''})
        result = data.get('result', data)
        rows = result if isinstance(result, list) else next((result[k] for k in ('items','products') if isinstance(result.get(k), list)), None)
        require(rows is not None, 'unexpected product response')
        matches, archived = {}, set()
        for r in rows:
            a = article(r['offer_id'])
            if a in approved:
                require(a not in matches, 'ambiguous product')
                if a in extra:
                    require(str(r['offer_id']) == a and int(r['product_id']) == extra[a]['product_id'], 'migrated card identity mismatch')
                matches[a] = str(r['offer_id'])
                if r.get('archived'):
                    archived.add(a)
        require(set(matches) == set(approved), 'could not resolve approved Ozon IDs')
        matches = {a: oid for a, oid in matches.items() if a not in archived}
        require(matches, 'no active approved cards')
        print('Approved active cards:',len(matches),'archived skipped:',len(archived),flush=True)
        return targets, matches

    def stocks(self, matches, targets):
        rows = self.pages('/v2/product/info/stocks-by-warehouse/fbs', {'offer_id': list(matches.values()), 'limit': 100}, ('items','stocks','products'))
        require(rows, 'empty warehouse stock response')
        result = {a: {'fish': 0, 'reserved': 0, 'vlad': 0} for a in matches}
        seen = set()
        for r in rows:
            a = article(r['offer_id'])
            if a not in matches or str(r['offer_id']) != matches[a]:
                continue
            w = int(r['warehouse_id'])
            if w not in targets.values():
                continue
            require((a, w) not in seen, 'duplicate warehouse stock row')
            seen.add((a, w))
            free, reserve = int(r['free_stock']), int(r['reserved'])
            require(free >= 0 and reserve >= 0, 'invalid stock response')
            if w == targets['2Рыб']:
                result[a].update(fish=free, reserved=reserve)
            else:
                result[a]['vlad'] = free
        return result

    def prices(self, matches):
        rows = self.pages('/v5/product/info/prices', {'filter': {'offer_id': list(matches.values()), 'visibility': 'ALL'}, 'limit': 100}, 'items')
        result = {}
        for r in rows:
            a = article(r['offer_id'])
            if a in matches and str(r['offer_id']) == matches[a]:
                require(a not in result, 'duplicate current price')
                p = Decimal(str(r['price']['price']))
                require(p.is_finite() and p > 0, 'invalid current price')
                result[a] = p
        require(set(result) == set(matches), 'current prices missing')
        return result

    def ordered(self, date, matches, warehouse):
        since = datetime.combine(date, datetime.min.time(), tzinfo=MOSCOW).astimezone(timezone.utc)
        now = datetime.now(timezone.utc)
        stamp = lambda d: d.isoformat(timespec='seconds').replace('+00:00', 'Z')
        rows = self.pages('/v4/posting/fbs/list', {'sort_dir':'ASC', 'filter':{'since':stamp(since), 'to':stamp(now), 'warehouse_ids':[str(warehouse)]}, 'limit':100, 'with':{'analytics_data':False,'financial_data':False}}, 'postings')
        counts, seen = Counter(), set()
        for p in rows:
            number = str(p.get('posting_number', ''))
            require(number and number not in seen, 'duplicate posting')
            seen.add(number)
            for item in p.get('products', []):
                a = article(item.get('offer_id', ''))
                if a in matches and str(item['offer_id']) == matches[a]:
                    counts[a] += int(item['quantity'])
        return counts

    def update_fish(self, desired, matches, wid):
        require(self.live and 0 < len(desired) <= 54 and set(desired) == set(matches), 'invalid write scope')
        body = {'stocks': [{'offer_id':matches[a], 'warehouse_id':wid, 'stock':q} for a,q in desired.items()]}
        data = self.api('/v2/products/stocks', body)
        rows = data['result']
        require(len(rows) == len(desired) and all(r.get('updated') is True and not r.get('errors') for r in rows), 'stock write not fully acknowledged; DO NOT RETRY')
        received = {(str(r['offer_id']), int(r['warehouse_id'])) for r in rows}
        require(received == {(v, wid) for v in matches.values()}, 'stock response scope mismatch; DO NOT RETRY')


class Ledger:
    def __init__(self, live):
        self.live = live
        self.sha = None

    def get(self):
        if not self.live:
            return json.loads(Path(STATE_FILE).read_text(encoding='utf-8'))
        repo = os.environ['GITHUB_REPOSITORY']
        require(repo == 'maria17-ai/ozon-stock-feed' and os.environ['GITHUB_REF'] == 'refs/heads/main', 'live branch or repository mismatch')
        self.url = f'https://api.github.com/repos/{repo}/contents/{STATE_FILE}'
        self.headers = {'Authorization':'Bearer '+os.environ['GITHUB_TOKEN'], 'Accept':'application/vnd.github+json', 'Content-Type':'application/json', 'X-GitHub-Api-Version':'2022-11-28'}
        data = request_json(self.url+'?ref=main', None, self.headers, 'GET')
        self.sha = data['sha']
        return json.loads(base64.b64decode(data['content']))

    def save(self, state):
        require(self.live and self.sha, 'ledger write forbidden')
        # GitHub checks the file's prior SHA, so a concurrent change fails safely.
        payload = base64.b64encode((json.dumps(state, sort_keys=True, indent=2)+'\n').encode()).decode()
        data = request_json(self.url, {'message':'Record fish supplier synchronization checkpoint', 'branch':'main', 'sha':self.sha, 'content':payload}, self.headers, 'PUT')
        self.sha = data['content']['sha']


def state_for_snapshot(state, date, digest, extra_digest, now):
    require(state.get('version') == 1 and state.get('phase') in ('empty','pending','applying','applied'), 'invalid persistent state')
    if state['phase'] == 'applying':
        raise ValueError('uncertain previous stock write; manual review needed, never retry automatically')
    old_date = state.get('date')
    if old_date is not None:
        require(old_date <= date.isoformat(), 'older supplier snapshot; no changes')
    if old_date == date.isoformat():
        require(state['digest'] == digest, 'same-date supplier file changed; review required')
        if 'extra_digest' in state:
            require(state['extra_digest'] == extra_digest, 'same-date migrated articles changed; review required')
            return state, False, False
        # The ten migrated cards were manually activated for the 18 Dec price list.
        # Never replay that dated batch, even if some units have since sold.
        require(old_date == '2026-12-18' and state['phase'] == 'applied', 'migration baseline must already be applied')
        return dict(state, extra_digest=extra_digest), False, True
    # New dated price list. No expiry/zeroing for delayed mail; hold existing free stock.
    return {'version':1,'date':date.isoformat(),'digest':digest,'extra_digest':extra_digest,'phase':'pending','staged_at':now.isoformat()}, True, False


def desired_stock(fish, orders, actual):
    return {a:max(0,q-orders.get(a,0)-actual[a]['reserved']) for a,(q,_) in fish.items()}


def ready_to_apply(fish, desired, actual, prices, state, now):
    # Allow at least an hour after initial staging, and require actual confirmation
    # of all positive-target prices plus zero available Vladivostok quantities.
    at = datetime.fromisoformat(state['staged_at'])
    if now-at < timedelta(hours=1):
        return False
    return all(q==0 or (actual[a]['vlad']==0 and prices[a]==fish[a][1]) for a,q in desired.items())


def adjust_feed(fish, matches, actual, desired, current_prices, pending, extra):
    root = ET.parse(legacy.OUTPUT_FILE).getroot()
    items = root.findall('./shop/offers/offer')
    before = {o.attrib['id']:ET.tostring(o) for o in items}
    require(len(before)==len(items), 'duplicate feed IDs')
    by_id = {o.attrib['id']:o for o in items}
    overlap = {oid for a, oid in matches.items() if a not in extra}
    require(overlap <= set(by_id), 'approved exact IDs missing from feed')
    container = root.find('./shop/offers')
    added, removed = set(), set()
    for a, meta in extra.items():
        old = meta['old']
        if old in by_id:
            container.remove(by_id.pop(old))
            removed.add(old)
        if a not in matches:
            continue
        oid = matches[a]
        require(not any(article(i) == a and i != oid for i in by_id), 'migrated numeric feed ID collides with legacy ID')
        if oid not in by_id:
            o = ET.SubElement(container, 'offer', {'id': oid})
            outlets = ET.SubElement(o, 'outlets')
            ET.SubElement(outlets, 'outlet', {'warehouse_name': '2', 'instock': '0'})
            by_id[oid] = o
            added.add(oid)
        else:
            require(by_id[oid].find('./outlets/outlet').get('instock') == '0', 'migrated article has unexpected legacy stock')
    for a, oid in matches.items():
        o = by_id[oid]
        outlets = o.findall('./outlets/outlet')
        require(len(outlets)==1 and outlets[0].get('warehouse_name')=='2', 'legacy outlet changed')
        # On a pending new batch, hold the higher-priority price and zero the older
        # warehouse before enabling fish. After application, live free stock alone
        # decides priority, so an already-sold article never returns from old data.
        fish_active = actual[a]['fish']>0 or (pending and desired[a]>0)
        if fish_active or a in extra:
            outlets[0].set('instock','0')
            p = fish[a][1] or current_prices[a]
            require(p>0, 'fish price missing')
            pe = o.find('price')
            if pe is None:
                pe = ET.SubElement(o,'price')
            pe.text = str(int(p))
    final_items = root.findall('./shop/offers/offer')
    after = {o.attrib['id']:ET.tostring(o) for o in final_items}
    require(len(after) == len(final_items), 'duplicate final feed IDs')
    require(set(after)-set(before) == added and set(before)-set(after) == removed, 'unexpected feed additions/removals')
    changed = {a for a in before.keys() & after.keys() if before[a]!=after[a]}
    require(changed <= set(matches.values()), 'nonapproved feed changed')
    ET.indent(root, space='  ')
    ET.ElementTree(root).write(legacy.OUTPUT_FILE, encoding='utf-8', xml_declaration=True)
    Path(legacy.XML_OUTPUT_FILE).write_bytes(Path(legacy.OUTPUT_FILE).read_bytes())
    print('Validated feed offers:',len(final_items),'approved changed:',len(changed),'migrated added:',len(added),'obsolete IDs removed:',len(removed),'others changed: 0',flush=True)


def main(live):
    stage = 'configuration'
    try:
        mapping = json.loads(os.environ['FISH_ARTICLE_MAP'])
        require(len(mapping)==44 and len(set(mapping.values()))==44 and all(k.isdigit() and v.isdigit() for k,v in mapping.items()), 'invalid approved mapping')
        extra = json.loads(os.environ['FISH_EXTRA_ARTICLE_MAP'])
        require(isinstance(extra,dict) and len(extra)==10 and all(a.isdigit() and isinstance(m,dict) and set(m)=={'old','product_id'} and isinstance(m['old'],str) and re.fullmatch(r'[a-z0-9]+',m['old']) and isinstance(m['product_id'],int) and m['product_id']>0 for a,m in extra.items()), 'invalid migrated article map')
        require(not set(extra) & (set(mapping) | set(mapping.values())), 'migrated article overlaps existing map')
        require(len({m['old'] for m in extra.values()})==10 and len({m['product_id'] for m in extra.values()})==10, 'duplicate migrated identity')
        mapping.update({a:a for a in extra})
        ledger = Ledger(live)
        state = ledger.get()
        stage = 'supplier snapshot'
        date, digest, extra_digest, fish = read_snapshot(mapping,extra)
        now = datetime.now(timezone.utc)
        state, new, migrated = state_for_snapshot(state,date,digest,extra_digest,now)
        stage = 'Ozon warehouse and product resolution'
        api = Ozon(live)
        targets,matches = api.resolve(fish,extra)
        fish = {a: fish[a] for a in matches}
        stage = 'Ozon warehouse stock read'
        actual = api.stocks(matches,targets)
        stage = 'Ozon current price read'
        current_prices = api.prices(matches)
        stage = 'Ozon posting read'
        pending = state['phase']=='pending'
        desired = desired_stock(fish,api.ordered(date,matches,targets['2Рыб']),actual) if pending else {a:0 for a in fish}
        stage = 'legacy feed'
        legacy.download_source()
        vlad,sale,standard = legacy.extract_supplier_data(legacy.OZON_SUPPLIER_LOCATION, require_location=True)
        legacy.write_feed(vlad,sale,standard)
        # Validate candidate before any Ozon mutation or ledger update.
        adjust_feed(fish,matches,actual,desired,current_prices,pending,extra)
        from build_kit_feed import write_feed as write_kit_feed
        write_kit_feed(legacy.extract_offers(),standard)
        if live and (new or migrated):
            stage = 'record pending price list or migration checkpoint'
            ledger.save(state)
        if pending:
            ready = not new and ready_to_apply(fish,desired,actual,current_prices,state,now)
            print('Pending snapshot; stock activation ready:',ready,'planned positive:',sum(q>0 for q in desired.values()),flush=True)
            if live and ready:
                # Recheck orders/reserves/prices immediately before claim/API write.
                stage = 'activation recheck'
                latest = api.stocks(matches,targets)
                prices = api.prices(matches)
                desired = desired_stock(fish,api.ordered(date,matches,targets['2Рыб']),latest)
                if not ready_to_apply(fish,desired,latest,prices,state,datetime.now(timezone.utc)):
                    print('Activation recheck not ready; no stock write',flush=True)
                    return
                stage = 'claim dated batch before stock write'
                # Never automatically repeat an applying batch, even after crash or
                # partial HTTP response. User can reconcile and explicitly recover.
                state = dict(state,phase='applying')
                ledger.save(state)
                stage = 'single batch stock update; uncertain result must not retry'
                api.update_fish(desired,matches,targets['2Рыб'])
                stage = 'record successful batch'
                ledger.save(dict(state,phase='applied'))
                print('New supplier stock batch applied once',flush=True)
            else:
                print('No Fish stock write; waiting for confirmed staged prices and Vladivostok stock',flush=True)
        else:
            print('Snapshot already applied; no Fish stock write, live free stock controls priority',flush=True)
        print('Live publishing candidate built' if live else 'DRY RUN passed; no Ozon mutation, no state write, no publication',flush=True)
    except Exception as exc:
        # Do not print payloads, order data, supplier prices, IDs or credentials.
        reason = str(exc) if isinstance(exc, ValidationError) or (isinstance(exc,RuntimeError) and re.fullmatch(r"HTTP \d+",str(exc))) else 'review required'
        raise SystemExit(f'Fish sync stopped at {stage}: {type(exc).__name__}: {reason}') from None


if __name__ == '__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--live',action='store_true')
    args=parser.parse_args()
    main(args.live)
