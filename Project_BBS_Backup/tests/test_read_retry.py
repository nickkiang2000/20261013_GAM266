import json
import tempfile
import unittest
from pathlib import Path
from contextlib import closing
from html.parser import HTMLParser
from types import SimpleNamespace
from unittest.mock import Mock, patch
from board_session import BoardSession, ArticleStalled, BoardNavigationError
import app
import archive
import board_metadata
from scroll_capture import ScrollCapture, edge_extension
from ansi_capture import CapturedLine
from tests.helpers import line as row
from PyPtt import command
import app, archive
from ansi_capture import CapturedLine, NumberedArticle
from board_session import BoardSession, END_KEY
from scroll_capture import ScrollCapture
from tests.helpers import styled


class ColorRetryTests(unittest.TestCase):
    def test_formal_page_color_conflict_returns_to_list_for_existing_retry_path(self):
        from ansi_capture import NumberedArticle
        n=NumberedArticle();rows=[row('a'),row('b'),row('c')]
        n.observe(rows,'瀏覽 第 1~3 行',at_end=True,styled=rows);n.color_conflicts=1
        session=BoardSession(SimpleNamespace(connect_core=SimpleNamespace(_decode_screen=Mock(),send=Mock()),cursor='>'))
        session.prefer_line_at_uncertain_seam=True
        with patch.object(session,'_send_article_key',return_value=0),patch.object(session,'_return_to_list') as leave:
            with self.assertRaisesRegex(ArticleStalled,'配色衝突'):session._read_article_pages(lambda:n)
        leave.assert_called_once()
        session.prefer_line_at_uncertain_seam=False
        with patch.object(session,'_send_article_key',return_value=0):
            self.assertEqual(session._read_article_pages(lambda:n),'a\nb\nc')


class EndAndRetryTests(unittest.TestCase):
    def session(self):
        return BoardSession(SimpleNamespace(connect_core=SimpleNamespace(_decode_screen=Mock(),send=Mock()),cursor='>'))

    def test_redraw_pacing_is_short_only_inside_verified_line_retry(self):
        from PyPtt import connect_core, screens
        for retry, expected in ((False,.95),(True,.05)):
            session=self.session();session.pacing=True;session.last_sent=10.0;session.refresh_each_line=retry
            with patch('board_session.time.monotonic',return_value=10.05),patch('board_session.time.sleep') as sleep:
                session._send(command.refresh,[connect_core.TargetUnit(screens.Target.PostEnd)])
            self.assertAlmostEqual(sleep.call_args.args[0],expected)

    def end_state(self):
        n=NumberedArticle();n.scrolling=ScrollCapture();c=n.scrolling
        c.rows=[('row '+str(i),()) for i in range(1,15)];c.previous=c.rows[-5:];c.last_range=(10,14);c.revision=8;c.offsets.extend([0,0])
        n._observe_scrolling(styled(c.previous),10,14,False)
        return n

    def test_83_percent_requires_identical_colored_end_up_end(self):
        for failure in (None,'no_up','changed_color','changed_extent','not_last_page'):
            with self.subTest(failure=failure):
                s=self.session();n=self.end_state();original=n.scrolling.previous[:]
                state={'range':(10,14),'frame':original[:],'page':'1/2' if failure=='not_last_page' else '1/1'}
                s._screen=lambda:f'瀏覽 第 {state["page"]} 頁 (83%) 目前顯示: 第 {state["range"][0]}~{state["range"][1]} 行'
                calls=[]
                def send(key):
                    self.assertTrue(s.probing_scroll_end);calls.append(key)
                    state['range']=(9,13) if key==command.up and failure!='no_up' else (10,14)
                    state['frame']=original[:]
                    if key==END_KEY and len(calls)==3:
                        if failure=='changed_color':state['frame'][0]=('row 10',(('row 10',('f1',)),))
                        if failure=='changed_extent':state['range']=(11,15)
                    s.last_article_frame=state['frame'];return 1
                s._send_article_key=send
                body=s._verify_scroll_end(lambda:n)
                if failure is None:
                    self.assertEqual(body,'\n'.join('row '+str(i) for i in range(1,15)))
                    self.assertEqual(calls,[END_KEY,command.up,END_KEY]);self.assertEqual(n.end_evidence,'colored_end_up_end_round_trip')
                else:self.assertIsNone(body)
                self.assertFalse(getattr(s,'probing_scroll_end',False))

    def test_redraw_retry_requeries_same_aid_once_and_restores_flag(self):
        for wrong in (False,True):
            s=self.session();n=self.end_state();selected=SimpleNamespace(aid='Sample01',lock_post=False);s.selected=selected
            s._return_to_list=Mock();s._query=Mock(return_value=SimpleNamespace(aid='Other001' if wrong else 'Sample01',lock_post=False))
            states=[]
            def read(get_numbering):
                states.append(getattr(s,'refresh_each_line',False));return None if len(states)==1 else 'body'
            s._read_numbered_pass=read
            self.assertEqual(s._read_numbered_article(lambda:n),None if wrong else 'body')
            self.assertEqual(states,[False] if wrong else [False,True]);self.assertFalse(getattr(s,'refresh_each_line',False))
            s._query.assert_called_once_with('#Sample01'+command.enter)
            self.assertEqual(s.operations['full_redraw_retries'],0 if wrong else 1)

    def test_failed_full_redraw_retry_is_bounded_and_keeps_diagnostic(self):
        s=self.session();n=self.end_state();selected=SimpleNamespace(aid='Sample01',lock_post=False);s.selected=selected
        s._return_to_list=Mock();s._query=Mock(return_value=selected)
        with patch.object(s,'_read_numbered_pass',return_value=None) as read:
            self.assertIsNone(s._read_numbered_article(lambda:n));self.assertEqual(read.call_count,2)
        self.assertIsNotNone(s.full_redraw_initial_failure);self.assertFalse(s.refresh_each_line)

