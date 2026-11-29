import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import app
from article_frame import ArticleFrame, BEGIN, END
from board_session import ArticleTargetUnit, BoardNavigationError, ArticleStalled
from ansi_capture import CapturedLine, NumberedArticle, read_colored_post
from PyPtt import screens, connect_core


class FrameTests(unittest.TestCase):
    def test_every_marker_split_and_repeated_redraw_is_tracked(self):
        for cut in range(1,len(BEGIN)):
            f=ArticleFrame();f.feed(BEGIN[:cut]);self.assertFalse(f.ready())
            f.feed(BEGIN[cut:]+b'body');self.assertFalse(f.ready())
            f.feed(END[:cut]);self.assertFalse(f.ready())
            f.feed(END[cut:]);self.assertTrue(f.ready())
        f=ArticleFrame();f.feed(BEGIN+b'first'+END+BEGIN+b'second')
        self.assertFalse(f.ready());f.feed(END);self.assertTrue(f.ready())

    def test_marker_free_legacy_response_does_not_require_new_protocol(self):
        f=ArticleFrame();f.feed(b'ordinary legacy screen\x1b[31mtext\x1b[m')
        self.assertTrue(f.ready());self.assertEqual(f.starts,0)

    def test_marker_free_article_still_requires_complete_footer_range(self):
        target=ArticleTargetUnit(screens.Target.InPost,ready=lambda:True)
        prefix='body\n瀏覽 第 18 頁 ( 4%) 目前顯示: 第 3'
        self.assertFalse(target.is_match(prefix,'>'))
        self.assertTrue(target.is_match(prefix+'67~389 行','>'))

    def test_closed_marker_followed_by_new_open_is_not_complete(self):
        f=ArticleFrame();f.feed(b'previous tail'+END+BEGIN+b'next partial')
        self.assertFalse(f.ready())

    def capture(self, complete=True, chunk_size=1):
        wire=BEGIN+b'\x1b[H\x1b[2Jalpha\nbeta\ngamma\ndelta\nepsilon\n'
        wire+='瀏覽 第 1/1 頁 (100%) 目前顯示: 第 1~5 行 (h)說明'.encode()
        if complete: wire+=END
        class Core:
            current_encoding='utf-8'
            config=SimpleNamespace(screen_height=6)
            def __init__(self): self.sent=[];self.parts=0
            def _stream_screen(self,encoding,data):
                parser=self._stream_parsers.setdefault(encoding,screens.IncrementalScreen(encoding,6))
                parser.feed(data);return parser.screen
            def send(self,key,targets):
                self.sent.append(key);self._stream_parsers={}
                for start in range(0,len(wire),chunk_size):
                    self.parts+=1;self.screen=self._stream_screen('utf-8',wire[start:start+chunk_size])
                    for i,t in enumerate(targets):
                        if t.is_match(self.screen,'>'):return i
                return -1
            def get_screen_queue(self):return [self.screen] if hasattr(self,'screen') else []
        core=Core()
        def get_post(board,aid):
            result=core.send('open',[connect_core.TargetUnit(screens.Target.PostEnd,break_detect=True)])
            if result<0:raise BoardNavigationError('incomplete redraw')
            return {'aid':aid,'full_content':'alpha\nbeta\ngamma\ndelta\nepsilon'}
        api=SimpleNamespace(connect_core=core,get_post=get_post)
        return core,wire,lambda:read_colored_post(api,'SampleBoard','Sample01')

    def test_real_capture_waits_for_last_chunk_including_split_utf8(self):
        for chunk in (1,2,7,4096):
            core,wire,run=self.capture(chunk_size=chunk)
            post=run()
            self.assertEqual(core.parts,(len(wire)+chunk-1)//chunk)
            self.assertEqual(core.sent,['open'])
            self.assertTrue(post['ansi_diagnostics']['reached_end'])
            self.assertEqual(post['full_content'],'alpha\nbeta\ngamma\ndelta\nepsilon')
            state=post['ansi_diagnostics']['frame_completion']['utf-8']
            self.assertFalse(state['in_progress'])
            if chunk==1:self.assertGreater(state['blocked_checks'],0)

    def test_unclosed_redraw_does_not_return_false_100_percent_success(self):
        core,_,run=self.capture(complete=False)
        with self.assertRaises(BoardNavigationError) as error:run()
        self.assertTrue(error.exception.capture_diagnostics['frame_completion']['utf-8']['in_progress'])
        self.assertFalse(error.exception.capture_diagnostics['reached_end'])
        self.assertEqual(core.sent,['open'])

    def test_gate_preserves_target_options_and_allows_list_after_completion(self):
        frame=ArticleFrame();frame.feed(BEGIN)
        old=connect_core.TargetUnit('list sentinel',break_detect=True,max_match=1)
        t=ArticleTargetUnit(old,ready=frame.ready)
        self.assertFalse(t.is_match('list sentinel','>'))
        self.assertEqual(t._current_match,0)
        frame.feed(END);self.assertTrue(t.is_match('list sentinel','>'))
        self.assertTrue(t.is_break());self.assertFalse(t.is_match('list sentinel','>'))
