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
    if read_started(db,site,board,node):return False
    return bool(db.execute('SELECT 1 FROM digest_annotations WHERE site=? AND board=? AND path=? AND fingerprint=?',(site,board,node['path'],node['fingerprint'])).fetchone()) or (pending or {}).get(node['path'])==node['fingerprint']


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
    # Existing verified metadata and bodies remain authoritative until rechecked.
    with db:
        schema(db)
        for n in nodes:
            db.execute('INSERT OR IGNORE INTO digest_entries VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (site,board,n['path'],n['parent'],n['ordinal'],n['kind'],n['title'],'','','',fingerprint(n),'discovered','索引建立，尚未核對實際目錄',time.time()))
    return len(nodes)


def offline_items(db,site,board):
    return sum(n['kind']=='directory' or n['status']=='empty' or bool(body(db,site,board,n)) for n in entries(db,site,board))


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
            previous=db.execute('SELECT fingerprint,status,reason,kind,title FROM digest_entries WHERE site=? AND board=? AND path=?',(site,board,n['path'])).fetchone()
            status,reason=(previous[1],previous[2]) if previous and previous[0]==fp else ('discovered','')
            if previous and (previous[0]!=fp or previous[3]!=n['kind']) and not (previous[2]=='索引建立，尚未核對實際目錄' and previous[3]==n['kind'] and previous[4]==n['title']):
                db.execute('DELETE FROM digest_entries WHERE site=? AND board=? AND path LIKE ?',(site,board,n['path']+'-%'))
                db.execute('DELETE FROM digest_directories WHERE site=? AND board=? AND (path=? OR path LIKE ?)',(site,board,n['path'],n['path']+'-%'))
            db.execute('INSERT OR REPLACE INTO digest_entries VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (site,board,n['path'],parent,n['ordinal'],n['kind'],n['title'],n['marker'],n['editor'],n['source_date'],fp,status,reason,time.time()))
        db.execute('INSERT OR REPLACE INTO digest_directories VALUES(?,?,?,?,?)',(site,board,parent,1,time.time()))


def entries(db,site,board):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='digest_entries'").fetchone():return []
    names='path parent ordinal kind title marker editor source_date fingerprint status reason'.split()
    rows=[dict(zip(names,row)) for row in db.execute('SELECT '+','.join(names)+' FROM digest_entries WHERE site=? AND board=?',(site,board))]
    rows=sorted(rows,key=lambda n:tuple(map(int,n['path'].split('-'))))
    verified=set(db.execute('SELECT path FROM digest_directories WHERE site=? AND board=? AND complete=1',(site,board)))
    saved=set(db.execute('SELECT path,fingerprint FROM digest_bodies WHERE site=? AND board=?',(site,board)))
    children={}
    for n in rows:children.setdefault(n['parent'],[]).append(n)
    for n in reversed(rows):
        n['complete']=((n['status']=='empty' or n['status']=='saved' and (n['path'],n['fingerprint']) in saved)) if n['kind']!='directory' else (n['status']=='listed' and (n['path'],) in verified and all(c['complete'] for c in children.get(n['path'],[])))
    evidence=set(db.execute("SELECT path,fingerprint FROM digest_read_evidence WHERE site=? AND board=?",(site,board))) if db.execute("SELECT 1 FROM sqlite_master WHERE name='digest_read_evidence'").fetchone() else set()
    for n in rows:n['read_started']=(n['path'],n['fingerprint']) in evidence or (n['path'],n['fingerprint']) in saved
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
        db.execute('INSERT OR REPLACE INTO digest_bodies VALUES(?,?,?,?,?)',(site,board,node['path'],node['fingerprint'],json.dumps(post,ensure_ascii=False)))
        db.execute("UPDATE digest_entries SET status='saved',reason='' WHERE site=? AND board=? AND path=?",(site,board,node['path']))


def refresh_offline(db,folder,site,board,*,force=False,confirmations=(),progress=None):
    """Apply confirmed metadata and render through the same offline pipeline."""
    import archive
    schema(db)
    reconcile_read_evidence(db,site,board)
    pending=pending_confirmations(db,site,board,folder)
    current={n['path']:n for n in entries(db,site,board)}
    for path,fp in pending.items():
        n=current.get(path)
        if n and n['fingerprint']==fp and n['kind']=='article' and not read_started(db,site,board,n):mark_empty(db,site,board,path,fp)
    for path,fp in confirmations:mark_empty(db,site,board,path,fp)
    with db:
        db.execute("""UPDATE digest_entries SET status='empty',reason=(SELECT a.reason FROM digest_annotations a
            WHERE a.site=digest_entries.site AND a.board=digest_entries.board AND a.path=digest_entries.path AND a.fingerprint=digest_entries.fingerprint)
            WHERE site=? AND board=? AND kind='article' AND EXISTS(SELECT 1 FROM digest_annotations a
            WHERE a.site=digest_entries.site AND a.board=digest_entries.board AND a.path=digest_entries.path AND a.fingerprint=digest_entries.fingerprint)
            AND NOT EXISTS(SELECT 1 FROM digest_read_evidence e WHERE e.site=digest_entries.site AND e.board=digest_entries.board AND e.path=digest_entries.path AND e.fingerprint=digest_entries.fingerprint)
            AND NOT EXISTS(SELECT 1 FROM digest_bodies b WHERE b.site=digest_entries.site AND b.board=digest_entries.board AND b.path=digest_entries.path AND b.fingerprint=digest_entries.fingerprint)""",(site,board))
    stats={};count=archive.export_html(db,folder,index_only=True,force=force,stats=stats,digest_progress=progress)
    nodes=entries(db,site,board)
    return dict(exported=count,html_written=stats.get('written',0),local_count=len(nodes),digest_offline_items=offline_items(db,site,board),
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
            label=('<span class="digest-completion '+state+'" title="'+('已完成' if n['complete'] else '尚未完成')+'">'+symbol+'</span> ')+'<span class="digest-path">'+escape(n['path'])+'</span> <span class="digest-mark">'+marker+'</span> '+escape(n['title'])
            tip=escape(n['reason'] or {'saved':'已保存正文','listed':'目錄已核對','discovered':'尚未下載','restricted':'目前帳號無權限','failed':'下載待查','empty':'僅標題，無正文'}.get(n['status'],n['status']))
            if n['marker']:tip+=' · '+escape(n['marker'])+'：'+('僅版主' if n['marker']=='X' else '版主／看板成員')
            if n['kind']=='directory':content='<details><summary class="digest-tree-row"><span>'+label+' <small>'+tip+'</small></span></summary>'+branch(n['path'])+'</details>'
            elif body(db,site,board,n):content='<div class="digest-tree-row"><span><a href="digest/'+article_name(site,board,n)+'">'+label+'</a> <small>'+tip+'</small></span></div>'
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
    pages=[]
    for parent,items in children.items():
        path_width=max(9,max((len(n['path']+n['marker']) for n in items),default=1)+3)
        rows=[]
        for n in items:
            marker='◆' if n['kind']=='directory' else '◎' if n['kind']=='index' else '◇'
            available=n['kind']=='directory' or bool(body(db,site,board,n))
            state,symbol=completion_state(n,nodes)
            label='<span class="digest-number"><span class="digest-completion '+state+'" title="'+('已完成' if n['complete'] else '尚未完成')+'">'+symbol+'</span><span class="digest-path">'+escape(n['path']+n['marker'])+'</span></span><span class="digest-mark">'+marker+'</span><span class="digest-title-cell">'+escape(n['title'])+(' <small>〔僅標題，無正文〕</small>' if n['status']=='empty' else ' <small>〔未備份〕</small>' if not available else '')+'</span><span class="digest-editor">'+escape(n['editor'])+'</span><span class="digest-date">'+escape(n['source_date'])+'</span>'
            attrs=' data-digest-path="'+escape(n['path'],quote=True)+'" title="'+escape(n['path']+' '+n['title'],quote=True)+'"'
            if n['kind']=='directory':item='<button class="digest-entry" type="button"'+attrs+' data-digest-folder="'+escape(n['path'],quote=True)+'">'+label+'</button>'
            elif available:item='<a class="digest-entry"'+attrs+' href="digest/'+article_name(site,board,n)+'">'+label+'</a>'
            else:item='<span class="digest-entry unavailable" tabindex="0"'+attrs+'>'+label+'</span>'
            rows.append('<li>'+item+'</li>')
        toolbar='<div class="digest-columns"><span>編號</span><span></span><div class="digest-column-title"><span>標題</span><nav class="digest-pagination"><button type="button" data-digest-turn="-1">‹ 上頁</button><span class="digest-page-label" hidden></span><button type="button" data-digest-turn="1">下頁 ›</button></nav></div><span>編選</span><span>日期</span></div>'
        pages.append('<div class="digest-folder-page" style="--digest-path-width:'+str(path_width)+'ch" data-digest-parent="'+escape(parent,quote=True)+'" data-digest-title="'+escape(parent+' '+titles.get(parent,''),quote=True)+'"'+(' hidden' if parent else '')+'>'+toolbar+('<p>尚未備份此目錄下的內容，或此目錄沒有項目。</p>' if not items else '')+'<ul>'+''.join(rows)+'</ul></div>')
    return ''.join(pages)


def digest_panels(db,site,board):
    normal='<div id="'+anchor(site,board)+'" class="digest-view digest-browser" data-archive-view="digest" hidden aria-label="精華區">'+render_digest_browser(db,site,board)+'</div>'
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
    from ansi_style import render_metadata
    folder=Path(folder);count=0;nodes=entries(db,site,board)
    readable=[]
    for n in nodes:
        if n['kind']=='directory':continue
        post=body(db,site,board,n)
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
    if progress:progress(0,len(readable))
    for n,post in readable:
        if check_stop:check_stop()
        target=folder/'digest'/article_name(site,board,n);relative=target.relative_to(folder).as_posix()
        siblings=by_parent[n['parent']];index=locations[n['path']]
        stamp=sha256(json.dumps([renderer,post,n,[(s['path'],s['title']) for s in siblings],all_positions[n['path']],position_key],ensure_ascii=False,sort_keys=True).encode()).hexdigest()
        search.append(dict(path=n['path'],title=n['title'],author=post.get('author',''),body=post['full_content'],file=article_name(site,board,n)))
        if not force and relative in cache and target.is_file() and cache[relative]==(stamp,*file_stamp(target)):
            count+=1
            if progress:progress(count,len(readable))
            continue
        rows=post['full_content'].splitlines();post=dict(post)
        standard=len(rows)>=4 and all(re.match(r'\s*'+label+r'\s+',r) for label,r in zip(('作者','標題','時間'),rows)) and rows[3].strip() and set(rows[3].strip())<=set('─━═-')
        if standard:
            post['author']=re.split(r'\s+看[板版]\s+',re.sub(r'^\s*作者\s+','',rows[0]))[0].strip()
            post['date']=re.sub(r'^\s*時間\s+','',rows[2]).strip()
        links=['<span class="digest-location">'+escape(n['path'])+'</span>','<a id="back" href="../index.html#'+anchor(site,board)+'">返回精華區</a>']
        if index:links.append('<a id="previous" href="'+article_name(site,board,siblings[index-1])+'">上一篇 ↑</a>')
        if index+1<len(siblings):links.append('<a id="next" href="'+article_name(site,board,siblings[index+1])+'">下一篇 ↓</a>')
        links.append('<button id="frame-view" type="button" aria-pressed="false">'+str(FRAME_ROWS)+' 行視窗</button>')
        links.append('<a id="help" href="../ReadMe.html#keyboard" hidden>操作說明</a>')
        for link_id,direction in [('subject-older',-1),('subject-newer',1)]:
            target=next((siblings[i] for i in range(index+direction,len(siblings) if direction>0 else -1,direction) if subject_key(siblings[i]['title'])==subject_key(n['title'])),None)
            if target:links.append('<a id="'+link_id+'" href="'+article_name(site,board,target)+'" hidden>同主題</a>')
        nav='<nav>'+''.join(links)+'</nav>'
        content=color_article(site,board,n['title'],post,post['full_content'],nav)
        if not standard:content=content.replace('</header>','</header>'+render_metadata(post.get('author'),n['title'],post.get('date'),board),1)
        position=dict(folder=n['parent'],path=n['path'],page=all_positions[n['path']]//20)
        js='try{sessionStorage.setItem('+json.dumps(position_key or 'bbs-digest-position:'+site+' / '+board)+','+json.dumps(json.dumps(position))+');}catch{}\n'
        js+='const digestCurrentTitle='+json.dumps(n['title']).replace('<','\\u003c')+';const digestSearchSource='+json.dumps(source_name)+';\n'
        search_keys=DIGEST_SEARCH_KEYS.replace('本看板已保存的精華區正文','本包已保存的精華區正文') if position_key else DIGEST_SEARCH_KEYS
        html=page(n['title'],content+SEARCH_DIALOG,js+search_keys+'\n'+ARTICLE_KEYS,ansi=True)
        target=folder/'digest'/article_name(site,board,n);target.parent.mkdir(exist_ok=True);write_page(target,html)
        updates.append((relative,stamp,*file_stamp(target)));count+=1
        if progress:progress(count,len(readable))
    if cache_enabled and updates:
        with db:db.executemany('INSERT OR REPLACE INTO html_render_cache VALUES(?,?,?,?)',updates)
    if readable:write_page(folder/'digest'/source_name,'window.bbsDigestSearchData='+json.dumps(search,ensure_ascii=False)+';')
    return count
