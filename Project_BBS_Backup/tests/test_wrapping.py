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


class WrappingTests(unittest.TestCase):
    def test_late_wrap_is_joined_after_long_numbered_prefix_without_inserting_blank_lines(self):
        n=NumberedArticle(allow_wrapping=True,short_wrap_retry=True)
        ordinary=[CapturedLine('row '+str(i),()) for i in range(2044)]
        prefix='x'*78
        marker=CapturedLine(prefix+'\\',((prefix,('f1',)),('\\',('f7','hl'))))
        tail=CapturedLine('tail',(('tail',('f1',)),))
        rows=ordinary+[marker,tail,CapturedLine('after A',()),CapturedLine('after B',())]
        for start in range(len(rows)-22):
            current=rows[start:start+23]
            # The two physical rows become one numbered source row.
            first=start+1-(start>2044)
            last=start+23-(start+23>2045)
            at_end=start+23==len(rows)
            n.observe(current,f'瀏覽 第 1/2 頁 ({100 if at_end else 40}%) 第 {first}~{last} 行',at_end=at_end,styled=current)
        self.assertIsNotNone(n.assemble())
        self.assertEqual(n.assemble().split('\n'),list(ordinary)+[prefix+'tail','after A','after B'])
        self.assertEqual(n.scrolling.wrapped_lines,[2044])
        self.assertEqual(n.colors[2045],((prefix,('f1',)),('tail',('f1',))))
