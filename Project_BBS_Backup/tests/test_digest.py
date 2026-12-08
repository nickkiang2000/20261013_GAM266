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
        if getattr(self,'board_view',False):return '【板主:tester】 看板《NickBoy》\n[i]看板設定 閱讀\n文章列表'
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
        if key in ('z',''):self.board_view=False
        elif key=='i':
            assert self.parent=='', 'latest index must be opened from root'
            self.article='1';self.page=0
        elif key=='\x1b[4~':self.offset=max(0,len(self.nodes[self.parent])-20)
        elif key=='\x1b[1~':self.offset=0
        elif key=='\x1b[6~':
            if self.article:self.page+=1
            else:self.offset=min(self.offset+19,max(0,len(self.nodes[self.parent])-20))
        elif key==command.enter:return self.send(command.right,targets,**kwargs)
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
            elif self.parent:self.parent='';self.offset=0
            else:self.board_view=True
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
    def test_selected_article_downloads_once_then_resume_reuses_checkpoint(self):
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


    def test_title_only_empty_directory_title_uses_verified_index_display_without_changing_identity(self):
        nodes=[node('1','index','Index'),node('2')];nodes[1]['title']=''
        d.save_directory(self.db,'PTT2','NickBoy','',nodes)
        nodes=d.entries(self.db,'PTT2','NickBoy');raw=nodes[1];d.mark_empty(self.db,'PTT2','NickBoy','2',raw['fingerprint'],'title-only')
        content='序號 精華區主題\n1. ◎ Index\n2. ◇ Original note title'
        post=dict(full_content=content,index_source='root_i',ansi_coverage={'total':3,'matched':3},ansi_diagnostics={'reached_end':True})
        d.save_body(self.db,'PTT2','NickBoy',nodes[0],post)
        self.assertEqual(d.reconcile_index_titles(self.db,'PTT2','NickBoy'),1)
        current=d.entries(self.db,'PTT2','NickBoy')[1]
        self.assertEqual((current['title'],current['fingerprint']),('',raw['fingerprint']))
        self.assertEqual(current['display_title'],'Original note title');self.assertTrue(current['complete']);self.assertIsNone(d.body(self.db,'PTT2','NickBoy',current))
        html=d.render_digest_browser(self.db,'PTT2','NickBoy');self.assertIn('Original note title',html);self.assertIn('僅標題，無正文',html)
        post.pop('index_source');d.save_body(self.db,'PTT2','NickBoy',nodes[0],post);d.reconcile_index_titles(self.db,'PTT2','NickBoy')
        self.assertEqual(d.entries(self.db,'PTT2','NickBoy')[1]['display_title'],'')

    def test_zero_start_index_is_read_once_and_verified(self):
        core=FakeCore();core.zero=True
        session=SimpleNamespace(connect_core=core,_enter=lambda b:None,cursor='>',_screen=lambda:core.screen)
        with patch('digest_session.time.sleep'):
            collect(session,self.db,'PTT2','NickBoy',['1'],True,lambda:None,lambda *a,**k:None)
        n=d.entries(self.db,'PTT2','NickBoy')[0]
        post=d.body(self.db,'PTT2','NickBoy',n)
        self.assertEqual(len(post['full_content'].splitlines()),30)
        self.assertTrue(post['ansi_diagnostics']['read_attempts']==1)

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
    def test_root_i_is_used_once_and_saved_as_first_article(self):
        core=FakeCore();core.selected=3
        session=SimpleNamespace(connect_core=core,_enter=lambda b:None,cursor='>',_screen=lambda:core.screen)
        with closing(sqlite3.connect(':memory:')) as db,patch('digest_session.time.sleep'):
            collect(session,db,'PTT2','NickBoy',['1'],True,lambda:None,lambda *a,**k:None)
            nodes=d.entries(db,'PTT2','NickBoy')
            self.assertEqual(nodes[0]['path'],'1');self.assertEqual(nodes[0]['kind'],'index')
            post=d.body(db,'PTT2','NickBoy',nodes[0])
            self.assertEqual(post['index_source'],'root_i')
            self.assertTrue(post['ansi_diagnostics']['read_attempts']==1)
            self.assertEqual(len(post['full_content'].splitlines()),30)
            self.assertEqual(core.keys.count('i'),1)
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
            core=run();self.assertEqual(core.keys.count('i'),1)
            core=run();self.assertEqual(core.keys.count('i'),1)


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
            self.assertTrue(post['ansi_diagnostics']['read_attempts']==1)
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
            run();self.assertEqual(run().keys.count('i'),1)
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
        self.assertIn('3',[k['path'] for e,k in events if e=='digest_failed'])
        self.assertFalse(any(e=='digest_restricted' and k['path']=='3' for e,k in events))
        self.assertIn('4',[k['path'] for e,k in events if e=='digest_saved'])
        self.assertEqual(next(n for n in d.entries(self.db,'PTT2','NickBoy') if n['path']=='3')['status'],'failed')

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
        self.assertEqual(core.keys.count('i'),1)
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


class DigestV310Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=self.enterContext(tempfile.TemporaryDirectory());self.enterContext(patch('local_state.LOG_DIRECTORY',Path(self.tmp)))
        self.db=sqlite3.connect(':memory:');self.addCleanup(self.db.close);d.schema(self.db)

    def test_inline_exclusion_is_order_independent_and_validated(self):
        self.assertEqual(d.parse_selection('2-9-1, !2-9-1-1'),(['2-9-1'],['2-9-1-1']))
        self.assertEqual(d.parse_selection(' !2-9-1-1，2-9-1 '),(['2-9-1'],['2-9-1-1']))
        for text in ['!','!2-9','2-9,!3','2-9,,!2-9-1','2-9,!../x','2.9']:
            with self.subTest(text=text),self.assertRaises(ValueError):d.parse_selection(text)

    def test_confirmed_title_only_item_is_complete_and_fingerprint_bound(self):
        d.save_directory(self.db,'PTT2','NickBoy','',[node('1')]);n=d.entries(self.db,'PTT2','NickBoy')[0]
        d.mark_empty(self.db,'PTT2','NickBoy','1',n['fingerprint'])
        n=d.entries(self.db,'PTT2','NickBoy')[0]
        self.assertTrue(n['complete']);self.assertEqual(n['status'],'empty');self.assertTrue(d.confirmed_empty(self.db,'PTT2','NickBoy',n));self.assertEqual(d.offline_items(self.db,'PTT2','NickBoy'),1)
        d.save_directory(self.db,'PTT2','NickBoy','',[node('1',title='changed')]);n=d.entries(self.db,'PTT2','NickBoy')[0]
        self.assertFalse(d.confirmed_empty(self.db,'PTT2','NickBoy',n));self.assertFalse(n['complete'])

    def test_empty_directory_is_normal_but_unknown_blank_screen_is_not(self):
        class EmptyCore(FakeCore):
            def render(self):
                text=super().render()
                if self.parent=='2':
                    rows=text.splitlines();rows[1]='[i]目錄索引';rows[3]='《精華區》尚在吸取天地間的日月精華中... :)';text='\n'.join(rows)
                return text
        core=EmptyCore();core.nodes['2']=[]
        session=SimpleNamespace(connect_core=core,_enter=lambda b:None,cursor='>',_screen=lambda:core.screen)
        events=[]
        collect(session,self.db,'PTT2','NickBoy',['2'],True,lambda:None,lambda e,**k:events.append((e,k)))
        n=next(n for n in d.entries(self.db,'PTT2','NickBoy') if n['path']=='2');self.assertEqual(n['status'],'listed');self.assertTrue(n['complete'])
        self.assertFalse(directory('\n'*24,'NickBoy'))
        self.assertNotIn('digest_failed',[e for e,k in events])

    def test_parent_completion_requires_all_children_and_verified_directory(self):
        d.save_directory(self.db,'PTT2','NickBoy','',[node('1','directory')]);d.save_directory(self.db,'PTT2','NickBoy','1',[node('1-1'),node('1-2')])
        for n in d.entries(self.db,'PTT2','NickBoy'):
            if n['kind']=='article':d.mark_empty(self.db,'PTT2','NickBoy',n['path'],n['fingerprint'])
        d.status(self.db,'PTT2','NickBoy','1','listed')
        self.assertTrue(d.entries(self.db,'PTT2','NickBoy')[0]['complete'])
        d.status(self.db,'PTT2','NickBoy','1-2','restricted');self.assertFalse(d.entries(self.db,'PTT2','NickBoy')[0]['complete'])

    def test_single_read_and_one_bounded_retry(self):
        t=DigestSession.__new__(DigestSession);t.board='NickBoy';t.session=SimpleNamespace(_screen=lambda:'瀏覽 第 1/1 頁 (100%) 目前顯示: 第 1~1 行');t.event=Mock();t.back=Mock();t.open=Mock(return_value=('article',''))
        def post():return dict(full_content='body',ansi_diagnostics={})
        t.read_pass=Mock(return_value=post());result=t.read(node('2-1'),'parent')
        self.assertEqual(result['ansi_diagnostics']['read_attempts'],1);t.read_pass.assert_called_once();t.open.assert_not_called()
        t.read_pass=Mock(side_effect=[ValueError('seam'),post()]);result=t.read(node('2-1'),'parent')
        self.assertEqual(result['ansi_diagnostics']['read_attempts'],2);self.assertEqual(t.read_pass.call_count,2);t.open.assert_called_once()
        t.read_pass=Mock(side_effect=ValueError('still invalid'))
        with self.assertRaises(ValueError):t.read(node('2-1'),'parent')
        self.assertEqual(t.read_pass.call_count,2)


    def test_wrap_normalization_preserves_plain_backslash_and_painted_padding(self):
        from digest_session import normalize_digest_page
        from ansi_capture import CapturedLine
        rows=['ordinary backslash\\','continuation','  ']
        styled=[CapturedLine(rows[0],((rows[0],('f7',)),)),CapturedLine(rows[1],((rows[1],('f7',)),)),CapturedLine(rows[2],((rows[2],('b4',)),))]
        plain,colors,footer=normalize_digest_page(rows,styled,'瀏覽 第 1/1 頁 (100%) 目前顯示: 第 1~2 行')
        self.assertEqual(plain,rows);self.assertEqual(colors,styled)

    def test_normal_reader_rejects_conflicting_overlap_instead_of_accepting_100_percent(self):
        from ansi_capture import NumberedArticle,CapturedLine
        collector=NumberedArticle(page_mode=True,allow_wrapping=True)
        collector.observe(['one','two'],'瀏覽 第 1/2 頁 (50%) 目前顯示: 第 1~2 行',at_end=False,styled=[CapturedLine(t,((t,('f7',)),)) for t in ['one','two']])
        collector.observe(['changed','three'],'瀏覽 第 2/2 頁 (100%) 目前顯示: 第 2~3 行',at_end=True,styled=[CapturedLine(t,((t,('f7',)),)) for t in ['changed','three']])
        self.assertIsNone(collector.assemble())


