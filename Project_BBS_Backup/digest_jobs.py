"""HTTP and background jobs for digest backups; ordinary batches stay isolated."""
from pathlib import Path
from contextlib import closing
import json,sqlite3,secrets,time,threading
import digest_archive as store
import continuation


def destination(app,data):
    site=data.get('site');board=data.get('board','')
    if site not in app.SITES or not app.valid_board(site,board):raise ValueError('精華區站名或看板格式不正確')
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
    if request.path=='/digest/annotate':
        items=data.get('items',[dict(path=data.get('path'),fingerprint=data.get('fingerprint'))])
        if not isinstance(items,list) or not items or any(not isinstance(item,dict) or not isinstance(item.get('path'),str) or not isinstance(item.get('fingerprint'),str) for item in items):
            raise ValueError('請選擇要確認為純標題的項目')
        confirmations=list(dict.fromkeys((item['path'],item['fingerprint']) for item in items))
        with app.LOCK:
            if app.STATE['running']:return request.reply(409,json.dumps(dict(error='請等目前工作完成'),ensure_ascii=False))
            if not (folder/'articles.sqlite3').is_file():raise ValueError('找不到本機備份')
            with closing(sqlite3.connect((folder/'articles.sqlite3').as_uri()+'?mode=ro',uri=True)) as db:
                try:store.title_confirmation_targets(db,site,board,confirmations)
                except ValueError as exc:return request.reply(400,json.dumps(dict(error=str(exc)),ensure_ascii=False))
            app.STATE.update(running=True,operation='digest',content_kind='digest_refresh',phase='prepare',message='正在以離線內容重整確認僅標題項目…',
                folder=str(folder),result=None,task_id=secrets.token_urlsafe(12),issues=[],saved=0,updated=0,unresolved=0,unavailable=0,
                index_path=None,index_url=None,log_path=None,digest_action=None,digest_nodes=[],digest_revision=0,digest_tree_delta=None,
                digest_context=dict(site=site,board=board,folder=data['folder']),digest_progress={},digest_last_failed_path=None,digest_last_failed_reason=None,digest_last_failed_targets=[])
            app.STOP.clear()
            threading.Thread(target=app.export_existing,args=(folder,'digest',site,board),kwargs=dict(confirmations=confirmations),daemon=True).start()
        return request.reply(202,json.dumps(dict(message='已啟動離線內容重整，完成後自動更新僅標題狀態')))
    continuation_id=None
    if data.get('mode') == 'continue':
        task_id=data.get('continuation_id')
        saved=continuation.pending(folder,site,board,'digest',task_id) if task_id else None
        if not saved:return request.reply(409,json.dumps(dict(error='找不到相符的接續任務，請重新查詢。'),ensure_ascii=False))
        continuation_id=saved['id']
        current={k:data[k] for k in ('user','password','folder') if k in data}
        data={**saved['config'],**current,'action':'download'}
        data['paths']=','.join(data.get('paths',[]));data['excluded_paths']=','.join(data.get('excluded_paths',[]))
    if data.get('backup_mode') == 'metadata':
        data.update(action='scan', paths='', excluded_paths='', all='', update_directory='on', backup_mode='recheck')
    paths,inline_excluded=store.parse_selection(data.get('paths',''))
    excluded=store.parse_paths(','.join(inline_excluded+store.parse_paths(data.get('excluded_paths',''))))
    if data.get('update_directory')=='on':
        data['backup_mode']='recheck';paths=[];excluded=[]
        data['action']='download' if data.get('all')=='on' else 'scan'
    if data.get('action')=='scan':data['update_directory']='on';data['backup_mode']='recheck'
    if any(not any(q==p or p.startswith(q+'-') for q in paths) for p in excluded) and data.get('all')!='on':raise ValueError('排除路徑必須位於下載範圍內')
    if data.get('action')=='download' and not paths and data.get('all')!='on':raise ValueError('請指定數字路徑')
    if data.get('action') not in ('root','scan','download'):raise ValueError('未知精華區操作')
    if data.get('backup_mode','fill') not in ('fill','recheck'):raise ValueError('未知下載方式')
    if not all(isinstance(data.get(k),str) and data[k] for k in ('user','password')):raise ValueError('請填寫帳號與密碼')
    with app.LOCK:
        if app.STATE['running']:return request.reply(409,json.dumps(dict(error='請等目前工作完成')))
        if app.active_rate_limits(from_disk=True).get(site):return request.reply(429,json.dumps(dict(error='站方限速仍生效，請稍後再試')))
        if data['action']=='download' and not continuation_id:
            tasks=continuation.pending_all(folder,site,board,'digest')
            replace_id=data.get('replace_continuation_id')
            error=continuation.creation_error(tasks,replace_id)
            if error:return request.reply(409,json.dumps(dict(error=error,replace_tasks=tasks if replace_id is None else None),ensure_ascii=False))
        app.STATE.update(running=True,operation='digest',content_kind='digest',phase='prepare',message='正在啟動精華區備份…',
            digest_continuation_id=continuation_id,
            digest_action=data.get('action'),digest_last_failed_path=None,digest_last_failed_reason=None,digest_last_failed_targets=[],result=None,folder=str(folder),task_id=secrets.token_urlsafe(12),saved=0,skipped=0,reused_local=0,
            unresolved=0,unavailable=0,scanned=0,batch_total=0,digest_nodes=[],digest_revision=0,digest_context=dict(site=site,board=board,folder=data['folder']),digest_progress={},
            index_path=None,index_url=None,elapsed=0,issues=[],log_path=None,updated=0,exported=0,export_total=0,html_written=0,board_info_error=None,entrance_status=None,wait_until=None,wait_kind=None)
        app.STATE.update(export_stage='prepare',export_stage_started=time.monotonic(),export_timings={},digest_exported=0,digest_export_total=0,portal_warning=None)
        app.STOP.clear()
        config=dict(data,site=site,board=board,folder=str(folder),paths=paths,excluded_paths=excluded,continuation_id=continuation_id)
        threading.Thread(target=work,args=(app,config),daemon=True).start()
    return request.reply(200,json.dumps(dict(folder=str(folder))))


