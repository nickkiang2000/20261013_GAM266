"""PTT/PTT2 digest traversal. Unknown screens never receive guessed keys."""
import json,re,time,base64
from pathlib import Path
from itertools import zip_longest
from types import SimpleNamespace
from PyPtt import command,connect_core,screens,exceptions
from article_frame import ArticleFrame, BlankScreenControls
from ansi_capture import ColorScreen,CapturedLine,NumberedArticle,fold_numbered_rows
from board_session import BoardNavigationError
import digest_archive as store

PAGE_DOWN='\x1b[6~'
HOME='\x1b[1~'
END='\x1b[4~'
def restricted_marker(node):
    return node.get('marker') in ('X',')')


DENIED=re.compile(r'權限不足|沒有權限|無權限|僅限.*(?:板主|版主|成員)|限.*(?:板主|版主).*進入|非.*成員.*(?:進入|閱讀)|不允許.*(?:進入|閱讀)')


def directory_checks(screen,board):
    rows=screen.splitlines();heading=columns=None
    for i,row in enumerate(rows[:5]):
        if re.search(r'【\s*精\s*華\s*文\s*章\s*】',row) and re.search(r'看板\s*《\s*'+re.escape(board)+r'\s*》',row,re.I):
            heading=i;break
    command_ok=False
    if heading is not None:
        for i in range(heading+1,min(heading+6,len(rows))):
            compact=re.sub(r'\s+','',rows[i])
            command_ok |= '讀取資料' in compact
            if compact.startswith('編號標題') and '編選' in compact and '日期' in compact:
                columns=i;break
    footer=next((r.strip() for r in reversed(rows) if r.strip()),'')
    return dict(heading=heading is not None,command=command_ok,columns=columns is not None,
        footer=bool(re.search(r'精華管理|精華文章|精華列表',footer) and '離開' in footer and '說明' in footer),
        heading_row=heading,columns_row=columns)


def directory(screen,board):
    checks=directory_checks(screen,board)
    return all(checks[k] for k in ('heading','command','columns','footer'))


def listing(screen,board,parent='',cursor='>'):
    if not directory(screen,board):raise BoardNavigationError('精華區目錄畫面尚未通過辨識')
    result=[]
    for row in screen.splitlines()[directory_checks(screen,board)['columns_row']+1:]:
        m=re.match(r'^\s*(?:'+re.escape(cursor)+r'\s*)?(\d+)\s*([X)]|\.)?\s*([◆◇◎])\s*(.*?)\s+(\S+)\s+\[(\d{2}/\d{2}/\d{2})\]\s*$',row)
        if not m:
            if re.match(r'^\s*(?:'+re.escape(cursor)+r'\s*)?\d+\s*[X).]?',row):raise BoardNavigationError('精華區項目欄位不完整，未略過該列')
            continue
        ordinal=int(m[1])
        if not 1<=ordinal<=100000:raise BoardNavigationError('目錄編號超過支援範圍')
        kind={'◆':'directory','◇':'article','◎':'index'}[m[3]]
        result.append(dict(path=(parent+'-' if parent else '')+str(ordinal),parent=parent,ordinal=ordinal,
            kind=kind,title=m[4].strip(),marker=m[2] if m[2] in ('X',')') else '',editor=m[5],source_date=m[6]))
    if len({n['ordinal'] for n in result})!=len(result):raise BoardNavigationError('目錄編號重複')
    return result


def bound_board_header(screen,board):
    rows=screen.splitlines()
    return bool(len(rows)>=2 and re.match(r'^\s*【\s*板主',rows[0])
        and re.search(r'看板\s*《\s*'+re.escape(board)+r'\s*》',rows[0],re.I)
        and '[i]' in rows[1] and '閱讀' in rows[1] and not screens.in_board_setting(screen))