class DigestV311Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=self.enterContext(tempfile.TemporaryDirectory());self.enterContext(patch('local_state.LOG_DIRECTORY',Path(self.tmp)))
        self.db=sqlite3.connect(':memory:');self.addCleanup(self.db.close);d.schema(self.db)

    def test_final_extra_row_requires_unique_matching_prior_text(self):
        from ansi_capture import CapturedLine
        first=['line '+str(i) for i in range(1,24)]
        second=['line '+str(i) for i in range(2,25)]
        frames=[first+['瀏覽 第 1/2 頁 (89%) 目前顯示: 第 1~23 行'],second+['瀏覽 第 2/2 頁 (100%) 目前顯示: 第 2~23 行']]
        t=DigestSession.__new__(DigestSession);t.board='NickBoy';t.stop=lambda:None;t.buffers={};t.event=Mock();position=[0]
        def load():
            rows=frames[position[0]];t.screen='\n'.join(rows);t.packed=[CapturedLine(row,((row,('f7',)),)) for row in rows]
        def send(*a):position[0]+=1;load()
        t.send=send;load();post=t.read_pass(node('2-1'))
        self.assertEqual(post['full_content'],'\n'.join('line '+str(i) for i in range(1,25)))
        self.assertEqual(post['ansi_coverage'],dict(total=24,matched=24))
        position[0]=0;frames[1][5]='conflicting content';load()
        with self.assertRaises(ValueError):t.read_pass(node('2-1'))

    def test_disconnect_is_recorded_at_current_article(self):
        from PyPtt import exceptions
        class BrokenCore(FakeCore):
            def send(self,key,targets,**kwargs):
                if self.article and key=='\x1b[6~':raise exceptions.ConnectionClosed()
                return super().send(key,targets,**kwargs)
        core=BrokenCore();session=SimpleNamespace(connect_core=core,_enter=lambda b:None,cursor='>',_screen=lambda:core.screen);events=[]
        with self.assertRaises(exceptions.ConnectionClosed):collect(session,self.db,'PTT2','NickBoy',['2-1'],True,lambda:None,lambda e,**k:events.append((e,k)))
        failure=[k for e,k in events if e=='digest_failed'][-1]
        self.assertEqual(failure['path'],'2-1');self.assertTrue(failure['reason'])
        self.assertEqual(next(n for n in d.entries(self.db,'PTT2','NickBoy') if n['path']=='2-1')['status'],'failed')

    def test_offline_pipeline_applies_confirmation_and_preserves_body_tables(self):
        d.save_directory(self.db,'PTT2','NickBoy','',[node('1')]);n=d.entries(self.db,'PTT2','NickBoy')[0]
        self.db.execute('INSERT INTO digest_annotations VALUES(?,?,?,?,?)',('PTT2','NickBoy','1',n['fingerprint'],'user confirmed'))
        with patch('archive.export_html',return_value=0) as export:
            stats=d.refresh_offline(self.db,Path(self.tmp),'PTT2','NickBoy')
        export.assert_called_once();self.assertEqual(d.entries(self.db,'PTT2','NickBoy')[0]['status'],'empty')
        self.assertEqual(stats['digest_offline_items'],1);self.assertEqual(self.db.execute('select count(*) from digest_bodies').fetchone()[0],0)

    def test_title_only_entry_does_not_link_to_nonexistent_article(self):
        d.save_directory(self.db,'PTT2','NickBoy','',[node('1')]);n=d.entries(self.db,'PTT2','NickBoy')[0];d.mark_empty(self.db,'PTT2','NickBoy','1',n['fingerprint'])
        html=d.render_digest_browser(self.db,'PTT2','NickBoy')
        self.assertIn('僅標題，無正文',html);self.assertNotIn('href="digest/',html)
        self.assertIn('digest-number',html)


    def test_automatic_completion_and_manual_rebuild_share_one_pipeline(self):
        import app,digest_jobs
        core=FakeCore();core.close=Mock();api=SimpleNamespace(connect_core=core,login=Mock())
        session=SimpleNamespace(connect_core=core,_enter=lambda b:None,cursor='>',_screen=lambda:core.screen)
        config=dict(site='PTT2',board='NickBoy',folder=self.tmp,paths=['2-1'],action='download',user='tester',password='synthetic',backup_mode='fill')
        state=dict(running=True,saved=0,updated=0,unresolved=0,reused_local=0,issues=[])
        with patch.object(app,'STATE',state),patch('PyPtt.API',return_value=api),patch('board_session.BoardSession',return_value=session),patch('digest_session.time.sleep'),patch('digest_archive.refresh_offline',wraps=d.refresh_offline) as refresh:
            app.STOP.clear();digest_jobs.work(app,config)
            self.assertEqual(state['result'],'done');self.assertEqual(refresh.call_count,1)
            before=(Path(self.tmp)/'index.html').read_bytes()
            app.export_existing(Path(self.tmp),'digest','PTT2','NickBoy')
            self.assertEqual(refresh.call_count,2);self.assertEqual(before,(Path(self.tmp)/'index.html').read_bytes())


    def test_pending_confirmation_is_applied_only_inside_offline_pipeline(self):
        d.save_directory(self.db,'PTT2','NickBoy','',[node('1')]);n=d.entries(self.db,'PTT2','NickBoy')[0]
        pending=Path(self.tmp)/'pending.json';pending.write_text(json.dumps([dict(folder=self.tmp,site='PTT2',board='NickBoy',path='1',fingerprint=n['fingerprint'])]),encoding='utf-8')
        with patch.object(d,'CONFIRMATIONS_FILE',pending):
            queue=d.pending_confirmations(self.db,'PTT2','NickBoy',self.tmp)
            self.assertTrue(d.confirmed_empty(self.db,'PTT2','NickBoy',n,pending=queue))
            self.assertEqual(d.entries(self.db,'PTT2','NickBoy')[0]['status'],'discovered')
            with patch('archive.export_html',return_value=0):d.refresh_offline(self.db,Path(self.tmp),'PTT2','NickBoy')
            self.assertEqual(d.entries(self.db,'PTT2','NickBoy')[0]['status'],'empty')


    def test_title_confirmation_endpoint_queues_rebuild_without_direct_database_edit(self):
        import app,digest_jobs
        folder=Path(self.tmp)/'PTT2_NickBoy';folder.mkdir()
        with closing(app.database(folder)) as db:
            d.save_directory(db,'PTT2','NickBoy','',[node('1')]);n=d.entries(db,'PTT2','NickBoy')[0];d.status(db,'PTT2','NickBoy','1','failed','pending')
        request=SimpleNamespace(path='/digest/annotate',reply=Mock())
        data=dict(site='PTT2',board='NickBoy',folder=self.tmp,path='1',fingerprint=n['fingerprint'])
        with patch.object(app,'STATE',dict(running=False)),patch('digest_jobs.threading.Thread') as thread:
            digest_jobs.handle(app,request,data)
            self.assertEqual(request.reply.call_args.args[0],202)
            self.assertEqual(thread.call_args.kwargs['target'],app.export_existing)
            self.assertEqual(thread.call_args.kwargs['kwargs']['confirmations'],[('1',n['fingerprint'])])
        with closing(sqlite3.connect((folder/'articles.sqlite3').as_uri()+'?mode=ro',uri=True)) as db:self.assertEqual(db.execute('select status from digest_entries').fetchone()[0],'failed')

    def test_batch_confirmation_persists_and_rejects_stale_or_body_evidence(self):
        site, board = 'CCNS', 'TestBoard'
        nodes = [node('1'), node('2'), node('3')]
        d.save_directory(self.db, site, board, '', nodes)
        for entry in nodes:
            d.status(self.db, site, board, entry['path'], 'failed', '開啟無回應')
        first, second, body = d.entries(self.db, site, board)
        d.record_read_started(self.db, site, board, body)
        targets = [(entry['path'], entry['fingerprint']) for entry in (first, second)]
        with patch('archive.export_html', return_value=0):
            for invalid in [('2', 'outdated'), ('3', body['fingerprint'])]:
                with self.assertRaises(ValueError):
                    d.refresh_offline(self.db, Path(self.tmp), site, board, confirmations=[targets[0], invalid])
                self.assertFalse(d.confirmed_empty(self.db, site, board, first))
            d.refresh_offline(self.db, Path(self.tmp), site, board, confirmations=targets)
        # The next online directory scan uses the same item identities.
        d.save_directory(self.db, site, board, '', nodes)
        saved = d.entries(self.db, site, board)
        self.assertEqual([entry['status'] for entry in saved], ['empty', 'empty', 'failed'])
        self.assertTrue(all(d.confirmed_empty(self.db, site, board, entry) for entry in saved[:2]))
        self.assertFalse(saved[2]['can_confirm_title_only'])
        d.save_directory(self.db, site, board, '', [{**nodes[0], 'title':'新項目'}, *nodes[1:]])
        self.assertFalse(d.confirmed_empty(self.db, site, board, d.entries(self.db, site, board)[0]))


