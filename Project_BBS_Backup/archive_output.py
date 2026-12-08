"""Read-only, scoped HTML packages and a portable library entry page."""
import json,sqlite3,tempfile,zipfile,os,secrets,time,threading
from pathlib import Path
from contextlib import closing
from datetime import datetime
from html import escape
from urllib.parse import quote,unquote,urlsplit
import digest_archive as store

PORTAL_MARKER='<!-- bbs-library-portal-v1 -->'
PACKAGE_KEYS=store.DIGEST_FIELDS_KEYS+r"""
const toggleFields=installDigestFields(document.querySelector('.digest-browser'),storageKey);
const pages=Array.from(document.querySelectorAll('[data-digest-parent]'));
let position={folder:'',path:'',page:0};
try{Object.assign(position,JSON.parse(sessionStorage.getItem(storageKey)||'{}'));}catch{}
if(!pages.some(p=>p.dataset.digestParent===position.folder))position={folder:'',path:'',page:0};
function render(focus=true){
 for(const p of pages)p.hidden=p.dataset.digestParent!==position.folder;
 toggleFields?.sync();
 const active=pages.find(p=>!p.hidden);if(!active)return;
 const items=Array.from(active.querySelectorAll('.digest-entry'));
 let index=items.findIndex(e=>e.dataset.digestPath===position.path);if(index<0)index=0;
 position.page=Math.floor(index/20);items.forEach((e,i)=>e.closest('li').hidden=Math.floor(i/20)!==position.page);
 if(items[index]){position.path=items[index].dataset.digestPath;if(focus)items[index].focus();}
 const location=document.getElementById('package-location');location.textContent=position.folder?active.dataset.digestHeading:'';location.title=active.dataset.digestTitle;
 try{sessionStorage.setItem(storageKey,JSON.stringify(position));}catch{}
}
function openFolder(folder){position={folder,path:'',page:0};render();}
for(const page of pages){
 page.querySelectorAll('[data-digest-folder]').forEach(b=>b.onclick=()=>openFolder(b.dataset.digestFolder));
 page.querySelectorAll('.digest-entry').forEach(e=>e.addEventListener('focus',()=>{position.path=e.dataset.digestPath;}));
 page.querySelectorAll('[data-digest-turn]').forEach(b=>b.onclick=()=>{const all=Array.from(page.querySelectorAll('.digest-entry'));const i=Math.max(0,Math.min(all.length-1,(position.page+Number(b.dataset.digestTurn))*20));if(all[i]){position.path=all[i].dataset.digestPath;render();}});
}
document.onkeydown=e=>{
 if(e.target.matches('input,textarea')||document.getElementById('search-dialog')?.open)return;
 if(e.altKey||e.ctrlKey||e.metaKey)return;
 if(e.key.toLowerCase()==='f'&&toggleFields){e.preventDefault();toggleFields();return;}
 if(e.key==='?'||e.key==='/'){e.preventDefault();bbsArticleSearch(e.key==='?'?'all':'title');return;}
 const page=pages.find(p=>!p.hidden);const items=Array.from(page?.querySelectorAll('.digest-entry')||[]);let i=items.findIndex(x=>x.dataset.digestPath===position.path);
 if(e.key==='ArrowDown'||e.key==='ArrowUp'){e.preventDefault();i=e.key==='ArrowDown'&&document.querySelector('.digest-ccns')&&i===items.length-1?0:Math.max(0,Math.min(items.length-1,i+(e.key==='ArrowDown'?1:-1)));if(items[i]){position.path=items[i].dataset.digestPath;render();}}
 else if(e.key==='ArrowLeft'||e.key==='Escape'){e.preventDefault();const parent=parents[position.folder];if(parent!==undefined)openFolder(parent);}
 else if(e.key==='ArrowRight'||e.key==='Enter'){e.preventDefault();items[i]?.click();}
};render();
"""

