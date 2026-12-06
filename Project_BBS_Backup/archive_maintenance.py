"""Keep failed-reader evidence private and select only readable article versions."""
from pathlib import Path
from hashlib import sha256
from tempfile import NamedTemporaryFile
import json
from local_state import LOG_DIRECTORY

def save_fallback_diagnostic(site,board,aid,post):
    data=json.dumps(dict(site=site,board=board,aid=aid,post=post),ensure_ascii=False,sort_keys=True).encode('utf-8')
    folder=LOG_DIRECTORY/'fallbacks';folder.mkdir(parents=True,exist_ok=True)
    path=folder/(sha256(data).hexdigest()+'.json')
    if not path.exists():
        with NamedTemporaryFile(dir=folder,delete=False) as stream:
            temp=Path(stream.name);stream.write(data)
        try:temp.replace(path)
        finally:temp.unlink(missing_ok=True)
    return path

def reading_rank(post):
    if post.get('capture_status')=='page_facsimile':return 0
    if post.get('manual_ansi'):return 1
    c=post.get('ansi_coverage') or {}
    return 2 if c.get('total',0)>0 and c.get('matched')==c['total'] and (post.get('ansi_diagnostics') or {}).get('reached_end') else 0

def detach_fallbacks(db,folder):
    """Move legacy inline pages to private evidence; preserve primary text exactly."""
    changed=0
    for site,board,aid,data in db.execute('SELECT site,board,aid,data FROM articles').fetchall():
        if not data:continue
        try:post=json.loads(data)
        except (ValueError,TypeError):continue
        if not isinstance(post,dict):continue
        if not post.get('page_backup') and post.get('capture_status')!='page_facsimile':continue
        save_fallback_diagnostic(site,board,aid,post)
        chosen=dict(post)
        if post.get('capture_status')=='page_facsimile':
            candidates=[]
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='article_revisions'").fetchone():
                candidates=[json.loads(r[0]) for r in db.execute('SELECT data FROM article_revisions WHERE site=? AND board=? AND aid=? ORDER BY created DESC,rowid DESC',(site,board,aid))]
            candidates=[p for p in candidates if reading_rank(p)>0]
            chosen=max(candidates,key=reading_rank) if candidates else None
        if chosen:
            chosen=dict(chosen);chosen.pop('page_backup',None)
            with db:db.execute('UPDATE articles SET data=?,body=?,title=? WHERE site=? AND board=? AND aid=?',
                (json.dumps(chosen,ensure_ascii=False),chosen['full_content'],chosen.get('title'),site,board,aid))
        else:
            key=sha256(json.dumps((site,board,aid)).encode()).hexdigest()
            old_page=Path(folder)/'articles'/(key+'.html')
            if old_page.is_file():
                from archive import write_page
                write_page(old_page,'<!doctype html><meta charset="utf-8"><p>尚無完整正文備份。請重新下載或人工匯入。</p>')
            with db:db.execute('DELETE FROM articles WHERE site=? AND board=? AND aid=?',(site,board,aid))
        changed+=1
    return changed


def close_manually_fulfilled_batches(db, folder):
    """Close obsolete requests only when all bodies exist and manual bytes verify.

    This closes a request, not an automatic-download checkpoint. Historical
    failures and batch_verified are intentionally left intact.
    """
    import re
    from manual_archive import parse_ansi_article
    folder=Path(folder).resolve()
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='batch_ranges'").fetchone():return []
    closures=[]
    for site,board,first,last,selected in db.execute('SELECT site,board,first_index,last_index,selected_indices FROM batch_ranges WHERE completed=0').fetchall():
        indices=json.loads(selected) if selected else list(range(first,last+1))
        if not indices or any(type(i) is not int or i<first or i>last for i in indices):continue
        evidence=[];valid=True
        for index in indices:
            records=db.execute('SELECT aid,data FROM articles WHERE site=? AND board=? AND source_index=?',(site,board,index)).fetchall()
            if len(records)!=1:valid=False;break
            aid,data=records[0];post=json.loads(data)
            key=sha256(json.dumps((site,board,aid)).encode()).hexdigest()
            if not post.get('full_content') or not (folder/'articles'/(key+'.html')).is_file():valid=False;break
            if reading_rank(post)==2:continue
            manual=post.get('manual_ansi') or {}
            name=manual.get('original','')
            match=re.fullmatch(r'manual-ansi/([a-f0-9]{64})\.ans',name)
            source=folder/name
            if not match or not source.resolve().is_relative_to(folder) or not source.is_file():valid=False;break
            raw=source.read_bytes()
            try:
                try:_,parsed=parse_ansi_article(raw)
                except UnicodeError:
                    # Legacy imports explicitly used CP950 with replacement.
                    # Reproduce that recorded decoder only for byte-for-byte
                    # source verification; do not rewrite the accepted body.
                    if manual.get('encoding')!='CP950':raise
                    text=raw.decode('cp950',errors='replace')
                    if text.count('\ufffd')!=manual.get('decode_replacements'):raise ValueError('legacy decode differs')
                    _,parsed=parse_ansi_article(text.encode('utf-8'))
            except (ValueError,UnicodeError):valid=False;break
            if (sha256(raw).hexdigest()!=match[1] or any(parsed.get(k)!=post.get(k) for k in ('full_content','author','title'))):valid=False;break
            evidence.append(dict(index=index,aid=aid,original=name))
        if valid and evidence:
            with db:
                db.execute('CREATE TABLE IF NOT EXISTS batch_closures(site TEXT,board TEXT,first_index INTEGER,last_index INTEGER,reason TEXT,evidence TEXT,created REAL)')
                db.execute("INSERT INTO batch_closures VALUES(?,?,?,?,?,?,strftime('%s','now'))",(site,board,first,last,'fulfilled_with_verified_manual_source',json.dumps(evidence,ensure_ascii=False)))
                db.execute('UPDATE batch_ranges SET completed=1 WHERE site=? AND board=? AND completed=0',(site,board))
            closures.append(dict(site=site,board=board,first=first,last=last,manual=evidence))
    return closures