def reader(screen):
    footer=next((r for r in reversed(screen.splitlines()) if r.strip()),'')
    return bool(re.match(r'^\s*瀏覽\s+第\s*\d+(?:\s*/\s*\d+)?\s*頁\s*\(\s*\d+%\s*\)',footer) and re.search(r'目前顯示.*第\s*\d+\s*~\s*\d+\s*行',footer))


def normalize_digest_page(rows,styled,footer,*,header_offset=False):
    """Reconcile PTT source extents with viewer padding and known wrap glyphs.

    Screen whitespace is removable only beyond the declared source extent and
    without painted background. Ordinary text and backgrounds are never cut.
    """
    match=re.search(r'第\s*(\d+)\s*~\s*(\d+)\s*行',footer)
    if not match:return rows,styled,footer
    first,last=map(int,match.groups());count=last-first+1
    if header_offset and (first==1 or (count<len(rows) and any(row.strip() for row in rows[count:]))):
        last+=1;count+=1
        footer=footer[:match.start(2)]+str(last)+footer[match.end(2):]
    folded=fold_numbered_rows(rows,styled,first,count,{},near_edge=True)
    if folded is not None and folded[1] is None and len(folded[0])==count:
        styled=folded[0];rows=[str(line) for line in styled]
    def padding(line):
        return not line.strip() and not any(token.startswith('b') for _,style in line.color_runs for token in style)
    while len(rows)>count and padding(styled[-1]):
        rows=rows[:-1];styled=styled[:-1]
    return rows,styled,footer


