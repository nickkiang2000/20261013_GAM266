import json,sqlite3,tempfile,unittest
from pathlib import Path
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock,patch
from PyPtt import screens,command
import digest_archive as d
from digest_session import collect,listing,directory,DigestSession,reader
from board_session import BoardNavigationError


def node(path,kind='article',title=None,marker=''):
    return dict(path=path,parent=path.rpartition('-')[0],ordinal=int(path.split('-')[-1]),kind=kind,title=title or 'Title '+path,marker=marker,editor='tester',source_date='11/30/26')


def listing_screen(nodes,title='NickBoy',selected=1):
    rows=['【精華文章】 '+title+' 看板《NickBoy》','[→]讀取資料 [/]搜尋 [f]修改符號','編號 標 題 編 選 日 期']
    for n in nodes:
        rows.append(('>' if n['ordinal']==selected else ' ')+' '+str(n['ordinal'])+(n['marker'] or '.')+' '+{'directory':'◆','article':'◇','index':'◎'}[n['kind']]+' '+n['title']+'  '+n['editor']+' ['+n['source_date']+']')
    return '\n'.join(rows+['']*(23-len(rows))+['精華管理 (←)離開 (h)說明'])


class FakeCore:
    current_encoding='utf-8';last_timeout_was_silent=False
    config=SimpleNamespace(screen_height=24)
    def __init__(self):
        self.nodes={'':[node('1','index','精華區目錄索引'),node('2','directory','Folder'),node('3','directory','Restricted','X')],
                    '2':[node('2-'+str(i)) for i in range(1,27)]}
        self.parent='';self.selected=1;self.offset=0;self.article=None;self.page=0;self.keys=[];self.zero=False
        self.screen=listing_screen(self.nodes['']);self._decode_screen=lambda *a:None
    def get_screen_queue(self):return [self.screen]
    def _stream_screen(self,encoding,chunk):
        self.parsers.setdefault(encoding,screens.IncrementalScreen(encoding,24)).feed(chunk)
        return self.parsers[encoding].screen
    def render(self):
        if self.article:
            lines=[f'{self.article} line {i}' for i in range(1,31)]
            first=1+self.page*22;part=lines[first-1:first+22];last=first+len(part)-1
            footer=f'瀏覽 第 {self.page+1}/2 頁 ({100 if last==30 else 0}%) 目前顯示: 第 {first}~{last} 行 (←)離開'
            if self.zero and self.page==0:footer=footer.replace('第 1~23 行','第 0~23 行')
            return '\n'.join(part+['']*(23-len(part))+[footer])
        title='NickBoy' if not self.parent else 'Folder'
        return listing_screen(self.nodes[self.parent][self.offset:self.offset+20],title,self.selected)
    def send(self,key,targets,**kwargs):
        self.keys.append(key)
        key=key.replace(command.refresh,'')
        if key=='z':pass
        elif key=='i':
            assert self.parent=='', 'latest index must be opened from root'
            self.article='1';self.page=0
        elif key=='\x1b[4~':self.offset=max(0,len(self.nodes[self.parent])-20)
        elif key=='\x1b[1~':self.offset=0
        elif key=='\x1b[6~':
            if self.article:self.page+=1
            else:self.offset=min(self.offset+19,max(0,len(self.nodes[self.parent])-20))
        elif key.endswith(command.enter):
            self.selected=int(key[:-len(command.enter)]);self.offset=min(max(0,self.selected-1),max(0,len(self.nodes[self.parent])-20))
        elif key==command.right:
            n=next(n for n in self.nodes[self.parent] if n['ordinal']==self.selected)
            if n['path']=='3':
                text='\n'.join(['權限不足，僅限版主進入']+['']*22+['請按任意鍵繼續'])
                return self.wire(text,targets)
            if n['kind']=='directory':self.parent=n['path'];self.offset=0;self.selected=1
            else:self.article=n['path'];self.page=0
        elif key==command.left:
            if self.article:self.article=None;self.page=0
            else:self.parent='';self.offset=0
        elif key==command.space:pass
        else:raise AssertionError(repr(key))
        return self.wire(self.render(),targets)
    def wire(self,text,targets):
        self.parsers={}
        raw=('\x1b[?2026h\x1b[2J\x1b[H\x1b[0;37m'+'\r\n'.join(text.split('\n'))+'\x1b[?2026l').encode()
        for start in range(0,len(raw),7):
            end=min(start+7,len(raw));screen=self._stream_screen('utf-8',raw[start:end])
            for index,target in enumerate(targets):
                if target.is_match(screen,'>'):
                    assert end==len(raw),'premature frame acceptance'
                    self.screen=screen;return index
        raise AssertionError('No matching target: '+text)