def export_package(folder,site,board,path,output,*,check_stop=None):
    from archive import page,SEARCH_DIALOG,INDEX_STYLE
    folder=Path(folder).resolve();output=Path(output).resolve()
    if output.is_relative_to(folder) or output.suffix.lower()!='.zip':raise ValueError('ZIP 必須輸出至來源時光庫以外的新檔案')
    paths=store.parse_paths(path)
    if not paths:raise ValueError('請指定至少一個精華區資料夾數字路徑')
    # Validate even explicitly requested descendants covered by another root.
    requested=[token.strip() for token in path.replace('，',',').split(',')]
    single=len(paths)==1
    root_paths=set(paths)
    with closing(sqlite3.connect((folder/'articles.sqlite3').as_uri()+'?mode=ro',uri=True)) as source,closing(sqlite3.connect(':memory:')) as model:
        source.execute('BEGIN')
        nodes=store.entries(source,site,board)
        by_path={n['path']:n for n in nodes}
        bad=next((p for p in requested if p not in by_path or by_path[p]['kind']!='directory'),None)
        if bad is not None:raise ValueError('指定路徑不是本機精華區資料夾：'+bad)
        roots=[by_path[p] for p in paths]
        root=roots[0]
        selected_prefixes=tuple(p+'-' for p in paths)
        scoped=[n for n in nodes if n['path'].startswith(selected_prefixes)
                or not single and n['path'] in root_paths]

        def package_parent(n):
            if single and n['parent']==root['path'] or not single and n['path'] in root_paths:
                return ''
            return n['parent']
        store.schema(model);columns='site board path parent ordinal kind title marker editor source_date fingerprint status reason seen'.split()
        for n in scoped:
            if check_stop:check_stop()
            row=dict(n,site=site,board=board,parent=package_parent(n),seen=time.time())
            model.execute('INSERT INTO digest_entries VALUES('+','.join('?' for _ in columns)+')',[row[k] for k in columns])
            if n['kind']=='directory' and n['status']=='listed':model.execute('INSERT INTO digest_directories VALUES(?,?,?,?,?)',(site,board,n['path'],1,time.time()))
            if n.get('display_title_source')=='root_i':
                hint=source.execute('SELECT site,board,path,fingerprint,title,index_fingerprint FROM digest_title_hints WHERE site=? AND board=? AND path=? AND fingerprint=?',(site,board,n['path'],n['fingerprint'])).fetchone()
                if hint:model.execute('INSERT INTO digest_title_hints VALUES(?,?,?,?,?,?)',hint)
            if n.get('display_title_truncated'):
                model.execute('INSERT OR IGNORE INTO digest_title_clips VALUES(?,?,?,?)',(site,board,n['path'],n['fingerprint']))
            if n.get('recovered_locally'):model.execute('INSERT OR IGNORE INTO digest_recovered_entries VALUES(?,?,?,?)',(site,board,n['path'],n['fingerprint']))
            if source.execute("SELECT 1 FROM sqlite_master WHERE name='digest_list_titles'").fetchone():
                paint=source.execute('SELECT site,board,path,fingerprint,data FROM digest_list_titles WHERE site=? AND board=? AND path=? AND fingerprint=?',(site,board,n['path'],n['fingerprint'])).fetchone()
                if paint:model.execute('INSERT INTO digest_list_titles VALUES(?,?,?,?,?)',paint)
            for fp,version in store.offline_versions(source,site,board,n):
                model.execute('INSERT OR IGNORE INTO digest_bodies VALUES(?,?,?,?,?)',(site,board,n['path'],fp,json.dumps(version,ensure_ascii=False)))
                model.execute('INSERT OR IGNORE INTO digest_offline_links VALUES(?,?,?,?,?)',(site,board,n['path'],n['fingerprint'],fp))
            body=store.body(source,site,board,n)
            if body:model.execute('INSERT INTO digest_bodies VALUES(?,?,?,?,?)',(site,board,n['path'],n['fingerprint'],json.dumps(body,ensure_ascii=False)))
            if body and body.get('manual_ansi'):
                model.execute('INSERT INTO digest_manual_imports VALUES(?,?,?,?,?)',(site,board,n['path'],n['fingerprint'],body['manual_ansi']['original']))
        model.commit()
        output.parent.mkdir(parents=True,exist_ok=True)
        if output.exists():raise ValueError('輸出檔已存在，請選擇新檔名')
        with tempfile.TemporaryDirectory(prefix='bbs-package-') as temporary:
            target=Path(temporary);position_key='bbs-digest-position:'+site+' / '+board+':package:'+','.join(sorted(root_paths))
            count=store.export_digest(model,target,site,board,position_key=position_key,check_stop=check_stop)
            search=[]
            for file in (target/'digest').glob('*.js'):
                payload=json.loads(file.read_text(encoding='utf-8').split('=',1)[1].rstrip(';'))
                search=[dict(row,file='digest/'+row['file']) for row in payload]
            (target/'package-search.js').write_text('window.bbsDigestSearchData='+json.dumps(search,ensure_ascii=False)+';',encoding='utf-8')
            parents={n['path']:package_parent(n) for n in scoped if n['kind']=='directory'}
            heading=store.short_heading(root['path'],root['title']) if single else f'精華區（{len(roots)} 個資料夾）'
            title=site+' / '+board+' / '+(root['path']+' '+root['title'] if single else '、'.join(paths))
            script='const storageKey='+json.dumps(position_key)+';const packageTitle='+json.dumps(title).replace('<','\\u003c')+';const parents='+json.dumps(parents)+';'+PACKAGE_KEYS
            script+='const digestCurrentTitle="";const digestSearchSource="package-search.js";'+store.DIGEST_SEARCH_KEYS.replace('本看板已保存的精華區正文','本包已保存的精華區正文')
            package_style='body{margin:0;padding:0;max-width:none;background:#000}.package-top{position:sticky;top:0;z-index:20;display:flex;align-items:center;gap:12px;box-sizing:border-box;height:40px;background:#0c0a66;padding:0 8px;font:13px/1.3 system-ui}.package-top h1{flex:1;min-width:0;font:inherit;margin:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.package-top p{min-width:0;max-width:30%;margin:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.package-top button{font:12px/1.3 system-ui}'
            content='<style>'+INDEX_STYLE+package_style+'</style><header class="package-top"><h1 title="'+escape(title,quote=True)+'">'+escape(site+' / '+board+' / '+heading)+'</h1><p id="package-location"></p><button type="button" onclick="bbsArticleSearch(&quot;all&quot;)">搜尋本包</button></header><div class="'+store.browser_class(site)+'" data-digest-fields="0" id="'+store.anchor(site,board)+'">'+store.render_digest_browser(model,site,board)+'</div>'
            (target/'index.html').write_text(page(title,content+SEARCH_DIALOG,script),encoding='utf-8')
            (target/'ReadMe.html').write_text('<meta charset="utf-8"><h1>精華區離線閱讀包</h1><p>開啟 index.html。保留原始數字路徑；未下載與受限項目仍有標示。</p>',encoding='utf-8')
            complete=all(n['complete'] for n in roots)
            items=[{k:n[k] for k in ('path','parent','kind','title','fingerprint','status')} for n in scoped]
            manifest=dict(format='bbs-digest-package-v1' if single else 'bbs-digest-package-v2',
                          site=site,board=board,created=datetime.now().astimezone().isoformat(),
                          saved_articles=count,complete=complete,items=items)
            if single:
                manifest.update(root_path=root['path'],title=root['title'],root_status=root['status'])
            else:
                manifest.update(root_paths=paths,roots=[{k:n[k] for k in ('path','title','status','complete')} for n in roots])
            (target/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf-8')
            pending=output.with_name(output.name+'.'+secrets.token_hex(4)+'.tmp')
            try:
                with zipfile.ZipFile(pending,'w',zipfile.ZIP_DEFLATED) as archive:
                    for file in sorted(target.rglob('*')):
                        if check_stop:check_stop()
                        if file.is_file():archive.write(file,file.relative_to(target).as_posix())
                os.replace(pending,output)
            finally:
                if pending.exists():pending.unlink()
    return dict(file=str(output),saved_articles=count,items=len(scoped),incomplete=max(sum(not n['complete'] for n in roots),sum(not n['complete'] for n in scoped)))


def build_portal(root):
    from archive import page
    root=Path(root).resolve();output=root/'index.html'
    if output.exists() and PORTAL_MARKER not in output.read_text(encoding='utf-8'):
        raise ValueError('此處已有其他 index.html，請選擇所有時光庫共同的上層目錄')
    candidates=[]
    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.is_symlink():continue
        candidates.append(child)
        for name in ('Board','Digest','Archive'):
            if (child/name).is_dir() and not (child/name).is_symlink():candidates.append(child/name)
    cards=[]
    for folder in candidates:
        database=folder/'articles.sqlite3'
        if not database.is_file() or not (folder/'index.html').is_file():continue
        try:
            with closing(sqlite3.connect(database.as_uri()+'?mode=ro',uri=True)) as db:
                identities=db.execute('SELECT DISTINCT site,board FROM articles').fetchall()
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='digest_entries'").fetchone():identities+=db.execute('SELECT DISTINCT site,board FROM digest_entries').fetchall()
                for site,board in sorted(set(identities)):
                    count=db.execute('SELECT count(*) FROM articles WHERE site=? AND board=?',(site,board)).fetchone()[0]
                    nodes=store.entries(db,site,board)
                    href=quote((folder.relative_to(root)/'index.html').as_posix())
                    links=('<a href="'+href+'?view=list">看板文章（'+str(count)+'篇）</a>' if count else '')
                    if nodes:links+=' · <a href="'+href+'?view=digest">精華區（已保存'+str(sum(n['status']=='saved' for n in nodes))+'篇）</a>'
                    cards.append('<section><h2>'+escape(site+' / '+board)+'</h2><p>'+links+'</p></section>')
        except sqlite3.Error:continue
    if not cards:raise ValueError('共同目錄下找不到可開啟的時光庫')
    html=page('BBS時光庫',PORTAL_MARKER+'<h1>BBS時光庫</h1>'+''.join(cards),'')
    temporary=output.with_name('index.html.library.tmp');temporary.write_text(html,encoding='utf-8');os.replace(temporary,output)
    return dict(file=str(output),libraries=len(cards))


def portal_for_http(app,root,html):
    """Runtime-only links; the saved portal always retains portable relative URLs."""
    import re
    if PORTAL_MARKER not in html:return html
    def replace(match):
        href=match[1];parts=urlsplit(href)
        if parts.scheme or parts.netloc:return match[0]
        target=(Path(root)/unquote(parts.path)).resolve()
        if not target.is_relative_to(root) or target.name!='index.html' or not target.is_file():return match[0]
        folder=target.parent
        token=next((key for key,value in app.READERS.items() if value==folder),None) or secrets.token_urlsafe(24)
        app.READERS[token]=folder
        return 'href="/reader/'+token+'/index.html'+('?' + parts.query if parts.query else '')+'"'
    return re.sub(r'href="([^"<>]+)"',replace,html)


def handle(app,request,data):
    action=data.get('action');site=data.get('site');board=data.get('board','')
    if site not in app.SITES or not app.valid_board(site,board):raise ValueError('站名或看板不正確')
    root=Path(data.get('folder','')).expanduser()
    if not root.is_absolute():raise ValueError('請填寫備份目錄')
    folder=app.archive_destination(root.resolve(),site,board)
    if action not in ('package','portal'):raise ValueError('未知輸出功能')
    with app.LOCK:
        if app.STATE['running']:raise ValueError('請等下載或重整完成後再輸出')
        app.STATE.update(running=True,phase='export',operation='output',result=None,message='正在建立離線輸出…',task_id=secrets.token_urlsafe(12),index_path=None,index_url=None,output_file=None,output_summary=None)
        app.STOP.clear()
        def check_stop():
            if app.STOP.is_set():raise app.DownloadStopped()
        def work():
            try:
                if action=='package':
                    selection=data.get('path','')
                    paths=store.parse_paths(selection)
                    if not paths:raise ValueError('請指定至少一個精華區資料夾數字路徑')
                    scope=paths[0] if len(paths)==1 and len(paths[0])<=100 else f'folders-{len(paths)}'
                    name=site+'_'+board+'_'+scope+'_'+datetime.now().strftime('%Y%m%d-%H%M%S')+'_'+secrets.token_hex(2)+'.zip'
                    result=export_package(folder,site,board,selection,folder.parent/'Exports'/name,check_stop=check_stop)
                    url=None
                else:
                    result=build_portal(folder.parent);token=secrets.token_urlsafe(24);app.READERS[token]=folder.parent.resolve();url=f'/reader/{token}/index.html'
                app.STATE.update(result='done',message='離線輸出完成：'+result['file'],output_file=result['file'],output_summary=result,index_path=result['file'] if action=='portal' else None,index_url=url)
            except app.DownloadStopped:app.STATE.update(result='stopped',message='離線輸出已停止，來源資料未變動。')
            except Exception as exc:app.STATE.update(result='failed',message='離線輸出失敗：'+str(exc))
            finally:app.STATE.update(running=False,phase='done')
        threading.Thread(target=work,daemon=True).start()
    return request.reply(202,json.dumps(dict(message='已開始離線輸出')))