class DigestV312Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch('local_state.LOG_DIRECTORY',Path(self.tmp)))
    def scrolling(self,*,first_personal=False,repaint=False,bad_end=False,disconnect=False,restore_numbered=False,wrapped=False):
        from ansi_capture import CapturedLine
        from digest_session import HOME,END
        t=DigestSession.__new__(DigestSession);t.stop=lambda:None;t.event=Mock();t.buffers={};t.path='4-12-3';t.board='NickBoy'
        rows=[CapturedLine('line '+str(i),(('line '+str(i),('f7',)),)) for i in range(1,31)]
        if wrapped:rows[22:23]=[CapturedLine('x'*78+chr(92),(('x'*78,('f1',)),(chr(92),('f7','hl')))),CapturedLine('continuation',(('continuation',('f1',)),))]
        maximum=len(rows)-23
        state=dict(offset=0,distort=False);keys=[]
        def load():
            offset=state['offset'];part=list(rows[offset:offset+23]);end=offset==maximum
            if state['distort']:
                part[5]=CapturedLine(str(part[5]),((str(part[5]),('f1',)),))
            personal=first_personal or offset>=2
            if restore_numbered and offset>=6:personal=False
            footer=f'瀏覽 第 {2 if end else 1}/2 頁 ({100 if end else 5+offset*10}%) '
            footer+=('▲此頁內容會依閱讀者不同,原文未必有您的資料 (←)離開' if personal else f'目前顯示: 第 {offset+1}~{offset+23} 行 (←)離開')
            t.screen='\n'.join([*map(str,part),footer]);t.packed=part+[CapturedLine(footer,((footer,('f7',)),))]
        def send(key,accept):
            keys.append(key)
            if key==HOME+command.refresh:state['offset']=0
            elif key==END+command.refresh:
                state['offset']=maximum
                if bad_end:rows[-1]=CapturedLine('changed',(('changed',('f7',)),))
            elif key==command.down:
                if disconnect:raise ConnectionError('synthetic disconnect')
                state['offset']=min(maximum,state['offset']+1)
                state['distort']=repaint and state['offset']==1
            elif key==command.up:state['offset']=max(0,state['offset']-1)
            elif key==command.refresh:state['distort']=False
            else:raise AssertionError(repr(key))
            load();self.assertTrue(accept(t.screen))
        t.send=send;load();return t,rows,keys
    def test_shared_footer_accepts_personalization_but_rejects_partial_or_invalid_status(self):
        from board_session import article_footer,ArticleTargetUnit
        footer='瀏覽 第 7/17 頁 (37%) ▲此頁內容會依閱讀者不同,原文未必有您的資料 (←)離開'
        self.assertTrue(reader(footer));self.assertTrue(ArticleTargetUnit(screens.Target.InPost).is_match(footer,'>'))
        for bad in (footer.replace('37%','137%'),footer.replace('7/17','18/17'),footer.replace('原文未必有您的資料',''), '瀏覽 第 1/2 頁 (5%) 目前顯示: 第 3'):
            self.assertIsNone(article_footer(bad));self.assertFalse(reader(bad))
    def test_numbered_to_personalized_capture_retains_all_text_colors_and_end_proof(self):
        t,rows,keys=self.scrolling();post=t.read_scrolling(node('4-12-3'))
        self.assertEqual(post['full_content'],'\n'.join(map(str,rows)))
        self.assertEqual(post['ansi_coverage'],dict(total=30,matched=30))
        self.assertTrue(post['personalized_capture']);self.assertIn(command.up,keys)
        self.assertIn('round_trip',post['ansi_diagnostics']['verification'])
    def test_personalized_first_page_has_verified_home_without_invented_extents(self):
        t,rows,_=self.scrolling(first_personal=True);post=t.read_scrolling(node('4-12-3'))
        self.assertEqual(post['full_content'],'\n'.join(map(str,rows)))
        self.assertTrue(post['ansi_diagnostics']['numbering']['end_without_extent'])
    def test_local_color_redraw_recovers_without_accepting_conflict(self):
        t,rows,keys=self.scrolling(repaint=True);post=t.read_scrolling(node('4-12-3'))
        self.assertEqual(post['full_content'],'\n'.join(map(str,rows)));self.assertIn(command.refresh,keys)
    def test_changed_end_cannot_be_saved(self):
        t,_,_=self.scrolling(bad_end=True)
        with self.assertRaisesRegex(ValueError,'文末.*內容'):t.read_scrolling(node('4-12-3'))
    def test_actual_disconnect_is_not_retried_or_relogged_in(self):
        t,_,keys=self.scrolling(disconnect=True)
        with self.assertRaises(ConnectionError):t.read_scrolling(node('4-12-3'))
        self.assertEqual(keys.count(command.down),1)
    def test_body_evidence_prevents_confirmation_and_expires_with_fingerprint(self):
        with closing(sqlite3.connect(':memory:')) as db:
            d.schema(db);d.save_directory(db,'PTT2','NickBoy','',[node('1')]);n=d.entries(db,'PTT2','NickBoy')[0]
            d.record_read_started(db,'PTT2','NickBoy',n);self.assertTrue(d.entries(db,'PTT2','NickBoy')[0]['read_started'])
            with self.assertRaises(ValueError):d.mark_empty(db,'PTT2','NickBoy','1',n['fingerprint'])
            d.save_directory(db,'PTT2','NickBoy','',[node('1',title='changed')]);self.assertFalse(d.entries(db,'PTT2','NickBoy')[0]['read_started'])
    def test_legacy_read_evidence_import_is_scoped_to_board_and_title(self):
        with closing(sqlite3.connect(':memory:')) as db:
            d.schema(db);d.save_directory(db,'PTT2','NickBoy','',[node('1'),node('2')])
            for path in ('1','2'):d.status(db,'PTT2','NickBoy',path,'failed','unknown')
            events=[dict(event='start',site='PTT2',board='Other',operation='digest'),dict(event='digest_read',path='2',title='Title 2'),dict(event='start',site='PTT2',board='NickBoy',operation='digest'),dict(event='digest_read',path='1',title='Title 1')]
            (Path(self.tmp)/'synthetic.log').write_text('\n'.join(json.dumps(e) for e in events),encoding='utf-8')
            d.reconcile_read_evidence(db,'PTT2','NickBoy');nodes=d.entries(db,'PTT2','NickBoy')
            self.assertTrue(nodes[0]['read_started']);self.assertFalse(nodes[1]['read_started'])
    def test_silent_annotation_requires_three_probes_relocation_and_next_article_continues(self):
        class AnnotationCore(FakeCore):
            def __init__(self):super().__init__();self.opens=0;self.nodes[''] += [node('4'),node('5')]
            def send(self,key,targets,**kwargs):
                if self.parent=='' and self.selected==4 and key in (command.right,command.enter):self.opens+=1;return -1
                return super().send(key,targets,**kwargs)
        core=AnnotationCore();session=SimpleNamespace(connect_core=core,_enter=lambda b:None,cursor='>',_screen=lambda:core.screen);events=[]
        with closing(sqlite3.connect(':memory:')) as db:
            collect(session,db,'PTT2','NickBoy',['4','5'],True,lambda:None,lambda e,**k:events.append((e,k)))
            n=next(n for n in d.entries(db,'PTT2','NickBoy') if n['path']=='4')
            self.assertEqual(n['status'],'empty');self.assertEqual(core.opens,3)
            self.assertTrue(any(e=='digest_relocated' for e,k in events));self.assertTrue(any(e=='digest_saved' and k['path']=='5' for e,k in events))
    def test_seen_body_silent_item_is_deferred_not_empty(self):
        class SeenCore(FakeCore):
            def __init__(self):super().__init__();self.nodes[''] += [node('4'),node('5')]
            def send(self,key,targets,**kwargs):
                if self.parent=='' and self.selected==4 and key in (command.right,command.enter):return -1
                return super().send(key,targets,**kwargs)
        core=SeenCore();session=SimpleNamespace(connect_core=core,_enter=lambda b:None,cursor='>',_screen=lambda:core.screen)
        with closing(sqlite3.connect(':memory:')) as db:
            d.schema(db);d.save_directory(db,'PTT2','NickBoy','',core.nodes['']);n=next(n for n in d.entries(db,'PTT2','NickBoy') if n['path']=='4');d.record_read_started(db,'PTT2','NickBoy',n)
            collect(session,db,'PTT2','NickBoy',['4','5'],True,lambda:None,lambda *a,**k:None)
            self.assertEqual(next(n for n in d.entries(db,'PTT2','NickBoy') if n['path']=='4')['status'],'failed')
            self.assertEqual(db.execute("select count(*) from digest_annotations where path='4'").fetchone()[0],0)

    def test_personalized_footer_can_restore_numbering_mid_article(self):
        t,rows,_=self.scrolling(restore_numbered=True);post=t.read_scrolling(node('4-12-3'))
        self.assertEqual(post['full_content'],'\n'.join(map(str,rows)));self.assertTrue(post['personalized_capture'])
    def test_physical_wrap_spanning_two_windows_preserves_source_text_and_colors(self):
        t,rows,_=self.scrolling(wrapped=True)
        post=t.read_scrolling(node('4-12-3'))
        self.assertIn('x'*78+'continuation',post['full_content'])
        self.assertNotIn(chr(92),post['full_content']);self.assertEqual(post['ansi_coverage'],dict(total=30,matched=30))
    def test_unknown_response_bytes_are_not_accepted_as_title_only(self):
        class UnknownCore(FakeCore):
            def __init__(self):super().__init__();self.nodes[''] += [node('4'),node('5')]
            def send(self,key,targets,**kwargs):
                if self.parent=='' and self.selected==4 and key==command.right:
                    self._stream_screen('utf-8',b'\x1b[0m');return -1
                return super().send(key,targets,**kwargs)
        core=UnknownCore();session=SimpleNamespace(connect_core=core,_enter=lambda b:None,cursor='>',_screen=lambda:core.screen)
        with closing(sqlite3.connect(':memory:')) as db:
            collect(session,db,'PTT2','NickBoy',['4','5'],True,lambda:None,lambda *a,**k:None)
            nodes=d.entries(db,'PTT2','NickBoy');self.assertEqual(next(n for n in nodes if n['path']=='4')['status'],'failed')
            self.assertEqual(next(n for n in nodes if n['path']=='5')['status'],'saved')
    def test_explicit_empty_notice_uses_station_evidence_and_continues(self):
        class EmptyCore(FakeCore):
            def __init__(self):super().__init__();self.nodes[''] += [node('4'),node('5')]
            def send(self,key,targets,**kwargs):
                if self.parent=='' and self.selected==4 and key==command.right:return self.wire('◆ 此文章無內容 [按任意鍵繼續]',targets)
                return super().send(key,targets,**kwargs)
        core=EmptyCore();session=SimpleNamespace(connect_core=core,_enter=lambda b:None,cursor='>',_screen=lambda:core.screen)
        with closing(sqlite3.connect(':memory:')) as db:
            collect(session,db,'PTT2','NickBoy',['4','5'],True,lambda:None,lambda *a,**k:None)
            n=next(n for n in d.entries(db,'PTT2','NickBoy') if n['path']=='4');self.assertEqual(n['status'],'empty');self.assertIn('站方',n['reason'])
    def test_relocation_never_types_into_login_prompt(self):
        t=DigestSession.__new__(DigestSession);t.session=SimpleNamespace(_screen=lambda:'請輸入密碼:');t.send=Mock()
        with self.assertRaises(BoardNavigationError):t.relocate('2')
        t.send.assert_not_called()

    def test_single_page_personalized_article_requires_matching_home_and_end(self):
        from ansi_capture import CapturedLine
        t=DigestSession.__new__(DigestSession);t.stop=lambda:None;t.event=Mock();t.buffers={};t.board='NickBoy'
        footer='瀏覽 第 1/1 頁 (100%) ▲此頁內容會依閱讀者不同,原文未必有您的資料 (←)離開'
        rows=['source','reader substitution','ending'];t.screen='\n'.join(rows+[footer]);t.packed=[CapturedLine(row,((row,('f7',)),)) for row in rows+[footer]]
        t.send=Mock();post=t.read_scrolling(node('2-1'))
        self.assertEqual(post['full_content'],'\n'.join(rows));self.assertEqual(t.send.call_count,3)

    def test_station_empty_directory_without_column_heading_is_bound_to_board_and_footer(self):
        text='【精華文章】 Folder 看板《NickBoy》\n[i]目錄索引\n《精華區》尚在吸取天地間的日月精華中\n精華管理 (←)離開 (h)說明'
        self.assertTrue(directory(text,'NickBoy'));self.assertEqual(listing(text,'NickBoy','2'),[])
        self.assertFalse(directory(text,'Other'));self.assertFalse(directory(text.rsplit('\n',1)[0],'NickBoy'))
    def test_recheck_failed_body_cannot_be_overridden_by_old_empty_annotation(self):
        with closing(sqlite3.connect(':memory:')) as db:
            d.schema(db);d.save_directory(db,'PTT2','NickBoy','',[node('1')]);n=d.entries(db,'PTT2','NickBoy')[0]
            d.mark_empty(db,'PTT2','NickBoy','1',n['fingerprint']);d.record_read_started(db,'PTT2','NickBoy',n);d.status(db,'PTT2','NickBoy','1','failed','body incomplete')
            with patch('archive.export_html',return_value=0):d.refresh_offline(db,Path(self.tmp),'PTT2','NickBoy')
            self.assertEqual(d.entries(db,'PTT2','NickBoy')[0]['status'],'failed');self.assertFalse(d.confirmed_empty(db,'PTT2','NickBoy',n))

    def test_nested_annotation_relocates_through_board_and_original_parent(self):
        class NestedCore(FakeCore):
            def __init__(self):super().__init__();self.opens=0
            def send(self,key,targets,**kwargs):
                if self.parent=='2' and self.selected==1 and not self.article and key in (command.right,command.enter):self.opens+=1;return -1
                return super().send(key,targets,**kwargs)
        core=NestedCore();session=SimpleNamespace(connect_core=core,_enter=lambda b:None,cursor='>',_screen=lambda:core.screen)
        with closing(sqlite3.connect(':memory:')) as db:
            collect(session,db,'PTT2','NickBoy',['2-1','2-2'],True,lambda:None,lambda *a,**k:None)
            nodes=d.entries(db,'PTT2','NickBoy');self.assertEqual(next(n for n in nodes if n['path']=='2-1')['status'],'empty')
            self.assertEqual(next(n for n in nodes if n['path']=='2-2')['status'],'saved');self.assertEqual(core.opens,3)
    def test_mid_article_unknown_response_is_body_failure_and_next_item_continues(self):
        class BrokenReadCore(FakeCore):
            def __init__(self):super().__init__();self.nodes[''] += [node('4'),node('5')]
            def send(self,key,targets,**kwargs):
                if self.article=='4' and key=='\x1b[6~':
                    self._stream_screen('utf-8',b'\x1b[0m');return -1
                return super().send(key,targets,**kwargs)
        core=BrokenReadCore();session=SimpleNamespace(connect_core=core,_enter=lambda b:None,cursor='>',_screen=lambda:core.screen);events=[]
        with closing(sqlite3.connect(':memory:')) as db:
            collect(session,db,'PTT2','NickBoy',['4','5'],True,lambda:None,lambda e,**k:events.append((e,k)))
            n=next(n for n in d.entries(db,'PTT2','NickBoy') if n['path']=='4');self.assertEqual(n['status'],'failed');self.assertTrue(n['read_started'])
            self.assertTrue(any(e=='digest_saved' and k['path']=='5' for e,k in events))
            self.assertEqual(db.execute("select count(*) from digest_annotations where path='4'").fetchone()[0],0)

    def test_identical_item_in_wrong_parent_cannot_pass_selection(self):
        core=FakeCore();session=SimpleNamespace(connect_core=core,cursor='>',_screen=lambda:core.screen)
        t=DigestSession(session,'NickBoy',lambda:None,Mock());t.directory_headers['']=core.screen.splitlines()[0]
        core.parent='2';core.screen=core.render();t.screen=core.screen
        n=node('4',title='Shared title');n['fingerprint']=d.fingerprint(n)
        with self.assertRaisesRegex(BoardNavigationError,'父目錄不符'):t._select(n)
        self.assertEqual(core.keys,[])


