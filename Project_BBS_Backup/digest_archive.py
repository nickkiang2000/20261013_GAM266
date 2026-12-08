"""Numeric digest paths and incremental, isolated offline archive."""
import json,re,time
from hashlib import sha256
from html import escape
from pathlib import Path


def parse_paths(value):
    if not isinstance(value,str):raise ValueError('請填寫數字路徑')
    if not value.strip():return []
    result=[];seen=set()
    for item in value.replace('，',',').split(','):
        if not re.fullmatch(r'[1-9][0-9]*(?:-[1-9][0-9]*){0,31}',item.strip()):
            raise ValueError('路徑請用正整數與連字號，例如 2-6,2-2；全部精華區請留空')
        path=item.strip()
        if len(path)>255 or any(int(n)>100000 for n in path.split('-')):raise ValueError('路徑超過限制')
        if path not in seen:result.append(path);seen.add(path)
    return [p for p in result if not any('-'.join(p.split('-')[:i]) in seen for i in range(1,len(p.split('-'))))]


def parse_selection(value):
    if not isinstance(value,str):raise ValueError('請填寫下載數字路徑')
    tokens=[t.strip() for t in value.replace('，',',').split(',')] if value.strip() else []
    if any(not t or t.startswith('!') and not t[1:].strip() for t in tokens):raise ValueError('下載條件不得留空，! 後須有數字路徑')
    included=parse_paths(','.join(t for t in tokens if not t.startswith('!')))
    excluded=parse_paths(','.join(t[1:].strip() for t in tokens if t.startswith('!')))
    if excluded and not included:raise ValueError('排除條件前必須指定下載範圍')
    if any(not any(e==q or e.startswith(q+'-') for q in included) for e in excluded):raise ValueError('排除路徑必須位於下載範圍內')
    return included,excluded


def mark_empty(db,site,board,path,expected_fingerprint,reason="使用者確認：僅標題，無正文"):
    schema(db)
    n=next((n for n in entries(db,site,board) if n['path']==path),None)
    if not n or n['kind']!='article' or n['fingerprint']!=expected_fingerprint or body(db,site,board,n) or read_started(db,site,board,n):
        raise ValueError('項目已變更或已有正文，不能確認為僅標題項目')
    with db:
        db.execute('INSERT OR REPLACE INTO digest_annotations VALUES(?,?,?,?,?)',(site,board,path,expected_fingerprint,reason))
        db.execute("UPDATE digest_entries SET status='empty',reason=? WHERE site=? AND board=? AND path=?",(reason,site,board,path))


CONFIRMATIONS_FILE=Path(__file__).resolve().parent/'private'/'digest-confirmations.json'
RESTRICTIONS_FILE=Path(__file__).resolve().parent/'private'/'digest-restrictions.json'


def confirmed_restrictions(db,site,board,folder=None):
    if not RESTRICTIONS_FILE.is_file():return {}
    if folder is None:
        name=db.execute('PRAGMA database_list').fetchone()[2]
        if not name:return {}
        folder=Path(name).parent
    records=json.loads(RESTRICTIONS_FILE.read_text(encoding='utf-8'))
    if not isinstance(records,list):raise ValueError('權限確認佇列格式錯誤')
    result={}
    for r in records:
        if r.get('site')!=site or r.get('board')!=board or Path(r.get('folder','')).resolve()!=Path(folder).resolve():continue
        row=db.execute('SELECT path,kind,marker,fingerprint,status FROM digest_entries WHERE site=? AND board=? AND path=?',(site,board,r.get('path'))).fetchone()
        n=dict(zip(('path','kind','marker','fingerprint','status'),row)) if row else None
        if (not n or n['fingerprint']!=r.get('fingerprint') or n['kind']!=r.get('kind')
                or n['marker']!=r.get('marker') or n['marker'] not in ('X',')')
                or n['status'] not in ('failed','discovered','restricted') or db.execute('SELECT 1 FROM digest_bodies WHERE site=? AND board=? AND path=? AND fingerprint=?',(site,board,n['path'],n['fingerprint'])).fetchone()):continue
        result[n['path']]=n['fingerprint']
    return result


def apply_confirmed_restrictions(db,site,board,folder=None):
    confirmed=confirmed_restrictions(db,site,board,folder);changed=[]
    with db:
        for path,fp in confirmed.items():
            changed.append(path)
            db.execute("UPDATE digest_entries SET status='restricted',reason='使用者確認：目前帳號無權限' WHERE site=? AND board=? AND path=? AND fingerprint=?",(site,board,path,fp))
    return changed


def pending_confirmations(db,site,board,folder=None):
    if not CONFIRMATIONS_FILE.is_file():return {}
    if folder is None:
        filename=db.execute('PRAGMA database_list').fetchone()[2]
        if not filename:return {}
        folder=Path(filename).parent
    records=json.loads(CONFIRMATIONS_FILE.read_text(encoding='utf-8'))
    if not isinstance(records,list):raise ValueError('離線確認佇列格式錯誤')
    result={}
    for record in records:
        if record.get('site')!=site or record.get('board')!=board or Path(record.get('folder','')).resolve()!=Path(folder).resolve():continue
        paths=parse_paths(record.get('path',''))
        if len(paths)!=1 or not re.fullmatch(r'[0-9a-f]{64}',str(record.get('fingerprint',''))):raise ValueError('離線確認項目格式錯誤')
        result[paths[0]]=record['fingerprint']
    return result


def confirmed_empty(db,site,board,node,pending=None):
    if ccns_system_article(site,node):return False
    if read_started(db,site,board,node):return False
    return bool(db.execute('SELECT 1 FROM digest_annotations WHERE site=? AND board=? AND path=? AND fingerprint=?',(site,board,node['path'],node['fingerprint'])).fetchone()) or (pending or {}).get(node['path'])==node['fingerprint']


def ccns_system_article(site,node):
    return site=='CCNS' and not node.get('parent') and node.get('kind')=='article' and node.get('editor')=='[尋夢使者]' and any(t in node.get('title','') for t in ('精華區索引','精華區異動'))


CCNS_RETRY_OPEN = '舊版 CCNS 開啟結果未確認，待重新下載'


def review_pending(node):
    return node['status']=='failed' or (node['status']=='discovered' and (
        node['reason']==CCNS_RETRY_OPEN or node['reason'].startswith('權限設定項目待核對')))


def can_confirm_title_only(site,node):
    return (node['kind']=='article' and review_pending(node) and not node['read_started']
            and not node['offline_versions'] and not node['recovered_locally']
            and not ccns_system_article(site,node) and node['marker'] not in ('X',')'))


def title_confirmation_targets(db,site,board,confirmations):
    nodes={n['path']:n for n in entries(db,site,board)}
    for path,fp in confirmations:
        node=nodes.get(path)
        if not node or node['fingerprint']!=fp or not can_confirm_title_only(site,node):
            raise ValueError(f'{path} 已變更、已有正文證據或不適用純標題確認')


def repair_ccns_system_empty(db,site,board):
    """Normal maintenance repairs old automatic no-response annotations only."""
    fixed=[]
    if site!='CCNS':return fixed
    with db:
        candidates=db.execute(
            'SELECT path,fingerprint FROM digest_annotations WHERE site=? AND board=? AND reason LIKE ?',
            (site,board,'僅標題，無正文〔CCNS 同連線%')).fetchall()
        if not candidates:return fixed
        marked=set(candidates)
        for n in entries(db,site,board):
            if (n['path'],n['fingerprint']) in marked and not body(db,site,board,n):
                db.execute('DELETE FROM digest_annotations WHERE site=? AND board=? AND path=? AND fingerprint=?',(site,board,n['path'],n['fingerprint']))
                if n['status']=='empty':
                    db.execute('UPDATE digest_entries SET status=?,reason=? WHERE site=? AND board=? AND path=?',
                               ('failed' if ccns_system_article(site,n) else 'discovered',CCNS_RETRY_OPEN,site,board,n['path']))
                    fixed.append(n['path'])
    return fixed