class DigestSession:
    def __init__(self,session,board,check_stop,event):
        self.session=session;self.core=session.connect_core;self.board=board;self.stop=check_stop;self.event=event
        self.footer_style_reported=False
        self.stream=self.core._stream_screen;self.buffers={};self.frames={};self.renderers={};self.path='';self.screen='';self.packed=None;self.commands=0;self.controls={};self.observed_screens={}
    def install(self):self.core._stream_screen=self.capture
    def restore(self):self.core._stream_screen=self.stream
    def capture(self,encoding,chunk):
        buf=self.buffers.setdefault(encoding,bytearray())
        if len(buf)+len(chunk)>2_000_000:raise BoardNavigationError('精華區單次回應超過限制')
        buf.extend(chunk);self.frames.setdefault(encoding,ArticleFrame()).feed(chunk)
        filtered=self.controls.setdefault(encoding,BlankScreenControls()).feed(chunk)
        screen=self.stream(encoding,filtered)
        if isinstance(screen,str):self.observed_screens[encoding]=screen
        return screen
    def send(self,key,accept):
        self.stop();self.commands+=1
        self.buffers={};self.frames={};self.controls={};self.observed_screens={};owner=self
        class Target(connect_core.TargetUnit):
            def __init__(self):super().__init__(screens.Target.AnyKey,break_detect=True)
            def is_match(self,text,cursor):
                frame=owner.frames.get(owner.core.current_encoding)
                return bool(frame and frame.ready() and accept(text))
        try:
            result=self.core.send(key,[Target()],refresh=False,screen_timeout=12)
            if result<0:raise BoardNavigationError('精華區回應逾時或格式未知；已保留進度')
            self.screen=self.session._screen();encoding=self.core.current_encoding
            terminal=getattr(self.session,'terminal_state',None)
            if terminal is not None:
                colored=terminal.snapshot(encoding)
            else:
                renderer=self.renderers.setdefault(encoding,ColorScreen(self.core.config.screen_height))
                raw=bytes(self.buffers.get(encoding,b''));colored=renderer.replay(raw,encoding)
            if '\n'.join(map(str,colored))!=self.screen:
                if self.is_dir(self.screen):
                    # Directory titles, ordinals, kinds and permissions come
                    # from the verified SDK text. Menu styles are not archived
                    # as article colors and cannot block metadata inventory.
                    self.packed=None
                    self.diagnostic('directory_style_mismatch')
                    self.event('digest_directory_style_unverified',path=self.path)
                    return self.screen
                rows=self.screen.split('\n');styled=[str(line) for line in colored]
                footer=max((i for i,row in enumerate(rows) if row.strip()),default=-1)
                if not reader(self.screen) or len(rows)!=len(styled) or footer<0 or rows[:footer]!=styled[:footer]:
                    raise BoardNavigationError('精華文章正文文字與配色重播不一致')
                # The reader control bar is not an article source line. Keep
                # strict equality for every archived row, excluding only it.
                if not self.footer_style_reported:
                    self.diagnostic('reader_footer_style_mismatch')
                    self.event('digest_reader_footer_style_unverified',path=self.path)
                    self.footer_style_reported=True
            self.packed=[CapturedLine(str(line),tuple(line.runs()),tuple(line.specified)) for line in colored]
            return self.screen
        except Exception:
            self.diagnostic(key);raise
    def diagnostic(self,key):
        from local_state import LOG_DIRECTORY
        folder=Path(LOG_DIRECTORY)/'digest-diagnostics';folder.mkdir(parents=True,exist_ok=True)
        path=folder/(str(time.time_ns())+'.json')
        screen=self.observed_screens.get(getattr(self.core,'current_encoding',None),self.session._screen())
        decoded=[]
        for encoding,raw in self.buffers.items():
            try:text=bytes(raw).decode(encoding,errors='replace')
            except LookupError:continue
            decoded.append(re.sub(r'\x1b(?:\[[0-?]*[ -/]*[@-~]|.)','',text))
        login=re.compile(r'請輸入[^\n]*(?:代號|帳號|密碼)|password\s*:|login\s*:|密碼不正確',re.I)
        def context(text):
            compact=re.sub(r'\s+','',text)
            return bool(('精華文章' in compact and self.board.casefold() in compact.casefold())
                or ('精華管理' in compact and '讀取資料' in compact and self.board.casefold() in compact.casefold())
                or (self.board.casefold() in compact.casefold() and '看板' in compact and '板主' in compact and '閱讀' in compact and '[i]' in compact)
                or reader(text) or DENIED.search(text))
        terminal=getattr(self.session,'terminal_state',None)
        colored_screen='\n'.join(map(str,terminal.snapshot(self.core.current_encoding))) if terminal is not None else ''
        blocked=any(login.search(text) for text in [screen,colored_screen]+decoded)
        known=not blocked and any(context(text) for text in [screen]+decoded)
        checks=directory_checks(screen,self.board)
        payload=dict(terminal_state=getattr(self.session,'terminal_state',None).diagnostics() if getattr(self.session,'terminal_state',None) is not None else None,board=self.board,path=self.path,key=key,screen=screen if known else '',screen_omitted=not known,
            colored_screen=colored_screen if known else '',
            color_difference_rows=[i for i,(a,b) in enumerate(zip_longest(screen.split('\n'),colored_screen.split('\n'),fillvalue='')) if a!=b] if known and colored_screen else [],
            omission_reason='login_prompt' if blocked else 'unrecognized_context' if not known else None,
            height=self.core.config.screen_height,encoding=getattr(self.core,'current_encoding',None),checks=checks,
            byte_counts={k:len(v) for k,v in self.buffers.items()},
            frames={k:v.diagnostics() for k,v in self.frames.items()},
            controls={k:dict(removed=v.removed,unsupported=v.unhandled) for k,v in self.controls.items()},
            parser_bailed={k:bool(getattr(v,'_bailed',False)) for k,v in getattr(self.core,'_stream_parsers',{}).items()},
            raw={k:base64.b64encode(v).decode() for k,v in self.buffers.items()} if known else {})
        path.write_text(json.dumps(payload,ensure_ascii=False),encoding='utf-8')
        self.event('digest_diagnostic',path=str(path),numeric_path=self.path,byte_counts=payload['byte_counts'],checks=checks,omission_reason=payload['omission_reason'])
    def is_dir(self,text):return directory(text,self.board)
    def start(self):
        # Attach after login but before board navigation, so entering the board
        # is covered by the same terminal-control handling and diagnostics.
        if getattr(self.session,'terminal_state',None) is not None:self.session.activate_terminal_state()
        self.install()
        self.event('digest_navigation',phase='enter_board')
        try:
            try:
                self.session._enter(self.board)
            except exceptions.ConnectionClosed:
                # The shared reader calls a silent receive-only timeout a
                # ConnectionClosed. A bound, read-only board list permits one
                # harmless Ctrl-L to finish its redraw; no unknown-screen retry.
                quiet=bool(getattr(self.core,'last_timeout_was_silent',False))
                matches=getattr(self.session,'_matches_board_list',None)
                current=self.session._screen()
                bound=(callable(matches) and matches(self.board,current)) or bound_board_header(current,self.board)
                if not quiet or not bound:raise
                self.event('digest_navigation',phase='refresh_verified_board_list')
                self.session._checked_send(command.refresh,self.session._list_targets(self.board),refresh=False)
                self.session._require_list(self.board)
                self.session.board=self.board
                self.event('digest_board_list_recovered',method='single_ctrl_l_after_silent_wait')
        except Exception:
            self.diagnostic('enter_board');raise
        self.event('digest_navigation',phase='enter_digest')
        self.send('z',self.is_dir);self.path='' 
        self.event('digest_entry_verified',board=self.board,checks=directory_checks(self.screen,self.board),
            encoding=self.core.current_encoding,byte_counts={k:len(v) for k,v in self.buffers.items()},
            controls={k:dict(removed=v.removed,unsupported=v.unhandled) for k,v in self.controls.items()})
    def scan(self,parent):
        # Read the final page first to establish an end bound, then verify every
        # ordinal from the first page. Missing numbers never mean completion.
        self.send(END+command.refresh,self.is_dir)
        last=listing(self.screen,self.board,parent,self.session.cursor)
        maximum=max((n['ordinal'] for n in last),default=0)
        self.send(HOME+command.refresh,self.is_dir)
        found={}
        for _ in range(10000):
            self.stop();page=listing(self.screen,self.board,parent,self.session.cursor)
            old=len(found)
            for n in page:
                if n['ordinal'] in found and found[n['ordinal']]!=n:raise BoardNavigationError('盤點途中目錄內容變動')
                found[n['ordinal']]=n
            if maximum==0:
                if page:raise BoardNavigationError('目錄尾端與首頁不一致')
                return []
            if max(found,default=0)>=maximum:
                if sorted(found)!=list(range(1,maximum+1)):raise BoardNavigationError('目錄未完整盤點，仍有缺號')
                return [found[i] for i in sorted(found)]
            if len(found)==old:raise BoardNavigationError('目錄翻頁未前進')
            self.send(PAGE_DOWN+command.refresh,self.is_dir)
        raise BoardNavigationError('目錄頁數超過限制')
    def open(self,node):
        root_index=node['parent']=='' and node['kind']=='index'
        if not root_index:
            # Select the requested ordinal before opening it.
            self.send(str(node['ordinal'])+command.enter+command.refresh,self.is_dir)
        elif not self.is_dir(self.screen):
            raise BoardNavigationError('必須從精華區根目錄取得最新索引')
        selected=listing(self.screen,self.board,node['parent'],self.session.cursor)
        actual=next((n for n in selected if n['ordinal']==node['ordinal']),None)
        if not actual or store.fingerprint(actual)!=node['fingerprint']:raise BoardNavigationError('數字路徑已變更，請更新目錄')
        if not root_index:
            cursor=re.escape(self.session.cursor)
            if not re.search(r'^\s*'+cursor+r'\s*'+str(node['ordinal'])+r'\s*[X).]?\s*[◆◇◎]',self.screen,re.M):raise BoardNavigationError('精華區選取位置不符')
        self.path=node['path']
        # i generates/opens the latest PTT/PTT2 index; it is not a folder.
        origin=self.screen
        try:
            self.send('i' if root_index else command.right,
                lambda s:self.is_dir(s) or reader(s) or (not reader(s) and bool(DENIED.search(s))))
        except BoardNavigationError as exc:
            current=self.session._screen()
            if not root_index and self.is_dir(current) and current==origin:
                self.screen=current
                if restricted_marker(node):return 'restricted','目前帳號無法進入受限項目；已確認仍停在原目錄'
                exc.confirmed_original_directory=True
            raise
        if not root_index and self.is_dir(self.screen) and self.screen==origin and restricted_marker(node):
            return 'restricted','目前帳號無法進入受限項目；已確認仍停在原目錄'
        if not self.is_dir(self.screen) and not reader(self.screen) and DENIED.search(self.screen):
            reason='目前登入帳號無權限：'+next((r.strip() for r in self.screen.splitlines() if DENIED.search(r)),'')
            if not re.search(r'任意鍵|繼續',self.screen):raise BoardNavigationError(reason+'；無法確認返回方式')
            self.send(command.space,self.is_dir)
            return 'restricted',reason
        if node['kind']=='directory':
            if not self.is_dir(self.screen) or node['title'] not in self.screen.splitlines()[0]:raise BoardNavigationError('未抵達預期子目錄')
            return 'directory',''
        if not reader(self.screen):raise BoardNavigationError('未抵達預期精華文章')
        return 'article',''
    def back(self,parent_title=None):
        self.send(command.left,self.is_dir)
        if parent_title:
            def title(text):
                # SGR cursor positions and padding may differ after a redraw.
                text=text.split('看板',1)[0].replace('【精華文章】','').replace('◆','')
                return re.sub(r'\s+','',text)
            if title(parent_title)!=title(self.screen.splitlines()[0]):
                raise BoardNavigationError('未返回預期父目錄')
    def read_pass(self,node,pass_no=1):
        collector=NumberedArticle(page_mode=True,allow_wrapping=True)
        previous=None;header_offset=False;evidence=[];evidence_bytes=0
        for _ in range(20000):
            self.stop();rows=self.screen.splitlines()
            footer_index=max(i for i,r in enumerate(rows) if r.strip())
            footer=rows[footer_index]
            self.event('digest_read',path=node['path'],title=node['title'],pass_no=pass_no,footer=footer.strip())
            span=re.search(r'第\s*(\d+)\s*~\s*(\d+)\s*行',footer)
            # PTT's initial top-of-file viewport reports 0~23 for 23 rows.
            # Accept this single, exact first-screen convention; subsequent
            # source ranges and page overlaps still have to reconcile.
            if span and span[1]=='0':
                if collector.seen or int(span[2])!=footer_index or not re.search(r'第\s*1(?:\s*/\s*\d+)?\s*頁',footer):
                    raise ValueError('無法核對精華文章的第 0 行首屏')
                footer=footer[:span.start(1)]+'1'+footer[span.end(1):]
            at_end=bool(re.search(r'\(\s*100%\s*\)',footer))
            body_rows=rows[:footer_index];body_styles=self.packed[:footer_index]
            if collector.seen==0 and node['kind']!='index' and span:
                count=int(span[2])-max(1,int(span[1]))+1
                visible=max((i+1 for i,row in enumerate(body_rows) if row.strip()),default=0)
                standard_header=bool(re.search(r'作者\s+\w+',body_rows[0]) and any('時間' in r for r in body_rows[:4]))
                header_offset=standard_header and (visible==count+1 or (not at_end and len(body_rows)==count+1))
            body_rows,body_styles,footer=normalize_digest_page(body_rows,body_styles,footer,header_offset=header_offset)
            # First-screen PTT extents can use a different origin. Correct
            # only a unique one-line shift proved by the observed overlap.
            bounds=re.search(r'第\s*(\d+)\s*~\s*(\d+)\s*行',footer)
            if bounds and collector.rows and len(body_rows)==int(bounds[2])-int(bounds[1])+1:
                first,last=map(int,bounds.groups())
                def alignment(delta):
                    overlap=[(collector.rows[first+delta+i],row) for i,row in enumerate(body_rows) if first+delta+i in collector.rows]
                    return overlap and all(a.rstrip(' ')==b.rstrip(' ') for a,b in overlap)
                if not alignment(0):
                    choices=[delta for delta in (-1,1) if alignment(delta)]
                    if len(choices)==1:
                        delta=choices[0];footer=footer[:bounds.start(2)]+str(last+delta)+footer[bounds.end(2):]
                        footer=footer[:bounds.start(1)]+str(first+delta)+footer[bounds.end(1):]
                        self.event('digest_range_alignment',path=node['path'],delta=delta)
            snapshot=dict(screen=self.screen,footer=footer,raw={enc:base64.b64encode(bytes(buf)).decode('ascii') for enc,buf in self.buffers.items()},runs=[list(line.color_runs) for line in body_styles])
            size=len(json.dumps(snapshot,ensure_ascii=False).encode('utf-8'))
            if evidence_bytes+size<=8_000_000:evidence.append(snapshot);evidence_bytes+=size
            collector.observe(body_rows,footer,at_end=at_end,styled=body_styles)
            if at_end:
                content=collector.assemble()
                if content is None or collector.color_conflicts or len(collector.colors)!=len(content.split('\n')):
                    from local_state import LOG_DIRECTORY
                    folder=Path(LOG_DIRECTORY)/'digest-diagnostics';folder.mkdir(parents=True,exist_ok=True)
                    capture=folder/(str(time.time_ns())+'-reader.json')
                    capture.write_text(json.dumps(dict(board=self.board,path=node['path'],pass_no=pass_no,
                        numbering=collector.diagnostics(),frames=evidence,evidence_limit_reached=evidence_bytes>=8_000_000),ensure_ascii=False),encoding='utf-8')
                    self.event('digest_reader_evidence',path=node['path'],file=str(capture),frames=len(evidence))
                    self.event('digest_assembly_failed' ,path=node['path'],numbering=collector.diagnostics(),color_rows=len(collector.colors),text_rows=len(collector.rows))
                    raise ValueError('精華文章全文／配色接合尚未通過核對')
                return dict(title=node['title'],full_content=content,
                    ansi_lines={str(i-1):list(runs) for i,runs in collector.colors.items()},
                    ansi_coverage=dict(total=len(content.split('\n')),matched=len(collector.colors)),
                    ansi_diagnostics=dict(reached_end=True,numbering=collector.diagnostics()),capture_version=1,
                    digest_path=node['path'])
            if self.screen==previous:raise ValueError('精華文章翻頁未前進')
            previous=self.screen
            self.send(command.up if collector.bridge_remaining else PAGE_DOWN,reader)
        raise ValueError('精華文章超過讀取上限')
    def read(self,node,parent_title):
        first=self.read_pass(node);self.back(parent_title)
        kind,reason=self.open(node)
        if kind!='article':raise BoardNavigationError('第二次讀取文章身分不符')
        second=self.read_pass(node,2);self.back(parent_title)
        if (first['full_content'],first['ansi_lines'])!=(second['full_content'],second['ansi_lines']):
            raise ValueError('精華文章兩次讀取內容或配色不一致')
        if node['parent']=='' and node['kind']=='index':first['index_source']='root_i'
        first['ansi_diagnostics']['two_reads_match']=True
        return first


