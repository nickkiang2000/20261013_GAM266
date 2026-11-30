"""HTTP and background jobs for digest backups; ordinary batches stay isolated."""
from pathlib import Path
from contextlib import closing
import json,sqlite3,secrets,time,threading
import digest_archive as store


def destination(app,data):
    site=data.get('site');board=data.get('board','')
    if site not in ('PTT','PTT2') or not app.valid_board(site,board):raise ValueError('精華區首版支援 PTT／PTT2')
    root=Path(data['folder']).expanduser()
    if not root.is_absolute():raise ValueError('請填寫備份完整路徑')
    return site,board,app.archive_destination(root.resolve(),site,board)


def handle(app,request,data):
    site,board,folder=destination(app,data)
    if request.path=='/digest/tree':
        nodes=[]
        if (folder/'articles.sqlite3').is_file():
            with closing(sqlite3.connect((folder/'articles.sqlite3').as_uri()+'?mode=ro',uri=True)) as db:nodes=store.entries(db,site,board)
        return request.reply(200,json.dumps(dict(nodes=nodes,folder=str(folder)),ensure_ascii=False))
    paths=store.parse_paths(data.get('paths',''))
    excluded=store.parse_paths(data.get('excluded_paths',''))
    if data.get('update_directory')=='on':
        data['backup_mode']='recheck';paths=[];excluded=[]
        data['action']='download' if data.get('all')=='on' else 'scan'
    if data.get('action')=='scan':data['update_directory']='on';data['backup_mode']='recheck'
    if any(not any(q==p or p.startswith(q+'-') for q in paths) for p in excluded) and data.get('all')!='on':raise ValueError('排除路徑必須位於下載範圍內')
    if data.get('action')=='download' and not paths and data.get('all')!='on':raise ValueError('請指定數字路徑，或明確勾選全部精華區')
    if data.get('action') not in ('root','scan','download'):raise ValueError('未知精華區操作')
    if data.get('backup_mode','fill') not in ('fill','recheck'):raise ValueError('未知下載方式')
    if not all(isinstance(data.get(k),str) and data[k] for k in ('user','password')):raise ValueError('請填寫帳號與密碼')
    with app.LOCK:
        if app.STATE['running']:return request.reply(409,json.dumps(dict(error='請等目前工作完成')))
        if app.active_rate_limits(from_disk=True).get(site):return request.reply(429,json.dumps(dict(error='站方限速仍生效，請稍後再試')))
        app.STATE.update(running=True,operation='digest',content_kind='digest',phase='prepare',message='正在啟動精華區備份…',
            result=None,folder=str(folder),task_id=secrets.token_urlsafe(12),saved=0,skipped=0,reused_local=0,
            unresolved=0,unavailable=0,scanned=0,batch_total=0,digest_nodes=[],digest_progress={},
            index_path=None,index_url=None,elapsed=0,issues=[],log_path=None,updated=0,exported=0,export_total=0,html_written=0,board_info_error=None,entrance_status=None,wait_until=None,wait_kind=None)
        app.STOP.clear()
        config=dict(data,site=site,board=board,folder=str(folder),paths=paths,excluded_paths=excluded)
        threading.Thread(target=work,args=(app,config),daemon=True).start()
    return request.reply(200,json.dumps(dict(folder=str(folder))))


