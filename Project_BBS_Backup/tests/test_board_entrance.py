"""Static PTT/PTT2 memo capture using synthetic terminal redraws only."""
import unittest
from types import SimpleNamespace
from PyPtt import screens
from board_session import capture_ptt_entrance, BoardNavigationError


def redraw(lines):
    return ('\x1b[?2026h\x1b[2J'+''.join(f'\x1b[{y+1};1H'+line for y,line in enumerate(lines))+'\x1b[?2026l').encode()

class MemoSession:
    def __init__(self,pages=None,height=40,unknown=False,broken=False):
        self.board='SampleBoard';self.view='list';self.check_stop=lambda:None;self.keys=[];self.resizes=[]
        self.text='LIST SampleBoard';self.unknown=unknown;self.broken=broken
        self.pages=pages or [['\x1b[1;31mstatic <art>\x1b[0m']+['']*22+['請按任意鍵繼續']]
        self.page=0;self.parser=screens.IncrementalScreen('utf-8',height)
        self.core=SimpleNamespace(config=SimpleNamespace(screen_height=height),current_encoding='utf-8')
        self.stream=lambda encoding,chunk:self.parser.feed(chunk)
        self.core._stream_screen=self.stream;self.connect_core=self.core
    def _enter(self,board):assert board==self.board
    def _require_list(self,board=None):assert self.text=='LIST SampleBoard'
    def _resize_list(self,height):self._require_list();self.resizes.append(height);self.core.config.screen_height=height
    def _list_targets(self):return []
    def _screen(self):return self.text
    def confirm_list(self,board):
        ok=board==self.board and self.text=='LIST SampleBoard'
        if ok:self.view='list'
        return ok
    def _checked_send(self,key,targets,**kwargs):
        if key in ('b',' '):assert kwargs.get('refresh') is False, 'SDK refresh would dismiss memo'
        self.keys.append(key)
        if key=='b' or (key==' ' and self.page<len(self.pages)):
            lines=['unknown'] if self.unknown else self.pages[self.page];self.page+=1
            raw=redraw(lines)
            # Split synchronized-end marker across transport messages.
            self.core._stream_screen('utf-8',raw[:-3]);self.core._stream_screen('utf-8',raw[-3:])
            self.text=self.parser.screen
            if self.broken:self.text=self.text.replace('static','changed')
            if not self.unknown and not any(t.is_match(self.text,None) for t in targets):raise AssertionError('memo target not matched')
        else:self.text='LIST SampleBoard'

class EntranceTests(unittest.TestCase):
    def test_preserves_colors_spaces_and_restores_height_hook_and_list(self):
        session=MemoSession();pages=capture_ptt_entrance(session,'SampleBoard')
        self.assertEqual(len(pages),1);self.assertEqual(len(pages[0]['rows']),24)
        self.assertIn('static <art>',pages[0]['screen'])
        self.assertIn('f1',pages[0]['rows'][0][0][1]);self.assertIn('hl',pages[0]['rows'][0][0][1])
        self.assertEqual(session.keys,['\x0c','b',' ']);self.assertEqual(session.resizes,[])
        self.assertIs(session.core._stream_screen,session.stream);self.assertEqual(session.entrance_status,'saved')
    def test_multiple_static_screens_then_verified_list(self):
        first=['first']+['']*22+['請按任意鍵繼續'];second=['second']+['']*22+['請按任意鍵繼續']
        session=MemoSession([first,second],height=24)
        self.assertEqual(len(capture_ptt_entrance(session,'SampleBoard')),2);self.assertEqual(session.resizes,[])
    def test_unknown_screen_never_gets_guessed_exit_key(self):
        session=MemoSession(unknown=True)
        with self.assertRaises(BoardNavigationError):capture_ptt_entrance(session,'SampleBoard')
        self.assertEqual(session.keys,['\x0c','b']);self.assertIs(session.core._stream_screen,session.stream)
    def test_text_color_replay_mismatch_is_not_published(self):
        session=MemoSession(broken=True)
        with self.assertRaises(BoardNavigationError):capture_ptt_entrance(session,'SampleBoard')
        self.assertTrue(session.confirm_list('SampleBoard'));self.assertEqual(session.resizes,[])
    def test_missing_memo_notice_is_not_archived(self):
        session=MemoSession([['本看板尚未設定進板畫面']+['']*22+['請按任意鍵繼續']])
        self.assertEqual(capture_ptt_entrance(session,'SampleBoard'),[])
        self.assertEqual(session.entrance_status,'not_configured')

    def test_real_sdk_target_rejects_abbreviated_list_but_bound_adapter_accepts(self):
        from unittest.mock import Mock
        from board_session import BoardSession
        from PyPtt import connect_core
        core=SimpleNamespace(send=Mock(),_decode_screen=Mock())
        session=BoardSession(SimpleNamespace(connect_core=core,cursor='>'));session.board='SampleBoard'
        rows=['【板主:SampleUser】 Board heading 看板《SampleBoard》','[←]離開 [→]閱讀 [i]看板資訊','編號 日 期 作 者 文 章 標 題']+['']*20+['文章選讀 (y)回應 (jk)相關主題']
        screen='\n'.join(rows)
        self.assertFalse(connect_core.TargetUnit(screens.Target.InBoard).is_match(screen,'>'))
        target=session._list_targets()[0]
        self.assertTrue(target.is_match(screen,'>'))
        self.assertTrue(target.is_match(screen+'\n '*76,'>'))
        self.assertFalse(target.is_match(screen.replace('SampleBoard','OtherBoard'),'>'))
        self.assertFalse(target.is_match('\n'.join(rows[:-1]+['']),'>'))
        self.assertFalse(target.is_match('看板設定\n'+screen,'>'))

    def test_native_100_rows_does_not_resize_or_require_bottom_row_100_footer(self):
        session=MemoSession(height=100)
        pages=capture_ptt_entrance(session,'SampleBoard')
        self.assertEqual(session.resizes,[])
        self.assertEqual(session.core.config.screen_height,100)
        self.assertEqual(len(pages[0]['rows']),24)
        self.assertEqual(pages[0]['capture_height'],100)
    def test_native_100_row_footer_and_interior_spaces_are_preserved(self):
        page=['first']+['']*98+['請按任意鍵繼續']
        session=MemoSession([page],height=100)
        pages=capture_ptt_entrance(session,'SampleBoard')
        self.assertEqual(len(pages[0]['rows']),100)
        self.assertEqual(session.resizes,[])