class DigestTests(unittest.TestCase):
    def setUp(self):
        self.tmp=self.enterContext(tempfile.TemporaryDirectory());self.db=sqlite3.connect(':memory:');self.addCleanup(self.db.close)
        d.schema(self.db)
    def test_paths(self):
        self.assertEqual(d.parse_paths('2-6,2,3-1'),['2','3-1'])
        for value in ('0','../a','1--2','1,','1-0',None):
            with self.subTest(value=value),self.assertRaises(ValueError):d.parse_paths(value)
    def test_parse_symbols_permissions_and_nested_numeric_paths(self):
        nodes=[node('2-1','article'),node('2-2','directory',marker=')'),node('2-3','directory',marker='X')]
        self.assertEqual(listing(listing_screen(nodes),'NickBoy','2'),nodes)
        self.assertFalse(directory(listing_screen(nodes).replace('NickBoy','Other'),'NickBoy'))
    def test_incomplete_listing_does_not_replace_previous(self):
        d.save_directory(self.db,'PTT2','NickBoy','',[node('1')])
        with self.assertRaises(ValueError):d.save_directory(self.db,'PTT2','NickBoy','',[node('2')])
        self.assertEqual(len(d.entries(self.db,'PTT2','NickBoy')),1)
    def run_collect(self,paths,download,stop=lambda:None):
        core=FakeCore();session=SimpleNamespace(connect_core=core,_enter=lambda b:None,cursor='>',_screen=lambda:core.screen)
        old=core._stream_screen;events=[]
        with patch('digest_session.time.sleep'):
            collect(session,self.db,'PTT2','NickBoy',paths,download,stop,lambda e,**kw:events.append((e,kw)))
        self.assertEqual(core._stream_screen,old)
        return core,events
    def test_scan_only_saves_index_and_lists_all_nested_pages_and_denial(self):
        core,events=self.run_collect([],False)
        nodes=d.entries(self.db,'PTT2','NickBoy')
        self.assertEqual(len(nodes),29)
        self.assertEqual([n['path'] for n in nodes if n['status']=='saved'],['1'])
        self.assertEqual(next(n for n in nodes if n['path']=='3')['status'],'restricted')
        self.assertEqual(self.db.execute('select count(*) from digest_bodies').fetchone()[0],1)
    def test_selected_article_downloads_twice_then_resume_reuses_checkpoint(self):
        _,events=self.run_collect(['2-1'],True)
        self.assertEqual([k['path'] for e,k in events if e=='digest_saved'],['2-1'])
        _,events=self.run_collect(['2-1'],True)
        self.assertIn(('digest_reused',{'path':'2-1'}),events)
    def test_stop_preserves_confirmed_listing(self):
        calls=0
        class Stopped(Exception):pass
        def stop():
            nonlocal calls
            calls+=1
            if calls>8:raise Stopped()
        with self.assertRaises(Stopped):self.run_collect([],False,stop)
        self.assertGreater(len(d.entries(self.db,'PTT2','NickBoy')),0)
    def test_body_requires_verified_end_and_matching_fingerprint(self):
        d.save_directory(self.db,'PTT2','NickBoy','',[node('1')]);n=d.entries(self.db,'PTT2','NickBoy')[0]
        with self.assertRaises(ValueError):d.save_body(self.db,'PTT2','NickBoy',n,{'full_content':'partial'})
        post=dict(full_content='body',title='title',ansi_coverage={'total':1,'matched':1},ansi_diagnostics={'reached_end':True},ansi_lines={'0':[['body',['f7']]]})
        d.save_body(self.db,'PTT2','NickBoy',n,post)
        self.assertEqual(d.body(self.db,'PTT2','NickBoy',n),post)
        d.save_directory(self.db,'PTT2','NickBoy','',[node('1',title='changed')])
        self.assertIsNone(d.body(self.db,'PTT2','NickBoy',d.entries(self.db,'PTT2','NickBoy')[0]))
        self.assertEqual(self.db.execute('select count(*) from digest_bodies').fetchone()[0],1)
    def test_digest_only_export_and_return_link(self):
        import app,archive
        with closing(app.database(Path(self.tmp))) as db:
            d.save_directory(db,'PTT2','NickBoy','',[node('1','index','<index>')]);n=d.entries(db,'PTT2','NickBoy')[0]
            post=dict(full_content='body',title='<index>',ansi_coverage={'total':1,'matched':1},ansi_diagnostics={'reached_end':True},ansi_lines={'0':[['body',['f7']]]})
            d.save_body(db,'PTT2','NickBoy',n,post)
            archive.export_html(db,Path(self.tmp),index_only=True)
            self.assertEqual(db.execute('select count(*) from articles').fetchone()[0],0)
            index=(Path(self.tmp)/'index.html').read_text(encoding='utf-8')
            self.assertIn('&lt;index&gt;',index);self.assertNotIn('id="view-default"',index)
            self.assertIn('返回精華區',next((Path(self.tmp)/'digest').glob('*.html')).read_text(encoding='utf-8'))

    def test_zero_start_index_is_read_and_verified_twice(self):
        core=FakeCore();core.zero=True
        session=SimpleNamespace(connect_core=core,_enter=lambda b:None,cursor='>',_screen=lambda:core.screen)
        with patch('digest_session.time.sleep'):
            collect(session,self.db,'PTT2','NickBoy',['1'],True,lambda:None,lambda *a,**k:None)
        n=d.entries(self.db,'PTT2','NickBoy')[0]
        post=d.body(self.db,'PTT2','NickBoy',n)
        self.assertEqual(len(post['full_content'].splitlines()),30)
        self.assertTrue(post['ansi_diagnostics']['two_reads_match'])

    def test_unknown_symbol_or_truncated_row_is_not_silently_ignored(self):
        for text in [listing_screen([node('1')]).replace('◇','?'),listing_screen([node('1')]).replace('[11/30/26]','[11/30/')]:
            with self.assertRaises(BoardNavigationError):listing(text,'NickBoy')

    def test_background_job_authentication_collection_export_and_credential_cleanup(self):
        import app,digest_jobs
        core=FakeCore();api=SimpleNamespace(connect_core=core,login=Mock())
        core.close=Mock()
        session=SimpleNamespace(connect_core=core,_enter=lambda b:None,cursor='>',_screen=lambda:core.screen)
        config=dict(site='PTT2',board='NickBoy',folder=self.tmp,paths=['2-1'],action='download',user='dummy',password='synthetic',backup_mode='fill')
        state=dict(running=True,saved=0,updated=0,unresolved=0,reused_local=0,issues=[])
        with patch.object(app,'STATE',state),patch('PyPtt.API',return_value=api),patch('board_session.BoardSession',return_value=session),patch('digest_session.time.sleep'),patch('local_state.LOG_DIRECTORY',Path(self.tmp)/'logs'):
            app.STOP.clear();digest_jobs.work(app,config)
        self.assertEqual(state['result'],'done');self.assertFalse(state['running'])
        api.login.assert_called_once_with('dummy','synthetic',kick_other_session=False)
        core.close.assert_called_once();self.assertEqual(config,{})
        self.assertTrue((Path(self.tmp)/'index.html').is_file())
        self.assertEqual(state['saved'],1)
        self.assertEqual(state['digest_progress']['saved'],1)

    def test_digest_export_does_not_modify_ordinary_body_or_html(self):
        import app,archive,hashlib
        with closing(app.database(Path(self.tmp))) as db:
            app.save_article(db,'NickBoy',dict(aid='Sample01',title='normal',full_content='ordinary body',pass_format_check=True),site='PTT2',source_index=1)
            archive.export_html(db,Path(self.tmp))
            before=db.execute('select * from articles').fetchall()
            html=next((Path(self.tmp)/'articles').glob('*.html'));original=html.read_bytes()
            d.save_directory(db,'PTT2','NickBoy','',[node('1','index','index')])
            archive.export_html(db,Path(self.tmp),index_only=True)
            self.assertEqual(before,db.execute('select * from articles').fetchall())
            self.assertEqual(original,html.read_bytes())

    def test_unknown_login_screen_is_not_saved_as_article_diagnostic(self):
        core=FakeCore();core.screen='請輸入代號：someone\n請輸入密碼：'
        session=SimpleNamespace(connect_core=core,_screen=lambda:core.screen)
        transport=DigestSession(session,'NickBoy',lambda:None,lambda *a,**k:None)
        transport.buffers={'utf-8':bytearray(b'private login prompt')}
        with patch('local_state.LOG_DIRECTORY',Path(self.tmp)):
            transport.diagnostic('unknown')
        report=json.loads(next((Path(self.tmp)/'digest-diagnostics').glob('*.json')).read_text(encoding='utf-8'))
        self.assertTrue(report['screen_omitted']);self.assertEqual(report['screen'],'');self.assertEqual(report['raw'],{})


class DigestEntryRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp=self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch('local_state.LOG_DIRECTORY',Path(self.tmp)))

    def test_heading_and_columns_tolerate_blank_padding_but_require_board_and_footer(self):
        from digest_session import directory_checks
        text=listing_screen([node('1','index'),node('2','directory',marker='X')])
        padded='\n  \n'+text.replace('編號 標 題 編 選 日 期','編 號    標 題    編 選    日 期')+'\n'*10
        self.assertTrue(directory(padded,'NickBoy'))
        self.assertEqual(len(listing(padded,'NickBoy')),2)
        self.assertFalse(directory(padded.replace('NickBoy','OtherBoard'),'NickBoy'))
        self.assertFalse(directory(padded.replace('(h)說明',''),'NickBoy'))
        self.assertFalse(directory(padded.replace('精華管理','看板設定'),'NickBoy'))
        self.assertTrue(directory_checks(padded,'NickBoy')['columns'])

    def test_root_only_lists_without_opening_index_or_children(self):
        core=FakeCore();session=SimpleNamespace(connect_core=core,_enter=lambda b:None,cursor='>',_screen=lambda:core.screen)
        core.nodes['']=[node('1','index')]+[node(str(i),'directory',marker='X' if i==7 else '') for i in range(2,8)]+[node('8',marker='X')]
        with closing(sqlite3.connect(':memory:')) as db:
            collect(session,db,'PTT2','NickBoy',[],False,lambda:None,lambda *a,**k:None,root_only=True)
            self.assertEqual([n['path'] for n in d.entries(db,'PTT2','NickBoy')],[str(i) for i in range(1,9)])
            self.assertEqual(db.execute('select count(*) from digest_bodies').fetchone()[0],0)
        self.assertEqual(core.keys,['z','\x1b[4~'+command.refresh,'\x1b[1~'+command.refresh])
        self.assertNotIn(command.right,core.keys)

    def test_raw_digest_context_survives_a_blank_failed_terminal_parse(self):
        import base64
        from digest_session import directory_checks
        core=FakeCore();core.screen='\n'*23
        session=SimpleNamespace(connect_core=core,_screen=lambda:core.screen)
        transport=DigestSession(session,'NickBoy',lambda:None,lambda *a,**k:None)
        raw=('\x1b[2J\x1bM'+listing_screen([node('1','index')])).encode()
        transport.buffers={'utf-8':bytearray(raw)}
        transport.diagnostic('z')
        report=json.loads(next((Path(self.tmp)/'digest-diagnostics').glob('*.json')).read_text(encoding='utf-8'))
        self.assertFalse(report['screen_omitted'])
        self.assertEqual(base64.b64decode(report['raw']['utf-8']),raw)
        self.assertEqual(report['byte_counts']['utf-8'],len(raw))
        self.assertFalse(report['checks']['heading'])

    def test_diagnostic_has_rejection_flags_even_when_no_response_received(self):
        core=FakeCore();session=SimpleNamespace(connect_core=core,_screen=lambda:'')
        transport=DigestSession(session,'NickBoy',lambda:None,lambda *a,**k:None);transport.diagnostic('z')
        report=json.loads(next((Path(self.tmp)/'digest-diagnostics').glob('*.json')).read_text(encoding='utf-8'))
        self.assertEqual(report['byte_counts'],{});self.assertEqual(report['raw'],{})
        self.assertEqual(report['omission_reason'],'unrecognized_context')
        self.assertEqual(report['checks']['heading'],False)

    def test_actual_sdk_receive_and_board_session_hooks_accept_split_reverse_index_redraw(self):
        import PyPtt,asyncio
        from PyPtt import data_type
        from board_session import BoardSession
        from article_frame import BlankScreenControls
        text=listing_screen([node('1','index'),node('2','directory',marker='X')])
        raw=('\x1b[?2026h\x1b[2J\x1b[H\x1bM\x1b[H\x1b[0;37m'+'\r\n'.join(text.splitlines())+'\x1b[?2026l').encode()
        old=screens.IncrementalScreen('utf-8',24);old.feed(raw)
        self.assertTrue(old._bailed)
        self.assertFalse(directory(old.screen,'NickBoy'))
        for chunk_size in (1,7,len(raw)):
            with self.subTest(chunk_size=chunk_size):
                api=PyPtt.API(check_update=False,log_level=PyPtt.LogLevel.SILENT,screen_height=24)
                core=api.connect_core
                class Peer:
                    def __init__(self):self.sent=[];self.parts=[raw[i:i+chunk_size] for i in range(0,len(raw),chunk_size)]
                    async def send(self,data):self.sent.append(data)
                    async def recv(self):
                        if self.parts:return self.parts.pop(0)
                        raise AssertionError('SDK requested bytes after complete response')
                peer=Peer();core._core=peer;core.current_encoding='big5uao'
                session=BoardSession(api);session._enter=lambda board:None
                transport=DigestSession(session,'NickBoy',lambda:None,lambda *a,**k:None)
                try:
                    transport.start()
                    self.assertEqual(peer.sent,[b'z'])
                    self.assertTrue(directory(transport.screen,'NickBoy'))
                    self.assertEqual(core.current_encoding,'utf-8')
                    self.assertEqual(len(listing(transport.screen,'NickBoy')),2)
                    self.assertEqual(transport.controls['utf-8'].removed,1)
                    self.assertFalse(core._stream_parsers['utf-8']._bailed)
                    self.assertEqual(len(transport.packed),24)
                finally:
                    transport.restore()
                    if core._loop and not core._loop.is_closed():core._loop.close()

    def test_raw_login_prompt_is_omitted_even_if_board_text_is_present(self):
        core=FakeCore();core.screen='\n'*23
        session=SimpleNamespace(connect_core=core,_screen=lambda:core.screen)
        transport=DigestSession(session,'NickBoy',lambda:None,lambda *a,**k:None)
        transport.buffers={'utf-8':bytearray((listing_screen([node('1','index')])+'\n請輸入密碼：').encode())}
        transport.diagnostic('z')
        report=json.loads(next((Path(self.tmp)/'digest-diagnostics').glob('*.json')).read_text(encoding='utf-8'))
        self.assertEqual(report['raw'],{});self.assertEqual(report['omission_reason'],'login_prompt')


