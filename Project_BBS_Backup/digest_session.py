"""PTT/PTT2 digest traversal. Unknown screens never receive guessed keys."""
import json,re,time,base64
from pathlib import Path
from itertools import zip_longest,accumulate
from types import SimpleNamespace
from PyPtt import command,connect_core,screens,exceptions
from article_frame import ArticleFrame, BlankScreenControls
from ansi_capture import ColorScreen,CapturedLine,NumberedArticle,fold_numbered_rows,right_edge_marker
from board_session import BoardNavigationError, article_footer, empty_article_notice, animation_notice
import digest_archive as store

PAGE_DOWN='\x1b[6~'
HOME='\x1b[1~'
END='\x1b[4~'
class DigestEndError(ValueError):
    """A complete capture needs local EOF verification, never another full read."""


class DigestReadLimit(ValueError):
    pass


def temporary_notice(screen):
    rows=[row.strip() for row in screen.splitlines() if row.strip()]
    return len(rows)==1 and bool(re.fullmatch(r'◆\s*讀取失敗[：:].*bbs_gem_unavailable.*\[\s*按任意鍵繼續\s*\]',rows[0]))


def heading_identity(text):
    return re.sub(r'\s+','',text.split('看板',1)[0].replace('【精華文章】','').replace('◆',''))


def directory_title(screen,board):
    row=screen.splitlines()[0] if screen.splitlines() else ''
    match=re.match(r'^\s*【\s*精\s*華\s*文\s*章\s*】\s*(?:◆\s*)?(.*?)\s*看板\s*《\s*'+re.escape(board)+r'\s*》\s*$',row,re.I)
    return match[1].strip() if match else None


def folder_title_matches(node,screen,board):
    actual=directory_title(screen,board)
    if actual is None:return False
    compact=lambda value:re.sub(r'\s+','',value)
    expected=compact(node['title']);observed=compact(actual)
    if expected==observed:return True
    # A station-clipped list label is a prefix, not a full heading identity.
    return expected.endswith('…') and len(expected[:-1])>=8 and observed.startswith(expected[:-1])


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
            command_ok |= '讀取資料' in compact or '[i]目錄索引' in compact and bool(re.search(r'《精華區》尚在吸取天地間的日月精華中',screen))
            if compact.startswith('編號標題') and '編選' in compact and '日期' in compact:
                columns=i;break
    footer=next((r.strip() for r in reversed(rows) if r.strip()),'')
    empty=heading is not None and columns is None and any('《精華區》尚在吸取天地間的日月精華中' in row for row in rows)
    return dict(heading=heading is not None,command=command_ok,columns=columns is not None or empty,
        footer=bool(re.search(r'精華管理|精華文章|精華列表',footer) and '離開' in footer and '說明' in footer),
        heading_row=heading,columns_row=columns if columns is not None else heading if empty else None)


def directory(screen,board):
    checks=directory_checks(screen,board)
    return all(checks[k] for k in ('heading','command','columns','footer'))


def listing(screen,board,parent='',cursor='>'):
    if not directory(screen,board):raise BoardNavigationError('精華區目錄畫面尚未通過辨識')
    result=[]
    rows=screen.splitlines();column_row=directory_checks(screen,board)['columns_row']
    heading=rows[column_row];editor_heading=re.search(r'編\s*選',heading)
    editor_column=screens._cell_len(heading[:editor_heading.start()]) if editor_heading else 0
    for row in rows[column_row+1:]:
        m=re.match(r'^\s*(?:'+re.escape(cursor)+r'\s*)?(\d+)\s*([X)]|\.)?\s*([◆◇◎])\s*(.*?)\s+(\S+)\s+\[(\d{2}/\d{2}/\d{2})\]\s*$',row)
        if not m:
            if re.match(r'^\s*(?:'+re.escape(cursor)+r'\s*)?\d+\s*[X).]?',row):raise BoardNavigationError('精華區項目欄位不完整，未略過該列')
            continue
        ordinal=int(m[1])
        if not 1<=ordinal<=100000:raise BoardNavigationError('目錄編號超過支援範圍')
        kind={'◆':'directory','◇':'article','◎':'index'}[m[3]]
        title,editor=m[4].strip(),m[5]
        # PTT draws fixed terminal cells, not whitespace-separated fields.
        # A full-width title may touch the editor with no separating space.
        if editor_column>=30:
            boundary=next((i for i,width in enumerate(accumulate((screens._cell_len(char) for char in row),initial=0)) if width==editor_column),None)
            date_start=m.start(6)-1
            if boundary is None or boundary<m.start(4) or boundary>=date_start:
                raise BoardNavigationError('精華區固定欄位邊界無法核對')
            title=row[m.start(4):boundary].strip();editor=row[boundary:date_start].strip()
            if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{1,11}|自動更新',editor):
                raise BoardNavigationError('精華區編選欄位無法核對')
        result.append(dict(path=(parent+'-' if parent else '')+str(ordinal),parent=parent,ordinal=ordinal,
            kind=kind,title=title,marker=m[2] if m[2] in ('X',')') else '',editor=editor,source_date=m[6]))
    if len({n['ordinal'] for n in result})!=len(result):raise BoardNavigationError('目錄編號重複')
    return result


def bound_board_header(screen,board):
    rows=screen.splitlines()
    return bool(len(rows)>=2 and re.match(r'^\s*【\s*板主',rows[0])
        and re.search(r'看板\s*《\s*'+re.escape(board)+r'\s*》',rows[0],re.I)
        and '[i]' in rows[1] and '閱讀' in rows[1] and not screens.in_board_setting(screen))


def reader(screen):
    return article_footer(screen) is not None


