import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from html.parser import HTMLParser
from PyPtt import command
import app, archive
from ansi_capture import CapturedLine, NumberedArticle
from board_session import BoardSession, END_KEY
from scroll_capture import ScrollCapture
from tests.helpers import styled


class CaptureIntegrationTests(unittest.TestCase):
    def capture(self, *, redraw=False, anomalous=False):
        from ansi_capture import ColorScreen, read_colored_post
        core=SimpleNamespace(config=SimpleNamespace(screen_height=24),current_encoding='utf-8',
                             _stream_parsers={},_decode_screen=Mock(),last_timeout_was_silent=False)
        queue=[];position=0;keys=[];count=28 if anomalous else 24
        def stream(encoding,wire):
            parser=ColorScreen(24);lines=parser.replay(wire,encoding)
            core._stream_parsers[encoding]=parser
            queue[:]=['\n'.join(lines)]
        core._stream_screen=stream;core.get_screen_queue=lambda:queue
        def transport(key,targets,*args,**kwargs):
            nonlocal position
            keys.append(key)
            if key==command.enter*2:position=0
            elif key==command.down:position=min(count-23,position+1)
            elif key==command.up:position=max(0,position-1)
            elif key==END_KEY:position=count-23
            lines=['row '+str(i) for i in range(position+1,position+24)]
            if redraw and key!=command.refresh:lines[0]='BAD partial redraw'
            percent=83 if anomalous else (100 if position==count-23 else 30)
            footer=f'瀏覽 第 1/1 頁 ({percent}%) 目前顯示: 第 {position+1}~{position+23} 行 (h)說明'
            wire=('\x1b[2J\x1b[H'+'\r\n'.join(lines+[footer])).encode('utf-8')
            core._stream_screen('utf-8',wire)
            return 0 if percent==100 else 1
        core.send=transport
        class Session(BoardSession):
            def get_post(self,board,*,aid,get_numbering,fallback_attempts):
                self.refresh_each_line=redraw
                body=self._read_numbered_pass(get_numbering)
                return {'aid':aid,'full_content':body,'pass_format_check':True}
        session=Session(SimpleNamespace(connect_core=core,cursor='>'))
        session.view='article'
        with tempfile.TemporaryDirectory() as tmp,patch('local_state.LOG_DIRECTORY',Path(tmp)):
            post=read_colored_post(session,'SampleBoard','Sample01')
        return post,keys

    def test_full_redraw_capture_ignores_partial_down_frames(self):
        post,keys=self.capture(redraw=True)
        self.assertEqual(post['full_content'],'\n'.join('row '+str(i) for i in range(1,25)))
        self.assertNotIn('BAD',post['full_content'])
        self.assertEqual(post['ansi_coverage']['matched'],24)
        self.assertEqual(keys,[command.enter*2,command.refresh,command.down,command.refresh])

    def test_83_percent_round_trip_captures_full_body_without_backwards_seam(self):
        post,keys=self.capture(anomalous=True)
        self.assertEqual(post['full_content'],'\n'.join('row '+str(i) for i in range(1,29)))
        self.assertEqual(post['ansi_coverage']['matched'],28)
        self.assertEqual(keys[-3:],[END_KEY,command.up,END_KEY])
        self.assertEqual(post['ansi_diagnostics']['numbering']['end_evidence'],'colored_end_up_end_round_trip')