class ListBoundaryTests(unittest.TestCase):
    def test_date_and_price_lists_share_completed_frame_validation(self):
        from unittest.mock import Mock
        from board_session import BoardSession
        from article_frame import BEGIN, END
        for columns in ('日 期', '價 格'):
            with self.subTest(columns=columns):
                text='\n'.join(['【板主:tester】 看板《SampleBoard》',
                    '[→]閱讀 [z]精華區 [i]看板設定',
                    '編號 '+columns+' 作 者 文 章 標 題', '> 42 user □ subject',
                    '列表 (y)回應'])
                core=SimpleNamespace(send=Mock(),_decode_screen=Mock(),
                    current_encoding='utf-8',_stream_screen=lambda *args:None,
                    get_screen_queue=lambda:[text])
                session=BoardSession(SimpleNamespace(connect_core=core,cursor='>'))
                session.board='SampleBoard'
                target=session._list_targets()[0]
                def check(expected):
                    self.assertEqual(target.is_match(text,'>'),expected)
                    self.assertEqual(session.confirm_list('SampleBoard'),expected)
                    if expected:session._require_list()
                    else:
                        with self.assertRaises(BoardNavigationError):session._require_list()
                core._stream_screen('utf-8',BEGIN)
                check(False)
                core._stream_screen('utf-8',END[:-2])
                check(False)
                core._stream_screen('utf-8',END[-2:])
                check(True)
                text=text.replace('列表 (y)回應','簡短的操作提示')
                check(True)
                text+='\n│ 文章代碼(AID): #Sample02 (SampleBoard) [ptt2.cc]'
                check(False)

    def test_modern_popup_positions_do_not_change_query_recognition(self):
        from board_session import query_info_aid
        for popup,selected in ((4,10),(12,4),(18,16)):
            with self.subTest(popup=popup,selected=selected):
                rows=['']*24
                rows[0]='【板主:tester】 看板《SampleBoard》'
                rows[selected]='> 42 user □ subject'
                rows[popup:popup+4]=['┌─────────────────┐',
                    '│ 文章代碼(AID): #Sample02 (SampleBoard) [ptt2.cc]',
                    '│ 價值:86 Ptt幣 留言:0 推:0 噓:0 轉錄:0',
                    '└─────────────────┘']
                rows[-1]='文章資訊 (Q)日期列表 (C)推噓列表 (V)推噓明細 (←)離開'
                self.assertEqual(query_info_aid('\n'.join(rows),'SampleBoard'),'Sample02')
