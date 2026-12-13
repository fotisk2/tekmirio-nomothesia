"""Collect official Parliament records into a private, atomic WordPress snapshot."""
import argparse
import datetime as dt
import fcntl
import json
import os
import re
import sys
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit, parse_qs, urljoin
from urllib.error import HTTPError
from urllib.request import Request, build_opener, HTTPRedirectHandler
from lxml import html, etree

ROOT = 'https://www.hellenicparliament.gr'
CAT = ROOT + '/Nomothetiko-Ergo/all-laws'
CARD = ROOT + '/Nomothetiko-Ergo/Anazitisi-Nomothetikou-Ergou?law_id='
RSS = ROOT + '/rssfeed/RssSubmittedBills.aspx'
AGENT = 'Tekmirio-Nomothesia/0.1'
def now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None

def fetch(url):
    with build_opener(NoRedirect).open(Request(url, headers={'User-Agent': AGENT}), timeout=22) as r:
        raw = r.read(6000001)
    if len(raw) > 6000000:
        raise ValueError('response too large')
    return raw

def page(raw):
    return html.fromstring(raw, parser=html.HTMLParser(encoding='utf-8', no_network=True))

def clean(node):
    return ' '.join(node.text_content().split())

def ids(links):
    out = set()
    for href in links:
        u = urlsplit(urljoin(ROOT, href))
        if u.hostname == 'www.hellenicparliament.gr' and u.path.startswith('/Nomothetiko-Ergo/'):
            for value in parse_qs(u.query).get('law_id', []):
                out.add(str(uuid.UUID(value)))
    if not out:
        raise ValueError('missing legislative identifiers')
    return out

def card(raw, key, prev):
    nodes = page(raw).xpath('//dl[@class="lawDetails"]/dd')
    fields = {clean(n.getprevious()): n for n in nodes}
    title = clean(fields['Τίτλος'])
    date = clean(fields['Ημ. Κατάθεσης'])
    status = clean(fields['Φάση Επεξεργασίας'])
    dt.datetime.strptime(date, '%d/%m/%Y')
    if not title or not status:
        raise ValueError('incomplete dossier')
    docs = {}
    amendments = dict(prev.get('amendments', {}))
    for label, node in fields.items():
        for a in node.xpath('.//a[@href]'):
            link = urljoin(ROOT, a.get('href'))
            u = urlsplit(link)
            if u.scheme != 'https':
                continue
            if u.hostname in ('www.et.gr','searchetv1.et.gr','search.et.gr') and 'φεκ' in label.lower():
                docs['ΦΕΚ'] = link
            if u.hostname != 'www.hellenicparliament.gr' or not u.path.startswith('/UserFiles/'):
                continue
            if a.xpath('.//img[@alt="Διατάξεις Σχεδίου ή Πρότασης Νόμου"]'):
                docs['Κατατεθέν'] = link
            if label == 'Ψηφισθέν Νομοσχέδιο':
                docs['Ψηφισθέν'] = link
        if label == 'Τροπολογίες':
            rows = node.xpath('.//li')
            if clean(node) and not rows:
                raise ValueError('unknown amendment layout')
            for li in rows:
                m = re.search(r'Αρ\.\s*Τροπολογίας:\s*(\d+/\d+)\s+(\d{1,2}\.\d{1,2}\.\d{4})', clean(li))
                if not m:
                    raise ValueError('unknown amendment')
                number, filed = m.groups()
                day = dt.datetime.strptime(filed,'%d.%m.%Y').strftime('%d/%m/%Y')
                links = [urljoin(ROOT, x) for x in li.xpath('.//a/@href')]
                pdf = next((x for x in links if x.startswith(ROOT+'/UserFiles/') and x.lower().endswith('.pdf')), '')
                amendments[number] = dict(date=day, pdf=pdf, seen=amendments.get(number,{}).get('seen',now()))
    return dict(title=title, date=date, status=status, url=CARD+key, docs=docs,
                seen=prev.get('seen',now()), checked=now(), amendments=amendments)

def save(path, state):
    with tempfile.NamedTemporaryFile(mode='w',dir=path.parent,delete=False) as f:
        json.dump(state,f,ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
        os.fchmod(f.fileno(),0o640)
    os.replace(f.name,path)

def collect(path, sample, limit, pages):
    state = json.loads(path.read_text()) if path.exists() else dict(laws={}, queue={}, sources={})
    def request(source,url,parse):
        try:
            time.sleep(6)
            value = parse(fetch(url))
        except Exception as e:
            s = state['sources'].setdefault(source,{})
            s.update(error=str(e), attempted=now())
            save(path,state)
            raise
        state['sources'][source] = dict(success=now())
        return value
    queue = state['queue']
    if sample:
        keys = [str(uuid.UUID(sample))]
    else:
        sources = [('RSS κατάθεσης',RSS,lambda raw: ids(etree.fromstring(raw,etree.XMLParser(resolve_entities=False,no_network=True)).xpath('/rss/channel/item/link/text()')))]
        for n in range(1,pages+1):
            sources.append((f'Κατάλογος Βουλής · {n}',CAT+(f'?pageNo={n}' if n>1 else ''),lambda raw: ids(page(raw).xpath('//a/@href'))))
        for name,url,parse in sources:
            for key in request(name,url,parse):
                queue.setdefault(key,'')
            save(path,state)
        keys = sorted((k for k in queue if state['laws'].get(k,{}).get('status')!='Ολοκλήρωση'),key=lambda k:(queue[k],k))[:limit]
    for key in keys:
        if not sample:
            queue[key]=now()
        row=request('Καρτέλες Βουλής',CARD+key,lambda raw:card(raw,key,state['laws'].get(key,{})))
        state['laws'][key]=row
        save(path,state)
    return len(keys)

if __name__ == '__main__':
    p=argparse.ArgumentParser()
    p.add_argument('snapshot', type=Path)
    p.add_argument('--law')
    p.add_argument('--limit',type=int,default=32)
    p.add_argument('--pages',type=int,default=6)
    args=p.parse_args()
    with open(str(args.snapshot)+'.lock','a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            print(collect(args.snapshot,args.law,args.limit,args.pages))
        except HTTPError as error:
            if error.code == 403:
                sys.exit(43)
            raise