def work(app,config):
    from board_session import BoardSession,StationRateLimit
    from digest_session import collect
    from local_state import JobLog
    import PyPtt
    cursor=None
    db=api=job=None;started=time.monotonic();result='failed'
    site,board,folder=config['site'],config['board'],Path(config['folder'])
    changed=False;navigation_phase='login';web_units=set()
    def stop():
        if app.STOP.is_set():raise app.DownloadStopped()
    last_tree_refresh=float('-inf')
    def publish_tree():
        nonlocal last_tree_refresh
        nodes=store.entries(db,site,board)
        base=str(app.STATE.get('task_id',''))+':'+str(app.STATE.get('digest_revision',''))
        previous={n['path']:n for n in app.STATE.get('digest_nodes',[])}
        latest={n['path']:n for n in nodes}
        delta=dict(base=base,changed=[n for path,n in latest.items() if previous.get(path)!=n],
                   removed=[path for path in previous if path not in latest])
        app.STATE.update(digest_nodes=nodes,digest_tree_delta=delta,digest_revision=app.STATE.get('digest_revision',0)+1,
                         digest_offline_items=store.offline_items(db,site,board,nodes=nodes))
        progress=app.STATE.setdefault('digest_progress',{})
        progress.update(discovered=len(nodes),saved=sum(n['status']=='saved' for n in nodes),
                        directories=sum(n['kind']=='directory' for n in nodes),
                        restricted=sum(n['status']=='restricted' for n in nodes),
                        failed=sum(n['status']=='failed' for n in nodes))
        last_tree_refresh=time.monotonic()

    def event(name,**details):
        nonlocal changed,navigation_phase
        if name in ('digest_directory','digest_root_verified','digest_saved','digest_empty','digest_index_skeleton'):changed=True
        if name=='digest_navigation':
            navigation_phase=details['phase']
            app.STATE['message']={'enter_board':'正在進入看板並核對列表…','refresh_verified_board_list':'看板列表已辨識，正在完成重繪核對…','enter_digest':'正在按 z 進入精華區…'}.get(navigation_phase,navigation_phase)
        if job:job.event(name,**details)
        app.STATE['elapsed']=round(time.monotonic()-started)
        path=details.get('path','')
        if name=='digest_open':app.STATE['message']='精華區 '+path+' · '+details.get('title','')
        elif name=='ccns_wait_slow':app.STATE['message']='CCNS 回應較慢，繼續等待畫面…（已等候 '+str(details['seconds'])+' 秒）'
        elif name=='ccns_wait_recovered':app.STATE['message']='CCNS 已回應，繼續核對目錄／文章…'
        elif name=='digest_read':app.STATE['message']='精華區 '+path+' · '+details.get('title','')+'\n第 '+str(details['pass_no'])+' 次讀取 · '+details['footer']
        elif name=='digest_index_resume':app.STATE['message']='精華區 '+path+' · '+details['message']
        elif name=='digest_rest':app.STATE['message']='精華區讀取暫停休息，稍後自動繼續…'
        elif name=='digest_saved':
            app.STATE['saved']+=1;app.STATE['updated']+=1
            app.STATE['message']='精華區 '+path+' · '+details.get('title','')+' · 已保存正文'
        elif name=='digest_index_skeleton':app.STATE['digest_index_updated']=True;app.STATE['message']='最新索引已更新 '+str(details['count'])+' 項清單；子目錄於下載時核對'
        elif name=='digest_index_unparsed':
            app.STATE['unresolved']+=1;app.STATE['issues'].append(dict(index=path,stage='精華區索引',message=details['reason']))
        elif name=='digest_retry':app.STATE['message']='精華區 '+path+' · '+details['reason']
        elif name=='digest_empty':
            app.STATE['digest_empty_count']+=1
            app.STATE['message']='精華區 '+path+' · '+details.get('title','')+' · 僅標題／無正文'
        elif name=='digest_reused':
            app.STATE['reused_local']+=1;app.STATE['skipped']+=1
            app.STATE['message']='精華區 '+path+' · 沿用本地正文'
        elif name=='digest_directory_start':
            app.STATE['message']='正在盤點精華區 '+path
        elif name in ('digest_failed','digest_restricted','digest_deferred'):
            if name=='digest_restricted':app.STATE['unavailable']=app.STATE.get('unavailable',0)+1
            else:
                app.STATE['unresolved']+=1;app.STATE['digest_last_failed_path']=path;app.STATE['digest_last_failed_reason']=details.get('reason','');app.STATE['digest_last_failed_targets']=details.get('requested_targets') or [path]
                if details.get('stage')=='directory_navigation':
                    targets=details.get('requested_targets') or []
                    app.STATE['message']='尚未確認進入目錄 '+path+'：'+details.get('reason','')+('；尚未抵達指定文章：'+', '.join(targets) if targets else '')
            app.STATE['issues'].append(dict(index=path,stage='精華區',message=details.get('reason','')))
        if db and name in ('digest_directory','digest_root_verified','digest_saved','digest_empty','digest_failed','digest_restricted','digest_index_skeleton','digest_deferred','digest_export','digest_reused'):
            if name=='digest_directory':
                parent='' if path=='根目錄' else path
                web_units.update(f'{parent}-{i}' if parent else str(i) for i in range(1,details['count']+1))
            elif name in ('digest_saved','digest_empty') or name in ('digest_failed','digest_restricted') and details.get('read_performed',True):
                web_units.add(path)
            app.STATE['scanned']=len(web_units)
            app.STATE.setdefault('digest_progress',{})['current']=path
            if name in ('digest_index_skeleton','digest_export') or time.monotonic()-last_tree_refresh>=8:
                publish_tree()
    try:
        folder.mkdir(parents=True,exist_ok=True);db=app.database(folder);store.schema(db);db.commit()
        initial_nodes=store.entries(db,site,board);app.STATE.update(digest_nodes=initial_nodes,digest_revision=1)
        app.STATE['local_count']=len(initial_nodes);app.STATE['scanned']=0;app.STATE['digest_offline_items']=store.offline_items(db,site,board)
        app.STATE.update(digest_index_updated=False,digest_empty_count=0)
        app.STATE.setdefault('skipped',0)
        job=JobLog();app.STATE['log_path']=str(job.path)
        job.event('start',version=app.APP_VERSION,site=site,board=board,operation='digest',action=config['action'],paths=config['paths'],excluded_paths=config.get('excluded_paths',[]),resumed=bool(config.get('continuation_id')))
        app.STATE['message']='正在登入 '+site+'…'
        if site=='CCNS':
            from ccns_session import CCNSSession
            api=session=CCNSSession(check_stop=stop,event=event)
        else:
            api=PyPtt.API(host=getattr(PyPtt.HOST,app.SITES[site]),log_level=PyPtt.LogLevel.SILENT,check_update=False,verify_ssl=True,screen_height=24)
            session=BoardSession(api,persistent_terminal=True);session.check_stop=stop
        api.login(config.pop('user'),config.pop('password'),kick_other_session=False)
        stop()
        if config['action']=='download':
            cursor=continuation.Cursor(db,site,board,'digest',config,task_id=config.get('continuation_id'),replace_id=config.get('replace_continuation_id'))
            app.STATE['digest_continuation_id']=cursor.id
        app.STATE['phase']='digest'
        collect(session,db,site,board,config['paths'],config['action']=='download',stop,event,config.get('backup_mode')=='recheck',root_only=config['action']=='root',update_directory=config.get('update_directory')=='on',excluded_paths=config.get('excluded_paths',[]),cursor=cursor)
        if cursor:cursor.finish()
        result='pending' if app.STATE['unresolved'] or app.STATE.get('unavailable') else 'done'
        if site=='CCNS' and config['action']=='scan' and not app.STATE['digest_index_updated']:result='pending'
        app.STATE['message']='精華區'+('入口／根目錄核對完成（未讀索引、未進入子目錄、未下載正文）' if config['action']=='root' else (('索引清單更新完成（未巡訪子目錄；下載時再核對）' if app.STATE['digest_index_updated'] else '索引清單尚未更新完成，既有目錄保留') if site=='CCNS' else '目錄盤點完成（索引正文已備份，其餘正文未下載）') if config['action']=='scan' else '指定範圍備份完成')
        if app.STATE['unresolved'] or app.STATE.get('unavailable'):app.STATE['message']+='；有無權限或下載待查項目，請查看目錄標示。'
        if config.get('continuation_id'):app.STATE['message']+='；先前已處理的待查項目未重試，可從待查清單選擇後登入新下載。'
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
                result_stats=store.refresh_offline(db,folder,site,board,progress=app.digest_export_progress)
                app.STATE.update(result_stats)
                app.publish_library_portal(folder,job)
                token=secrets.token_urlsafe(24);app.READERS[token]=folder.resolve()
                app.STATE.update(index_path=str(folder/'index.html'),index_url=f'/reader/{token}/index.html')
                event('digest_export')
            except Exception as exc:
                result='failed';app.STATE['message']+='；離線輸出失敗：'+str(exc)
                if job:job.error('digest_export',exc)
        if db:
            try:publish_tree()
            except Exception as exc:
                if job:job.error('digest_status_snapshot',exc)
            finally:db.close()
        app.STATE.update(running=False,phase='done',result=result,elapsed=round(time.monotonic()-started))
        if job:job.event('finish',result=result,elapsed=app.STATE['elapsed'],digest_progress=app.STATE.get('digest_progress'),saved=app.STATE['saved'],unresolved=app.STATE['unresolved'],last_failed_path=app.STATE.get('digest_last_failed_path'),last_failed_reason=app.STATE.get('digest_last_failed_reason'),last_failed_targets=app.STATE.get('digest_last_failed_targets'))
