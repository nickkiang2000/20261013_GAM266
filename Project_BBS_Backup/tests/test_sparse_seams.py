import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
import app
import board_metadata
import issue_records
from board_session import BoardSession, BoardNavigationError
from PyPtt import command
from scroll_capture import ScrollCapture, painted_key
from ansi_capture import CapturedLine, NumberedArticle
from manual_archive import prepare_ansi_article, store_ansi_article


class SparseSeamTests(unittest.TestCase):
    def wrapped_capture(self):
        c=ScrollCapture();prefix='x'*78
        wrap=(prefix+'\\',((prefix,()),('\\',('f7','hl'))))
        c.previous=[wrap,('tail',())]+[('',())]*12+[('one anchor',())]+[('',())]*8
        c.rows=c.previous[:];c.last_range=(42,63);c.revision=7;c.offsets.extend([0,0])
        return c
    def test_complete_wrap_can_leave_sparse_view_with_different_source_advances(self):
        c=self.wrapped_capture();current=c.previous[2:]+[('',())]*2
        self.assertEqual(c.source_advance_seam(current,43,65),[(21,0)])
        self.assertEqual(c.range_reconciliations[-1]['method'],'complete_wrap_crossing')
    def test_sparse_wrap_crossing_cannot_guess_numbering_colors_or_incomplete_wrap(self):
        for defect in ('extent','history','glyph','paint','halfwrap','blank'):
            c=self.wrapped_capture();current=c.previous[2:]+[('',())]*2
            if defect=='extent':last=66
            else:last=65
            if defect=='history':c.offsets.clear()
            if defect=='glyph':current[12]=('changed',())
            if defect=='paint':current[12]=('one anchor',(('one anchor',('b1',)),))
            if defect=='halfwrap':current=c.previous[1:]+[('',())]
            if defect=='blank':c.previous[14]=('',());current=c.previous[2:]+[('',())]*2
            with self.subTest(defect=defect):self.assertEqual(c.source_advance_seam(current,43,last),[])
    def capture(self):
        c=ScrollCapture();c.previous=[('',())]*6+[('only anchor',())]+[('',())]*16
        c.rows=c.previous[:];c.last_range=(5,27);c.revision=3
        return c
    def test_sparse_overlap_requires_established_history_and_equal_source_advance(self):
        c=self.capture();current=c.previous[6:]+[('new '+str(i),()) for i in range(6)]
        self.assertEqual(c.source_advance_seam(current,11,33),[(17,0)])
        c.revision=2;self.assertEqual(c.source_advance_seam(current,11,33),[])
        c.revision=3;self.assertEqual(c.source_advance_seam(current,11,34),[])
        self.assertEqual(c.source_advance_seam(current,4,26),[])
    def test_unchanged_full_screen_never_proves_advance(self):
        c=self.capture();self.assertEqual(c.source_advance_seam(c.previous,6,28),[])
    def test_source_advance_does_not_ignore_any_visible_content_or_background(self):
        c=self.capture();current=c.previous[6:]+[('new '+str(i),()) for i in range(6)]
        current[3]=(' ',((' ',('b1',)),))
        self.assertEqual(c.source_advance_seam(current,11,33),[])
    def test_only_foreground_on_plain_spaces_is_visually_equivalent(self):
        a=('  text',(('  ',('f1','hl')),('text',('f2',))))
        b=('  text',(('  ',()),('text',('f2',))))
        self.assertEqual(painted_key(a),painted_key(b))
        self.assertNotEqual(painted_key(('  text',(('  ',('b1',)),('text',('f2',))))),painted_key(b))
        self.assertNotEqual(painted_key(a),painted_key(('  text',(('  ',()),('text',('f3',))))))
    def test_numbered_color_conflict_on_visible_glyph_stays_unresolved(self):
        n=NumberedArticle()
        def observe(style):
            row=CapturedLine(' x',((' ',style),('x',('f2',))))
            n.observe([row],'瀏覽 第 1~1 行',at_end=True,styled=[row])
        observe(('f1',));observe(('f3','hl'))
        self.assertEqual(n.color_conflicts,0);self.assertEqual(n.space_color_equivalent_rows,{1})
        row=CapturedLine(' x',((' ',()),('x',('f3',))))
        n.observe([row],'瀏覽 第 1~1 行',at_end=True,styled=[row])
        self.assertGreater(n.color_conflicts,0)