class DigestV313Tests(unittest.TestCase):
    setUp=DigestV312Tests.setUp
    scrolling=DigestV312Tests.scrolling
    def test_personalized_footer_without_total_pages_is_accepted(self):
        from board_session import article_footer
        status=article_footer('瀏覽 第 46 頁 (99%) ▲此頁內容會依閱讀者不同,原文未必有您的資料 (←)離開')
        self.assertIsNotNone(status);self.assertIsNone(status['total'])
    def test_completed_capture_failure_never_repeats_whole_article(self):
        from digest_session import DigestEndError
        t=DigestSession.__new__(DigestSession);t.event=Mock();t.read_pass=Mock(side_effect=DigestEndError('end'));t.back=Mock();t.open=Mock()
        with self.assertRaises(DigestEndError):t.read(node('2-1'),'parent')
        t.read_pass.assert_called_once();t.open.assert_not_called()
    def test_silent_foreground_on_spaces_does_not_invalidate_end(self):
        from ansi_capture import CapturedLine
        from digest_session import END
        for background in (False,True):
            t,rows,keys=self.scrolling();base=t.send
            def send(key,accept):
                base(key,accept);painted=[]
                for row in t.packed[:-1]:
                    style=('b1',) if background else ('f3','hl')
                    painted.append(CapturedLine(str(row)+'  ',row.color_runs+(('  ',style if key==END+command.refresh else ()),)))
                t.packed=painted+[t.packed[-1]];t.screen='\n'.join(map(str,t.packed))
            t.send=send
            if background:
                with self.assertRaises(ValueError):t.read_scrolling(node('2-1'))
            else:self.assertEqual(t.read_scrolling(node('2-1'))['ansi_coverage']['matched'],30)
    def test_end_may_choose_a_later_covered_viewport(self):
        from ansi_capture import CapturedLine
        from digest_session import END
        t,rows,keys=self.scrolling();base=t.send
        def send(key,accept):
            base(key,accept)
            if key==END+command.refresh:
                t.packed=t.packed[3:-1]+[CapturedLine('',())]*3+[t.packed[-1]];t.screen='\n'.join(map(str,t.packed))
        t.send=send;post=t.read_scrolling(node('2-1'));self.assertEqual(post['full_content'],'\n'.join(map(str,rows)))
    def test_verified_large_steps_reduce_commands_without_losing_lines(self):
        from ansi_capture import CapturedLine
        from digest_session import HOME,END,PAGE_DOWN
        t=DigestSession.__new__(DigestSession);t.stop=lambda:None;t.event=Mock();t.buffers={};t.board='NickBoy';offset=[0];keys=[]
        rows=[CapturedLine('unique '+str(i),(('unique '+str(i),('f7',)),)) for i in range(200)]
        def load():
            i=offset[0];footer=f'瀏覽 第 {i//22+1}/10 頁 ({100 if i==177 else (i+23)*100//200}%) 目前顯示: 第 {i+1}~{i+23} 行'
            t.packed=rows[i:i+23]+[CapturedLine(footer,((footer,('f7',)),))];t.screen='\n'.join(map(str,t.packed))
        def send(key,accept):
            keys.append(key)
            if key==HOME+command.refresh:offset[0]=0
            elif key==END+command.refresh:offset[0]=177
            elif key==PAGE_DOWN:offset[0]=min(177,offset[0]+22)
            elif key==command.down:offset[0]=min(177,offset[0]+1)
            elif key==command.up:offset[0]=max(0,offset[0]-1)
            elif key!=command.refresh:raise AssertionError(repr(key))
            load();self.assertTrue(accept(t.screen))
        t.send=send;load();post=t.read_scrolling(node('2-1'))
        self.assertEqual(post['full_content'],'\n'.join(map(str,rows)));self.assertLess(len(keys),80)
    def test_pending_failed_subtree_is_deferred_but_exact_path_can_retry(self):
        core=FakeCore();session=SimpleNamespace(connect_core=core,_enter=lambda b:None,cursor='>',_screen=lambda:core.screen);events=[]
        with closing(sqlite3.connect(':memory:')) as db:
            d.schema(db);d.save_directory(db,'PTT2','NickBoy','',core.nodes['']);d.save_directory(db,'PTT2','NickBoy','2',core.nodes['2']);d.status(db,'PTT2','NickBoy','2-1','failed','known')
            collect(session,db,'PTT2','NickBoy',['2'],True,lambda:None,lambda e,**k:events.append((e,k)))
            self.assertTrue(any(e=='digest_deferred' and k['path']=='2-1' for e,k in events));self.assertFalse(any(e=='digest_saved' and k['path']=='2-1' for e,k in events))
            collect(session,db,'PTT2','NickBoy',['2-1'],True,lambda:None,lambda *a,**k:None)
            self.assertEqual(next(n for n in d.entries(db,'PTT2','NickBoy') if n['path']=='2-1')['status'],'saved')
    def test_station_unavailable_notice_is_acknowledged_and_next_item_continues(self):
        class BusyCore(FakeCore):
            def __init__(self):super().__init__();self.nodes[''] += [node('4'),node('5')]
            def send(self,key,targets,**kwargs):
                if self.parent=='' and self.selected==4 and key==command.right:return self.wire('◆ 讀取失敗：bbs_gem_unavailable cannot connect to gem.svc [按任意鍵繼續]',targets)
                return super().send(key,targets,**kwargs)
        core=BusyCore();session=SimpleNamespace(connect_core=core,_enter=lambda b:None,cursor='>',_screen=lambda:core.screen)
        with closing(sqlite3.connect(':memory:')) as db:
            collect(session,db,'PTT2','NickBoy',['4','5'],True,lambda:None,lambda *a,**k:None)
            nodes=d.entries(db,'PTT2','NickBoy');self.assertEqual(next(n for n in nodes if n['path']=='4')['status'],'failed');self.assertEqual(next(n for n in nodes if n['path']=='5')['status'],'saved')
    def test_failed_descendant_has_red_folder_state(self):
        nodes=[dict(path='2',kind='directory',status='listed',complete=False),dict(path='2-1',kind='article',status='failed',complete=False)]
        self.assertEqual(d.completion_state(nodes[0],nodes),('failed','！'))


