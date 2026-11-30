"""Numeric digest paths and incremental, isolated offline archive."""
import json,re,time
from hashlib import sha256
from html import escape
from pathlib import Path


def parse_paths(value):
    if not isinstance(value,str):raise ValueError('請填寫數字路徑')
    if not value.strip():return []
    result=[]
    for item in value.replace('，',',').split(','):
        if not re.fullmatch(r'[1-9][0-9]*(?:-[1-9][0-9]*){0,31}',item.strip()):
            raise ValueError('路徑請用正整數與連字號，例如 2-6,2-2；全部精華區請留空')
        path=item.strip()
        if len(path)>255 or any(int(n)>100000 for n in path.split('-')):raise ValueError('路徑超過限制')
        if path not in result:result.append(path)
    if len(result)>100:raise ValueError('一次最多指定 100 個路徑')
    return [p for p in result if not any(p.startswith(q+'-') for q in result if p!=q)]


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
    return sum(n['kind']=='directory' or bool(body(db,site,board,n)) for n in entries(db,site,board))


def schema(db):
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
    return sorted(rows,key=lambda n:tuple(map(int,n['path'].split('-'))))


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


def anchor(site,board):return 'digest-'+sha256(json.dumps([site,board]).encode()).hexdigest()[:16]
def article_name(site,board,node):return sha256(json.dumps([site,board,node['path'],node['fingerprint']]).encode()).hexdigest()+'.html'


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
            label='<span class="digest-path">'+escape(n['path'])+'</span> <span class="digest-mark">'+marker+'</span> '+escape(n['title'])
            tip=escape(n['reason'] or {'saved':'已保存正文','listed':'目錄已核對','discovered':'尚未下載','restricted':'目前帳號無權限','failed':'下載待查'}.get(n['status'],n['status']))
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
        rows=[]
        for n in items:
            marker='◆' if n['kind']=='directory' else '◎' if n['kind']=='index' else '◇'
            available=n['kind']=='directory' or bool(body(db,site,board,n))
            label='<span class="digest-path">'+escape(n['path']+n['marker'])+'</span><span class="digest-mark">'+marker+'</span><span class="digest-title-cell">'+escape(n['title'])+(' <small>〔未備份〕</small>' if not available else '')+'</span><span class="digest-editor">'+escape(n['editor'])+'</span><span class="digest-date">'+escape(n['source_date'])+'</span>'
            attrs=' data-digest-path="'+escape(n['path'],quote=True)+'" title="'+escape(n['path']+' '+n['title'],quote=True)+'"'
            if n['kind']=='directory':item='<button class="digest-entry" type="button"'+attrs+' data-digest-folder="'+escape(n['path'],quote=True)+'">'+label+'</button>'
            elif available:item='<a class="digest-entry"'+attrs+' href="digest/'+article_name(site,board,n)+'">'+label+'</a>'
            else:item='<span class="digest-entry unavailable" tabindex="0"'+attrs+'>'+label+'</span>'
            rows.append('<li>'+item+'</li>')
        toolbar='<div class="digest-columns"><span>編號</span><span></span><div class="digest-column-title"><span>標題</span><nav class="digest-pagination"><button type="button" data-digest-turn="-1">‹ 上頁</button><span class="digest-page-label" hidden></span><button type="button" data-digest-turn="1">下頁 ›</button></nav></div><span>編選</span><span>日期</span></div>'
        pages.append('<div class="digest-folder-page" data-digest-parent="'+escape(parent,quote=True)+'" data-digest-title="'+escape(parent+' '+titles.get(parent,''),quote=True)+'"'+(' hidden' if parent else '')+'>'+toolbar+('<p>尚未備份此目錄下的內容，或此目錄沒有項目。</p>' if not items else '')+'<ul>'+''.join(rows)+'</ul></div>')
    return ''.join(pages)


def digest_panels(db,site,board):
    normal='<div id="'+anchor(site,board)+'" class="digest-view digest-browser" data-archive-view="digest" hidden aria-label="精華區">'+render_digest_browser(db,site,board)+'</div>'
    review='<div class="digest-view digest-download-view" data-archive-view="digest-download" hidden aria-label="精華區下載檢視">'+render_digest(db,site,board)+'</div>'
    return normal+review


def export_digest(db,folder,site,board):
    from archive import color_article,page,write_page
    folder=Path(folder);count=0
    for n in entries(db,site,board):
        if n['kind']=='directory':continue
        post=body(db,site,board,n)
        if not post:continue
        target=folder/'digest'/article_name(site,board,n);target.parent.mkdir(exist_ok=True)
        label=escape(n['path']+' '+n['title'])
        nav='<nav>'+label+' · <a id="back" href="../index.html#'+anchor(site,board)+'">返回精華區</a></nav>'
        html=page(n['title'],color_article(site,board,n['title'],post,post['full_content'],nav),"document.addEventListener('keydown',e=>{if(e.key==='Escape'||e.key==='ArrowLeft'){e.preventDefault();document.getElementById('back').click();}});")
        if not target.exists() or target.read_text(encoding='utf-8')!=html:write_page(target,html)
        count+=1
    return count