class QueryRefreshTests(unittest.TestCase):
    def test_query_never_appends_refresh_that_would_dismiss_dialog(self):
        from PyPtt import data_type
        core=SimpleNamespace(_decode_screen=Mock(),send=Mock(),get_screen_queue=lambda:['query'],config=SimpleNamespace(host=data_type.HOST.PTT2))
        session=BoardSession(SimpleNamespace(connect_core=core,config=core.config,cursor='>'))
        expected=SimpleNamespace(aid='Sample01')
        with patch.object(session,'_checked_send') as send,patch('board_session._api_util.parse_query_post',return_value=expected):
            self.assertIs(session._query(''),expected)
        self.assertEqual(send.call_args.args[0],command.query_post)
        self.assertIs(send.call_args.kwargs['refresh'],False)


def modern_info_screen(board='SampleBoard',aid='Sample02',sticky=False):
    lines=['【板主:SampleUser】 heading 看板《'+board+'》','[→]閱讀 [i]看板設定','編號 日 期 作 者 文 章 標 題']+['']*97
    lines[4]='>   '+('★' if sticky else '2')+' m   8/15 SampleUser   □ Sample title'
    lines[5]='┌─────────────────────────────────────┐'
    lines[6]='│ 文章代碼(AID): #'+aid+' ('+board+') [ptt2.cc] Sample title │'
    lines[7]='│ 價值:7 Ptt幣 留言:0 推:0 噓:0 │'
    lines[8]='└─────────────────────────────────────┘'
    lines[99]='     資訊   Q)價格列表 (C)推噓列表 (V)推噓明細'
    return '\n'.join(lines)