class LatestDigestIndexTests(unittest.TestCase):
    def test_root_i_is_used_twice_and_saved_as_first_article(self):
        core=FakeCore();core.selected=3
        session=SimpleNamespace(connect_core=core,_enter=lambda b:None,cursor='>',_screen=lambda:core.screen)
        with closing(sqlite3.connect(':memory:')) as db,patch('digest_session.time.sleep'):
            collect(session,db,'PTT2','NickBoy',['1'],True,lambda:None,lambda *a,**k:None)
            nodes=d.entries(db,'PTT2','NickBoy')
            self.assertEqual(nodes[0]['path'],'1');self.assertEqual(nodes[0]['kind'],'index')
            post=d.body(db,'PTT2','NickBoy',nodes[0])
            self.assertEqual(post['index_source'],'root_i')
            self.assertTrue(post['ansi_diagnostics']['two_reads_match'])
            self.assertEqual(len(post['full_content'].splitlines()),30)
            self.assertEqual(core.keys.count('i'),2)
            self.assertNotIn(command.right,core.keys)
            self.assertNotIn('1'+command.enter+command.refresh,core.keys)

    def test_old_index_checkpoint_is_refreshed_using_i(self):
        with closing(sqlite3.connect(':memory:')) as db,patch('digest_session.time.sleep'):
            def run():
                core=FakeCore();session=SimpleNamespace(connect_core=core,_enter=lambda b:None,cursor='>',_screen=lambda:core.screen)
                collect(session,db,'PTT2','NickBoy',['1'],True,lambda:None,lambda *a,**k:None)
                return core
            run();n=d.entries(db,'PTT2','NickBoy')[0]
            old=d.body(db,'PTT2','NickBoy',n);old.pop('index_source');d.save_body(db,'PTT2','NickBoy',n,old)
            core=run();self.assertEqual(core.keys.count('i'),2)
            core=run();self.assertEqual(core.keys.count('i'),2)