def parse_index(content):
    """Parse the generated index, never titles of ordinary articles."""
    lines=content.splitlines()
    if not any('序號' in r and '精華區主題' in r for r in lines[:5]):
        raise ValueError('索引標頭未通過核對')
    nodes=[];known={};pending=None
    pattern=re.compile(r'^\s*((?:[1-9][0-9]*\.\s*)+)([◆◇◎])\s*(.*)$')
    for line in lines:
        match=pattern.match(line)
        if match:
            parts=re.findall(r'[1-9][0-9]*',match[1]);path='-'.join(parts)
            if path in known:raise ValueError('索引數字路徑重複：'+path)
            parent=path.rpartition('-')[0]
            if parent and (parent not in known or known[parent]['kind']!='directory'):
                raise ValueError('索引上層目錄缺漏：'+path)
            title=match[3].rstrip();continued=title.endswith('\\')
            if continued:title=title[:-1]
            pending=dict(path=path,parent=parent,ordinal=int(parts[-1]),kind={'◆':'directory','◇':'article','◎':'index'}[match[2]],title=title,marker='',editor='',source_date='')
            nodes.append(pending);known[path]=pending
        elif pending is not None and continued:
            text=line.rstrip();continued=text.endswith('\\')
            pending['title']+=text[:-1] if continued else text
        elif line.strip() and not nodes and not ('序號' in line or set(line.strip())<=set('─-')):
            raise ValueError('索引格式未知')
        elif line.strip() and nodes:
            raise ValueError('索引包含無法辨識的項目')
    if not nodes or continued:raise ValueError('索引不完整')
    return nodes


def save_index_skeleton(db,site,board,content):
    nodes=parse_index(content)
    return save_index_nodes(db,site,board,nodes)


