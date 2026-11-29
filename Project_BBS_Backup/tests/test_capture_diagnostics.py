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


class ConflictCaptureTests(unittest.TestCase):
    def test_first_conflicting_color_pair_is_saved_even_when_body_assembles(self):
        import local_state
        from board_session import BoardSession
        wires=[b'\x1b[H\x1b[2Jalpha\n\x1b[31mbeta\x1b[m\ngamma\ndelta\n'+
               '瀏覽 第 1/2 頁 (50%) 目前顯示: 第 1~4 行'.encode(),
               b'\x1b[H\x1b[2J\x1b[32mbeta\x1b[m\ngamma\ndelta\nepsilon\n'+
               '瀏覽 第 2/2 頁 (100%) 目前顯示: 第 2~5 行'.encode()]
        class Core:
            current_encoding='utf-8'
            config=SimpleNamespace(screen_height=5)
            def __init__(self):self.wires=iter(wires)
            def _decode_screen(self,*args):return args[0]
            def _stream_screen(self,encoding,data):
                p=self._stream_parsers.setdefault(encoding,screens.IncrementalScreen(encoding,5))
                p.feed(data);return p.screen
            def send(self,key,targets):
                self._stream_parsers={};self.screen=self._stream_screen('utf-8',next(self.wires))
                return next(i for i,t in enumerate(targets) if t.is_match(self.screen,'>'))
            def get_screen_queue(self):return [self.screen] if hasattr(self,'screen') else []
        core=Core();session=BoardSession(SimpleNamespace(connect_core=core,cursor='>'))
        session.capture_mode='page'
        def get_post(*args,**kwargs):
            core.send('open',session._article_targets());core.send('page',session._article_targets())
            return {'aid':'Sample01','full_content':'alpha\nbeta\ngamma\ndelta\nepsilon'}
        with tempfile.TemporaryDirectory() as tmp,patch.object(session,'get_post',side_effect=get_post),patch.object(local_state,'LOG_DIRECTORY',Path(tmp)):
            post=read_colored_post(session,'SampleBoard','Sample01')
            self.assertTrue(post['ansi_diagnostics']['first_alignment_failure_saved'])
            self.assertEqual(post['ansi_coverage']['matched'],4)
            saved=json.loads(Path(post['ansi_diagnostics']['reading_capture']).with_suffix('.json').read_text(encoding='utf-8'))
            self.assertEqual(len(saved['frames']),2)
            colors=[f['colors'] for f in saved['frames']]
            self.assertNotEqual(colors[0][1],colors[1][0])