class DigestV314Tests(unittest.TestCase):
    setUp=DigestV312Tests.setUp
    scrolling=DigestV312Tests.scrolling
    def test_retry_selection_accepts_all_pending_and_canonicalizes_ancestors(self):
        paths=','.join('2-'+str(i) for i in range(1,1201))
        included,excluded=d.parse_selection(paths+', !2-1199')
        self.assertEqual(len(included),1200);self.assertEqual(excluded,['2-1199'])
        self.assertEqual(d.parse_paths(paths+',2,2'),['2'])
    def test_transient_first_end_repaint_requires_covered_stable_final_view(self):
        from ansi_capture import CapturedLine
        from digest_session import END
        t,rows,keys=self.scrolling();base=t.send;ends=[0]
        def send(key,accept):
            base(key,accept)
            if key==END+command.refresh:
                ends[0]+=1
                if ends[0]==1:
                    old=t.packed[5];t.packed[5]=CapturedLine(str(old),((str(old),('f1',)),))
        t.send=send;post=t.read_scrolling(node('2-1'))
        self.assertEqual(post['full_content'],'\n'.join(map(str,rows)))
        self.assertTrue(any(call.args[0]=='digest_end_recovered' for call in t.event.call_args_list))
    def test_persistent_color_conflict_stays_pending(self):
        from ansi_capture import CapturedLine
        from digest_session import END
        t,_,keys=self.scrolling();base=t.send
        def send(key,accept):
            base(key,accept)
            if key==END+command.refresh or key==command.refresh:
                old=t.packed[5];t.packed[5]=CapturedLine(str(old),((str(old),('b1',)),))
        t.send=send
        with self.assertRaises(ValueError):t.read_scrolling(node('2-1'))
    def test_colored_repair_requires_independent_shift_and_same_glyphs(self):
        from scroll_capture import ScrollCapture
        rows=[('unique '+str(i),(('unique '+str(i),()),)) for i in range(30)]
        c=ScrollCapture();c.previous=rows[:23];c.rows=rows[:23];c.last_range=(1,23)
        current=list(rows[1:24]);current[5]=(current[5][0],((current[5][0],('f1',)),))
        shifted=list(rows[:23]);shifted[6]=current[5]
        self.assertEqual(c.confirm_colored_repaint(current,shifted,2,24),[7])
        self.assertEqual(c.rows[6],current[5])
        broken=list(current);broken[5]=('changed',(('changed',('f1',)),))
        self.assertEqual(c.confirm_colored_repaint(broken,shifted,2,24),[])

    def test_irreversible_page_seam_switches_before_scanning_rest_of_article(self):
        t,rows,keys=self.scrolling()
        collector=SimpleNamespace(seen=False,rows={},width_mismatches=1,conflicts=0,color_conflicts=0,observe=Mock(),diagnostics=lambda:{'width_mismatches':1})
        with patch('digest_session.NumberedArticle',return_value=collector):
            with self.assertRaisesRegex(ValueError,'提前切換'):t.read_pass(node('2-1'))
        self.assertEqual(keys,[]);collector.observe.assert_called_once()


class DigestV315Tests(unittest.TestCase):
    setUp=DigestV312Tests.setUp
    scrolling=DigestV312Tests.scrolling
    def test_station_clock_preserves_original_capture_while_seconds_change(self):
        from ansi_capture import CapturedLine
        from digest_session import END
        clock=lambda second:f'現在已經12/03/2026 23:24:{second:02d} Thu了,時間是不會等待任何人的,而你只不過是277人之一'
        t,rows,keys=self.scrolling(first_personal=True);original=clock(11);rows[20]=CapturedLine(original,((original,('f7',)),));base=t.send;seconds=[11]
        def send(key,accept):
            if key==END+command.refresh:seconds[0]+=1;value=clock(seconds[0]);rows[20]=CapturedLine(value,((value,('f7',)),))
            base(key,accept)
        t.send=send;post=t.read_scrolling(node('2-1'))
        self.assertIn(original,post['full_content']);self.assertNotIn(clock(12),post['full_content']);self.assertTrue(post['dynamic_fields'])
    def test_clock_template_does_not_hide_changed_count_or_ordinary_dates(self):
        from scroll_capture import station_clock_row
        a='現在已經12/03/2026 23:24:11 Thu了,時間是不會等待任何人的,而你只不過是277人之一'
        self.assertNotEqual(station_clock_row((a,()))[0],station_clock_row((a.replace('277人','278人'),()))[0])
        self.assertEqual(station_clock_row(('正文日期 12/03/2026 23:24:11 Thu',())),(('正文日期 12/03/2026 23:24:11 Thu',()),None))
        self.assertIsNone(station_clock_row((a.replace('Thu','Fri'),()))[1])
    def test_end_colors_require_shifted_view_and_stable_repaint(self):
        from ansi_capture import CapturedLine
        from digest_session import END
        t,rows,keys=self.scrolling();base=t.send
        def send(key,accept):
            if key==END+command.refresh:
                text=str(rows[20]);rows[20]=CapturedLine(text,((text,('f1','b7')),))
            base(key,accept)
        t.send=send;post=t.read_scrolling(node('2-1'))
        self.assertEqual(post['ansi_lines']['20'],[('line 21',('f1','b7'))]);self.assertTrue(post['ansi_diagnostics']['numbering']['tail_repaint_rows'])
    def test_tail_repair_rejects_single_view_or_text_replacement(self):
        from scroll_capture import ScrollCapture
        original=[('unique '+str(i),(('unique '+str(i),()),)) for i in range(30)]
        c=ScrollCapture();c.rows=list(original);c.previous=list(original[-23:]);c.result=list(original)
        target=list(original[-23:]);target[4]=(target[4][0],((target[4][0],('f1',)),));shifted=list(original[-24:-1])
        self.assertEqual(c.confirm_tail_repaint(target,shifted,target),[])
        shifted[5]=target[4];bad=list(target);bad[4]=('changed',(('changed',('f1',)),))
        self.assertEqual(c.confirm_tail_repaint(bad,shifted,bad),[])
        self.assertEqual(c.confirm_tail_repaint(target,shifted,original[-23:]),[])
        self.assertTrue(c.confirm_tail_repaint(target,shifted,target))
    def test_silent_selection_timeout_retries_only_verified_original_directory(self):
        from PyPtt import exceptions
        class QuietCore(FakeCore):
            def __init__(self):super().__init__();self.once=False
            def send(self,key,targets,**kwargs):
                if key=='2'+command.enter+command.refresh and not self.once:
                    self.once=True;self.last_timeout_was_silent=True;raise exceptions.ConnectionClosed()
                self.last_timeout_was_silent=False;return super().send(key,targets,**kwargs)
        core=QuietCore();session=SimpleNamespace(connect_core=core,cursor='>',_screen=lambda:core.screen)
        t=DigestSession(session,'NickBoy',lambda:None,Mock());t.screen=core.screen;t.directory_headers['']=core.screen.splitlines()[0];t.install()
        try:
            n=dict(core.nodes[''][1]);n['fingerprint']=d.fingerprint(n);t._select(n)
            self.assertTrue(any(call.args[0]=='digest_directory_timeout' for call in t.event.call_args_list))
        finally:t.restore()
    def test_true_disconnect_during_selection_does_not_relogin_or_retry(self):
        from PyPtt import exceptions
        core=FakeCore();session=SimpleNamespace(connect_core=core,cursor='>',_screen=lambda:core.screen)
        t=DigestSession(session,'NickBoy',lambda:None,Mock());t.screen=core.screen;t.directory_headers['']=core.screen.splitlines()[0];t.send=Mock(side_effect=exceptions.ConnectionClosed());t.buffers={}
        n=dict(core.nodes[''][1]);n['fingerprint']=d.fingerprint(n)
        with self.assertRaises(exceptions.ConnectionClosed):t._select(n)
        t.send.assert_called_once()

    def test_spacing_repaint_needs_two_distinct_source_positions(self):
        from ansi_capture import CapturedLine
        from scroll_capture import ScrollCapture
        rows=[CapturedLine('unique '+str(i),(('unique '+str(i),()),)) for i in range(40)]
        rows[10]=CapturedLine('unique 10 ',(('unique 10 ',()),));c=ScrollCapture()
        for offset in [0,1,2]:c.observe(rows[offset:offset+23],offset+1,offset+23,False,start_verified=offset==0)
        for offset in [3,4]:
            part=list(rows[offset:offset+23]);part[10-offset]=CapturedLine('unique 10',(('unique 10',()),));c.observe(part,offset+1,offset+23,False)
            if offset==3:self.assertEqual(c.error,'overlap_missing')
        self.assertIsNone(c.error);self.assertIn(11,c.edge_repaired_rows);self.assertEqual(c.rows[10][0],'unique 10 ')