def annotate_confirmed_year(db, site, board, index, year):
    """Explicit maintenance action after user confirmation; never auto-infer years."""
    from article_metadata import posting_date,parse_date,list_month_day
    records=db.execute('SELECT aid,data FROM articles WHERE site=? AND board=? AND source_index=?',(site,board,index)).fetchall()
    if len(records)!=1:raise ValueError('日期註記需要唯一文章')
    aid,data=records[0];post=json.loads(data)
    if parse_date(post.get('date')):raise ValueError('已有來源日期，不以推定覆寫')
    day=list_month_day(post.get('list_date'))
    if not day:raise ValueError('缺少列表月日')
    inferred=parse_date(f'{year:04d}-{day[0]:02d}-{day[1]:02d}')
    if inferred is None:raise ValueError('推定年份無效')
    references=[]
    for neighbor in (index-1,index+1):
        record=db.execute('SELECT aid,data FROM articles WHERE site=? AND board=? AND source_index=?',(site,board,neighbor)).fetchall()
        if len(record)!=1:raise ValueError('缺少相鄰文章佐證')
        other_aid,encoded=record[0];other=json.loads(encoded)
        display,_=posting_date(other,other.get('full_content',''),site=site,board=board,aid=other_aid)
        date=parse_date(display)
        if not date or date.year!=year or (neighbor<index and date>inferred) or (neighbor>index and date<inferred):raise ValueError('相鄰日期與推定年份不符')
        references.append(dict(index=neighbor,aid=other_aid,date=display))
    post['date_annotation']=dict(kind='user_confirmed_neighbor_year',date=inferred.strftime('%Y-%m-%d'),references=references)
    with db:db.execute('UPDATE articles SET data=? WHERE site=? AND board=? AND aid=?',(json.dumps(post,ensure_ascii=False),site,board,aid))
    return post['date_annotation']


def resolve_fulfilled_read_issues(db,folder):
    """Resolve only read errors superseded by a later verified saved body.

    Manual imports remain manual: never alter batch_verified or traversal cursors.
    """
    import re
    from manual_archive import parse_ansi_article
    import issue_records
    folder=Path(folder).resolve();resolved=[]
    rows=db.execute("SELECT i.site,i.board,i.idx,i.aid,i.last_seen,a.fetched,a.data FROM article_issues i JOIN articles a ON a.site=i.site AND a.board=i.board AND a.aid=i.aid WHERE i.issue_key NOT LIKE 'html:%' AND a.fetched>i.last_seen").fetchall()
    for site,board,idx,aid,last,fetched,raw in rows:
        post=json.loads(raw);manual=post.get('manual_ansi');method='automatic'
        if manual:
            name=manual.get('original','')
            if not re.fullmatch(r'manual-ansi/[0-9a-f]{64}\.ans',name):continue
            path=(folder/name).resolve()
            if not path.is_relative_to(folder) or not path.is_file():continue
            data=path.read_bytes()
            if sha256(data).hexdigest()!=path.stem:continue
            try:source,parsed=parse_ansi_article(data)
            except (ValueError,UnicodeError):continue
            if not post.get('terminal_verified') or parsed['full_content']!=post.get('full_content'):continue
            method='manual_ansi'
        elif reading_rank(post)!=2:continue
        with db:issue_records.resolve(db,site,board,idx,aid)
        resolved.append(dict(site=site,board=board,index=idx,aid=aid,method=method))
    return resolved