class ModernQueryTests(unittest.TestCase):
    def test_actual_sdk_legacy_target_misses_new_dialog_but_bound_target_accepts(self):
        from PyPtt import connect_core,screens
        from board_session import QueryPostTarget,query_info_aid
        text=modern_info_screen()
        self.assertFalse(connect_core.TargetUnit(screens.Target.PTT2_QueryPost).is_match(text,'>'))
        self.assertEqual(query_info_aid(text,'SampleBoard'),'Sample02')
        self.assertTrue(QueryPostTarget(screens.Target.PTT2_QueryPost,board='SampleBoard',host='ptt2.cc').is_match(text,'>'))
    def test_partial_or_wrong_identity_dialog_is_never_accepted(self):
        from board_session import query_info_aid
        text=modern_info_screen()
        for broken in [text.replace('└',' '),text.replace('#Sample02','#Sample021'),text.replace('>   2','    2'),text.replace('(SampleBoard)','(OtherBoard)'),text.replace('[ptt2.cc]','[ptt.cc]'),text.replace('資訊   Q)價格列表','irrelevant'),text+'\n│ 文章代碼(AID): #Sample03 (SampleBoard) [ptt2.cc]']:
            with self.subTest(text=broken[-90:]):self.assertIsNone(query_info_aid(broken,'SampleBoard'))
        self.assertIsNone(query_info_aid(text,'OtherBoard'))
    def test_sync_end_marker_is_required_before_accepting_new_or_legacy_dialog(self):
        from board_session import QueryPostTarget
        from article_frame import ArticleFrame
        from PyPtt import screens
        frame=ArticleFrame();target=QueryPostTarget(screens.Target.PTT2_QueryPost,board='SampleBoard',host='ptt2.cc',ready=frame.ready)
        frame.feed(b'\x1b[?2026h')
        for text in [modern_info_screen(),'文章代碼(AID): #Sample02\n請按任意鍵繼續']:self.assertFalse(target.is_match(text,'>'))
        frame.feed(b'\x1b[?2026');self.assertFalse(target.is_match(modern_info_screen(),'>'))
        frame.feed(b'l');self.assertTrue(target.is_match(modern_info_screen(),'>'))
    def test_new_query_is_not_a_list_and_closes_with_left_legacy_closes_with_enter(self):
        from PyPtt import data_type,log
        if log.logger is None:log.init(log.SILENT)
        for modern in [False,True]:
            text=modern_info_screen() if modern else modern_info_screen().replace('資訊   Q)價格列表 (C)推噓列表 (V)推噓明細','請按任意鍵繼續')
            queue=[text]
            core=SimpleNamespace(_decode_screen=Mock(),send=Mock(),get_screen_queue=lambda:queue,config=SimpleNamespace(host=data_type.HOST.PTT2))
            session=BoardSession(SimpleNamespace(connect_core=core,config=core.config,cursor='>'));session.board='SampleBoard'
            with patch.object(session,'_checked_send'):
                selected=session._query('');self.assertEqual(selected.aid,'Sample02');self.assertEqual(selected.index,2)
            self.assertFalse(session.confirm_list('SampleBoard'))
            with self.assertRaises(BoardNavigationError):session._require_list()
            lines=text.splitlines();lines[5:9]=['']*4;lines[99]='文章列表 (b)進板'
            def returned(*a,**kw):queue[:]=['\n'.join(lines)]
            with patch.object(session,'_checked_send',side_effect=returned) as send:session._return_to_list()
            self.assertEqual(send.call_args.args[0],command.left if modern else command.enter)
            self.assertIs(send.call_args.kwargs['refresh'],False);self.assertTrue(session.confirm_list('SampleBoard'))
    def test_starred_row_can_query_identity_without_treating_date_as_requested_index(self):
        from board_session import query_info_aid
        self.assertEqual(query_info_aid(modern_info_screen(sticky=True),'SampleBoard'),'Sample02')

    def test_modern_body_open_closes_and_verifies_list_then_opens_once(self):
        from PyPtt import connect_core,screens
        core=SimpleNamespace(_decode_screen=Mock(),send=Mock(return_value=0))
        session=BoardSession(SimpleNamespace(connect_core=core,cursor='>'))
        selected=SimpleNamespace(aid='Sample02');session.view='query';session.selected=selected;session.query_exit_key=command.left
        def closed():session.view='list';session.selected=None
        with patch.object(session,'_return_to_list',side_effect=closed) as close:
            session._prepare_query_article()
            self.assertIs(session.selected,selected);self.assertEqual(session.view,'list')
            session._send(command.enter*2,[connect_core.TargetUnit(screens.Target.PostEnd)])
        close.assert_called_once();self.assertEqual(session.send.call_args.args[0],command.enter)
        self.assertFalse(session._open_from_list)
    def test_legacy_body_open_keeps_two_enter_protocol(self):
        from PyPtt import connect_core,screens
        core=SimpleNamespace(_decode_screen=Mock(),send=Mock(return_value=0))
        session=BoardSession(SimpleNamespace(connect_core=core,cursor='>'));session.view='query';session.query_exit_key=command.enter
        with patch.object(session,'_return_to_list') as close:
            session._prepare_query_article();session._send(command.enter*2,[connect_core.TargetUnit(screens.Target.PostEnd)])
        close.assert_not_called();self.assertEqual(session.send.call_args.args[0],command.enter*2)