class DigestV3110Tests(unittest.TestCase):
    setUp=DigestV312Tests.setUp
    scrolling=DigestV312Tests.scrolling

    def test_fixed_terminal_columns_split_touching_separator_and_editor(self):
        from PyPtt import screens
        heading='   編號   標  題                                        編  選       日  期     '
        for ordinal in (4,8,16):
            prefix=f'    {ordinal:3d}.  ◇ '
            title='-'*(56-screens._cell_len(prefix)-2)+'…'
            row=prefix+title+'jorabear     [06/20/13]'
            text='\n'.join(['【精華文章】 Folder 看板《NickBoy》','[→]讀取資料 [/]搜尋 [i]目錄索引',heading,row,'精華管理 (←)離開 (h)說明'])
            n=listing(text,'NickBoy','2-9-1-1-1')[0]
            self.assertEqual((n['title'],n['editor']),(title,'jorabear'))
            self.assertEqual(n['path'],'2-9-1-1-1-'+str(ordinal))

    def test_legacy_separator_alias_preserves_body_and_raw_identity(self):
        with closing(sqlite3.connect(':memory:')) as db:
            d.schema(db);old=node('1',title='placeholder');old.update(title='',editor='-'*41+'…jorabear')
            d.save_directory(db,'PTT2','NickBoy','',[old]);n=d.entries(db,'PTT2','NickBoy')[0]
            raw=d.fingerprint(old);post=dict(full_content='nothing',ansi_coverage=dict(total=1,matched=1),ansi_diagnostics=dict(reached_end=True))
            d.save_body(db,'PTT2','NickBoy',n,post)
            n=d.entries(db,'PTT2','NickBoy')[0]
            self.assertEqual((n['display_title'],n['display_editor']),('-'*41,'jorabear'))
            self.assertEqual((n['title'],n['editor'],n['fingerprint']),('',old['editor'],raw))
            html=d.render_digest_browser(db,'PTT2','NickBoy')
            self.assertIn('-'*41,html);self.assertNotIn(old['editor'],html)
            corrected=dict(old,title='-'*41+'…',editor='jorabear')
            d.save_directory(db,'PTT2','NickBoy','',[corrected]);new=d.entries(db,'PTT2','NickBoy')[0]
            self.assertEqual(new['status'],'saved');self.assertTrue(new['complete'])
            self.assertEqual(d.body(db,'PTT2','NickBoy',new),post)
            self.assertEqual(db.execute('select count(*) from digest_bodies').fetchone()[0],2)

    def test_separator_recovery_does_not_guess_ordinary_or_changed_metadata(self):
        for title,editor in [('Known','---jorabear'),('','ordinaryjorabear'),('','---中文')]:
            self.assertEqual(d.display_fields(title,editor),(title,editor))
        with closing(sqlite3.connect(':memory:')) as db:
            d.schema(db);old=node('1');old.update(title='',editor='---jorabear');d.save_directory(db,'PTT2','NickBoy','',[old])
            n=d.entries(db,'PTT2','NickBoy')[0]
            d.save_body(db,'PTT2','NickBoy',n,dict(full_content='source',ansi_coverage=dict(total=1,matched=1),ansi_diagnostics=dict(reached_end=True)))
            changed=dict(old,title='---',editor='jorabear',source_date='12/05/26')
            d.save_directory(db,'PTT2','NickBoy','',[changed]);new=d.entries(db,'PTT2','NickBoy')[0]
            self.assertIsNone(d.body(db,'PTT2','NickBoy',new));self.assertEqual(new['status'],'discovered')

    def test_numbered_short_tail_requires_exact_source_rows_colors_and_extent(self):
        from scroll_capture import ScrollCapture
        from digest_session import numbered_tail_covered
        c=ScrollCapture();c.rows=[('line '+str(i),()) for i in range(1,29)]+[('',()),('',())]
        c.result=list(c.rows);c.end=30;c.expected_end_lines=30
        status=dict(first=29,last=30,percent=100)
        blank=[('',())]*23
        self.assertTrue(numbered_tail_covered(c,(status,blank)))
        self.assertFalse(numbered_tail_covered(c,(dict(status,percent=99),blank)))
        self.assertFalse(numbered_tail_covered(c,(dict(status,last=31),blank)))
        self.assertFalse(numbered_tail_covered(c,(status,[(' ',((' ',('b1',)),))]+blank[1:])))
        self.assertFalse(numbered_tail_covered(c,(status,[('changed',())]+blank[1:])))
        c.result=None;self.assertFalse(numbered_tail_covered(c,(status,blank)))

    def test_end_single_line_and_all_blank_tail_have_connected_numbered_proof(self):
        from ansi_capture import CapturedLine
        from digest_session import HOME,END,PAGE_DOWN
        for blank in (False,True):
            t=DigestSession.__new__(DigestSession);t.stop=lambda:None;t.event=Mock();t.buffers={};t.board='NickBoy'
            rows=[CapturedLine('source '+str(i),(('source '+str(i),()),)) for i in range(1,31)]
            if blank:rows[-2:]=[CapturedLine('',())]*2
            position=[0]
            def load():
                i=position[0];part=rows[i:i+23];last=min(i+23,30)
                footer=f'瀏覽 第 {1 if i<7 else 2}/2 頁 ({100 if last==30 else 50}%) 目前顯示: 第 {i+1}~{last} 行 (←)離開'
                t.packed=part+[CapturedLine('',())]*(23-len(part))+[CapturedLine(footer,((footer,()),))];t.screen='\n'.join(map(str,t.packed))
            def send(key,accept):
                if key==HOME+command.refresh:position[0]=0
                elif key==END+command.refresh:position[0]=29
                elif key==command.up:position[0]=max(0,position[0]-1)
                elif key==command.down:position[0]=min(29,position[0]+1)
                elif key==PAGE_DOWN:position[0]=min(7,position[0]+21)
                elif key!=command.refresh:raise AssertionError(repr(key))
                load();self.assertTrue(accept(t.screen))
            t.send=send;load();post=t.read_scrolling(node('2-1'))
            self.assertEqual(post['full_content'],'\n'.join(map(str,rows)))

    def test_stationary_page_bridge_uses_small_step_and_keeps_all_rows(self):
        from ansi_capture import CapturedLine
        from digest_session import HOME,END,PAGE_DOWN
        t=DigestSession.__new__(DigestSession);t.stop=lambda:None;t.event=Mock();t.buffers={};t.board='NickBoy'
        rows=[CapturedLine('unique '+str(i),(('unique '+str(i),()),)) for i in range(50)]
        position=[0];keys=[];silences=[2]
        def load():
            i=position[0];footer=f'瀏覽 第 {1 if i<22 else 2}/3 頁 ({100 if i==27 else 10+i}%) 目前顯示: 第 {i+1}~{i+23} 行 (←)離開'
            t.packed=rows[i:i+23]+[CapturedLine(footer,((footer,()),))];t.screen='\n'.join(map(str,t.packed))
        def send(key,accept):
            keys.append(key)
            if key==HOME+command.refresh:position[0]=0
            elif key==END+command.refresh:position[0]=27
            elif key==PAGE_DOWN:pass
            elif key==command.down:
                if silences[0]:silences[0]-=1
                else:position[0]=min(27,position[0]+1)
            elif key==command.up:position[0]=max(0,position[0]-1)
            elif key!=command.refresh:raise AssertionError(repr(key))
            load();self.assertTrue(accept(t.screen))
        t.send=send;load();post=t.read_scrolling(node('2-1'))
        self.assertEqual(post['full_content'],'\n'.join(map(str,rows)))
        self.assertTrue(any(c.args[0]=='digest_stationary_retry' for c in t.event.call_args_list))
        self.assertLess(len(keys),100)

    def test_persistent_stall_stops_with_bounded_commands(self):
        from digest_session import HOME
        t,rows,keys=self.scrolling(first_personal=True);base=t.send
        def send(key,accept):
            if key==command.down:keys.append(key);return t.screen
            return base(key,accept)
        t.send=send
        with self.assertRaisesRegex(ValueError,'讀取未前進'):t.read_scrolling(node('2-1'))
        self.assertEqual(keys.count(command.down),3)

    def test_completed_body_survives_relocatable_return_failure(self):
        t=DigestSession.__new__(DigestSession);t.event=Mock();t.read_pass=Mock(return_value=dict(full_content='source',ansi_diagnostics=dict(reached_end=True)))
        t.back=Mock(side_effect=BoardNavigationError('return repaint'));t.relocate=Mock()
        post=t.read(node('2-1'),'parent')
        self.assertEqual(post['full_content'],'source');t.read_pass.assert_called_once();t.relocate.assert_called_once_with('2')