def work(app,config):
    from board_session import BoardSession,StationRateLimit
    from digest_session import collect
    from local_state import JobLog
    import PyPtt
    db=api=job=None;started=time.monotonic();result='failed'
    site,board,folder=config['site'],config['board'],Path(config['folder'])
    changed=False;navigation_phase='login';web_units=set()
    def stop():
        if app.STOP.is_set():raise app.DownloadStopped()
    def event(name,**details):
        nonlocal changed,navigation_phase
        if name in ('digest_directory','digest_root_verified','digest_saved','digest_index_skeleton'):changed=True
        if name=='digest_navigation':
            navigation_phase=details['phase']
            app.STATE['message']={'enter_board':'正在進入看板並核對列表…','refresh_verified_board_list':'看板列表已辨識，正在完成重繪核對…','enter_digest':'正在按 z 進入精華區…'}.get(navigation_phase,navigation_phase)
        if job:job.event(name,**details)
        app.STATE['elapsed']=round(time.monotonic()-started)
        path=details.get('path','')
        if name=='digest_open':app.STATE['message']='精華區 '+path+' · '+details.get('title','')
        elif name=='digest_read':app.STATE['message']='精華區 '+path+' · '+details.get('title','')+'\n第 '+str(details['pass_no'])+'/2 次核對 · '+details['footer']
        elif name=='digest_rest':app.STATE['message']='精華區讀取暫停休息，稍後自動繼續…'
        elif name=='digest_saved':app.STATE['saved']+=1;app.STATE['updated']+=1
        elif name=='digest_index_skeleton':app.STATE['message']='最新索引已建立 '+str(details['count'])+' 項目錄骨架'
        elif name=='digest_reused':app.STATE['reused_local']+=1;app.STATE['skipped']+=1
        elif name in ('digest_failed','digest_restricted'):
            if name=='digest_restricted':app.STATE['unavailable']=app.STATE.get('unavailable',0)+1
            else:app.STATE['unresolved']+=1
            app.STATE['issues'].append(dict(index=path,stage='精華區',message=details.get('reason','')))
        if db and name not in ('digest_diagnostic','digest_read','digest_rest'):
            nodes=store.entries(db,site,board);app.STATE['digest_nodes']=nodes
            if name=='digest_directory':
                app.STATE['updated']+=details.get('changed_folders',0)
                app.STATE['skipped']+=details.get('unchanged_folders',0)
                parent='' if path=='根目錄' else path
                web_units.update(n['path'] for n in nodes if n['parent']==parent)
            elif name in ('digest_saved','digest_failed','digest_restricted'):web_units.add(path)
            app.STATE['scanned']=len(web_units)
            app.STATE['digest_offline_items']=sum(n['kind']=='directory' or n['kind']!='directory' and bool(store.body(db,site,board,n)) for n in nodes)
            app.STATE['digest_progress']=dict(current=path,discovered=len(nodes),saved=sum(n['status']=='saved' for n in nodes),
                directories=sum(n['kind']=='directory' for n in nodes),restricted=sum(n['status']=='restricted' for n in nodes),
                failed=sum(n['status']=='failed' for n in nodes))
    try:
        folder.mkdir(parents=True,exist_ok=True);db=app.database(folder);store.schema(db);db.commit()
        app.STATE['local_count']=len(store.entries(db,site,board));app.STATE['scanned']=0;app.STATE['digest_offline_items']=store.offline_items(db,site,board)
        app.STATE.setdefault('skipped',0)
        job=JobLog();app.STATE['log_path']=str(job.path)
        job.event('start',version=app.APP_VERSION,site=site,board=board,operation='digest',action=config['action'],paths=config['paths'],excluded_paths=config.get('excluded_paths',[]))
        app.STATE['message']='正在登入 '+site+'…'
        api=PyPtt.API(host=getattr(PyPtt.HOST,app.SITES[site]),log_level=PyPtt.LogLevel.SILENT,check_update=False,verify_ssl=True,screen_height=24)
        session=BoardSession(api,persistent_terminal=True);session.check_stop=stop
        api.login(config.pop('user'),config.pop('password'),kick_other_session=False)
        app.STATE['phase']='digest'
        collect(session,db,site,board,config['paths'],config['action']=='download',stop,event,config.get('backup_mode')=='recheck',root_only=config['action']=='root',update_directory=config.get('update_directory')=='on',excluded_paths=config.get('excluded_paths',[]))
        result='pending' if app.STATE['unresolved'] or app.STATE.get('unavailable') else 'done'
        app.STATE['message']='精華區'+('入口／根目錄核對完成（未讀索引、未進入子目錄、未下載正文）' if config['action']=='root' else '目錄盤點完成（索引正文已備份，其餘正文未下載）' if config['action']=='scan' else '指定範圍備份完成')
        if app.STATE['unresolved'] or app.STATE.get('unavailable'):app.STATE['message']+='；有無權限或下載待查項目，請查看目錄標示。'
    except app.DownloadStopped:
        result='stopped';app.STATE['message']='已停止，精華區已確認的目錄及正文進度保留；用相同路徑再次開始即可續傳。'
    except Exception as exc:
        if isinstance(exc,StationRateLimit):
            app.record_rate_limit(site,exc.details,job);result='rate_limited'
        app.STATE['message']='精華區未完成：'+(str(exc) or type(exc).__name__)
        if job:job.event('digest_failure_context',phase=navigation_phase,error=type(exc).__name__)
        if job:job.error('digest',exc)
    finally:
        config.clear()
        if api:
            try:api.connect_core.close()
            except Exception:pass
        if db and not changed:
            if job:job.event('digest_export_skipped',reason='no_verified_directory_or_body_changed')
        if db and changed:
            try:
                import archive
                app.STATE['phase']='export'
                # The exporter owns the output lock; digest pages and indexes are
                # written there. Existing ordinary article HTML stays untouched.
                stats={}
                count=archive.export_html(db,folder,index_only=True,stats=stats)
                nodes=store.entries(db,site,board)
                app.STATE['digest_offline_items']=sum(n['kind']=='directory' or n['kind']!='directory' and bool(store.body(db,site,board,n)) for n in nodes)
                app.STATE.update(exported=count,html_written=stats.get('written',0))
                token=secrets.token_urlsafe(24);app.READERS[token]=folder.resolve()
                app.STATE.update(index_path=str(folder/'index.html'),index_url=f'/reader/{token}/index.html')
                event('digest_export')
            except Exception as exc:
                result='failed';app.STATE['message']+='；離線輸出失敗：'+str(exc)
                if job:job.error('digest_export',exc)
        if db:db.close()
        app.STATE.update(running=False,phase='done',result=result,elapsed=round(time.monotonic()-started))
        if job:job.event('finish',result=result,elapsed=app.STATE['elapsed'],digest_progress=app.STATE.get('digest_progress'),saved=app.STATE['saved'],unresolved=app.STATE['unresolved'])