class SharedBoardReaderV313Tests(unittest.TestCase):
    def fixture(self):
        core=SimpleNamespace(_decode_screen=Mock(),send=Mock(),config=SimpleNamespace(screen_height=100),_stream_screen=Mock(),current_encoding='utf-8')
        session=BoardSession(SimpleNamespace(connect_core=core,cursor='>'));session.board='SampleBoard';session.check_stop=None
        selected=SimpleNamespace(aid='Sample01',index=7,title='Fixture',author='tester',url='https://example.invalid',money=0,list_date='12/06',push_number=0,lock_post=False)
        def returned():session.view='list'
        session._return_to_list=Mock(side_effect=returned);session._query=Mock(return_value=selected)
        session._resize_list=Mock(side_effect=lambda n:setattr(core.config,'screen_height',n))
        session._restore_height=Mock(side_effect=lambda:setattr(core.config,'screen_height',session.retry_height))
        session.confirm_list=Mock(return_value=True);session._prepare_query_article=Mock(side_effect=lambda:setattr(session,'_open_from_list',True))
        return session,selected
    def transport_class(self,transport):
        class Transport:
            def __init__(self,*args):self.core=args[0].connect_core
            def install(self):return transport.install()
            def restore(self):return transport.restore()
            def send(self,key,accept):transport.send(key,accept);return ''
            def read_pass(self,*args):return transport.read_pass(*args)
            @property
            def last_read_method(self):return transport.last_read_method
        return Transport
    def post(self):return dict(full_content='preserved source body',ansi_lines={'0':[['preserved source body',[]]]},ansi_coverage={'total':1,'matched':1},ansi_diagnostics={'reached_end':True},digest_path='#Sample01')
    def test_short_page_reader_brackets_body_with_aid_and_restores_height(self):
        s,selected=self.fixture();transport=Mock();transport.last_read_method='page';transport.link_decoders={};transport.read_pass.return_value=self.post()
        with patch('digest_session.DigestSession',self.transport_class(transport)):post=s.read_shared_colored_post('SampleBoard','Sample01',source_index=7)
        self.assertEqual(post['aid'],'Sample01');self.assertNotIn('digest_path',post)
        self.assertEqual(post['ansi_diagnostics']['read_attempts'],1);self.assertTrue(post['ansi_diagnostics']['identity_verified'])
        self.assertEqual(s.connect_core.config.screen_height,100);transport.restore.assert_called_once();transport.send.assert_called_once_with(command.enter,unittest.mock.ANY)
        self.assertEqual(s._query.call_count,2)
    def test_failed_page_uses_only_one_scrolling_attempt_in_same_session(self):
        s,selected=self.fixture();transport=Mock();transport.last_read_method='screen_overlap';transport.link_decoders={};transport.read_pass.side_effect=[ValueError('page seam'),self.post()]
        with patch('digest_session.DigestSession',self.transport_class(transport)):post=s.read_shared_colored_post('SampleBoard','Sample01',source_index=7)
        self.assertEqual([c.args[1] for c in transport.read_pass.call_args_list],[1,2]);self.assertEqual(post['ansi_diagnostics']['read_attempts'],2)
        self.assertEqual(transport.restore.call_count,2);self.assertEqual(s._query.call_count,3)
    def test_wrong_identity_never_opens_body(self):
        s,selected=self.fixture();selected.aid='Other001'
        with patch('digest_session.DigestSession') as transport,self.assertRaises(BoardNavigationError):s.read_shared_colored_post('SampleBoard','Sample01',source_index=7)
        transport.assert_not_called();self.assertEqual(s.connect_core.config.screen_height,100)
    def test_bounded_failure_keeps_diagnostics_and_restores_hooks(self):
        s,selected=self.fixture();transport=Mock();transport.last_read_method='screen_overlap';transport.read_pass.side_effect=ValueError('still ambiguous')
        with patch('digest_session.DigestSession',self.transport_class(transport)),self.assertRaises(ArticleStalled) as caught:s.read_shared_colored_post('SampleBoard','Sample01',source_index=7)
        self.assertEqual(len(caught.exception.capture_diagnostics['attempts']),2);self.assertFalse(caught.exception.capture_diagnostics['reached_end'])
        self.assertEqual(transport.restore.call_count,2);self.assertEqual(s.connect_core.config.screen_height,100)

    def test_actual_common_reader_uses_same_cells_for_sdk_text_and_colors(self):
        from board_session import PAGE_DOWN_KEY
        s,selected=self.fixture();core=s.connect_core;core.current_encoding='utf-8';core._stream_parsers={};core.last_timeout_was_silent=False
        queue=[];core.get_screen_queue=lambda:queue
        body=['source '+str(i) for i in range(1,31)];body[9]='https://example.invalid/short';keys=[]
        def send(key,targets,*args,**kwargs):
            keys.append(key);first=23 if key==PAGE_DOWN_KEY else 1;last=min(30,first+22)
            rows=body[first-1:last]+['']*(23-(last-first+1))
            footer=f'瀏覽 第 {2 if last==30 else 1}/2 頁 ({100 if last==30 else 0}%) 目前顯示: 第 {first}~{last} 行 (h)說明'
            display='\r\n'.join(rows+[footer]).replace(body[9],'\x1b]8;;https://example.invalid/full-target\x07'+body[9]+'\x1b]8;;\x07')
            wire=('\x1b[?2026h\x1b[2J\x1b[H\x1b[31m'+display+'\x1b[?2026l').encode()
            core._stream_parsers.clear();text=core._stream_screen('utf-8',wire);queue[:]=[text]
            return next((i for i,t in enumerate(targets) if t.is_match(text,'>')),-1)
        s.send=send
        post=s.read_shared_colored_post('SampleBoard','Sample01',source_index=7)
        self.assertEqual(post['full_content'],'\n'.join(body));self.assertEqual(post['ansi_coverage'],dict(total=30,matched=30))
        self.assertTrue(all('f1' in style for runs in post['ansi_lines'].values() for text,style in runs if text))
        self.assertEqual(post['link_targets'][body[9]],'https://example.invalid/full-target')
        self.assertIn('https://example.invalid/full-target',post['ansi_diagnostics']['hyperlink_targets'])
        self.assertEqual(keys,[command.enter,PAGE_DOWN_KEY]);self.assertIsNone(s.terminal_state);self.assertFalse(s._terminal_screen_active)

    def test_formal_fallback_uses_common_reader_and_preserves_manual_revision(self):
        for complete in (False,True):
            s,selected=self.fixture();s.capture_mode='page';s.view='list';s.get_post=Mock(return_value=dict(index=7,aid='Sample01'))
            candidate=dict(self.post(),aid='Sample01',pass_format_check=True)
            if not complete:candidate['ansi_coverage']={'total':1,'matched':0}
            s.read_shared_colored_post=Mock(return_value=candidate)
            old=dict(aid='Sample01',title='Old fixture',full_content='manual preserved',manual_ansi={'original':'manual-ansi/fixture.ans'},pass_format_check=True)
            with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db,patch.object(app,'STATE',dict(saved=0,skipped=0)),patch.object(app.STOP,'is_set',return_value=False),patch('ansi_capture.read_colored_post',side_effect=ArticleStalled(23)):
                app.save_article(db,'SampleBoard',old,site='PTT2')
                if complete:
                    outcome,verified=app.download_article(s,db,'PTT2','SampleBoard','Sample01',source_index=7,existing=old,checkpoint=True)
                    self.assertEqual(outcome,'saved');self.assertTrue(verified)
                    self.assertEqual(json.loads(db.execute('SELECT data FROM article_revisions').fetchone()[0]),old)
                    self.assertIn('replaces_manual',app.stored_article(db,'PTT2','SampleBoard','Sample01'))
                else:
                    with self.assertRaises(app.ArticleReadError):app.download_article(s,db,'PTT2','SampleBoard','Sample01',source_index=7,existing=old,checkpoint=True)
                    self.assertEqual(app.stored_article(db,'PTT2','SampleBoard','Sample01')['full_content'],'manual preserved')
                s.read_shared_colored_post.assert_called_once_with('SampleBoard','Sample01',source_index=7)