class DigestV3111Tests(unittest.TestCase):
    setUp=DigestV312Tests.setUp

    def test_parent_metadata_change_keeps_descendants_and_saved_bodies(self):
        with closing(sqlite3.connect(':memory:')) as db:
            d.schema(db);d.save_directory(db,'PTT2','NickBoy','',[node('1','directory','Old parent')]);d.save_directory(db,'PTT2','NickBoy','1',[node('1-1')])
            child=d.entries(db,'PTT2','NickBoy')[1];post=dict(full_content='verified source',ansi_coverage=dict(total=1,matched=1),ansi_diagnostics=dict(reached_end=True));d.save_body(db,'PTT2','NickBoy',child,post)
            d.save_directory(db,'PTT2','NickBoy','',[node('1','directory','Changed parent…')])
            nodes=d.entries(db,'PTT2','NickBoy');self.assertEqual(len(nodes),2);self.assertFalse(nodes[0]['complete']);self.assertEqual(d.body(db,'PTT2','NickBoy',nodes[1]),post)
            self.assertEqual(db.execute("select complete from digest_directories where path='1'").fetchone()[0],0)
            d.save_directory(db,'PTT2','NickBoy','1',[])
            self.assertEqual(len(d.entries(db,'PTT2','NickBoy')),1)
            self.assertEqual(db.execute('select count(*) from digest_bodies').fetchone()[0],1)

    def test_reinventory_relinks_only_exact_retained_body_fingerprint(self):
        with closing(sqlite3.connect(':memory:')) as db:
            d.schema(db);d.save_directory(db,'PTT2','NickBoy','',[node('1')]);n=d.entries(db,'PTT2','NickBoy')[0]
            post=dict(full_content='source',ansi_coverage=dict(total=1,matched=1),ansi_diagnostics=dict(reached_end=True));d.save_body(db,'PTT2','NickBoy',n,post)
            db.execute('delete from digest_entries');d.save_directory(db,'PTT2','NickBoy','',[node('1')]);self.assertTrue(d.entries(db,'PTT2','NickBoy')[0]['complete'])
            db.execute('delete from digest_entries');d.save_directory(db,'PTT2','NickBoy','',[node('1',title='Other source')]);self.assertFalse(d.entries(db,'PTT2','NickBoy')[0]['complete'])

    def test_clipped_heading_round_trip_then_downloads_and_preserves_raw_label(self):
        class ClippedCore(FakeCore):
            def __init__(self):
                super().__init__();self.nodes[''][1]['title']='Folder abcdefgh…';self.screen=self.render()
            def render(self):
                text=super().render()
                return text.replace('Folder 看板','Folder abcdefghijklmnop 看板') if self.parent=='2' and not self.article else text
        core=ClippedCore();session=SimpleNamespace(connect_core=core,_enter=lambda b:None,cursor='>',_screen=lambda:core.screen);events=[]
        with closing(sqlite3.connect(':memory:')) as db:
            collect(session,db,'PTT2','NickBoy',['2-1'],True,lambda:None,lambda e,**k:events.append((e,k)))
            nodes={n['path']:n for n in d.entries(db,'PTT2','NickBoy')};self.assertEqual(nodes['2-1']['status'],'saved');self.assertEqual(nodes['2']['title'],'Folder abcdefgh…');self.assertEqual(nodes['2']['display_title'],'Folder abcdefgh')
            self.assertTrue(any(e=='digest_directory_identity_verified' for e,k in events))

    def test_wrong_folder_is_not_accepted_and_requested_target_is_reported(self):
        class WrongCore(FakeCore):
            def __init__(self):super().__init__();self.nodes[''][1]['title']='Expected abcdefgh…';self.nodes[''].append(node('4'));self.screen=self.render()
        core=WrongCore();session=SimpleNamespace(connect_core=core,_enter=lambda b:None,cursor='>',_screen=lambda:core.screen);events=[]
        with closing(sqlite3.connect(':memory:')) as db:
            collect(session,db,'PTT2','NickBoy',['2-1','4'],True,lambda:None,lambda e,**k:events.append((e,k)))
            failures=[k for e,k in events if e=='digest_failed'];self.assertEqual(failures[0]['path'],'2');self.assertEqual(failures[0]['requested_targets'],['2-1']);self.assertEqual(failures[0]['stage'],'directory_navigation')
            self.assertTrue(any(e=='digest_saved' and k['path']=='4' for e,k in events))
            self.assertFalse(any(e=='digest_restricted' and k['path']=='2' for e,k in events))

    def test_heading_prefix_requires_explicit_clipping_and_expected_board(self):
        from digest_session import folder_title_matches
        label=node('2','directory','Folder abcdefgh…')
        self.assertTrue(folder_title_matches(label,listing_screen([],title='Folder abcdefghijklmnop'),'NickBoy'))
        self.assertFalse(folder_title_matches(label,listing_screen([],title='Other abcdefghijklmnop'),'NickBoy'))
        self.assertFalse(folder_title_matches(dict(label,title='Folder abcdefgh'),listing_screen([],title='Folder abcdefghijklmnop'),'NickBoy'))
        self.assertFalse(folder_title_matches(label,listing_screen([],title='Folder abcdefghijklmnop').replace('看板《NickBoy》','看板《Other》'),'NickBoy'))

    def test_only_proven_station_clipping_is_hidden(self):
        with closing(sqlite3.connect(':memory:')) as db:
            d.schema(db);d.save_directory(db,'PTT2','NickBoy','',[node('1',title='Real title…'),node('2',title='-'*41+'…')]);n=d.entries(db,'PTT2','NickBoy')[0]
            self.assertEqual(n['display_title'],'Real title…');self.assertFalse(d.confirm_title_clip(db,'PTT2','NickBoy',n,'Real title…'))
            self.assertFalse(d.confirm_title_clip(db,'PTT2','NickBoy',n,'Different title'))
            self.assertTrue(d.confirm_title_clip(db,'PTT2','NickBoy',n,'Real title longer than listing'))
            labels=d.entries(db,'PTT2','NickBoy');self.assertEqual(labels[0]['display_title'],'Real title');self.assertEqual(labels[0]['title'],'Real title…');self.assertEqual(labels[1]['display_title'],'-'*41)
            d.save_directory(db,'PTT2','NickBoy','',[node('1',title='Changed title…')]);self.assertEqual(d.entries(db,'PTT2','NickBoy')[0]['display_title'],'Changed title…')

    def test_explicit_animation_prompt_is_declined_before_static_body(self):
        class AnimationCore(FakeCore):
            def __init__(self):super().__init__();self.prompting=False;self.prompt_count=0
            def send(self,key,targets,**kwargs):
                if key==command.right and self.parent=='2' and not self.article:
                    self.prompting=True;self.prompt_count+=1
                    return self.wire('★ 這份文件是可播放的文字動畫，要開始播放嗎？ (y/N)',targets)
                if key=='n' and self.prompting:
                    self.prompting=False;return super().send(command.right,targets,**kwargs)
                return super().send(key,targets,**kwargs)
        core=AnimationCore();session=SimpleNamespace(connect_core=core,_enter=lambda b:None,cursor='>',_screen=lambda:core.screen);events=[]
        with closing(sqlite3.connect(':memory:')) as db:
            collect(session,db,'PTT2','NickBoy',['2-1'],True,lambda:None,lambda e,**k:events.append((e,k)))
            self.assertEqual(next(n for n in d.entries(db,'PTT2','NickBoy') if n['path']=='2-1')['status'],'saved');self.assertEqual(core.prompt_count,1)
            self.assertTrue(any(e=='digest_animation_declined' for e,k in events))

    def test_animation_recognition_excludes_login_and_arbitrary_question(self):
        from board_session import animation_notice
        prompt='★ 這份文件是可播放的文字動畫，要開始播放嗎？'
        self.assertTrue(animation_notice(prompt));self.assertFalse(animation_notice('請輸入密碼：\n'+prompt));self.assertFalse(animation_notice('要播放嗎？'))


class DigestV3112Tests(unittest.TestCase):
    setUp=DigestV312Tests.setUp
    def post(self,text='retained source'):
        return dict(title='retained title',full_content=text,ansi_lines={'0':[[text,['f7']]]},ansi_coverage=dict(total=1,matched=1),ansi_diagnostics=dict(reached_end=True))
    def test_offline_refresh_restores_orphan_without_network_or_body_changes(self):
        import app
        with closing(app.database(Path(self.tmp))) as db:
            d.schema(db);n=node('7-2-1');fp=d.fingerprint(n);post=self.post()
            db.execute('INSERT INTO digest_bodies VALUES(?,?,?,?,?)',('PTT2','NickBoy',n['path'],fp,json.dumps(post,ensure_ascii=False)));db.commit()
            before=db.execute('select * from digest_bodies').fetchall()
            with patch('socket.create_connection',side_effect=AssertionError('network forbidden')):
                stats=d.refresh_offline(db,Path(self.tmp),'PTT2','NickBoy')
            nodes={n['path']:n for n in d.entries(db,'PTT2','NickBoy')}
            self.assertEqual(stats['offline_restoration']['restored_articles'],1);self.assertEqual(stats['offline_restoration']['restored_directories'],2)
            self.assertEqual(nodes['7-2-1']['fingerprint'],fp);self.assertTrue(nodes['7-2-1']['recovered_locally']);self.assertFalse(nodes['7-2']['complete'])
            self.assertEqual(nodes['7-2']['title'],'〔目錄名稱待核對〕');self.assertEqual(db.execute('select * from digest_bodies').fetchall(),before)
            self.assertTrue((Path(self.tmp)/'digest'/d.article_name('PTT2','NickBoy',nodes['7-2-1'])).is_file())
            again=d.refresh_offline(db,Path(self.tmp),'PTT2','NickBoy');self.assertEqual(again['offline_restoration']['restored_articles'],0)
            self.assertEqual(db.execute('select * from digest_bodies').fetchall(),before)
    def test_mismatched_old_version_is_readable_but_not_online_cache_hit(self):
        with closing(sqlite3.connect(':memory:')) as db:
            d.schema(db);d.save_directory(db,'PTT2','NickBoy','',[node('1',title='old metadata')]);n=d.entries(db,'PTT2','NickBoy')[0];oldfp=n['fingerprint'];post=self.post();d.save_body(db,'PTT2','NickBoy',n,post)
            d.save_directory(db,'PTT2','NickBoy','',[node('1',title='new metadata')]);current=d.entries(db,'PTT2','NickBoy')[0];newfp=current['fingerprint'];d.restore_retained(db,'PTT2','NickBoy')
            current=d.entries(db,'PTT2','NickBoy')[0];self.assertEqual(current['fingerprint'],newfp);self.assertNotEqual(oldfp,newfp);self.assertFalse(current['complete'])
            self.assertIsNone(d.body(db,'PTT2','NickBoy',current));self.assertEqual(d.offline_body(db,'PTT2','NickBoy',current),post)
            self.assertIn('離線版本',d.render_digest_browser(db,'PTT2','NickBoy'))
    def test_distinct_versions_all_remain_readable_without_guessing_latest(self):
        import app
        with closing(app.database(Path(self.tmp))) as db:
            d.schema(db)
            for fp,text in [('a'*64,'version alpha'),('b'*64,'version beta')]:db.execute('INSERT INTO digest_bodies VALUES(?,?,?,?,?)',('PTT2','NickBoy','2-1',fp,json.dumps(self.post(text))))
            db.commit();stats=d.refresh_offline(db,Path(self.tmp),'PTT2','NickBoy');n=next(n for n in d.entries(db,'PTT2','NickBoy') if n['path']=='2-1')
            self.assertEqual(stats['offline_restoration']['version_conflicts'],1);self.assertIsNone(d.offline_body(db,'PTT2','NickBoy',n))
            page=(Path(self.tmp)/'digest'/d.offline_name('PTT2','NickBoy',n)).read_text(encoding='utf-8');self.assertIn('保留版本 1',page);self.assertIn('保留版本 2',page)
            text=''.join(p.read_text(encoding='utf-8') for p in (Path(self.tmp)/'digest').glob('*.html'));self.assertIn('version alpha',text);self.assertIn('version beta',text)
            self.assertEqual(db.execute('select count(*) from digest_bodies').fetchone()[0],2)
    def test_invalid_or_foreign_versions_do_not_become_verified_restorations(self):
        with closing(sqlite3.connect(':memory:')) as db:
            d.schema(db)
            db.execute('INSERT INTO digest_bodies VALUES(?,?,?,?,?)',('PTT2','Other','7-1','x',json.dumps(self.post())))
            bad=dict(self.post(),ansi_diagnostics=dict(reached_end=False))
            db.execute('INSERT INTO digest_bodies VALUES(?,?,?,?,?)',('PTT2','NickBoy','7-1','y',json.dumps(bad)));db.commit()
            stats=d.restore_retained(db,'PTT2','NickBoy');self.assertEqual(stats['invalid_versions'],1);self.assertEqual(d.entries(db,'PTT2','NickBoy'),[])
    def test_confirmed_title_only_record_recovers_with_explicit_missing_title_label(self):
        with closing(sqlite3.connect(':memory:')) as db:
            d.schema(db);db.execute('INSERT INTO digest_annotations VALUES(?,?,?,?,?)',('PTT2','NickBoy','7-1','c'*64,'confirmed empty'));db.commit()
            stats=d.restore_retained(db,'PTT2','NickBoy');n=next(n for n in d.entries(db,'PTT2','NickBoy') if n['path']=='7-1')
            self.assertEqual(stats['restored_title_only'],1);self.assertEqual(n['status'],'empty');self.assertIn('原標題待核對',n['title']);self.assertEqual(n['fingerprint'],'c'*64)
    def test_silent_marker_denial_is_reclassified_but_explicit_denial_is_preserved(self):
        with closing(sqlite3.connect(':memory:')) as db:
            d.schema(db);d.save_directory(db,'PTT2','NickBoy','',[node('1',marker=')'),node('2',marker='X')])
            d.status(db,'PTT2','NickBoy','1','restricted','目前帳號無法進入受限項目；已確認仍停在原目錄')
            d.status(db,'PTT2','NickBoy','2','restricted','目前登入帳號無權限：站方明確拒絕')
            d.restore_retained(db,'PTT2','NickBoy');nodes=d.entries(db,'PTT2','NickBoy')
            self.assertEqual(nodes[0]['status'],'discovered');self.assertEqual(nodes[0]['marker'],')');self.assertEqual(nodes[1]['status'],'restricted')
    def test_user_confirmation_is_applied_only_by_managed_refresh_and_identity(self):
        import app
        with closing(app.database(Path(self.tmp))) as db:
            d.schema(db);d.save_directory(db,'PTT2','NickBoy','',[node('1',marker=')')]);n=d.entries(db,'PTT2','NickBoy')[0]
            file=Path(self.tmp)/'confirmations.json';file.write_text(json.dumps([dict(site='PTT2',board='NickBoy',path='1',fingerprint=n['fingerprint'],folder=self.tmp)]),encoding='utf-8')
            with patch.object(d,'CONFIRMATIONS_FILE',file):d.refresh_offline(db,Path(self.tmp),'PTT2','NickBoy')
            self.assertEqual(d.entries(db,'PTT2','NickBoy')[0]['status'],'empty')
            d.save_directory(db,'PTT2','NickBoy','',[node('1',title='changed source',marker=')')])
            with patch.object(d,'CONFIRMATIONS_FILE',file):d.refresh_offline(db,Path(self.tmp),'PTT2','NickBoy')
            self.assertNotEqual(d.entries(db,'PTT2','NickBoy')[0]['status'],'empty')