def numbered_tail_covered(capture,view):
    """Prove short End windows against captured logical rows, including blanks.

    No relaxed text/color comparison and no invented EOF: all reported source
    rows must exist in a completed, connected capture with the same end extent.
    """
    from scroll_capture import padding
    status,rows=view;first,last=status['first'],status['last']
    if capture.result is None or capture.error or first is None or last!=capture.end or first<1 or first>last or status['percent']!=100:return False
    offset=(capture.expected_end_lines or len(capture.result))-last
    established=(len(capture.offsets)>=2 and capture.offsets[-1]==capture.offsets[-2]==offset)
    if offset not in (0,capture.initial_extra) and not established:return False
    if first-1+offset<0 or last+offset>len(capture.result) or any(not padding(row) for row in capture.result[last+offset:]):return False
    folded,pending=capture.fold(rows)
    expected=capture.result[first-1+offset:last+offset]
    if pending or not expected or len(folded)<len(expected):return False
    if any(not padding(row) for row in folded[len(expected):]):return False
    return [capture.comparison_key(r) for r in folded[:len(expected)]]==[capture.comparison_key(r) for r in expected]


def read_error_kind(reason):
    if '文末' in reason or 'End' in reason:return 'eof_verification'
    if '連線' in reason:return 'connection'
    if '換行' in reason or '接合' in reason:return 'assembly'
    if '配色' in reason:return 'color'
    if '無回應' in reason or '未收到' in reason:return 'open_unconfirmed'
    return 'navigation'


def normalize_digest_page(rows,styled,footer,*,header_offset=False):
    """Reconcile PTT source extents with viewer padding and known wrap glyphs.

    Screen whitespace is removable only beyond the declared source extent and
    without painted background. Ordinary text and backgrounds are never cut.
    """
    match=re.search(r'第\s*(\d+)\s*~\s*(\d+)\s*行',footer)
    if not match:return rows,styled,footer
    first,last=map(int,match.groups());count=last-first+1
    # Physical wrap continuations are not source lines. Fold the complete
    # viewport before reconciling source extents, preserving every painted row.
    markers=0
    for row,line in zip(rows,styled):
        marker=right_edge_marker(row,line.color_runs)
        if marker and marker[0] in (78,79,80) and set(marker[1])=={'f7','hl'} and marker[3]:markers+=1
    if markers:
        folded=fold_numbered_rows(rows,styled,first,len(rows)-markers,{},near_edge=True)
        if folded is not None and folded[1] is None:
            styled=folded[0];rows=[str(line) for line in styled]
    standard=first==1 and bool(rows) and bool(re.search(r'作者\s+\S+',rows[0])) and any('時間' in r for r in rows[:4])
    visible=max((i+1 for i,row in enumerate(rows) if row.strip()),default=0)
    at_end=bool(re.search(r'\(\s*100%\s*\)',footer))
    extra=header_offset and (first==1 or count<len(rows) and any(r.strip() for r in rows[count:])) or standard and (visible==count+1 or not at_end and len(rows)==count+1)
    if extra:count+=1
    if markers and len(rows)<count:count=len(rows)
    if count!=last-first+1:
        match=re.search(r'第\s*(\d+)\s*~\s*(\d+)\s*行',footer)
        footer=footer[:match.start(2)]+str(first+count-1)+footer[match.end(2):]
    def padding(line):
        return not line.strip() and not any(token.startswith('b') for _,style in line.color_runs for token in style)
    while len(rows)>count and padding(styled[-1]):
        rows=rows[:-1];styled=styled[:-1]
    return rows,styled,footer


