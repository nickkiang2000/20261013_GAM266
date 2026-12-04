"""Synthetic terminal deltas; real private responses are never fixtures."""
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from PyPtt import screens,connect_core
from terminal_state import TerminalState
from board_session import BoardSession
from digest_session import DigestSession,directory
from tests.test_digest import listing_screen,node


def frame(text,clear=True):
    return ('\x1b[?2026h'+('\x1b[2J\x1b[H' if clear else '')+text+'\x1b[?2026l').encode()


class TerminalStateTests(unittest.TestCase):
    def assert_plain_matches_colors(self,state,encoding='utf-8'):
        self.assertEqual(state.parser(encoding).screen,'\n'.join(map(str,state.snapshot(encoding))))
    def test_delta_preserves_unchanged_character_color_and_cursor(self):
        state=TerminalState(24)
        state.feed_all(frame('\x1b[31m【old\x1b[2;1Hrow two'))
        state.feed_all(frame('\x1b[1;3H\x1b[32m板主:tester】',False))
        self.assertEqual(state.parser('utf-8').screen.splitlines()[0],'【板主:tester】')
        runs=state.snapshot('utf-8')[0].runs()
        self.assertEqual(runs[0],('【',('f1',)))
        self.assertEqual(runs[1],('板主:tester】',('f2',)))
        self.assert_plain_matches_colors(state)
    def test_real_clear_removes_prior_cells_instead_of_inventing_a_bracket(self):
        state=TerminalState(24);state.feed_all(frame('【old'))
        state.feed_all(frame('\x1b[1;3Hnew'))
        self.assertFalse(state.parser('utf-8').screen.startswith('【'))
        self.assert_plain_matches_colors(state)
    def test_fragmented_unicode_sgr_and_reserved_wide_cells_match_one_chunk(self):
        raw=frame('\x1b[1;37;46m【合成畫面】\x1b[2;1H[  \x08\x08→]閱讀\x1b[3;1H\x1b[31m中文  ')
        expected=TerminalState(24);expected.feed_all(raw)
        for size in (1,2,7,128):
            with self.subTest(size=size):
                state=TerminalState(24)
                for i in range(0,len(raw),size):state.feed_all(raw[i:i+size])
                self.assertEqual(state.parser('utf-8').screen,expected.parser('utf-8').screen)
                self.assertEqual([r.runs() for r in state.snapshot('utf-8')],[r.runs() for r in expected.snapshot('utf-8')])
                self.assert_plain_matches_colors(state)
    def test_snapshot_does_not_consume_pending_unicode_or_whitespace(self):
        state=TerminalState(24)
        first='字'.encode();state.feed_all(b'\x1b[31mA  '+first[:2])
        state.snapshot('utf-8');state.snapshot('utf-8')
        state.feed_all(first[2:]);state.feed_all(b'  ')
        self.assert_plain_matches_colors(state)
        self.assertEqual(state.parser('utf-8').screen.splitlines()[0],'A  字  ')
        state.feed_all('尾'.encode());self.assert_plain_matches_colors(state)
        self.assertNotIn('\ufffd',state.parser('utf-8').screen)
    def test_two_connections_do_not_share_cells(self):
        one=TerminalState(24);two=TerminalState(24);one.feed_all(frame('private old screen'))
        self.assertNotIn('private',two.parser('utf-8').screen)
    def test_sdk_command_parser_reset_does_not_reset_connection_terminal(self):
        import PyPtt,asyncio
        normal='\n'.join(['【板主:tester】 Sample 看板《NickBoy》','[→]閱讀 [z]精華區 [i]看板設定','編號 日 期 作 者 文 章 標 題','> 1 tester sample']+['']*19+['文章列表 (←)離開 (h)說明'])
        # The server only sends column 3 onward, retaining the previous 【.
        delta=frame('\x1b[1;3H'+'\r\n'.join([normal.splitlines()[0][1:]]+normal.splitlines()[1:]),False)
        digest=frame('\x1b[37m'+'\r\n'.join(listing_screen([node('1','index'),node('2','directory')]).splitlines()))
        seed=frame('\x1b[1;37;46m【合成前一畫面】')
        for size in (1,7,65536):
            with self.subTest(size=size):
                api=PyPtt.API(check_update=False,log_level=PyPtt.LogLevel.SILENT,screen_height=24)
                core=api.connect_core;core.config.screen_timeout=.1;core.current_encoding='big5uao'
                session=BoardSession(api,persistent_terminal=True)
                class Peer:
                    def __init__(self):self.sent=[];self.parts=[]
                    async def send(self,data):
                        self.sent.append(data)
                        raw=seed if data==b'bootstrap' else digest if data==b'z' else delta
                        self.parts=[raw[i:i+size] for i in range(0,len(raw),size)]
                    async def recv(self):
                        if self.parts:return self.parts.pop(0)
                        raise AssertionError('Unexpected extra receive')
                peer=Peer();core._core=peer
                class SeedTarget(connect_core.TargetUnit):
                    def __init__(self):super().__init__(screens.Target.AnyKey,break_detect=True)
                    def is_match(self,text,cursor):
                        boundary=session._screen_frames.get(core.current_encoding)
                        return bool(boundary and boundary.ready() and '【合成前一畫面】' in text)
                transport=DigestSession(session,'NickBoy',lambda:None,lambda *a,**k:None)
                try:
                    with patch('board_session.MIN_COMMAND_INTERVAL',0):
                        self.assertEqual(core.send('bootstrap',[SeedTarget()],refresh=False),0)
                        parser=session.terminal_state.parser('utf-8')
                        self.assertIsNot(core._stream_parsers['utf-8'],parser)
                        self.assertFalse(session._terminal_screen_active)
                        transport.start()
                        self.assertTrue(session._terminal_screen_active)
                    self.assertEqual(peer.sent[-1],b'z')
                    self.assertEqual(len(peer.sent),3)
                    self.assertIs(core._stream_parsers['utf-8'],parser)
                    self.assertTrue(directory(transport.screen,'NickBoy'))
                    self.assertEqual(core.current_encoding,'utf-8')
                    self.assert_plain_matches_colors(session.terminal_state)
                    expected=len(seed)+len(delta)+len(digest)
                    self.assertEqual(session.terminal_state.lanes['utf-8'].bytes_seen,expected)
                    self.assertEqual(session.terminal_state.lanes['big5uao'].bytes_seen,expected)
                finally:
                    transport.restore()
                    if core._loop and not core._loop.is_closed():core._loop.close()

    def test_nested_index_article_read_and_resume_with_only_delta_redraws(self):
        import sqlite3
        from contextlib import closing
        from digest_session import collect
        import digest_archive as store
        from tests.test_digest import FakeCore
        class DeltaCore(FakeCore):
            def __init__(self):
                super().__init__();self.previous=['']*24;self._stream_parsers={}
            def wire(self,text,targets):
                rows=text.split('\n');parts=['\x1b[?2026h']
                for y,(old,new) in enumerate(zip(self.previous,rows),1):
                    if old==new:continue
                    prefix=0
                    while prefix<min(len(old),len(new)) and old[prefix]==new[prefix]:prefix+=1
                    col=screens._cell_len(new[:prefix])+1
                    parts.append(f'\x1b[{y};{col}H\x1b[37m'+new[prefix:]+'\x1b[K')
                parts.append('\x1b[?2026l');raw=''.join(parts).encode();self.previous=rows
                self.parsers={}
                for start in range(0,len(raw),7):
                    end=min(start+7,len(raw));screen=self._stream_screen('utf-8',raw[start:end])
                    for i,target in enumerate(targets):
                        if target.is_match(screen,'>'):
                            assert end==len(raw)
                            self.screen=screen;return i
                raise AssertionError('No delta target matched')
        with closing(sqlite3.connect(':memory:')) as db,patch('digest_session.time.sleep'),patch('board_session.MIN_COMMAND_INTERVAL',0):
            core=DeltaCore();session=BoardSession(SimpleNamespace(connect_core=core,cursor='>'),persistent_terminal=True)
            session._enter=lambda board:None
            collect(session,db,'PTT2','NickBoy',['2-1'],True,lambda:None,lambda *a,**k:None)
            nodes=store.entries(db,'PTT2','NickBoy')
            saved=[n for n in nodes if store.body(db,'PTT2','NickBoy',n) and n['kind']!='directory']
            self.assertEqual([n['path'] for n in saved],['2-1'])
            for n in saved:
                post=store.body(db,'PTT2','NickBoy',n)
                self.assertEqual(len(post['full_content'].splitlines()),30)
                self.assertTrue(post['ansi_diagnostics']['read_attempts']==1)
            before=db.execute('select count(*) from digest_bodies').fetchone()[0]
            collect(session,db,'PTT2','NickBoy',['2-1'],True,lambda:None,lambda *a,**k:None)
            self.assertEqual(before,db.execute('select count(*) from digest_bodies').fetchone()[0])