class IndexSnapshotV312Tests(unittest.TestCase):
 def test_index_date_only_change_keeps_verified_i_snapshot_bytes(self):
  with closing(sqlite3.connect(':memory:')) as db:
   d.schema(db);before=node('1','index');d.save_directory(db,'PTT2','NickBoy','',[before]);n=d.entries(db,'PTT2','NickBoy')[0]
   post=dict(full_content='verified index snapshot',index_source='root_i',ansi_coverage=dict(total=1,matched=1),ansi_diagnostics=dict(reached_end=True));d.save_body(db,'PTT2','NickBoy',n,post)
   d.save_directory(db,'PTT2','NickBoy','',[dict(before,source_date='12/06/26')]);n=d.entries(db,'PTT2','NickBoy')[0]
   self.assertTrue(n['complete']);self.assertEqual(d.body(db,'PTT2','NickBoy',n),post)
 def test_ordinary_article_date_change_does_not_claim_same_version(self):
  with closing(sqlite3.connect(':memory:')) as db:
   d.schema(db);before=node('1');d.save_directory(db,'PTT2','NickBoy','',[before]);n=d.entries(db,'PTT2','NickBoy')[0]
   d.save_body(db,'PTT2','NickBoy',n,dict(full_content='source',ansi_coverage=dict(total=1,matched=1),ansi_diagnostics=dict(reached_end=True)))
   d.save_directory(db,'PTT2','NickBoy','',[dict(before,source_date='12/06/26')]);n=d.entries(db,'PTT2','NickBoy')[0];self.assertFalse(n['complete']);self.assertIsNone(d.body(db,'PTT2','NickBoy',n))


class RecoveryConflictsV312Tests(unittest.TestCase):
 def test_orphan_confirmation_cannot_override_existing_body_read_evidence(self):
  with closing(sqlite3.connect(':memory:')) as db:
   d.schema(db);db.execute('INSERT INTO digest_annotations VALUES(?,?,?,?,?)',('PTT2','NickBoy','7-1','a'*64,'old confirmation'));db.execute('INSERT INTO digest_read_evidence VALUES(?,?,?,?,?)',('PTT2','NickBoy','7-1','a'*64,1));db.commit()
   result=d.restore_retained(db,'PTT2','NickBoy');n=next(n for n in d.entries(db,'PTT2','NickBoy') if n['path']=='7-1')
   self.assertEqual(n['status'],'failed');self.assertFalse(n['complete']);self.assertEqual(result['confirmation_conflicts'],1)


class DirectoryFinalizationV313Tests(unittest.TestCase):
    def database(self):
        db=sqlite3.connect(':memory:');self.addCleanup(db.close);d.schema(db);return db
    def test_managed_refresh_finalizes_scan_and_children_without_rewriting_body(self):
        db=self.database();root=node('1','directory');child=node('1-1')
        d.save_directory(db,'PTT2','NickBoy','',[root]);d.save_directory(db,'PTT2','NickBoy','1',[child])
        d.save_body(db,'PTT2','NickBoy',dict(child,fingerprint=d.fingerprint(child)),dict(full_content='kept',ansi_coverage={'total':1,'matched':1},ansi_diagnostics={'reached_end':True}))
        before=db.execute('SELECT * FROM digest_bodies').fetchall()
        with tempfile.TemporaryDirectory() as tmp,patch('archive.export_html',return_value=0):result=d.refresh_offline(db,Path(tmp),'PTT2','NickBoy')
        self.assertEqual(result['offline_restoration']['finalized_directories'],['1'])
        self.assertEqual(d.entries(db,'PTT2','NickBoy')[0]['status'],'listed')
        self.assertEqual(db.execute('SELECT * FROM digest_bodies').fetchall(),before)
    def test_missing_scan_invalidated_scan_or_missing_body_never_promotes(self):
        for state in ('missing_scan','invalidated_scan','missing_body','failed'):
            db=self.database();d.save_directory(db,'PTT2','NickBoy','',[node('1','directory')]);d.save_directory(db,'PTT2','NickBoy','1',[node('1-1')])
            if state=='missing_scan':db.execute("DELETE FROM digest_directories WHERE path='1'")
            if state=='invalidated_scan':db.execute("UPDATE digest_directories SET complete=0 WHERE path='1'")
            if state=='failed':d.status(db,'PTT2','NickBoy','1','failed','explicit navigation failure')
            self.assertEqual(d.reconcile_directory_completion(db,'PTT2','NickBoy'),[])
    def test_verified_empty_directory_can_finalize_without_creating_article(self):
        db=self.database();d.save_directory(db,'PTT2','NickBoy','',[node('1','directory')]);d.save_directory(db,'PTT2','NickBoy','1',[])
        self.assertEqual(d.reconcile_directory_completion(db,'PTT2','NickBoy'),['1'])
        self.assertTrue(d.entries(db,'PTT2','NickBoy')[0]['complete']);self.assertEqual(db.execute('SELECT count(*) FROM digest_bodies').fetchone()[0],0)


class DigestV315Tests(unittest.TestCase):
    scrolling=DigestV312Tests.scrolling
    def setUp(self):
        self.tmp=self.enterContext(tempfile.TemporaryDirectory());self.enterContext(patch('local_state.LOG_DIRECTORY',Path(self.tmp)))
    def test_control_guide_changes_only_explicit_clock_and_online_fields(self):
        from ansi_capture import CapturedLine
        from digest_session import END
        t,rows,keys=self.scrolling(first_personal=True);base=t.send
        first=' 線上總人數 **u   20548';clock=' 中原標準時間 **t   12/06/2026 15:17:25 Sun'
        rows[20]=CapturedLine(first,((first,('f6',)),));rows[21]=CapturedLine(clock,((clock,('f7','hl')),))
        def send(key,accept):
            if key==END+command.refresh:
                value=' 線上總人數 **u   20541';rows[20]=CapturedLine(value,((value,('f6',)),))
                value=clock.replace('15:17:25','15:17:27');rows[21]=CapturedLine(value,((value,('f7','hl')),))
            return base(key,accept)
        t.send=send;post=t.read_scrolling(node('2-4'))
        self.assertIn(first,post['full_content']);self.assertIn(clock,post['full_content'])
        self.assertEqual({f['kind'] for f in post['dynamic_fields']},{'station_online_users','station_control_clock'})
        self.assertTrue(post['ansi_diagnostics']['reached_end'])
    def test_movement_warning_footer_is_reader_state_and_preserves_complete_colored_body(self):
        from board_session import article_footer,ArticleTargetUnit
        from ansi_capture import CapturedLine
        from digest_session import PAGE_DOWN,END
        warning='▲此頁內容含移位碼,可能會顯示偽造的系統訊息 (←)離開'
        text='瀏覽 第 8/9 頁 (78%) '+warning
        self.assertTrue(article_footer(text)['movement_warning'])
        self.assertTrue(ArticleTargetUnit(screens.Target.InPost,ready=lambda:True).is_match(text,'>'))
        for bad in (text.replace('78%','178%'),text.replace('8/9','10/9'),text.replace('偽造的系統訊息','未知內容')):
            self.assertIsNone(article_footer(bad))
        t,rows,keys=self.scrolling();base=t.send
        def send(key,accept):
            base(END+command.refresh if key==PAGE_DOWN else key,accept)
            if '此頁內容會依閱讀者不同' in t.screen:
                footer=t.screen.splitlines()[-1];new=footer.split('▲')[0]+warning
                t.screen='\n'.join(t.screen.splitlines()[:-1]+[new]);t.packed[-1]=CapturedLine(new,((new,('f7',)),))
            self.assertTrue(reader(t.screen))
        t.send=send;post=t.read_scrolling(node('10-38'))
        self.assertEqual(post['full_content'],'\n'.join(map(str,rows)));self.assertTrue(post['ansi_diagnostics']['reached_end'])
    def test_confirmed_restrictions_are_scope_identity_and_marker_bound(self):
        import app
        folder=Path(self.tmp)/'PTT2_Fixture'
        with closing(app.database(folder)) as db:
            d.schema(db);d.save_directory(db,'PTT2','Fixture','',[node('1',marker=')'),node('2','directory',marker=')')])
            records=[dict(site='PTT2',board='Fixture',folder=str(folder),path=n['path'],kind=n['kind'],marker=n['marker'],fingerprint=n['fingerprint']) for n in d.entries(db,'PTT2','Fixture')]
            file=Path(self.tmp)/'permissions.json';file.write_text(json.dumps(records),encoding='utf-8')
            with patch.object(d,'RESTRICTIONS_FILE',file):
                self.assertEqual(d.apply_confirmed_restrictions(db,'PTT2','Fixture'),['1','2'])
                self.assertTrue(all(n['status']=='restricted' for n in d.entries(db,'PTT2','Fixture')))
                with db:db.execute("UPDATE digest_entries SET marker='X' WHERE path='1'")
                self.assertEqual(d.confirmed_restrictions(db,'PTT2','Fixture'),{'2':records[1]['fingerprint']})
                d.status(db,'PTT2','Fixture','2','listed')
                self.assertEqual(d.apply_confirmed_restrictions(db,'PTT2','Fixture'),[])
                self.assertEqual(d.apply_confirmed_restrictions(db,'PTT2','Other'),[])
            self.assertEqual(db.execute('SELECT count(*) FROM digest_bodies').fetchone()[0],0)