class DigestSession:
    def __init__(self,session,board,check_stop,event):
        self.session=session;self.core=session.connect_core;self.board=board;self.stop=check_stop;self.event=event
        self.footer_style_reported=False
        self.routes={};self.read_paths=set();self.current_parent="";self.directory_headers={}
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
        prior_screen=getattr(self,'screen','')
        self.stop();self.commands+=1
        self.buffers={};self.frames={};self.controls={};self.observed_screens={};owner=self
        class Target(connect_core.TargetUnit):
            def __init__(self):super().__init__(screens.Target.AnyKey,break_detect=True)
            def is_match(self,text,cursor):
                frame=owner.frames.get(owner.core.current_encoding)
                return bool(frame and frame.ready() and (accept(text) or temporary_notice(text) or animation_notice(text)))
        try:
            result=self.core.send(key,[Target()],refresh=False,screen_timeout=12)
            if result<0:
                received=bool(self.buffers.get(getattr(self.core,'current_encoding',None)))
                if received and not getattr(self,'refreshing_unknown',False) and self.path in getattr(self,'routes',{}):
                    self.diagnostic('unrecognized_before_refresh')
                    self.event('digest_unknown_refresh',path=self.path,method='single_readonly_redraw')
                    self.refreshing_unknown=True
                    try:
                        refreshed=self.send(command.refresh,accept)
                        if refreshed==prior_screen or self.is_dir(refreshed):
                            raise BoardNavigationError('收到未知回應，重繪後仍無法確認原操作；保留待查')
                        return refreshed
                    finally:self.refreshing_unknown=False
                raise BoardNavigationError('收到回應但畫面格式未辨識；已保留進度' if received else '未收到站方有效回應；已保留進度')
            self.screen=self.session._screen();encoding=self.core.current_encoding
            if animation_notice(self.screen):
                if getattr(self,'declining_animation',False):raise BoardNavigationError('動畫詢問未解除，保留待查')
                self.event('digest_animation_declined',path=self.path,method='station_prompt_n')
                self.declining_animation=True
                try:return self.send('n',accept)
                finally:self.declining_animation=False
            if temporary_notice(self.screen):
                self.diagnostic('station_temporary_unavailable')
                if getattr(self,'acknowledging_notice',False):raise BoardNavigationError('站方精華服務仍暫時不可用')
                self.acknowledging_notice=True
                try:self.send(command.space,lambda text:self.is_dir(text) or reader(text))
                finally:self.acknowledging_notice=False
                raise BoardNavigationError('站方精華服務暫時不可用；本次略過')
            if reader(self.screen) and any(row.strip() for row in self.screen.splitlines()[:-1]):self.read_paths.add(self.path)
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
            if reader(self.screen):
                body=self.screen.splitlines()[:-1]
                if any(row.strip() for row in body):self.read_paths.add(self.path)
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
                or reader(text) or animation_notice(text) or empty_article_notice(text) or temporary_notice(text) or DENIED.search(text))
        terminal=getattr(self.session,'terminal_state',None)
        colored_screen='\n'.join(map(str,terminal.snapshot(self.core.current_encoding))) if terminal is not None else ''
        blocked=any(login.search(text) for text in [screen,colored_screen]+decoded)
        known=not blocked and (any(context(text) for text in [screen]+decoded) or self.path in getattr(self,'read_paths',set()))
        checks=directory_checks(screen,self.board)
        payload=dict(timeout_silent=bool(getattr(self.core,'last_timeout_was_silent',False)),terminal_state=getattr(self.session,'terminal_state',None).diagnostics() if getattr(self.session,'terminal_state',None) is not None else None,board=self.board,path=self.path,key=key,screen=screen if known else '',screen_omitted=not known,
            colored_screen=colored_screen if known else '',
            color_difference_rows=[i for i,(a,b) in enumerate(zip_longest(screen.split('\n'),colored_screen.split('\n'),fillvalue='')) if a!=b] if known and colored_screen else [],
            omission_reason='login_prompt' if blocked else 'unrecognized_context' if not known else None,
            reader_status_candidates=[] if blocked else [line.strip()[:240] for text in [screen,colored_screen]+decoded for line in text.splitlines() if re.match(r'^\s*瀏覽\s*第\s*\d+',line)][:6],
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
        self.send('z',self.is_dir);self.path='';self.current_parent=''  
        self.event('digest_entry_verified',board=self.board,checks=directory_checks(self.screen,self.board),
            encoding=self.core.current_encoding,byte_counts={k:len(v) for k,v in self.buffers.items()},
            controls={k:dict(removed=v.removed,unsupported=v.unhandled) for k,v in self.controls.items()})
    def scan(self,parent):
        self.current_parent=parent
        self.directory_headers[parent]=self.screen.splitlines()[0]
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
            self.routes.update({n['path']:dict(n,fingerprint=store.fingerprint(n)) for n in page})
            if maximum==0:
                if page:raise BoardNavigationError('目錄尾端與首頁不一致')
                return []
            if max(found,default=0)>=maximum:
                if sorted(found)!=list(range(1,maximum+1)):raise BoardNavigationError('目錄未完整盤點，仍有缺號')
                return [found[i] for i in sorted(found)]
            if len(found)==old:raise BoardNavigationError('目錄翻頁未前進')
            self.send(PAGE_DOWN+command.refresh,self.is_dir)
        raise BoardNavigationError('目錄頁數超過限制')
    def _board_list(self,text):
        matches=getattr(self.session,'_matches_board_list',None)
        return bound_board_header(text,self.board) or bool(callable(matches) and matches(self.board,text))
    def _select(self,node):
        expected=getattr(self,'directory_headers',{}).get(node['parent'])
        if expected is not None and heading_identity(self.screen.splitlines()[0])!=heading_identity(expected):
            raise BoardNavigationError('選取前所在父目錄不符，須重新定位')
        for selection_attempt in range(2):
            try:
                self.send(str(node['ordinal'])+command.enter+command.refresh,self.is_dir);break
            except exceptions.ConnectionClosed:
                current=self.session._screen()
                quiet=bool(getattr(self.core,'last_timeout_was_silent',False)) and not any(self.buffers.values())
                bound=self.is_dir(current) and (expected is None or heading_identity(current.splitlines()[0])==heading_identity(expected))
                listed=next((n for n in listing(current,self.board,node['parent'],self.session.cursor) if n['ordinal']==node['ordinal']),None) if bound else None
                if selection_attempt or not quiet or not listed or store.fingerprint(listed)!=node['fingerprint']:raise
                self.event('digest_directory_timeout',path=node['path'],method='same_connection_verified_directory_refresh')
                self.send(command.refresh,self.is_dir)
                if expected is not None and heading_identity(self.screen.splitlines()[0])!=heading_identity(expected):raise BoardNavigationError('刷新後所在父目錄變動，停止重選')

        actual=next((n for n in listing(self.screen,self.board,node['parent'],self.session.cursor) if n['ordinal']==node['ordinal']),None)
        if not actual or store.fingerprint(actual)!=node['fingerprint'] or actual['marker']!=node['marker']:
            raise BoardNavigationError('數字路徑已變更，請更新目錄')
        if not re.search(r'^\s*'+re.escape(self.session.cursor)+r'\s*'+str(node['ordinal'])+r'\s*[X).]?\s*[◆◇◎]',self.screen,re.M):
            raise BoardNavigationError('精華區選取位置不符')
    def relocate(self,parent):
        """Bounded recovery in the existing connection. Never invokes login."""
        current=self.session._screen()
        if re.search(r'請輸入[^\n]*(?:帳號|代號|密碼)|password\s*:|login\s*:',current,re.I):
            raise BoardNavigationError('連線已回登入畫面，停止本次下載')
        self.send(command.refresh,lambda t:self.is_dir(t) or reader(t) or self._board_list(t))
        if reader(self.screen):self.send(command.left,self.is_dir)
        for _ in range(34):
            if self._board_list(self.screen):break
            if not self.is_dir(self.screen):raise BoardNavigationError('恢復時無法確認所在畫面')
            self.send(command.left,lambda t:self.is_dir(t) or self._board_list(t))
        else:raise BoardNavigationError('恢復目錄超過返回上限')
        self.send('z',self.is_dir);self.current_parent=''
        pieces=parent.split('-') if parent else []
        for i in range(1,len(pieces)+1):
            path='-'.join(pieces[:i]);n=self.routes.get(path)
            if not n or n['kind']!='directory':raise BoardNavigationError('恢復缺少已核對的祖先目錄：'+path)
            self._select(n);self.send(command.right,self.is_dir)
            expected=self.directory_headers.get(path)
            if (expected is not None and heading_identity(self.screen.splitlines()[0])!=heading_identity(expected)) or not folder_title_matches(n,self.screen,self.board):raise BoardNavigationError('恢復抵達錯誤目錄')
            self.current_parent=path
        self.event('digest_relocated',path=parent or '根目錄',method='existing_connection_board_z_path')
    def open(self,node,_attempt=0):
        root_index=node['parent']=='' and node['kind']=='index'
        self.path=node['path']
        for attempt in range(3):
            if attempt==2:self.relocate(node['parent'])
            if not root_index:self._select(node)
            else:
                if not self.is_dir(self.screen):raise BoardNavigationError('必須從精華區根目錄取得最新索引')
                actual=next((n for n in listing(self.screen,self.board,'',self.session.cursor) if n['ordinal']==node['ordinal']),None)
                if not actual or store.fingerprint(actual)!=node['fingerprint']:raise BoardNavigationError('索引項目已變更')
            origin=self.screen;failure=None
            try:
                self.send('i' if root_index else command.right if attempt!=1 else command.enter,
                    lambda t:self.is_dir(t) or reader(t) or empty_article_notice(t) or bool(DENIED.search(t)))
            except BoardNavigationError as exc:
                failure=exc
                current=self.session._screen()
                if not self.is_dir(current) or current!=origin:raise
                # Any unrecognized response is evidence, not a silent annotation.
                if any(self.buffers.values()):raise
                self.screen=current
            if self.is_dir(self.screen) and self.screen==origin:
                self.send(command.refresh,self.is_dir)
                if self.screen!=origin:raise BoardNavigationError('開啟後目錄內容變動，保留待確認')
                if attempt<2:continue
                if restricted_marker(node):
                    uncertain=BoardNavigationError('權限設定項目開啟無回應；尚無站方明確拒絕或無正文證據')
                    uncertain.confirmed_original_directory=True
                    raise uncertain
                if node['kind']=='article' and node['path'] not in self.read_paths:
                    self.event('digest_title_only_verified',path=node['path'],attempts=3,rounds=2)
                    return 'empty','僅標題，無正文〔經重新定位及三次開啟核對〕'
                uncertain=BoardNavigationError('開啟無回應，待確認；已核對原目錄')
                uncertain.confirmed_original_directory=True
                raise uncertain from failure
            if empty_article_notice(self.screen):
                self.send(command.space,self.is_dir)
                return 'empty','站方明確回報此文章無內容'
            if not self.is_dir(self.screen) and not reader(self.screen) and DENIED.search(self.screen):
                reason='目前登入帳號無權限：'+next((r.strip() for r in self.screen.splitlines() if DENIED.search(r)),'')
                if not re.search(r'任意鍵|繼續',self.screen):raise BoardNavigationError(reason+'；無法確認返回方式')
                self.send(command.space,self.is_dir);return 'restricted',reason
            if node['kind']=='directory':
                if not self.is_dir(self.screen) or not folder_title_matches(node,self.screen,self.board):
                    self.diagnostic('directory_identity_mismatch');raise BoardNavigationError('未抵達預期子目錄')
                if node['title'].endswith('…'):
                    entered=self.screen.splitlines()[0]
                    self.send(command.left,self.is_dir)
                    if heading_identity(self.screen.splitlines()[0])!=heading_identity(origin.splitlines()[0]):raise BoardNavigationError('截短目錄核對未返回原父目錄')
                    self._select(node);self.send(command.right,self.is_dir)
                    if self.screen.splitlines()[0]!=entered:raise BoardNavigationError('截短目錄再次進入的版頭不一致')
                    self.event('digest_directory_identity_verified',path=node['path'],method='selected_ordinal_parent_round_trip')
                node['verified_source_title']=directory_title(self.screen,self.board)
                self.current_parent=node['path'];return 'directory',''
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
    def seek_reader_start(self):
        self.send(HOME+command.refresh,reader)

    def verified_reader_end(self,capture,view):
        return False

    def confirm_reader_end(self):
        self.send(END+command.refresh,reader)

    def read_scrolling(self,node,pass_no=1,*,resume=None):
        """Same article, small scroll steps using the proven board overlap engine."""
        self.last_read_method='screen_overlap'
        from scroll_capture import ScrollCapture,visible_row,overlap_candidates,painted_key,padding
        capture=ScrollCapture();evidence=[];budget=0;personal=False;small_steps=0
        if resume is None:self.seek_reader_start()
        def viewport():
            rows=self.screen.splitlines();status=article_footer(self.screen)
            if not status:raise ValueError('逐行讀取失去文章頁尾')
            end=max(i for i,row in enumerate(rows) if row.strip())
            painted=self.packed[:end] if self.packed is not None else None
            if painted is None or len(painted)!=end:raise ValueError('文章配色資料不完整')
            return status,painted
        def snapshot():
            status,painted=viewport()
            return status,[visible_row((str(row),row.color_runs)) for row in painted]
        initial,_=viewport()
        if resume is None and (initial['page']!=1 or initial['first'] not in (None,0,1)):raise ValueError('無法確認文章起點')
        if resume is not None:
            capture=resume
        capture.ccns_terminal_wrap=getattr(self,'ccns_terminal_wrap',False)
        furthest=len(capture.rows)
        last_progress=time.monotonic()
        try:
            for step in range(20000):
                self.stop()
                if time.monotonic()-last_progress>300:
                    raise DigestReadLimit('文章連續五分鐘沒有新增可核對的內容，已保留待查')
                status,painted=viewport();personal|=status['personalized'];capture.dynamic_clock=personal
                first,last=status['first'],status['last']
                if first==0:
                    if capture.previous is not None or last!=len(painted):raise ValueError('來源第0行首屏無法核對')
                    first=1
                at_end=status['percent']==100
                self.event('digest_read',path=node['path'],title=node['title'],pass_no=pass_no,footer=status['footer'].strip(),method='screen_overlap')
                frame=dict(screen=self.screen,footer=status['footer'],runs=[list(row.color_runs) for row in painted],
                    raw={enc:base64.b64encode(bytes(buf)).decode('ascii') for enc,buf in self.buffers.items()})
                size=len(json.dumps(frame,ensure_ascii=False).encode('utf-8'))
                if budget+size<8_000_000:evidence.append(frame);budget+=size
                capture.observe(painted,first,last,at_end,start_verified=step==0 and initial['page']==1)
                if capture.error:
                    # Repaint exactly this viewport before moving further; no
                    # unresolved seam may silently grow into a missing tail.
                    self.send(command.refresh,reader)
                    status,painted=viewport()
                    capture.observe(painted,status['first'] if status['first']!=0 else 1,status['last'],status['percent']==100)
                    if capture.error=='overlap_missing':
                        original_failed=snapshot()
                        self.send(command.up,reader);self.send(command.refresh,reader);up=snapshot()
                        self.send(command.down,reader);self.send(command.refresh,reader);restored=snapshot()
                        if restored[1]!=original_failed[1]:
                            self.send(command.refresh,reader);confirmed=snapshot()
                        else:confirmed=original_failed
                        if (restored[0]['first'],restored[0]['last'])==(status['first'],status['last']) and restored==confirmed:
                            repaired=capture.confirm_colored_repaint(restored[1],up[1],status['first'],status['last'])
                            if repaired:
                                self.event('digest_local_repaint',path=node['path'],rows=repaired)
                                status,painted=viewport();capture.observe(painted,status['first'],status['last'],status['percent']==100)
                    if capture.error=='overlap_missing':
                        # Two distinct forward views can corroborate a spacing
                        # repaint that cannot be proved by refreshing one view.
                        for local_probe in range(2):
                            if status['percent']==100:break
                            before_probe=status
                            self.send(command.down,reader);status,painted=viewport()
                            if status['page']==1 and before_probe['page']>1 or status['first'] is not None and before_probe['first'] is not None and status['first']<before_probe['first']:
                                raise DigestEndError('局部恢復時文章位置重置')
                            capture.observe(painted,status['first'],status['last'],status['percent']==100)
                            if not capture.error:
                                at_end=status['percent']==100
                                self.event('digest_local_seam_recovered',path=node['path'],steps=local_probe+1)
                                break
                    if capture.error:raise ValueError('逐行換行／配色接合失敗：'+capture.error)
                    at_end=status['percent']==100
                if len(capture.rows)>furthest:
                    furthest=len(capture.rows)
                    last_progress=time.monotonic()
                if at_end:
                    result=capture.result
                    if result is None:raise ValueError('文末行數或換行接續尚未核對')
                    original=snapshot()
                    def keys(rows):return [capture.comparison_key(row) for row in rows]
                    def trimmed(rows):
                        rows=list(rows)
                        while rows and padding(rows[-1]):rows.pop()
                        return rows
                    def covered(rows):
                        observed=keys(trimmed(rows));known=keys(trimmed(capture.rows))
                        return bool(observed) and len(observed)<=len(known) and known[-len(observed):]==observed
                    self.confirm_reader_end()
                    endpoint=snapshot()
                    observations=[original,endpoint]
                    def record_end(reason):
                        def describe(view):
                            status,rows=view
                            return dict(first=status['first'],last=status['last'],percent=status['percent'],rows=rows)
                        self.event('digest_end_check',path=node['path'],reason=reason,views=[describe(view) for view in observations])
                    single=resume is None and step==0 and (first==1 and last is not None and not personal or status['page']==1 and status['total']==1)
                    if self.verified_reader_end(capture,original):
                        pass
                    elif not single:
                        self.send(command.up,reader);earlier=snapshot();observations.append(earlier)
                        numbered_round_trip=(all(numbered_tail_covered(capture,v) for v in (original,endpoint,earlier))
                            and earlier[0]['first']<endpoint[0]['first'])
                        if not numbered_round_trip and not overlap_candidates(keys(earlier[1]),keys(endpoint[1])) and not overlap_candidates(keys(earlier[1]),keys(original[1])):
                            record_end('up_overlap_missing');raise DigestEndError('文末往返未取得有效彩色重疊')
                        self.send(END+command.refresh,reader);again=snapshot();observations.append(again)
                        # Compare observed body coverage, not a transient End layout.
                        # A different window must still be an exact colored suffix.
                        valid=again[0]['percent']==100 and (covered(again[1]) or numbered_round_trip and numbered_tail_covered(capture,again))
                        stable=keys(trimmed(again[1]))==keys(trimmed(endpoint[1]))
                        if not valid or not stable:
                            self.send(command.refresh,reader);confirmed=snapshot();observations.append(confirmed)
                            stable=keys(trimmed(confirmed[1]))==keys(trimmed(again[1]))
                            valid=stable and confirmed[0]['percent']==100 and (covered(confirmed[1]) or numbered_round_trip and numbered_tail_covered(capture,confirmed))
                            if not valid and stable and confirmed[0]['percent']==100:
                                repaired=capture.confirm_tail_repaint(confirmed[1],earlier[1],again[1])
                                if repaired:
                                    result=capture.result;valid=covered(confirmed[1])
                                    self.event('digest_tail_repaint',path=node['path'],rows=repaired)
                            if not valid:
                                record_end('round_trip_mismatch');raise DigestEndError('End 文末內容未由完整擷取覆蓋' if not covered(confirmed[1]) else '文末往返內容不一致')
                            self.event('digest_end_recovered',path=node['path'],method='covered_stable_repaint')
                        # The Up view proves this is a connected reader movement.
                        if keys(earlier[1])==keys(again[1]) and not numbered_round_trip:
                            record_end('no_movement');raise DigestEndError('文末往返未取得有效彩色重疊')
                    elif endpoint[0]['percent']!=100 or not (covered(endpoint[1]) or numbered_tail_covered(capture,original) and numbered_tail_covered(capture,endpoint)):
                        record_end('end_not_covered');raise DigestEndError('End 文末內容未由完整擷取覆蓋')
                    if step==0 and personal:
                        self.send(HOME+command.refresh,reader)
                        if keys(snapshot()[1])!=keys(original[1]):raise DigestEndError('單頁文章 Home 與 End 不一致')
                    content='\n'.join(row for row,runs in result)
                    return dict(title=node['title'],full_content=content,
                        ansi_lines={str(i):list(runs) for i,(row,runs) in enumerate(result)},
                        ansi_coverage=dict(total=len(result),matched=len(result)),
                        ansi_diagnostics=dict(reached_end=True,verification='colored_overlap_home_end_round_trip',numbering=capture.diagnostics()),
                        dynamic_fields=([dict(kind='station_clock',observed_values=sorted(capture.dynamic_observations))] if capture.dynamic_observations else [])+[dict(kind=kind,observed_values=sorted(values)) for kind,values in sorted(capture.dynamic_controls.items())],
                        personalized_capture=personal,soft_wrap_lines=capture.wrapped_lines,capture_version=1,digest_path=node['path'])
                before=self.screen
                # Large advances are provisional. Walk back until the old and
                # new view have a unique colored seam; never queue arrow keys.
                if capture.revision>=3 and not personal and (status['percent']<90 or resume is not None and status['percent']<99) and small_steps==0:
                    import copy
                    self.send(PAGE_DOWN,reader)
                    for probe_no in range(25):
                        candidate,styles=viewport()
                        if candidate['page']==1 and (status['page']>1 or (candidate['first'] or 0)<(first or 0)):
                            raise DigestEndError('文章位置重置，拒絕接入其他文章')
                        test=copy.deepcopy(capture)
                        test.observe(styles,candidate['first'],candidate['last'],candidate['percent']==100)
                        if not test.error and test.revision>capture.revision:
                            # A valid but unchanged frame is not a forward bridge.
                            break
                        if self.screen==before:
                            small_steps=24;self.send(command.down,reader);break
                        if candidate['first'] is not None and first is not None and candidate['first']<=first:
                            small_steps=24;self.send(command.down,reader);break
                        if probe_no==24:raise ValueError('較大步幅無法核對重疊接縫')
                        self.send(command.up,reader)
                    self.event('digest_scroll_step',path=node['path'],method='verified_page_bridge',back_steps=probe_no)
                else:
                    small_steps=max(0,small_steps-1);self.send(command.down,reader)
                after=article_footer(self.screen)
                if after and after['page']==1 and status['page']>1:
                    raise DigestEndError('文章已變更，拒絕接入下一篇正文')
                for stationary_retry in range(2):
                    if self.screen!=before:break
                    self.event('digest_stationary_retry',path=node['path'],attempt=stationary_retry+1)
                    self.send(command.refresh,reader)
                    if self.screen!=before:break
                    self.send(command.down,reader)
                after=article_footer(self.screen)
                if after and (after['page']==1 and status['page']>1 or after['first'] is not None and first is not None and after['first']<first):
                    raise DigestEndError('局部重試時文章位置重置')
                if self.screen==before:raise DigestEndError('讀取未前進，改列文末待查')
            raise ValueError('逐行讀取超過畫面上限')
        except Exception:
            from local_state import LOG_DIRECTORY
            folder=Path(LOG_DIRECTORY)/'digest-diagnostics';folder.mkdir(parents=True,exist_ok=True)
            file=folder/(str(time.time_ns())+'-reader.json')
            file.write_text(json.dumps(dict(board=self.board,path=node['path'],pass_no=pass_no,numbering=capture.diagnostics(),frames=evidence,evidence_limit_reached=budget>=8_000_000),ensure_ascii=False),encoding='utf-8')
            self.event('digest_reader_evidence',path=node['path'],file=str(file),frames=len(evidence))
            raise
    def read_pass(self,node,pass_no=1):
        if pass_no>1:return self.read_scrolling(node,pass_no)
        self.last_read_method='page'
        collector=NumberedArticle(page_mode=True,allow_wrapping=True)
        previous=None;header_offset=False;evidence=[];evidence_bytes=0
        for _ in range(20000):
            self.stop();rows=self.screen.splitlines()
            footer_index=max(i for i,r in enumerate(rows) if r.strip())
            footer=rows[footer_index]
            if article_footer(self.screen)['personalized'] or article_footer(self.screen).get('movement_warning'):return self.read_scrolling(node,pass_no)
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
            body_rows,body_styles,footer=normalize_digest_page(body_rows,body_styles,footer,header_offset=header_offset)
            # First-screen PTT extents can use a different origin. Correct
            # only a unique one-line shift proved by the observed overlap.
            bounds=re.search(r'第\s*(\d+)\s*~\s*(\d+)\s*行',footer)
            if bounds and collector.rows:
                first,last=map(int,bounds.groups());extra=len(body_rows)-(last-first+1)
                def alignment(delta,minimum=1,require_text=False):
                    overlap=[(collector.rows[first+delta+i],row) for i,row in enumerate(body_rows) if first+delta+i in collector.rows]
                    return len(overlap)>=minimum and (not require_text or any(a.strip() for a,b in overlap)) and all(a.rstrip(' ')==b.rstrip(' ') for a,b in overlap)
                delta=None
                if extra==1:
                    # Some short PTT articles under-report the final viewport by
                    # one source line. Accept the additional row only when its
                    # placement has a unique, multi-line overlap with prior text.
                    choices=[d for d in (-1,0,1) if alignment(d,minimum=2,require_text=True)]
                    if len(choices)==1:delta=choices[0]
                elif extra==0 and not alignment(0):
                    choices=[d for d in (-1,1) if alignment(d)]
                    if len(choices)==1:delta=choices[0]
                if delta is not None:
                    footer=footer[:bounds.start(2)]+str(last+delta+extra)+footer[bounds.end(2):]
                    footer=footer[:bounds.start(1)]+str(first+delta)+footer[bounds.end(1):]
                    self.event('digest_range_alignment',path=node['path'],delta=delta,extra_row=extra)
            snapshot=dict(screen=self.screen,footer=footer,raw={enc:base64.b64encode(bytes(buf)).decode('ascii') for enc,buf in self.buffers.items()},runs=[list(line.color_runs) for line in self.packed[:footer_index]])
            size=len(json.dumps(snapshot,ensure_ascii=False).encode('utf-8'))
            if evidence_bytes+size<=8_000_000:evidence.append(snapshot);evidence_bytes+=size
            collector.observe(body_rows,footer,at_end=at_end,styled=body_styles)
            if not at_end and (collector.width_mismatches or collector.conflicts or collector.color_conflicts):
                self.event('digest_page_fallback',path=node['path'],screen_count=len(evidence),numbering=collector.diagnostics(),reason='irreversible_page_seam')
                raise ValueError('逐頁接合已無法完成，提前切換畫面重疊讀取')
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
        for attempt in range(2):
            began=time.monotonic();outcome='failed'
            try:
                post=self.read_pass(node,attempt+1)
                try:self.back(parent_title)
                except BoardNavigationError:
                    self.event('digest_return_recovery',path=node['path'],parent=node['parent'])
                    self.relocate(node['parent'])
                post['ansi_diagnostics']['read_attempts']=attempt+1
                post['ansi_diagnostics'].setdefault('verification','identity_ranges_overlap_colors_end')
                if node['parent']=='' and node['kind']=='index':post['index_source']='root_i'
                rows=post['full_content'].splitlines()
                if len(rows)>=3 and re.match(r'\s*作者\s+',rows[0]) and re.match(r'\s*標題\s+',rows[1]) and re.match(r'\s*時間\s+',rows[2]):
                    post['author']=re.split(r'\s+看[板版]\s+',re.sub(r'^\s*作者\s+','',rows[0]))[0].strip()
                    post['date']=re.sub(r'^\s*時間\s+','',rows[2]).strip()
                outcome='read_complete'
                return post
            except ValueError as exc:
                self.event('digest_read_rejected',path=node['path'],pass_no=attempt+1,method=getattr(self,'last_read_method','unknown'),reason=str(exc))
                if attempt or isinstance(exc,(DigestEndError,DigestReadLimit)):raise
                self.event('digest_retry',path=node['path'],reason='正文接合未通過，重新確認項目後重讀一次')
                if not reader(self.session._screen()):raise BoardNavigationError('重讀前無法確認文章位置')
                self.back(parent_title)
                kind,reason=self.open(node)
                if kind!='article':raise BoardNavigationError('重讀時項目身分不符')
            finally:
                self.event('digest_read_timing',path=node['path'],pass_no=attempt+1,seconds=round(time.monotonic()-began,3),method=getattr(self,'last_read_method','unknown'),outcome=outcome)



def collect(session,db,site,board,paths,download,check_stop,event,recheck=False,root_only=False,update_directory=False,excluded_paths=None,cursor=None):
    excluded_paths=excluded_paths or []
    store.schema(db);store.reconcile_read_evidence(db,site,board);pending=store.pending_confirmations(db,site,board)
    if site=='CCNS':
        store.repair_ccns_system_empty(db,site,board)
        from ccns_digest import CCNSDigestSession
        transport=CCNSDigestSession(session,board,check_stop,event)
    else:transport=DigestSession(session,board,check_stop,event)
    blocked=[]
    def walk(parent,depth=0):
        if depth>32:raise BoardNavigationError('目錄深度超過限制')
        check_stop();title=transport.screen.splitlines()[0]
        previous_nodes={n['path']:n for n in store.entries(db,site,board)}
        before={path:n['fingerprint'] for path,n in previous_nodes.items()}
        event('digest_directory_start',path=parent or '根目錄')
        nodes=transport.scan(parent)
        if site!='CCNS' and parent=='' and update_directory and sum(n['kind']=='index' for n in nodes)!=1:
            raise BoardNavigationError('尚未確認唯一正式目錄索引；不以文章名稱猜測入口')
        if cursor:cursor.check_directory(parent,nodes)
        store.save_directory(db,site,board,parent,nodes)
        if site=='CCNS':transport.save_list_styles(db,site,board,parent,nodes)
        restrictions=store.confirmed_restrictions(db,site,board)
        folders=[n for n in nodes if n['kind']=='directory']
        changed_folders=sum(before.get(n['path'])!=store.fingerprint(n) for n in folders)
        event('digest_directory',path=parent or '根目錄',count=len(nodes),changed_folders=changed_folders,unchanged_folders=len(folders)-changed_folders)
        work_nodes=nodes
        fast_index=site=='CCNS' and update_directory and not download
        if fast_index and parent=='' and sum(transport.is_index_candidate(n) for n in nodes)!=1:
            raise BoardNavigationError('CCNS 首頁未找到唯一可核對的系統索引，未巡訪子目錄；既有資料保留')
        if site=='CCNS' and update_directory and parent=='':work_nodes=sorted(nodes,key=lambda n:not transport.is_index_candidate(n))
        for n in work_nodes:
            n['fingerprint']=store.fingerprint(n)
            if any(n['path']==p or n['path'].startswith(p+'-') for p in excluded_paths):continue
            selected=not paths or any(n['path']==p or n['path'].startswith(p+'-') or p.startswith(n['path']+'-') for p in paths)
            # Always preserve the root directory-index article, including scan-only.
            is_index=transport.is_index_candidate(n) if site=='CCNS' else parent=='' and n['kind']=='index'
            if fast_index and not is_index:continue
            if not selected and (not is_index or download and not update_directory):continue
            if update_directory and n['kind']=='directory' and not download and site!='CCNS':continue
            if n['kind']!='directory' and not download and not is_index:continue
            if (not recheck or update_directory) and restrictions.get(n['path'])==n['fingerprint']:
                store.status(db,site,board,n['path'],'restricted','使用者確認：目前帳號無權限')
                if n['kind']=='directory':blocked.append(n['path'])
                event('digest_restricted',path=n['path'],reason='使用者確認：目前帳號無權限',read_performed=False)
                if cursor:cursor.done(n)
                continue
            reopen=previous_nodes.get(n['path'],{}).get('reason')==store.CCNS_RETRY_OPEN
            if cursor and not reopen and cursor.skipped(n):
                if n['kind']=='directory':store.reconcile_directory_completion(db,site,board)
                continue
            cached=store.body(db,site,board,n) if n['kind']!='directory' else None
            if not recheck and not is_index and cached:
                store.status(db,site,board,n['path'],'saved');event('digest_reused',path=n['path']);
                if cursor:cursor.done(n)
                continue
            if not recheck and not is_index and n['kind']=='article' and store.confirmed_empty(db,site,board,n,pending=pending):
                event('digest_empty',path=n['path'],title=n['title']);
                if cursor:cursor.done(n)
                continue
            old=previous_nodes.get(n['path'])
            if not recheck and not is_index and not store.ccns_system_article(site,n) and n['kind']=='article' and old and old['fingerprint']==n['fingerprint'] and old['status']=='failed' and n['path'] not in paths and not (cursor and cursor.progress.get('active')==n['path']):
                event('digest_deferred',path=n['path'],reason=old['reason'],read_performed=False)
                if cursor:cursor.done(n)
                continue
            if cursor:cursor.update(active=n['path'])
            event('digest_open',path=n['path'],title=n['title'])
            origin=transport.screen
            if store.read_started(db,site,board,n):transport.read_paths.add(n['path'])
            try:
                kind,reason=transport.open(n)
            except (BoardNavigationError,exceptions.ConnectionClosed,ConnectionError,TimeoutError) as exc:
                if n['path'] in transport.read_paths:store.record_read_started(db,site,board,n)
                store.status(db,site,board,n['path'],'failed',str(exc) or type(exc).__name__)
                targets=[p for p in paths if p==n['path'] or p.startswith(n['path']+'-')]
                if n['kind']=='directory':blocked.append(n['path'])
                event('digest_failed',path=n['path'],reason=str(exc) or type(exc).__name__,requested_targets=targets,stage='directory_navigation' if n['kind']=='directory' else 'article_open')
                current=transport.session._screen()
                if isinstance(exc,BoardNavigationError) and transport.is_dir(current) and (current==origin or getattr(exc,'confirmed_original_directory',False)):
                    transport.screen=current
                    if cursor:cursor.done(n)
                    continue
                if isinstance(exc,BoardNavigationError):
                    transport.relocate(parent)
                    if cursor:cursor.done(n)
                    continue
                raise
            if kind=='empty':
                if store.read_started(db,site,board,n):
                    store.status(db,site,board,n['path'],'failed','既有正文讀取證據，無法判為僅標題')
                    event('digest_failed',path=n['path'],reason='既有正文讀取證據，無法判為僅標題')
                    if cursor:cursor.done(n)
                    continue
                store.mark_empty(db,site,board,n['path'],n['fingerprint'],reason)
                event('digest_empty',path=n['path'],title=n['title']);
                if cursor:cursor.done(n)
                continue
            if kind=='restricted':
                store.status(db,site,board,n['path'],'restricted',reason);event('digest_restricted',path=n['path'],reason=reason)
                if cursor:cursor.done(n)
                continue
            if kind=='directory':
                store.confirm_title_clip(db,site,board,n,n.get('verified_source_title',''))
                walk(n['path'],depth+1)
                # The subtree is complete before the next network movement.
                # A disconnect while returning must not leave a stale question mark.
                store.status(db,site,board,n['path'],'listed')
                if cursor:cursor.done(n)
                transport.back(title)
            else:
                try:
                    store.record_read_started(db,site,board,n)
                    post=transport.read(n,title);ccns_index=None
                    if site=='CCNS' and is_index:
                        from ccns_digest import parse_index as parse_ccns_index
                        try:
                            ccns_index=parse_ccns_index(post,nodes)
                            post['index_source']='ccns_system';post['ccns_system_role']='index'
                        except ValueError as error:
                            post['ccns_system_role']='index_candidate_unverified'
                            event('digest_index_unparsed',path=n['path'],reason=str(error),fallback='preserve_existing_inventory' if fast_index else 'actual_directory_walk')
                    store.save_body(db,site,board,n,post)
                    source_rows=post['full_content'].splitlines()
                    source_title=next((re.sub(r'^\s*標題\s+','',row).strip() for row in source_rows[:3] if re.match(r'^\s*標題\s+',row)), '')
                    store.confirm_title_clip(db,site,board,n,source_title)
                    event('digest_saved',path=n['path'],title=n['title'])
                    if is_index and update_directory:
                        if site!='CCNS' or ccns_index is not None:
                            count=store.save_index_nodes(db,site,board,ccns_index) if site=='CCNS' else store.save_index_skeleton(db,site,board,post['full_content'])
                            event('digest_index_skeleton',path=n['path'],count=count)
                except (BoardNavigationError,exceptions.ConnectionClosed,ConnectionError,TimeoutError,ValueError) as exc:
                    reason=str(exc) or type(exc).__name__
                    store.status(db,site,board,n['path'],'failed',reason)
                    event('digest_failed',path=n['path'],reason=reason,error_kind=read_error_kind(reason),read_started=True)
                    if not isinstance(exc,(BoardNavigationError,ValueError)):raise
                    transport.diagnostic('read_failed')
                    current=transport.session._screen()
                    if reader(current):
                        try:transport.back(title)
                        except BoardNavigationError:transport.relocate(parent)
                    elif transport.is_dir(current) and current==origin:transport.screen=current
                    else:transport.relocate(parent)
                if cursor:cursor.done(n)
        if parent=='':
            known={n['path'] for n in store.entries(db,site,board)}
            for path in paths:
                if path not in known and not any(path==p or path.startswith(p+'-') for p in blocked):raise ValueError('指定路徑不存在或因上層權限無法盤點：'+path)
    try:
        transport.start()
        if root_only:
            nodes=transport.scan('');store.save_directory(db,site,board,'',nodes)
            if site=='CCNS':transport.save_list_styles(db,site,board,'',nodes)
            event('digest_root_verified',path='根目錄',count=len(nodes),ordinals=[n['ordinal'] for n in nodes])
            return
        walk('')
    finally:transport.restore()