class DigestBoardEntryTests(unittest.TestCase):
    def setUp(self):
        from PyPtt import i18n,data_type
        i18n.init(data_type.Language.MANDARIN)
        self.tmp=self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch('local_state.LOG_DIRECTORY',Path(self.tmp)/'logs'))

    def test_real_sdk_silent_board_wait_gets_one_verified_refresh_then_z(self):
        import PyPtt,asyncio
        from board_session import BoardSession
        normal='\n'.join(['【板主:tester】 Test board 看板《NickBoy》','[→]閱讀 [z]精華區 [i]看板設定','編號 日 期 作 者 文 章 標 題','> 1 tester article']+['']*19+['文章選讀 (b)進板 (jk)相關主題 (h)說明'])
        digest=listing_screen([node('1','index'),node('2','directory')])
        def redraw(text,complete=True):
            return ('\x1b[?2026h\x1b[2J\x1b[H'+'\r\n'.join(text.splitlines())+('\x1b[?2026l' if complete else '')).encode()
        api=PyPtt.API(check_update=False,log_level=PyPtt.LogLevel.SILENT,screen_height=24)
        core=api.connect_core;core.config.screen_timeout=.02;core.current_encoding='utf-8'
        class Peer:
            def __init__(self):self.sent=[];self.queue=[]
            async def send(self,data):
                self.sent.append(data)
                if len(self.sent)==1:self.queue.append(redraw('\n'.join(normal.splitlines()[:2]+['']*22),False))
                elif data==command.refresh.encode():self.queue.append(redraw(normal))
                elif data==b'z':self.queue.append(redraw(digest))
                else:raise AssertionError('Unexpected key '+repr(data))
            async def recv(self):
                if self.queue:return self.queue.pop(0)
                await asyncio.sleep(60)
        peer=Peer();core._core=peer;session=BoardSession(api);events=[]
        transport=DigestSession(session,'NickBoy',lambda:None,lambda e,**kw:events.append((e,kw)))
        try:
            transport.start()
            self.assertEqual(peer.sent[1:],[command.refresh.encode(),b'z'])
            self.assertTrue(directory(transport.screen,'NickBoy'))
            self.assertEqual(session.board,'NickBoy')
            self.assertTrue(any(e=='digest_board_list_recovered' for e,k in events))
        finally:
            transport.restore()
            if core._loop and not core._loop.is_closed():core._loop.close()

    def test_unknown_screen_or_real_disconnect_does_not_get_refresh_or_z(self):
        from PyPtt import exceptions
        for quiet,bound in ((True,False),(False,True)):
            with self.subTest(quiet=quiet,bound=bound):
                core=FakeCore();core.last_timeout_was_silent=quiet
                session=SimpleNamespace(connect_core=core,_enter=Mock(side_effect=exceptions.ConnectionClosed()),_screen=lambda:'',_matches_board_list=Mock(return_value=bound),_checked_send=Mock())
                transport=DigestSession(session,'NickBoy',lambda:None,lambda *a,**k:None)
                try:
                    with self.assertRaises(exceptions.ConnectionClosed):transport.start()
                    session._checked_send.assert_not_called();self.assertEqual(core.keys,[])
                finally:transport.restore()

    def test_failed_refresh_is_not_retried(self):
        from PyPtt import exceptions
        core=FakeCore();core.last_timeout_was_silent=True
        session=SimpleNamespace(connect_core=core,_enter=Mock(side_effect=exceptions.ConnectionClosed()),_screen=lambda:'',_matches_board_list=Mock(return_value=True),_checked_send=Mock(side_effect=BoardNavigationError('still unknown')),_list_targets=Mock(return_value=[]))
        transport=DigestSession(session,'NickBoy',lambda:None,lambda *a,**k:None)
        try:
            with self.assertRaises(BoardNavigationError):transport.start()
            session._checked_send.assert_called_once_with(command.refresh,[],refresh=False)
            self.assertEqual(core.keys,[])
        finally:transport.restore()

    def test_entry_failure_keeps_existing_index_and_skips_export(self):
        import app,digest_jobs
        from PyPtt import exceptions
        index=Path(self.tmp)/'index.html';index.write_bytes(b'original offline index')
        core=FakeCore();core.last_timeout_was_silent=False;core.close=Mock()
        api=SimpleNamespace(connect_core=core,login=Mock())
        session=SimpleNamespace(connect_core=core,_enter=Mock(side_effect=exceptions.ConnectionClosed()),_screen=lambda:'')
        state=dict(running=True,saved=0,updated=0,unresolved=0,reused_local=0,issues=[])
        config=dict(site='PTT2',board='NickBoy',folder=self.tmp,paths=[],action='root',user='dummy',password='synthetic')
        with patch.object(app,'STATE',state),patch('PyPtt.API',return_value=api),patch('board_session.BoardSession',return_value=session),patch('archive.export_html') as export:
            app.STOP.clear();digest_jobs.work(app,config)
        export.assert_not_called();self.assertEqual(index.read_bytes(),b'original offline index')
        self.assertEqual(state['result'],'failed');self.assertFalse(state['running'])
        logs=list((Path(self.tmp)/'logs').glob('*.log'))
        self.assertIn('no_verified_directory_or_body_changed',logs[0].read_text(encoding='utf-8'))

    def test_partial_read_only_header_requires_exact_board_and_read_command(self):
        from digest_session import bound_board_header
        text='【板主:tester】 Test 看板《NickBoy》\n[→]閱讀 [i]看板設定'
        self.assertTrue(bound_board_header(text,'NickBoy'))
        self.assertFalse(directory(text,'NickBoy'))
        for invalid in (text.replace('NickBoy','Other'),text.replace('閱讀','修改'),text.replace('【板主','【管理權限')):
            self.assertFalse(bound_board_header(invalid,'NickBoy'))


class DigestReadOnlyFooterTests(unittest.TestCase):
    def test_read_only_digest_list_footer_and_single_space_before_editor(self):
        nodes=[node('1','index')]+[node(str(i),'directory',marker='X' if i==7 else '') for i in range(2,8)]+[node('8',title='-'*42,marker='X')]
        text=listing_screen(nodes).replace('精華管理 (←)離開 (h)說明','精華列表 (c)複製項目 (→)讀取資料(%/)搜尋(dPgUp)上頁 (←)離開 (h)說明')
        # A title filling its display column leaves one separator before ID.
        text=text.replace('-'*42+'  tester','-'*42+' tester')
        self.assertTrue(directory(text,'NickBoy'))
        parsed=listing(text,'NickBoy')
        self.assertEqual(parsed,nodes)
        self.assertEqual(parsed[-1]['title'],'-'*42)
        self.assertEqual(parsed[-1]['editor'],'tester')
        self.assertFalse(directory(text.replace('精華列表','文章列表'),'NickBoy'))
        self.assertFalse(directory(text.replace('NickBoy','Other'),'NickBoy'))