def save_index_nodes(db,site,board,nodes):
    # Existing verified metadata and bodies remain authoritative until rechecked.
    with db:
        schema(db)
        for n in nodes:
            db.execute('INSERT OR IGNORE INTO digest_entries VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (site,board,n['path'],n['parent'],n['ordinal'],n['kind'],n['title'],'','','',fingerprint(n),'discovered','索引建立，尚未核對實際目錄',time.time()))
    return len(nodes)


def offline_items(db,site,board,*,nodes=None):
    return sum(n['kind']=='directory' or n['status']=='empty' or bool(offline_body(db,site,board,n)) or bool(n.get('offline_versions')) for n in (entries(db,site,board) if nodes is None else nodes))


def read_started(db,site,board,node):
    table=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='digest_read_evidence'").fetchone()
    return bool(body(db,site,board,node)) or bool(table and db.execute('SELECT 1 FROM digest_read_evidence WHERE site=? AND board=? AND path=? AND fingerprint=?',(site,board,node['path'],node['fingerprint'])).fetchone())


def record_read_started(db,site,board,node):
    with db:
        db.execute('INSERT OR IGNORE INTO digest_read_evidence VALUES(?,?,?,?,?)',(site,board,node['path'],node['fingerprint'],time.time()))


def reconcile_read_evidence(db,site,board):
    """Conservatively protect legacy body reads; called only by managed jobs/rebuilds."""
    from local_state import LOG_DIRECTORY
    pending={n['path']:n for n in entries(db,site,board) if n['kind']=='article' and n['status']=='failed' and not n['read_started'] and '開啟' not in n['reason']}
    for file in sorted(Path(LOG_DIRECTORY).glob('*.log'),reverse=True):
        if not pending:break
        bound=False
        try:
            with file.open(encoding='utf-8-sig') as stream:
                for raw in stream:
                    try:event=json.loads(raw)
                    except ValueError:continue
                    if event.get('event')=='start':bound=event.get('site')==site and event.get('board')==board and event.get('operation')=='digest'
                    if not bound or event.get('event')!='digest_read':continue
                    n=pending.get(event.get('path'))
                    if n and event.get('title')==n['title']:
                        record_read_started(db,site,board,n);pending.pop(n['path'])
        except (OSError,UnicodeError):continue


def schema(db):
    db.execute('CREATE TABLE IF NOT EXISTS digest_list_titles(site TEXT,board TEXT,path TEXT,fingerprint TEXT,data TEXT,PRIMARY KEY(site,board,path,fingerprint))')
    db.execute('CREATE TABLE IF NOT EXISTS digest_offline_links(site TEXT,board TEXT,path TEXT,fingerprint TEXT,body_fingerprint TEXT,PRIMARY KEY(site,board,path,fingerprint,body_fingerprint))')
    db.execute('CREATE TABLE IF NOT EXISTS digest_recovered_entries(site TEXT,board TEXT,path TEXT,fingerprint TEXT,PRIMARY KEY(site,board,path,fingerprint))')
    db.execute('CREATE TABLE IF NOT EXISTS digest_title_clips(site TEXT,board TEXT,path TEXT,fingerprint TEXT,PRIMARY KEY(site,board,path,fingerprint))')
    db.execute('CREATE TABLE IF NOT EXISTS digest_title_hints(site TEXT,board TEXT,path TEXT,fingerprint TEXT,title TEXT,index_fingerprint TEXT,PRIMARY KEY(site,board,path))')
    db.execute('CREATE TABLE IF NOT EXISTS digest_read_evidence(site TEXT,board TEXT,path TEXT,fingerprint TEXT,seen REAL,PRIMARY KEY(site,board,path,fingerprint))')
    db.execute('CREATE TABLE IF NOT EXISTS digest_annotations(site TEXT,board TEXT,path TEXT,fingerprint TEXT,reason TEXT,PRIMARY KEY(site,board,path))')
    db.execute('''CREATE TABLE IF NOT EXISTS digest_entries(
        site TEXT,board TEXT,path TEXT,parent TEXT,ordinal INTEGER,kind TEXT,title TEXT,
        marker TEXT,editor TEXT,source_date TEXT,fingerprint TEXT,status TEXT,reason TEXT,
        seen REAL,PRIMARY KEY(site,board,path))''')
    db.execute('''CREATE TABLE IF NOT EXISTS digest_directories(
        site TEXT,board TEXT,path TEXT,complete INTEGER,captured REAL,
        PRIMARY KEY(site,board,path))''')
    db.execute('''CREATE TABLE IF NOT EXISTS digest_bodies(
        site TEXT,board TEXT,path TEXT,fingerprint TEXT,data TEXT,
        PRIMARY KEY(site,board,path,fingerprint))''')
    db.execute('''CREATE TABLE IF NOT EXISTS digest_body_revisions(
        site TEXT,board TEXT,path TEXT,fingerprint TEXT,content_hash TEXT,data TEXT,captured REAL,
        PRIMARY KEY(site,board,path,fingerprint,content_hash))''')
    db.execute('''CREATE TABLE IF NOT EXISTS digest_manual_imports(
        site TEXT,board TEXT,path TEXT,fingerprint TEXT,original TEXT,
        PRIMARY KEY(site,board,path,fingerprint))''')


def fingerprint(node):
    return sha256(json.dumps([node[k] for k in ('path','kind','title','editor','source_date')],ensure_ascii=False).encode()).hexdigest()


def save_directory(db,site,board,parent,nodes):
    expected=1;paths=set()
    for node in nodes:
        if node['ordinal']!=expected or node['path']!=(parent+'-' if parent else '')+str(expected):
            raise ValueError('精華區目錄缺號或順序不連續')
        if node['kind'] not in ('directory','article','index') or node['path'] in paths:raise ValueError('未知目錄項目')
        expected+=1;paths.add(node['path'])
    with db:
        schema(db)
        # Remove only entries proved absent by a complete listing; bodies remain
        # in their versioned table, so a directory change cannot destroy text.
        old=db.execute('SELECT path FROM digest_entries WHERE site=? AND board=? AND parent=?',(site,board,parent)).fetchall()
        for (path,) in old:
            if path not in paths:
                db.execute("DELETE FROM digest_entries WHERE site=? AND board=? AND (path=? OR path LIKE ?)",(site,board,path,path+'-%'))
                db.execute("DELETE FROM digest_directories WHERE site=? AND board=? AND (path=? OR path LIKE ?)",(site,board,path,path+'-%'))
        for n in nodes:
            fp=fingerprint(n)
            previous=db.execute('SELECT fingerprint,status,reason,kind,title,editor,source_date FROM digest_entries WHERE site=? AND board=? AND path=?',(site,board,n['path'])).fetchone()
            corrected=bool(previous and previous[3]==n['kind']=='article' and previous[6]==n['source_date']
                and display_fields(previous[4],previous[5])==(n['title'],n['editor'])
                and (previous[4],previous[5])!=(n['title'],n['editor']))
            if corrected:
                # This parser-only correction is proved by exact separator/ID
                # equivalence. Preserve the body version, never fetch it again.
                db.execute('INSERT OR IGNORE INTO digest_bodies SELECT site,board,path,?,data FROM digest_bodies WHERE site=? AND board=? AND path=? AND fingerprint=?',(fp,site,board,n['path'],previous[0]))
                db.execute('INSERT OR IGNORE INTO digest_read_evidence SELECT site,board,path,?,seen FROM digest_read_evidence WHERE site=? AND board=? AND path=? AND fingerprint=?',(fp,site,board,n['path'],previous[0]))
                db.execute('INSERT OR IGNORE INTO digest_annotations SELECT site,board,path,?,reason FROM digest_annotations WHERE site=? AND board=? AND path=? AND fingerprint=?',(fp,site,board,n['path'],previous[0]))
            status,reason=(previous[1],previous[2]) if previous and (previous[0]==fp or corrected) else ('discovered','')
            if previous and (previous[0]!=fp or previous[3]!=n['kind']) and not (previous[2]=='索引建立，尚未核對實際目錄' and previous[3]==n['kind'] and previous[4]==n['title']):
                # A renamed/shortened parent does not prove any child absent.
                # Preserve inventory and body links until that folder is scanned.
                db.execute('UPDATE digest_directories SET complete=0 WHERE site=? AND board=? AND (path=? OR path LIKE ?)',(site,board,n['path'],n['path']+'-%'))
            date_only_index=bool(previous and parent=='' and previous[3]==n['kind']=='index' and previous[4]==n['title'] and previous[5]==n['editor'] and previous[6]!=n['source_date'])
            if date_only_index:
                snapshot=db.execute('SELECT data FROM digest_bodies WHERE site=? AND board=? AND path=? AND fingerprint=?',(site,board,n['path'],previous[0])).fetchone()
                if snapshot:
                    post=json.loads(snapshot[0])
                    if post.get('index_source')=='root_i' and verified_body(post):
                        # Preserve the existing i snapshot, not a claim of fresh text.
                        # Explicit directory update still reads i again unconditionally.
                        db.execute('INSERT OR IGNORE INTO digest_bodies VALUES(?,?,?,?,?)',(site,board,n['path'],fp,snapshot[0]))
                        status,reason='saved','已保存按 i 取得的索引快照；目錄更新會重新核對'
            if n['kind']!='directory' and db.execute('SELECT 1 FROM digest_bodies WHERE site=? AND board=? AND path=? AND fingerprint=?',(site,board,n['path'],fp)).fetchone():
                status='saved'
                if not date_only_index:reason=''
            db.execute('INSERT OR REPLACE INTO digest_entries VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (site,board,n['path'],parent,n['ordinal'],n['kind'],n['title'],n['marker'],n['editor'],n['source_date'],fp,status,reason,time.time()))
        for n in nodes:
            db.execute('DELETE FROM digest_recovered_entries WHERE site=? AND board=? AND path=?',(site,board,n['path']))
        db.execute('INSERT OR REPLACE INTO digest_directories VALUES(?,?,?,?,?)',(site,board,parent,1,time.time()))


def confirm_title_clip(db,site,board,node,source_title):
    """Hide a station clipping marker only when the original proves truncation."""
    compact=lambda value:re.sub(r'\s+','',value)
    title=node['title']
    if not title.endswith('…') or len(compact(title[:-1]))<3:return False
    prefix=compact(title[:-1]);full=compact(source_title)
    if not full.startswith(prefix) or len(full)<=len(prefix) or full==compact(title):return False
    with db:db.execute('INSERT OR IGNORE INTO digest_title_clips VALUES(?,?,?,?)',(site,board,node['path'],node['fingerprint']))
    return True


def display_fields(title,editor):
    """Recover only an unambiguous separator joined to an ASCII editor ID.

    This is a display alias, never a change to raw identity or saved bodies.
    """
    match=re.fullmatch(r'([-─━═_＝—]{3,}(?:…)?)([A-Za-z][A-Za-z0-9_]{1,11})',editor)
    if not title.strip() and match:return match[1],match[2]
    return title,editor


def entries(db,site,board):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='digest_entries'").fetchone():return []
    names='path parent ordinal kind title marker editor source_date fingerprint status reason'.split()
    rows=[dict(zip(names,row)) for row in db.execute('SELECT '+','.join(names)+' FROM digest_entries WHERE site=? AND board=?',(site,board))]
    rows=sorted(rows,key=lambda n:tuple(map(int,n['path'].split('-'))))
    verified=set(db.execute('SELECT path FROM digest_directories WHERE site=? AND board=? AND complete=1',(site,board)))
    saved=set(db.execute('SELECT path,fingerprint FROM digest_bodies WHERE site=? AND board=?',(site,board)))
    manual=set(db.execute('SELECT path,fingerprint FROM digest_manual_imports WHERE site=? AND board=?',(site,board))) if db.execute("SELECT 1 FROM sqlite_master WHERE name='digest_manual_imports'").fetchone() else set()
    children={}
    for n in rows:children.setdefault(n['parent'],[]).append(n)
    for n in reversed(rows):
        n['complete']=((n['status']=='empty' or n['status']=='saved' and (n['path'],n['fingerprint']) in saved)) if n['kind']!='directory' else (n['status']=='listed' and (n['path'],) in verified and all(c['complete'] for c in children.get(n['path'],[])))
    evidence=set(db.execute("SELECT path,fingerprint FROM digest_read_evidence WHERE site=? AND board=?",(site,board))) if db.execute("SELECT 1 FROM sqlite_master WHERE name='digest_read_evidence'").fetchone() else set()
    recovered=set(db.execute('SELECT path,fingerprint FROM digest_recovered_entries WHERE site=? AND board=?',(site,board))) if db.execute("SELECT 1 FROM sqlite_master WHERE name='digest_recovered_entries'").fetchone() else set()
    links={}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='digest_offline_links'").fetchone():
        for path,fp,bfp in db.execute('SELECT path,fingerprint,body_fingerprint FROM digest_offline_links WHERE site=? AND board=?',(site,board)):links.setdefault((path,fp),[]).append(bfp)
    clips=set(db.execute('SELECT path,fingerprint FROM digest_title_clips WHERE site=? AND board=?',(site,board))) if db.execute("SELECT 1 FROM sqlite_master WHERE name='digest_title_clips'").fetchone() else set()
    hints={}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='digest_title_hints'").fetchone():
        hints={(path,fp):title for path,fp,title in db.execute('SELECT path,fingerprint,title FROM digest_title_hints WHERE site=? AND board=?',(site,board))}
    for n in rows:
        n['manual_ansi']=(n['path'],n['fingerprint']) in manual
        n['recovered_locally']=(n['path'],n['fingerprint']) in recovered
        n['offline_versions']=links.get((n['path'],n['fingerprint']),[])
        n['display_reason']='已連結保留的離線版本；目錄待核對' if n['offline_versions'] else n['reason'] if n['recovered_locally'] else ''
        title,editor=display_fields(n['title'],n['editor'])
        n['display_title']=title if title.strip() else (hints.get((n['path'],n['fingerprint']),'') if n['status']=='empty' and n['kind']=='article' else '')
        n['display_editor']=editor
        n['display_title_source']='separator_columns' if title!=n['title'] else 'root_i' if not n['title'].strip() and n['display_title'] else 'directory'
        label=n['display_title']
        n['display_title_truncated']=bool(label.endswith('…') and ((n['path'],n['fingerprint']) in clips or re.fullmatch(r'[-─━═_＝—]{3,}…',label)))
        if n['display_title_truncated']:n['display_title']=label[:-1]
        n['read_started']=(n['path'],n['fingerprint']) in evidence or (n['path'],n['fingerprint']) in saved
        if review_pending(n):
            n['review_pending']=True
            n['can_confirm_title_only']=can_confirm_title_only(site,n)
    for n in reversed(rows):
        if n['kind']=='directory' and any(not child['complete'] or child.get('recovered_locally') or child.get('offline_versions') for child in children.get(n['path'],[])):n['complete']=False
    return rows


def status(db,site,board,path,value,reason=''):
    with db:db.execute('UPDATE digest_entries SET status=?,reason=? WHERE site=? AND board=? AND path=?',(value,reason,site,board,path))


def body(db,site,board,node):
    row=db.execute('SELECT data FROM digest_bodies WHERE site=? AND board=? AND path=? AND fingerprint=?',(site,board,node['path'],node['fingerprint'])).fetchone()
    return json.loads(row[0]) if row else None


def save_body(db,site,board,node,post):
    coverage=post.get('ansi_coverage') or {}
    if (not post.get('full_content') or not post.get('ansi_diagnostics',{}).get('reached_end') or
        not coverage.get('total') or coverage.get('matched')!=coverage['total']):raise ValueError('正文與顏色未通過完整核對')
    with db:
        previous=body(db,site,board,node)
        if previous and previous.get('manual_ansi'):
            from app import manual_capture_issues
            if manual_capture_issues(post):raise ValueError('自動全文核對未通過，保留人工 ANSI 正文')
        preserve_body(db,site,board,node)
        db.execute('INSERT OR REPLACE INTO digest_bodies VALUES(?,?,?,?,?)',(site,board,node['path'],node['fingerprint'],json.dumps(post,ensure_ascii=False)))
        db.execute('DELETE FROM digest_manual_imports WHERE site=? AND board=? AND path=? AND fingerprint=?',(site,board,node['path'],node['fingerprint']))
        db.execute("UPDATE digest_entries SET status='saved',reason='' WHERE site=? AND board=? AND path=?",(site,board,node['path']))


def preserve_body(db,site,board,node):
    """Keep every replaced body, including manually imported originals."""
    old=db.execute('SELECT data FROM digest_bodies WHERE site=? AND board=? AND path=? AND fingerprint=?',(site,board,node['path'],node['fingerprint'])).fetchone()
    if old:db.execute('INSERT OR IGNORE INTO digest_body_revisions VALUES(?,?,?,?,?,?,?)',(site,board,node['path'],node['fingerprint'],sha256(old[0].encode()).hexdigest(),old[0],time.time()))


def reconcile_index_titles(db,site,board):
    """Cache display-only hints from a verified i index; never change raw identity."""
    schema(db)
    sources=db.execute("SELECT e.fingerprint,b.data FROM digest_entries e JOIN digest_bodies b USING(site,board,path,fingerprint) WHERE e.site=? AND e.board=? AND e.parent='' AND e.kind='index' AND e.status='saved'",(site,board)).fetchall()
    hints=[]
    if len(sources)==1:
        index_fp,raw=sources[0];post=json.loads(raw);coverage=post.get('ansi_coverage') or {}
        if post.get('index_source')=='root_i' and post.get('ansi_diagnostics',{}).get('reached_end') and coverage.get('total') and coverage.get('matched')==coverage['total']:
            try:index={n['path']:n for n in parse_index(post['full_content'])}
            except (ValueError,KeyError):index={}
            for path,fp in db.execute("SELECT path,fingerprint FROM digest_entries WHERE site=? AND board=? AND kind='article' AND status='empty' AND trim(title)=''",(site,board)):
                candidate=index.get(path)
                if candidate and candidate['kind']=='article' and candidate['title'].strip():hints.append((site,board,path,fp,candidate['title'],index_fp))
    with db:
        db.execute('DELETE FROM digest_title_hints WHERE site=? AND board=?',(site,board))
        db.executemany('INSERT INTO digest_title_hints VALUES(?,?,?,?,?,?)',hints)
    return len(hints)



def verified_body(post):
    if not isinstance(post,dict):return False
    coverage=post.get('ansi_coverage') or {};diagnostics=post.get('ansi_diagnostics') or {}
    if not isinstance(coverage,dict) or not isinstance(diagnostics,dict):return False
    total=coverage.get('total');matched=coverage.get('matched')
    return bool(isinstance(post.get('full_content'),str) and post['full_content'] and diagnostics.get('reached_end') and type(total) is int and type(matched) is int and total>0 and matched==total)


def retained_body(post):
    if verified_body(post):return True
    if not isinstance(post,dict):return False
    manual=post.get('manual_ansi');text=post.get('full_content')
    return bool(isinstance(manual,dict) and manual.get('kind')=='digest' and isinstance(text,str) and text
        and manual.get('path')==post.get('digest_path') and isinstance(manual.get('fingerprint'),str)
        and re.fullmatch(r'[0-9a-f]{64}',manual['fingerprint'])
        and re.fullmatch(r'manual-ansi/[0-9a-f]{64}\.ans',manual.get('original',''))
        and manual.get('content_sha256')==sha256(text.encode()).hexdigest())


def restore_retained(db,site,board):
    """Managed offline maintenance. Keep raw body bytes and version identities.

    Recovered names are explicit placeholders where original metadata is gone.
    An old version never becomes an online download checkpoint by association.
    """
    schema(db);names='path parent ordinal kind title marker editor source_date fingerprint status reason'.split()
    current={r[0]:dict(zip(names,r)) for r in db.execute('SELECT '+','.join(names)+' FROM digest_entries WHERE site=? AND board=?',(site,board))}
    versions={};invalid=0
    for path,fp,raw in db.execute('SELECT path,fingerprint,data FROM digest_bodies WHERE site=? AND board=?',(site,board)):
        try:
            post=json.loads(raw)
            if not isinstance(post,dict) or not isinstance(post.get('full_content'),str) or not isinstance(fp,str) or not re.fullmatch(r'[0-9a-f]{64}',fp) or parse_paths(path)!=[path] or not retained_body(post) or post.get('digest_path',path)!=path:raise ValueError()
            manual=post.get('manual_ansi')
            if manual and (manual.get('site'),manual.get('target_board'),manual.get('path'),manual.get('fingerprint'))!=(site,board,path,fp):raise ValueError()
        except (ValueError,TypeError,KeyError):invalid+=1;continue
        versions.setdefault(path,[]).append((fp,post))
    result=dict(restored_articles=0,restored_directories=0,restored_title_only=0,linked_versions=0,version_conflicts=0,invalid_versions=invalid,confirmation_conflicts=0,blocked_paths=[])
    def insert(path,kind,title,fp,status,reason):
        parent=path.rpartition('-')[0];ordinal=int(path.split('-')[-1])
        db.execute('INSERT INTO digest_entries VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',(site,board,path,parent,ordinal,kind,title,'','','',fp,status,reason,time.time()))
        db.execute('INSERT OR IGNORE INTO digest_recovered_entries VALUES(?,?,?,?)',(site,board,path,fp))
        current[path]=dict(path=path,parent=parent,ordinal=ordinal,kind=kind,title=title,marker='',editor='',source_date='',fingerprint=fp,status=status,reason=reason)
    def parents(path):
        bits=path.split('-')
        for i in range(1,len(bits)):
            parent='-'.join(bits[:i])
            if parent in current:
                if current[parent]['kind']!='directory':return False
            else:
                title='〔目錄名稱待核對〕';n=dict(path=parent,kind='directory',title=title,editor='',source_date='')
                insert(parent,'directory',title,fingerprint(n),'discovered','離線重建階層；原目錄名稱與站上狀態待核對')
                result['restored_directories']+=1
        return True
    with db:
        db.execute('DELETE FROM digest_offline_links WHERE site=? AND board=?',(site,board))
        for path,choices in sorted(versions.items(),key=lambda pair:tuple(map(int,pair[0].split('-')))):
            n=current.get(path)
            if n and any(fp==n['fingerprint'] for fp,post in choices):continue
            if not parents(path) or n and n['kind']=='directory':
                result['blocked_paths'].append(path);continue
            choices=sorted(choices,key=lambda pair:pair[0])
            if n is None:
                # A single version can retain its original identity directly.
                # Multiple versions get a separate selection page, not a guessed latest.
                title=choices[0][1].get('title','') if len(choices)==1 else '〔保留多個版本，請選擇閱讀〕'
                fp=choices[0][0] if len(choices)==1 else sha256(('offline-versions:'+site+':'+board+':'+path).encode()).hexdigest()
                insert(path,'article',title,fp,'saved' if len(choices)==1 else 'discovered','離線恢復；原目錄資料待核對')
                result['restored_articles']+=1;n=current[path]
            if any(fp==n['fingerprint'] for fp,post in choices):continue
            for fp,post in choices:
                db.execute('INSERT OR IGNORE INTO digest_offline_links VALUES(?,?,?,?,?)',(site,board,path,n['fingerprint'],fp))
                result['linked_versions']+=1
            if len(choices)>1:result['version_conflicts']+=1
        annotations=db.execute('SELECT path,fingerprint,reason FROM digest_annotations WHERE site=? AND board=?',(site,board)).fetchall()
        for path,fp,reason in annotations:
            if path in current or path in versions:continue
            try:
                if parse_paths(path)!=[path] or not parents(path):continue
            except (ValueError,TypeError):continue
            conflict=db.execute('SELECT 1 FROM digest_read_evidence WHERE site=? AND board=? AND path=? AND fingerprint=?',(site,board,path,fp)).fetchone() or db.execute('SELECT 1 FROM digest_bodies WHERE site=? AND board=? AND path=? AND fingerprint=?',(site,board,path,fp)).fetchone()
            insert(path,'article','〔原標題待核對〕' if conflict else '〔僅標題項目：原標題待核對〕',fp,'failed' if conflict else 'empty','正文讀取證據與僅標題確認衝突；待核對' if conflict else reason+'；離線恢復，原標題待核對')
            result['confirmation_conflicts' if conflict else 'restored_title_only']+=1
        # A marker and a silent open did not prove access denial.
        db.execute("UPDATE digest_entries SET status='discovered',reason='權限設定項目待核對；先前未取得站方明確拒絕' WHERE site=? AND board=? AND status='restricted' AND reason='目前帳號無法進入受限項目；已確認仍停在原目錄'",(site,board))
    return result


def offline_versions(db,site,board,node):
    if 'offline_versions' in node and not node['offline_versions']:return []
    return [(fp,json.loads(raw)) for fp,raw in db.execute('SELECT b.fingerprint,b.data FROM digest_offline_links l JOIN digest_bodies b ON b.site=l.site AND b.board=l.board AND b.path=l.path AND b.fingerprint=l.body_fingerprint WHERE l.site=? AND l.board=? AND l.path=? AND l.fingerprint=? ORDER BY b.fingerprint',(site,board,node['path'],node['fingerprint']))] if db.execute("SELECT 1 FROM sqlite_master WHERE name='digest_offline_links'").fetchone() else []


def offline_body(db,site,board,node):
    exact=body(db,site,board,node)
    if exact:return exact
    choices=offline_versions(db,site,board,node)
    return choices[0][1] if len(choices)==1 else None


def offline_name(site,board,node):
    return ('versions-'+sha256((site+':'+board+':'+node['path']+':'+node['fingerprint']).encode()).hexdigest()+'.html') if len(node.get('offline_versions',[]))>1 else article_name(site,board,node)


def reconcile_directory_completion(db,site,board):
    """Finish interrupted status writes using retained, still-valid scan evidence.

    A changed folder invalidates its scan in save_directory. A failed/restricted
    folder or an offline reconstruction cannot be promoted by this reconciliation.
    """
    nodes=entries(db,site,board);children={};fixed=[]
    scans={path for path, in db.execute('SELECT path FROM digest_directories WHERE site=? AND board=? AND complete=1',(site,board))}
    for n in nodes:children.setdefault(n['parent'],[]).append(n)
    for n in reversed(nodes):
        if n['kind']!='directory':continue
        verified=(n['path'] in scans and not n['recovered_locally']
                  and all(c['complete'] and not c['recovered_locally'] and not c['offline_versions'] for c in children.get(n['path'],[])))
        if n['status']=='discovered' and not n['reason'] and verified:
            fixed.append(n['path']);n['status']='listed';n['complete']=True
        elif n['status']=='listed':n['complete']=verified
    if fixed:
        with db:db.executemany("UPDATE digest_entries SET status='listed',reason='' WHERE site=? AND board=? AND path=?",[(site,board,path) for path in fixed])
    return fixed


def refresh_offline(db,folder,site,board,*,force=False,confirmations=(),progress=None):
    """Apply confirmed metadata and render through the same offline pipeline."""
    import archive
    schema(db)
    repaired_system=repair_ccns_system_empty(db,site,board)
    restoration=restore_retained(db,site,board)
    restoration['repaired_system_empty']=repaired_system
    restoration['confirmed_restrictions']=apply_confirmed_restrictions(db,site,board,folder)
    reconcile_read_evidence(db,site,board)
    pending=pending_confirmations(db,site,board,folder)
    if confirmations:
        title_confirmation_targets(db,site,board,confirmations)
        reason='使用者確認：僅標題，無正文'
        with db:
            db.executemany('INSERT OR REPLACE INTO digest_annotations VALUES(?,?,?,?,?)',
                           [(site,board,path,fp,reason) for path,fp in confirmations])
            db.executemany("UPDATE digest_entries SET status='empty',reason=? WHERE site=? AND board=? AND path=? AND fingerprint=?",
                           [(reason,site,board,path,fp) for path,fp in confirmations])
    current={n['path']:n for n in entries(db,site,board)}
    for path,fp in pending.items():
        n=current.get(path)
        if n and n['fingerprint']==fp and n['kind']=='article' and not read_started(db,site,board,n):mark_empty(db,site,board,path,fp)
    with db:
        db.execute("""UPDATE digest_entries SET status='empty',reason=(SELECT a.reason FROM digest_annotations a
            WHERE a.site=digest_entries.site AND a.board=digest_entries.board AND a.path=digest_entries.path AND a.fingerprint=digest_entries.fingerprint)
            WHERE site=? AND board=? AND kind='article' AND EXISTS(SELECT 1 FROM digest_annotations a
            WHERE a.site=digest_entries.site AND a.board=digest_entries.board AND a.path=digest_entries.path AND a.fingerprint=digest_entries.fingerprint)
            AND NOT EXISTS(SELECT 1 FROM digest_read_evidence e WHERE e.site=digest_entries.site AND e.board=digest_entries.board AND e.path=digest_entries.path AND e.fingerprint=digest_entries.fingerprint)
            AND NOT EXISTS(SELECT 1 FROM digest_bodies b WHERE b.site=digest_entries.site AND b.board=digest_entries.board AND b.path=digest_entries.path AND b.fingerprint=digest_entries.fingerprint)""",(site,board))
    reconcile_index_titles(db,site,board)
    restoration['finalized_directories']=reconcile_directory_completion(db,site,board)
    stats={};count=archive.export_html(db,folder,index_only=True,force=force,stats=stats,digest_progress=progress)
    nodes=entries(db,site,board)
    restoration['catalog_pending']=sum(bool(n.get('recovered_locally') or n.get('offline_versions')) for n in nodes)
    return dict(offline_restoration=restoration,exported=count,html_written=stats.get('written',0),local_count=len(nodes),digest_offline_items=offline_items(db,site,board),
        digest_progress=dict(current='',discovered=len(nodes),directories=sum(n['kind']=='directory' for n in nodes),saved=sum(n['status']=='saved' for n in nodes),restricted=sum(n['status']=='restricted' for n in nodes),failed=sum(n['status']=='failed' for n in nodes)))


def anchor(site,board):return 'digest-'+sha256(json.dumps([site,board]).encode()).hexdigest()[:16]
def article_name(site,board,node):return sha256(json.dumps([site,board,node['path'],node['fingerprint']]).encode()).hexdigest()+'.html'


def completion_state(node,nodes):
    failed=node['status']=='failed' or node['kind']=='directory' and any(n['status']=='failed' and n['path'].startswith(node['path']+'-') for n in nodes)
    return ('failed','！') if failed else ('done','✓') if node['complete'] else ('pending','？')


def render_digest(db,site,board):
    nodes=entries(db,site,board)
    if not nodes:return '<h2>精華區</h2><p>尚未取得精華區目錄。</p>'
    children={}
    for n in nodes:children.setdefault(n['parent'],[]).append(n)
    if '' in children:children[''].sort(key=lambda n:(n['kind']!='index',n['ordinal']))
    def branch(parent):
        parts=[]
        for n in children.get(parent,[]):
            marker='◆' if n['kind']=='directory' else '◎' if n['kind']=='index' else '◇'
            state,symbol=completion_state(n,nodes)
            label=('<span class="digest-completion '+state+'" title="'+('已完成' if n['complete'] else '尚未完成')+'">'+symbol+'</span> ')+'<span class="digest-path">'+escape(n['path'])+'</span> <span class="digest-mark">'+marker+'</span> '+escape(n.get('display_title') or n['title'])
            tip=escape(n.get('display_reason') or n['reason'] or {'saved':'已保存正文','listed':'目錄已核對','discovered':'尚未下載','restricted':'目前帳號無權限','failed':'下載待查','empty':'僅標題，無正文'}.get(n['status'],n['status']))
            if n['marker']:tip+=' · '+escape(n['marker'])+'：'+('僅版主' if n['marker']=='X' else '版主／看板成員')
            if n['kind']=='directory':content='<details><summary class="digest-tree-row"><span>'+label+' <small>'+tip+'</small></span></summary>'+branch(n['path'])+'</details>'
            elif offline_body(db,site,board,n) or n.get('offline_versions'):content='<div class="digest-tree-row"><span><a href="digest/'+offline_name(site,board,n)+'">'+label+'</a> <small>'+tip+'</small></span></div>'
            else:content='<div class="digest-tree-row"><span>'+label+' <small>'+tip+'</small></span></div>'
            parts.append('<li>'+content+'</li>')
        return '<ul>'+''.join(parts)+'</ul>'
    return '<h2>精華區</h2><p>數字路徑對應備份時位置；資料夾預設收合。未下載與無權限項目會保留標示。</p>'+branch('')


def render_digest_browser(db,site,board):
    nodes=entries(db,site,board)
    if not nodes:return '<p>尚未取得目錄。</p>'
    children={}
    for n in nodes:children.setdefault(n['parent'],[]).append(n)
    if '' in children:children[''].sort(key=lambda n:(n['kind']!='index',n['ordinal']))
    for n in nodes:
        if n['kind']=='directory':children.setdefault(n['path'],[])
    titles={n['path']:n['title'] for n in nodes if n['kind']=='directory'}
    paints={}
    if site=='CCNS' and db.execute("SELECT 1 FROM sqlite_master WHERE name='digest_list_titles'").fetchone():
        from ansi_style import render_run
        for path,fp,data in db.execute('SELECT path,fingerprint,data FROM digest_list_titles WHERE site=? AND board=?',(site,board)):
            try:
                data=json.loads(data);runs=data['runs']
                if data.get('unselected_verified') and ''.join(value for value,style in runs)==data['title']:
                    paints[(path,fp,data['title'])]=''.join(render_run(value,style) for value,style in runs)
            except (ValueError,KeyError,TypeError):continue
    pages=[]
    for parent,items in children.items():
        path_width=max(9,max((len(n['path']+n['marker']) for n in items),default=1)+3)
        rows=[]
        for n in items:
            marker='◆' if n['kind']=='directory' else '◎' if n['kind']=='index' else '◇'
            available=n['kind']=='directory' or bool(offline_body(db,site,board,n)) or bool(n.get('offline_versions'))
            state,symbol=completion_state(n,nodes)
            title=n.get('display_title') or n['title']
            title_html=paints.get((n['path'],n['fingerprint'],title),escape(title))
            note='〔離線版本，目錄待核對〕' if n.get('offline_versions') else '〔離線恢復，目錄待核對〕' if n.get('recovered_locally') else '〔僅標題，無正文〕' if n['status']=='empty' else '〔未備份〕' if not available else ''
            label='<span class="digest-number"><span class="digest-completion '+state+'" title="'+('已完成' if n['complete'] else '尚未完成')+'">'+symbol+'</span><span class="digest-path">'+escape(n['path']+n['marker'])+'</span></span><span class="digest-mark">'+marker+'</span><span class="digest-title-cell">'+title_html+(' <small class="digest-status-note">'+note+'</small>' if note else '')+'</span><span class="digest-editor">'+escape(n.get('display_editor',n['editor']))+'</span><span class="digest-date">'+escape(n['source_date'])+'</span>'
            attrs=' data-digest-path="'+escape(n['path'],quote=True)+'" title="'+escape(n['path']+' '+(n.get('display_title') or n['title']),quote=True)+'"'
            if n['kind']=='directory':item='<button class="digest-entry" type="button"'+attrs+' data-digest-folder="'+escape(n['path'],quote=True)+'">'+label+'</button>'
            elif available:item='<a class="digest-entry"'+attrs+' href="digest/'+offline_name(site,board,n)+'">'+label+'</a>'
            else:item='<span class="digest-entry unavailable" tabindex="0"'+attrs+'>'+label+'</span>'
            rows.append('<li>'+item+'</li>')
        toolbar='<div class="digest-columns"><span>編號</span><span></span><div class="digest-column-title"><span>標題</span>'+('<button type="button" data-digest-fields-toggle aria-pressed="false">編選／日期（f）</button>' if site=='CCNS' else '')+'<nav class="digest-pagination"><button type="button" data-digest-turn="-1">‹ 上頁</button><span class="digest-page-label" hidden></span><button type="button" data-digest-turn="1">下頁 ›</button></nav></div><span class="digest-editor">編選</span><span class="digest-date">日期</span></div>'
        pages.append('<div class="digest-folder-page" style="--digest-path-width:'+str(path_width)+'ch" data-digest-parent="'+escape(parent,quote=True)+'" data-digest-heading="'+escape(short_heading(parent,titles.get(parent,'')),quote=True)+'" data-digest-title="'+escape(parent+' '+titles.get(parent,''),quote=True)+'"'+(' hidden' if parent else '')+'>'+toolbar+('<p>尚未備份此目錄下的內容，或此目錄沒有項目。</p>' if not items else '')+'<ul>'+''.join(rows)+'</ul></div>')
    if site=='CCNS':
        from ansi_style import ANSI_STYLE
        return '<style>'+ANSI_STYLE+CCNS_LIST_STYLE+'</style>'+''.join(pages)
    return ''.join(pages)


def short_heading(path,title):
    text=re.sub(r'\s+',' ',title).strip()
    text=re.sub(r'^[^A-Za-z0-9\u3400-\u9fff]+','',text).rstrip(' =／/.')
    text=text or '資料夾'
    return (path+' ' if path else '')+text[:16]+('…' if len(text)>16 else '')


CCNS_LIST_STYLE='''
.digest-ccns { font:20px/22px "MingLiU","細明體",monospace; }
.digest-ccns .digest-folder-page { overflow:visible; }
.digest-ccns .digest-entry,.digest-ccns .digest-columns { grid-template-columns:var(--digest-path-width,11ch) 2.3ch 46ch 13ch 8ch; min-width:max-content; }
.digest-ccns .digest-entry { height:22px; min-height:22px; grid-auto-rows:22px; font:20px/22px "MingLiU","細明體",monospace; font-variant-ligatures:none; letter-spacing:0; }
.digest-ccns .digest-entry .digest-mark { font:inherit; line-height:22px; }
.digest-ccns .digest-title-cell { white-space:pre; text-overflow:clip; color:#999; }
.digest-ccns .digest-title-cell .ansi-run,.digest-ccns .digest-title-cell .block-cell { height:22px; line-height:22px; }
.digest-ccns .digest-entry>.digest-editor,.digest-ccns .digest-entry>.digest-date { display:block; }
.digest-ccns[data-digest-fields="0"] .digest-entry,.digest-ccns[data-digest-fields="0"] .digest-columns { grid-template-columns:var(--digest-path-width,11ch) 2.3ch 69ch; }
.digest-ccns[data-digest-fields="0"] .digest-editor,.digest-ccns[data-digest-fields="0"] .digest-date,.digest-ccns[data-digest-fields="0"] .digest-status-note { display:none; }
'''


DIGEST_FIELDS_KEYS=r'''
function installDigestFields(browser,key,changed=()=>{}){
 if(!browser?.classList.contains('digest-ccns'))return null;
 const pages=Array.from(browser.querySelectorAll('[data-digest-parent]'));
 for(const page of pages){let full=page.dataset.digestParent!=='';try{const saved=sessionStorage.getItem(key+':fields:'+page.dataset.digestParent);if(saved!==null)full=saved==='1';}catch{}page.dataset.digestFields=full?'1':'0';}
 function paint(){const page=pages.find(p=>!p.hidden);if(!page)return;browser.dataset.digestFields=page.dataset.digestFields;for(const b of browser.querySelectorAll('[data-digest-fields-toggle]'))b.setAttribute('aria-pressed',String(browser.dataset.digestFields==='1'));}
 function toggle(){const page=pages.find(p=>!p.hidden);if(!page)return;page.dataset.digestFields=page.dataset.digestFields==='1'?'0':'1';paint();try{sessionStorage.setItem(key+':fields:'+page.dataset.digestParent,page.dataset.digestFields);}catch{}changed();}
 for(const b of browser.querySelectorAll('[data-digest-fields-toggle]'))b.addEventListener('click',e=>{e.preventDefault();toggle();});
 toggle.sync=paint;paint();return toggle;
}
'''


def browser_class(site):return 'digest-browser'+(' digest-ccns' if site=='CCNS' else '')


def digest_panels(db,site,board):
    normal='<div id="'+anchor(site,board)+'" class="digest-view '+browser_class(site)+'" data-digest-fields="0" data-archive-view="digest" hidden aria-label="精華區">'+render_digest_browser(db,site,board)+'</div>'
    review='<div class="digest-view digest-download-view" data-archive-view="digest-download" hidden aria-label="精華區下載檢視">'+render_digest(db,site,board)+'</div>'
    return normal+review


DIGEST_SEARCH_KEYS = r"""
let digestSearchData, digestSearchMode, digestSearchPrior=null;
const digestSearchDialog=document.getElementById('search-dialog');
const digestQuery=document.getElementById('search-query');
const norm=v=>String(v||'').trim().toLowerCase();
window.bbsArticleSearch=async mode=>{
 digestSearchMode=mode;
 const labels={all:'精華區全文搜尋',title:'精華區標題搜尋',author:'精華區作者搜尋',aid:'精華區數字路徑搜尋',subject:'精華區同主題',exclude:'精華區排除關鍵字'};
 document.getElementById('search-label').textContent=labels[mode];
 document.getElementById('search-status').textContent='範圍：本看板已保存的精華區正文';
 if(!digestSearchDialog.open)digestSearchDialog.showModal();digestQuery.value=mode==='subject'?digestCurrentTitle:'';digestQuery.focus();
 if(!digestSearchData){await new Promise((resolve,reject)=>{const script=document.createElement('script');script.src=digestSearchSource;script.onload=resolve;script.onerror=reject;document.head.append(script);}).catch(()=>{document.getElementById('search-status').textContent='搜尋資料未完成，請執行離線內容重整';});digestSearchData=window.bbsDigestSearchData;}
 if(mode==='subject'&&digestSearchData)runDigestSearch();
};
function runDigestSearch(){
 const query=norm(digestQuery.value);if(!query||!digestSearchData)return;
 const subject=t=>norm(t).replace(/^(?:re|r)\s*:\s*/,'');
 const match=row=>digestSearchMode==='title'?norm(row.title).includes(query):digestSearchMode==='author'?norm(row.author).split(/[\s(（]/)[0]===query:digestSearchMode==='aid'?row.path===digestQuery.value.trim():digestSearchMode==='subject'?subject(row.title)===subject(query):norm(row.title+' '+row.body).includes(query);
 const matches=digestSearchMode==='exclude'?(digestSearchPrior||digestSearchData).filter(row=>!match(row)):digestSearchData.filter(match);
 digestSearchPrior=matches;const list=document.getElementById('search-results');list.replaceChildren();
 for(const row of matches){const item=document.createElement('li'),link=document.createElement('a');link.href=row.file;link.textContent=row.path+' · '+row.title;item.append(link);list.append(item);}
 document.getElementById('search-status').textContent='精華區：找到 '+matches.length+' 篇（已保存正文）';
}
document.getElementById('search-form').onsubmit=e=>{e.preventDefault();runDigestSearch();};
document.getElementById('search-close').onclick=()=>digestSearchDialog.close();document.getElementById('search-more').hidden=true;
digestSearchDialog.addEventListener('keydown',e=>{if(e.key==='Escape'){e.preventDefault();e.stopPropagation();digestSearchDialog.close();return;}if(e.key==='ArrowDown'||e.key==='ArrowUp'){const links=Array.from(document.querySelectorAll('#search-results a'));const i=links.indexOf(document.activeElement);const next=links[Math.max(0,Math.min(links.length-1,i+(e.key==='ArrowDown'?1:-1)))];if(next){e.preventDefault();next.focus();}}});
"""


def export_digest(db,folder,site,board,*,position_key=None,check_stop=None,progress=None,force=False):
    from archive import color_article,page,write_page,ARTICLE_KEYS,FRAME_ROWS,SEARCH_DIALOG,subject_key
    folder=Path(folder);count=0;nodes=entries(db,site,board)
    readable=[]
    for n in nodes:
        if n['kind']=='directory':continue
        post=offline_body(db,site,board,n)
        if post:readable.append((n,post))
    source_name=sha256(json.dumps([site,board,'digest-search']).encode()).hexdigest()+'.js'
    search=[];by_parent={};all_positions={}
    for n,_ in readable:by_parent.setdefault(n['parent'],[]).append(n)
    groups={}
    for n in nodes:
        group=groups.setdefault(n['parent'],[]);all_positions[n['path']]=len(group);group.append(n)
    locations={n['path']:i for group in by_parent.values() for i,n in enumerate(group)}
    cache_enabled=bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='html_render_cache'").fetchone())
    cache={p:(fp,size,mtime) for p,fp,size,mtime in db.execute('SELECT path,fingerprint,size,modified FROM html_render_cache')} if cache_enabled else {}
    from archive import file_stamp
    renderer=sha256(b''.join(Path(__file__).with_name(name).read_bytes() for name in ('digest_archive.py','archive.py','ansi_style.py','article_frame.py','screen_backup.py','article_metadata.py'))).hexdigest()
    updates=[]
    total=len(readable)+sum(len(n.get('offline_versions',[]))>1 for n in nodes)
    if progress:progress(0,total)
    for n,post in readable:
        if check_stop:check_stop()
        target=folder/'digest'/article_name(site,board,n);relative=target.relative_to(folder).as_posix()
        siblings=by_parent[n['parent']];index=locations[n['path']]
        stamp=sha256(json.dumps([renderer,post,n,[(s['path'],s['title']) for s in siblings],all_positions[n['path']],position_key],ensure_ascii=False,sort_keys=True).encode()).hexdigest()
        search.append(dict(path=n['path'],title=n.get('display_title') or n['title'],author=post.get('author',''),body=post['full_content'],file=article_name(site,board,n)))
        if not force and relative in cache and target.is_file() and cache[relative]==(stamp,*file_stamp(target)):
            count+=1
            if progress:progress(count,total)
            continue
        rows=post['full_content'].splitlines();post=dict(post)
        standard=len(rows)>=4 and all(re.match(r'\s*'+label+r'\s+',r) for label,r in zip(('作者','標題','時間'),rows)) and rows[3].strip() and set(rows[3].strip())<=set('─━═-')
        if standard:
            post['author']=re.split(r'\s+看[板版]\s+',re.sub(r'^\s*作者\s+','',rows[0]))[0].strip()
            post['date']=re.sub(r'^\s*時間\s+','',rows[2]).strip()
        links=['<span class="digest-location">'+escape(n['path'])+'</span>','<a id="back"'+(' data-digest-ccns="1"' if site=='CCNS' else '')+' href="../index.html#'+anchor(site,board)+'">返回精華區</a>']
        if index:links.append('<a id="previous" href="'+article_name(site,board,siblings[index-1])+'">上一篇 ↑</a>')
        if index+1<len(siblings):links.append('<a id="next" href="'+article_name(site,board,siblings[index+1])+'">下一篇 ↓</a>')
        links.append('<button id="frame-view" type="button" aria-pressed="false">'+str(FRAME_ROWS)+' 行視窗</button>')
        links.append('<a id="help" href="../ReadMe.html#keyboard" hidden>操作說明</a>')
        for link_id,direction in [('subject-older',-1),('subject-newer',1)]:
            target=next((siblings[i] for i in range(index+direction,len(siblings) if direction>0 else -1,direction) if subject_key(siblings[i]['title'])==subject_key(n['title'])),None)
            if target:links.append('<a id="'+link_id+'" href="'+article_name(site,board,target)+'" hidden>同主題</a>')
        nav='<nav>'+''.join(links)+'</nav>'
        if n.get('offline_versions'):nav+='<p>閱讀的是保留的離線舊版本，尚未確認與目前目錄相同。</p>'
        elif n.get('recovered_locally'):nav+='<p>離線恢復的正文；原目錄資訊待核對。</p>'
        if post.get('manual_ansi'):nav+='<p>人工 ANSI 匯入；未經自動全文讀取核對。</p>'
        content=color_article(site,board,n.get('display_title') or n['title'],post,post['full_content'],nav)
        # Directory metadata belongs in navigation/search, never in a fabricated source header.
        position=dict(folder=n['parent'],path=n['path'],page=all_positions[n['path']]//20)
        js='try{sessionStorage.setItem('+json.dumps(position_key or 'bbs-digest-position:'+site+' / '+board)+','+json.dumps(json.dumps(position))+');}catch{}\n'
        js+='const digestCurrentTitle='+json.dumps(n.get('display_title') or n['title']).replace('<','\\u003c')+';const digestSearchSource='+json.dumps(source_name)+';\n'
        search_keys=DIGEST_SEARCH_KEYS.replace('本看板已保存的精華區正文','本包已保存的精華區正文') if position_key else DIGEST_SEARCH_KEYS
        html=page(n.get('display_title') or n['title'],content+SEARCH_DIALOG,js+search_keys+'\n'+ARTICLE_KEYS,ansi=True)
        target=folder/'digest'/article_name(site,board,n);target.parent.mkdir(exist_ok=True);write_page(target,html)
        updates.append((relative,stamp,*file_stamp(target)));count+=1
        if progress:progress(count,total)

    for n in nodes:
        choices=offline_versions(db,site,board,n)
        if len(choices)<2:continue
        links=[]
        for i,(fp,post) in enumerate(choices,1):
            version=dict(n,fingerprint=fp);name=article_name(site,board,version)
            nav='<nav><a href="../index.html?view=digest">返回精華區</a></nav><p>保留版本 '+str(i)+'；未確認與目前目錄相同。</p>'
            target=folder/'digest'/name;target.parent.mkdir(exist_ok=True)
            write_page(target,page(post.get('title') or n['title'],color_article(site,board,post.get('title') or n['title'],post,post['full_content'],nav),ARTICLE_KEYS,ansi=True))
            links.append('<li><a href="'+name+'">保留版本 '+str(i)+'</a></li>')
            search.append(dict(path=n['path'],title=post.get('title') or n['title'],author=post.get('author',''),body=post['full_content'],file=name))
        write_page(folder/'digest'/offline_name(site,board,n),page('選擇保留版本','<h1>'+escape(n['path'])+'：保留多個版本</h1><p>不推定哪個是最新版；原始正文全部保留。</p><ul>'+''.join(links)+'</ul><a href="../index.html?view=digest">返回精華區</a>',''))
        count+=1
        if progress:progress(count,total)
    if cache_enabled and updates:
        with db:db.executemany('INSERT OR REPLACE INTO html_render_cache VALUES(?,?,?,?)',updates)
    if search:write_page(folder/'digest'/source_name,'window.bbsDigestSearchData='+json.dumps(search,ensure_ascii=False)+';')
    return count