class TerminalScrollTests(unittest.TestCase):
    def test_bottom_linefeed_scrolls_old_text_and_colors_in_all_chunk_sizes(self):
        seed=('\x1b[2J'+''.join(f'\x1b[{i+1};1H\x1b[31mold {i}' for i in range(24))).encode()
        delta=b'\x1b[24;1H\n\x1b[K\x1b[32mnew tail\x1b[24;1Hfooter'
        for size in (1,2,7,65536):
            state=TerminalState(24);state.feed_all(seed)
            for i in range(0,len(delta),size):state.feed_all(delta[i:i+size])
            rows=state.parser('utf-8').screen.split('\n')
            self.assertEqual(rows[0],'old 1')
            self.assertEqual(rows[22],'old 23')
            self.assertEqual(rows[23],'footeril')
            self.assertEqual(state.snapshot('utf-8')[0].runs(),[('old 1',('f1',))])
            self.assertEqual('\n'.join(map(str,state.snapshot('utf-8'))),state.parser('utf-8').screen)


class BackspaceTerminalTests(unittest.TestCase):
    def test_real_backspace_moves_cursor_preserving_styles_and_wide_cells(self):
        for raw,expected in [(b'\x1b[31mABCD\b\b\x1b[32mXY','ABXY'),('中\b\b文'.encode(),'文')]:
            for size in (1,2,7,65536):
                state=TerminalState(24)
                for i in range(0,len(raw),size):state.feed_all(raw[i:i+size])
                self.assertEqual(state.parser('utf-8').screen.split('\n')[0],expected)
                self.assertEqual('\n'.join(map(str,state.snapshot('utf-8'))),state.parser('utf-8').screen)
                self.assertNotIn('\b',state.parser('utf-8').screen)
        self.assertEqual(TerminalState(24).parser('utf-8').screen,'\n'*23)


class StandardTerminalV311Tests(unittest.TestCase):
    def test_lf_preserves_column_but_crlf_returns_to_first_column(self):
        state=TerminalState(24);state.feed_all(b'ABC\nD\r\nE')
        self.assertEqual(state.parser('utf-8').screen.split('\n')[:3],['ABC','   D','E'])
    def test_ambiguous_symbols_reserve_two_cells_for_absolute_updates(self):
        raw='\x1b[31m◇\x1b[1;3HX\x1b[2;17H28'.encode()
        for size in (1,7,65536):
            state=TerminalState(24)
            for i in range(0,len(raw),size):state.feed_all(raw[i:i+size])
            self.assertEqual(state.parser('utf-8').screen.split('\n')[0],'◇X')
            self.assertEqual(state.parser('utf-8').screen.split('\n')[1],' '*16+'28')