class DigestMenuStyleTests(unittest.TestCase):
    def setUp(self):
        self.tmp=self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch('local_state.LOG_DIRECTORY',Path(self.tmp)))
    def transport(self):
        core=FakeCore();events=[]
        terminal=SimpleNamespace(snapshot=lambda encoding:['different rendered text']+['']*23,diagnostics=lambda:{})
        session=SimpleNamespace(connect_core=core,terminal_state=terminal,_screen=lambda:core.screen)
        transport=DigestSession(session,'NickBoy',lambda:None,lambda e,**k:events.append(e))
        transport.install();self.addCleanup(transport.restore)
        return core,transport,events
    def test_verified_directory_metadata_survives_menu_style_difference(self):
        core,transport,events=self.transport()
        transport.send('z',transport.is_dir)
        self.assertTrue(directory(transport.screen,'NickBoy'))
        self.assertEqual(len(listing(transport.screen,'NickBoy')),3)
        self.assertIsNone(transport.packed)
        self.assertIn('digest_directory_style_unverified',events)
        report=json.loads(next((Path(self.tmp)/'digest-diagnostics').glob('*.json')).read_text(encoding='utf-8'))
        self.assertTrue(report['colored_screen']);self.assertTrue(report['color_difference_rows'])
    def test_article_color_difference_still_rejects_article(self):
        from digest_session import reader,PAGE_DOWN
        core,transport,events=self.transport();core.article='1'
        with self.assertRaisesRegex(BoardNavigationError,'精華文章正文文字與配色'):
            transport.send(PAGE_DOWN,reader)
        self.assertNotIn('digest_directory_style_unverified',events)


class DigestReaderFooterTests(unittest.TestCase):
    def test_only_reader_controls_differ_but_all_saved_body_rows_must_match(self):
        from ansi_capture import StyledLine
        from color_evidence import ALL
        import tempfile
        core=FakeCore();events=[]
        class FooterTerminal:
            def diagnostics(self):return {}
            def snapshot(self,encoding):
                rows=core.screen.split('\n');rows[-1]=rows[-1].replace('離開','離開*')
                return [StyledLine(row,None,tuple([('f7',)]*len(row)),tuple([ALL]*len(row))) for row in rows]
        session=SimpleNamespace(connect_core=core,terminal_state=FooterTerminal(),activate_terminal_state=lambda:None,_enter=lambda b:None,_screen=lambda:core.screen,cursor='>')
        with tempfile.TemporaryDirectory() as folder,closing(sqlite3.connect(':memory:')) as db,patch('local_state.LOG_DIRECTORY',Path(folder)),patch('digest_session.time.sleep'):
            collect(session,db,'PTT2','NickBoy',['1'],True,lambda:None,lambda e,**k:events.append(e))
            n=d.entries(db,'PTT2','NickBoy')[0];post=d.body(db,'PTT2','NickBoy',n)
            self.assertTrue(post['ansi_diagnostics']['two_reads_match'])
            self.assertEqual(len(post['full_content'].splitlines()),30)
            self.assertNotIn('離開',post['full_content'])
            self.assertEqual(post['ansi_coverage'],dict(total=30,matched=30))
            self.assertEqual(events.count('digest_reader_footer_style_unverified'),1)


class DigestNavigationV308Tests(unittest.TestCase):
    def test_parent_heading_padding_can_change_but_identity_cannot(self):
        core=FakeCore()
        session=SimpleNamespace(connect_core=core,_screen=lambda:core.screen)
        transport=DigestSession(session,'NickBoy',lambda:None,lambda *a,**k:None)
        actual='【精華文章】     ◆ Same folder     看板《NickBoy》'
        def returned(*args):transport.screen=actual+'\n'
        transport.send=returned
        transport.back('【精華文章】 ◆ Same folder 看板《NickBoy》')
        with self.assertRaisesRegex(BoardNavigationError,'未返回預期父目錄'):
            transport.back('【精華文章】 ◆ Other folder 看板《NickBoy》')

    def test_selected_download_skips_index_and_has_no_twenty_second_pause(self):
        import sqlite3
        from contextlib import closing
        core=FakeCore();events=[]
        session=SimpleNamespace(connect_core=core,_enter=lambda b:None,cursor='>',_screen=lambda:core.screen)
        with closing(sqlite3.connect(':memory:')) as db,patch('digest_session.time.sleep') as sleep:
            collect(session,db,'PTT2','NickBoy',['2-1'],True,lambda:None,lambda e,**k:events.append(e))
            self.assertNotIn('i',core.keys)
            self.assertNotIn('digest_rest',events)
            sleep.assert_not_called()