def collect(session,db,site,board,paths,download,check_stop,event,recheck=False,root_only=False,update_directory=False,excluded_paths=None):
    excluded_paths=excluded_paths or []
    store.schema(db);transport=DigestSession(session,board,check_stop,event)
    def walk(parent,depth=0):
        if depth>32:raise BoardNavigationError('目錄深度超過限制')
        check_stop();title=transport.screen.splitlines()[0]
        before={n['path']:n['fingerprint'] for n in store.entries(db,site,board)}
        nodes=transport.scan(parent)
        if parent=='' and update_directory and sum(n['kind']=='index' for n in nodes)!=1:
            raise BoardNavigationError('尚未確認唯一正式目錄索引；不以文章名稱猜測入口')
        store.save_directory(db,site,board,parent,nodes)
        folders=[n for n in nodes if n['kind']=='directory']
        changed_folders=sum(before.get(n['path'])!=store.fingerprint(n) for n in folders)
        event('digest_directory',path=parent or '根目錄',count=len(nodes),changed_folders=changed_folders,unchanged_folders=len(folders)-changed_folders)
        for n in nodes:
            n['fingerprint']=store.fingerprint(n)
            if any(n['path']==p or n['path'].startswith(p+'-') for p in excluded_paths):continue
            selected=not paths or any(n['path']==p or n['path'].startswith(p+'-') or p.startswith(n['path']+'-') for p in paths)
            # Always preserve the root directory-index article, including scan-only.
            is_index=parent=='' and n['kind']=='index'
            if not selected and (not is_index or download and not update_directory):continue
            if update_directory and n['kind']=='directory' and not download:continue
            if n['kind']!='directory' and not download and not is_index:continue
            cached=store.body(db,site,board,n) if n['kind']!='directory' else None
            if not recheck and not is_index and cached:
                store.status(db,site,board,n['path'],'saved');event('digest_reused',path=n['path']);continue
            event('digest_open',path=n['path'],title=n['title'])
            origin=transport.screen
            try:
                kind,reason=transport.open(n)
            except BoardNavigationError as exc:
                store.status(db,site,board,n['path'],'failed',str(exc))
                event('digest_failed',path=n['path'],reason=str(exc))
                current=transport.session._screen()
                if transport.is_dir(current) and (current==origin or getattr(exc,'confirmed_original_directory',False)):
                    transport.screen=current
                    continue
                raise
            if kind=='restricted':
                store.status(db,site,board,n['path'],'restricted',reason);event('digest_restricted',path=n['path'],reason=reason);continue
            if kind=='directory':
                walk(n['path'],depth+1);transport.back(title)
                store.status(db,site,board,n['path'],'listed')
            else:
                try:
                    post=transport.read(n,title);store.save_body(db,site,board,n,post)
                    event('digest_saved',path=n['path'],title=n['title'])
                    if is_index and update_directory:
                        count=store.save_index_skeleton(db,site,board,post['full_content'])
                        event('digest_index_skeleton',path=n['path'],count=count)
                except BoardNavigationError as exc:
                    store.status(db,site,board,n['path'],'failed',str(exc))
                    event('digest_failed',path=n['path'],reason=str(exc))
                    raise
                except ValueError as exc:
                    transport.diagnostic('read_failed')
                    if reader(transport.session._screen()):transport.back(title)
                    elif not transport.is_dir(transport.session._screen()):raise BoardNavigationError('讀取失敗且未確認原目錄') from exc
                    store.status(db,site,board,n['path'],'failed',str(exc));event('digest_failed',path=n['path'],reason=str(exc))
        if parent=='':
            known={n['path'] for n in store.entries(db,site,board)}
            for path in paths:
                if path not in known:raise ValueError('指定路徑不存在或因上層權限無法盤點：'+path)
    try:
        transport.start()
        if root_only:
            nodes=transport.scan('');store.save_directory(db,site,board,'',nodes)
            event('digest_root_verified',path='根目錄',count=len(nodes),ordinals=[n['ordinal'] for n in nodes])
            return
        walk('')
    finally:transport.restore()
