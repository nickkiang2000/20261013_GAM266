import json
import tempfile
import unittest
from pathlib import Path
from contextlib import closing
from html.parser import HTMLParser
from types import SimpleNamespace
from unittest.mock import Mock, patch
from board_session import BoardSession, ArticleStalled
import app
import archive
import board_metadata
from scroll_capture import ScrollCapture, edge_extension
from ansi_capture import CapturedLine
from tests.helpers import line as row


class EdgeTests(unittest.TestCase):
    def setup_capture(self, tail=False):
        c=ScrollCapture();values=[row('row '+str(i)) for i in range(1,24)]
        values[10]=row('dot ' if tail else '.')
        c.rows=[(str(r),r.color_runs) for r in values];c.previous=c.rows[:];c.last_range=(1,23);c.revision=3
        return c,values
    def next_frame(self,first,tail=False):
        values=[row('row '+str(i)) for i in range(first,first+23)]
        values[11-first]=row('dot' if tail else '         .')
        return values
    def test_two_distinct_redraws_confirm_indentation_without_losing_intervening_rows(self):
        c,_=self.setup_capture();frame=self.next_frame(2)
        c.observe(frame,2,24,False)
        self.assertEqual(c.waiting,1);self.assertEqual(c.rows[10][0],'.')
        c.observe(self.next_frame(3),3,25,False)
        self.assertEqual(c.waiting,0);self.assertEqual(c.last_range,(3,25))
        self.assertEqual(c.rows[10][0],'         .');self.assertEqual(len(c.rows),25)
        self.assertEqual(c.rows[-2][0],'row 24');self.assertEqual(c.rows[-1][0],'row 25')
        self.assertEqual(c.first_failure['accepted'][10][0],'.')
        self.assertIn(11,c.edge_repaired_rows)
    def test_repeated_same_redraw_is_not_independent_evidence(self):
        c,_=self.setup_capture();frame=self.next_frame(2)
        for _ in range(3):c.observe(frame,2,24,False)
        self.assertEqual(c.rows[10][0],'.');self.assertEqual(c.revision,3)
    def test_top_redraw_preserves_previously_captured_row_and_uses_other_anchors(self):
        c,values=self.setup_capture();values[1]=row('.')
        c.rows=[(str(r),r.color_runs) for r in values];c.previous=c.rows[:]
        frame=[row('row '+str(i)) for i in range(2,25)]
        frame[0]=row('         .');frame[9]=row('.')
        c.observe(frame,2,24,False)
        self.assertEqual(c.waiting,0);self.assertEqual(c.rows[1][0],'.')
        self.assertIn(2,c.viewport_edge_reused_rows)
        self.assertEqual(c.rows[-1][0],'row 24')

    def test_trailing_plain_space_is_retained_instead_of_trimmed(self):
        c,_=self.setup_capture(tail=True)
        c.observe(self.next_frame(2,True),2,24,False);c.observe(self.next_frame(3,True),3,25,False)
        self.assertEqual(c.waiting,0);self.assertEqual(c.rows[10][0],'dot ')
    def test_background_or_changed_glyph_or_internal_spacing_is_not_repaired(self):
        a=('text ',(('text ',('b1',)),));b=('text',(('text',('b1',)),))
        self.assertIsNone(edge_extension(a,b))
        self.assertIsNone(edge_extension(('a  b',()),('a b',())))
        self.assertIsNone(edge_extension(('a',()),('  b',())))
        self.assertIsNone(edge_extension(('x',(('x',('f1',)),)),('  x',(('  x',('f2',)),))))