class DigestReaderV309Tests(unittest.TestCase):
    def styled(self,rows,style=('f7',)):
        from ansi_capture import CapturedLine
        return [CapturedLine(row,((row,style),) if row else ()) for row in rows]
    def test_short_header_article_includes_final_source_row_and_discards_only_padding(self):
        rows=['作者 tester 看板 NickBoy','標題 Sample','時間 Sample','separator']+['content']*10+['From: source']+['']*8
        from digest_session import normalize_digest_page
        plain,styled,footer=normalize_digest_page(rows,self.styled(rows),'瀏覽 第 1/1 頁 (100%) 目前顯示: 第 01~14 行',header_offset=True)
        self.assertEqual(len(plain),15);self.assertEqual(plain[-1],'From: source')
        self.assertIn('01~15',footer)
        from ansi_capture import NumberedArticle
        collector=NumberedArticle(page_mode=True,allow_wrapping=True);collector.observe(plain,footer,at_end=True,styled=styled)
        self.assertEqual(collector.assemble(),'\n'.join(rows[:15]))
    def test_background_padding_is_never_discarded(self):
        from digest_session import normalize_digest_page
        rows=['source',' '];styles=self.styled(rows,('b4',))
        plain,_,_=normalize_digest_page(rows,styles,'瀏覽 第 1/1 頁 (100%) 目前顯示: 第 1~1 行')
        self.assertEqual(len(plain),2)
    def test_known_78_column_wrap_matches_declared_source_count(self):
        from ansi_capture import CapturedLine
        from digest_session import normalize_digest_page
        prefix='x'*77
        rows=[prefix+'\\','continuation','next']
        styles=[CapturedLine(rows[0],((prefix,('f3',)),('\\',('f7','hl')))),CapturedLine(rows[1],(('continuation',('f3',)),)),CapturedLine(rows[2],(('next',('f3',)),))]
        plain,styled,_=normalize_digest_page(rows,styles,'瀏覽 第 1 頁 (0%) 目前顯示: 第 1~2 行')
        self.assertEqual(plain,[prefix+'continuation','next'])
    def test_checked_directory_update_refreshes_index_even_if_cached(self):
        with closing(sqlite3.connect(':memory:')) as db:
            def run():
                core=FakeCore();session=SimpleNamespace(connect_core=core,_enter=lambda b:None,cursor='>',_screen=lambda:core.screen)
                collect(session,db,'PTT2','NickBoy',['2-1'],True,lambda:None,lambda *a,**k:None,update_directory=True)
                return core
            run();self.assertEqual(run().keys.count('i'),2)
    def test_offline_has_separate_compact_and_aligned_review_panels(self):
        with closing(sqlite3.connect(':memory:')) as db:
            d.schema(db);d.save_directory(db,'PTT2','NickBoy','',[node('1','index'),node('2','directory')])
            html=d.digest_panels(db,'PTT2','NickBoy')
            self.assertIn('data-archive-view="digest-download"',html)
            self.assertIn('data-digest-parent=""',html)
            self.assertIn('digest-tree-row',html)


class DigestMultiPageExtentTests(unittest.TestCase):
    def test_header_extent_offset_reconciles_first_and_final_windows(self):
        from digest_session import normalize_digest_page
        from ansi_capture import NumberedArticle,CapturedLine
        source=['作者 tester 看板 NickBoy','標題 Sample','時間 Sample']+[f'source {i}' for i in range(4,26)]
        capture=NumberedArticle(page_mode=True,allow_wrapping=True)
        for rows,footer,end in [(source[:23],'瀏覽 第 1/2 頁 (0%) 目前顯示: 第 1~22 行',False),(source[2:],'瀏覽 第 2/2 頁 (100%) 目前顯示: 第 3~24 行',True)]:
            styled=[CapturedLine(r,((r,('f7',)),)) for r in rows]
            plain,painted,status=normalize_digest_page(rows,styled,footer,header_offset=True)
            capture.observe(plain,status,at_end=end,styled=painted)
        self.assertEqual(capture.assemble(),'\n'.join(source))
        self.assertEqual(capture.color_conflicts,0)


class DigestPageExtentV310Tests(unittest.TestCase):
    def test_first_page_adjustment_does_not_make_full_later_page_24_lines(self):
        from digest_session import normalize_digest_page
        from ansi_capture import CapturedLine
        rows=[f'row {i}' for i in range(23)];styles=[CapturedLine(r,((r,('f7',)),)) for r in rows]
        plain,_,footer=normalize_digest_page(rows,styles,'瀏覽 第 2 頁 (50%) 目前顯示: 第 22~44 行',header_offset=True)
        self.assertEqual(len(plain),23);self.assertIn('22~44',footer)
    def test_digest_rows_have_stable_paths_for_keyboard_restore(self):
        with closing(sqlite3.connect(':memory:')) as db:
            d.schema(db);d.save_directory(db,'PTT2','NickBoy','',[node('1','index'),node('2','directory')])
            html=d.render_digest_browser(db,'PTT2','NickBoy')
            self.assertIn('data-digest-path="1"',html);self.assertIn('data-digest-turn="1"',html)


class DigestNextVersionTests(unittest.TestCase):
    def setUp(self):
        self.tmp=self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch('local_state.LOG_DIRECTORY',Path(self.tmp)/'logs'))
        self.db=sqlite3.connect(':memory:');self.addCleanup(self.db.close);d.schema(self.db)

    def collect(self,core,paths,**kwargs):
        session=SimpleNamespace(connect_core=core,_enter=lambda b:None,cursor='>',_screen=lambda:core.screen)
        events=[]
        with patch('digest_session.time.sleep'):
            collect(session,self.db,'PTT2','NickBoy',paths,True,lambda:None,lambda e,**k:events.append((e,k)),**kwargs)
        return events

    def test_excluded_subtree_is_never_opened_and_other_siblings_continue(self):
        core=FakeCore()
        events=self.collect(core,['2'],excluded_paths=['2-1'])
        saved=[k['path'] for e,k in events if e=='digest_saved']
        self.assertNotIn('2-1',saved);self.assertIn('2-2',saved);self.assertEqual(len(saved),25)
        events=self.collect(FakeCore(),['2'],excluded_paths=['2-1'])
        self.assertEqual(sum(e=='digest_reused' for e,k in events),25)

    def test_silent_restricted_directory_is_skipped_without_losing_following_article(self):
        class SilentCore(FakeCore):
            def send(self,key,targets,**kwargs):
                if key==command.right and self.parent=='' and self.selected==3:return -1
                return super().send(key,targets,**kwargs)
        core=SilentCore();core.nodes[''].append(node('4'))
        events=self.collect(core,['3','4'])
        self.assertIn('3',[k['path'] for e,k in events if e=='digest_restricted'])
        self.assertIn('4',[k['path'] for e,k in events if e=='digest_saved'])
        self.assertEqual(next(n for n in d.entries(self.db,'PTT2','NickBoy') if n['path']=='3')['status'],'restricted')

    def test_unmarked_silent_failure_is_recorded_and_next_article_continues(self):
        class SilentCore(FakeCore):
            def send(self,key,targets,**kwargs):
                if key==command.right and self.parent=='' and self.selected==3:return -1
                return super().send(key,targets,**kwargs)
        core=SilentCore();core.nodes[''][2]['marker']='';core.nodes[''].append(node('4'))
        events=self.collect(core,['3','4'])
        self.assertIn('3',[k['path'] for e,k in events if e=='digest_failed'])
        self.assertIn('4',[k['path'] for e,k in events if e=='digest_saved'])

    def test_index_identity_does_not_depend_on_ordinal_or_article_title(self):
        core=FakeCore();core.nodes['']=[node('1',title='不是正式索引'),node('2','index','正式目錄'),node('3','directory',marker='X')]
        self.collect(core,['2'])
        self.assertEqual(core.keys.count('i'),2)
        self.assertNotIn('2'+command.enter+command.refresh,core.keys)
        nodes=d.entries(self.db,'PTT2','NickBoy')
        self.assertIsNone(d.body(self.db,'PTT2','NickBoy',nodes[0]))
        self.assertEqual(d.body(self.db,'PTT2','NickBoy',nodes[1])['index_source'],'root_i')

    def test_generated_index_builds_provisional_tree_and_preserves_verified_metadata(self):
        text='序號 精華區主題\n────────\n 1. ◎ 索引\n 2. ◆ Folder\n 2. 1. ◆ Nested\n 2. 1. 1. ◇ Long\\\n title\n'
        d.save_directory(self.db,'PTT2','NickBoy','',[node('1','index','索引'),node('2','directory','Folder')])
        self.assertEqual(d.save_index_skeleton(self.db,'PTT2','NickBoy',text),4)
        nodes=d.entries(self.db,'PTT2','NickBoy');self.assertEqual(nodes[-1]['title'],'Long title')
        self.assertEqual(nodes[1]['editor'],'tester');self.assertEqual(nodes[-1]['editor'],'')
        d.save_directory(self.db,'PTT2','NickBoy','2',[node('2-1','directory','Nested')])
        self.assertIn('2-1-1',[n['path'] for n in d.entries(self.db,'PTT2','NickBoy')])
        for bad in ['索引文章\n1. ◇ ordinary','序號 精華區主題\n2.1. ◇ missing parent','序號 精華區主題\n1. ◇ a\n1. ◇ b']:
            with self.assertRaises(ValueError):d.parse_index(bad)

    def test_digest_refresh_reports_digest_units_and_keeps_ordinary_html(self):
        import app,archive
        folder=Path(self.tmp)/'backup';folder.mkdir()
        with closing(app.database(folder)) as db:
            app.save_article(db,'NickBoy',dict(aid='Sample01',title='normal',full_content='ordinary',pass_format_check=True),site='PTT2',source_index=1)
            archive.export_html(db,folder)
            d.save_directory(db,'PTT2','NickBoy','',[node('1','directory')])
        ordinary=next((folder/'articles').glob('*.html'));before=ordinary.read_bytes()
        state=dict(running=True,html_written=0)
        with patch.object(app,'STATE',state):app.export_existing(folder,'digest','PTT2','NickBoy')
        self.assertEqual(state['result'],'done');self.assertEqual(state['digest_offline_items'],1)
        self.assertEqual(state['content_kind'],'digest_refresh');self.assertEqual(ordinary.read_bytes(),before)


    def test_directory_update_builds_index_tree_without_walking_all_subfolders(self):
        content='序號 精華區主題\n────\n1. ◎ 索引\n2. ◆ Folder\n2.1. ◇ Child'
        post=dict(full_content=content,ansi_coverage={'total':5,'matched':5},ansi_diagnostics={'reached_end':True},ansi_lines={str(i):[[r,['f7']]] for i,r in enumerate(content.splitlines())})
        transport=Mock();transport.screen=listing_screen([node('1','index'),node('2','directory')])
        transport.scan.return_value=[node('1','index'),node('2','directory')]
        transport.open.return_value=('article','');transport.read.return_value=post
        with patch('digest_session.DigestSession',return_value=transport):
            collect(Mock(),self.db,'PTT2','NickBoy',[],False,lambda:None,lambda *a,**k:None,True,update_directory=True)
        transport.scan.assert_called_once_with('')
        self.assertIn('2-1',[n['path'] for n in d.entries(self.db,'PTT2','NickBoy')])

    def test_directory_update_forces_backend_recheck_even_if_client_requests_fill(self):
        import app,digest_jobs
        request=SimpleNamespace(path='/digest/start',reply=Mock())
        config=dict(site='PTT2',board='NickBoy',folder=self.tmp,action='scan',paths='',user='tester',password='synthetic',backup_mode='fill',update_directory='on')
        with patch.object(app,'STATE',dict(running=False)),patch.object(app,'active_rate_limits',return_value={}),patch('digest_jobs.threading.Thread') as thread:
            digest_jobs.handle(app,request,config)
            task_config=thread.call_args.kwargs['args'][1]
            self.assertEqual(task_config['backup_mode'],'recheck')
            self.assertEqual(task_config['update_directory'],'on')
