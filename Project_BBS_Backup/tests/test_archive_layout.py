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
from PyPtt import command
import app, archive
from ansi_capture import CapturedLine, NumberedArticle
from board_session import BoardSession, END_KEY
from scroll_capture import ScrollCapture
from tests.helpers import styled


class BoardLayoutTests(unittest.TestCase):
    def test_zero_explains_latest_and_parser_still_rejects_zero_in_a_list(self):
        self.assertEqual(app.parse_start_input('0'),0)
        self.assertIn('從最新文章開始',app.START_INPUT_ERROR)
        with self.assertRaises(ValueError):app.parse_start_input('0,10')
        html=Path('web.html').read_text(encoding='utf-8')
        self.assertIn(app.START_INPUT_ERROR,html)
        start=html.index('<div class="form-row backup-fields">');end=html.index('<div class="download-actions',start)
        section=html[start:end]
        self.assertLess(section.index('name="backup_mode"'),section.index('name="sync_board_info"'))
        self.assertLess(section.index('name="folder"'),section.index('name="backup_mode"'))
    def test_pins_are_inside_only_latest_page_after_numbered_articles(self):
        class Pages(HTMLParser):
            def __init__(self):super().__init__();self.pages=[];self.active=None
            def handle_starttag(self,tag,attrs):
                a=dict(attrs)
                if tag=='ul' and a.get('class')=='entries':self.active=[];self.pages.append(self.active)
                if tag=='a' and self.active is not None:self.active.append(a)
            def handle_endtag(self,tag):
                if tag=='ul':self.active=None
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
            for i in range(1,43):app.save_article(db,'SampleBoard',{'aid':f'Sample{i:02}','title':str(i),'full_content':'body','pass_format_check':True},site='PTT2',source_index=i)
            board_metadata.save(db,'PTT2','SampleBoard',{'board':'SampleBoard','title':'Bright centered title','complete':True,'pins':[{'aid':'Sample05','title':'first pin'},{'aid':'Sample15','title':'second pin'}]})
            archive.export_html(db,Path(tmp));page=(Path(tmp)/'index.html').read_text(encoding='utf-8')
            p=Pages();p.feed(page);self.assertEqual(len(p.pages),3)
            self.assertFalse(any(a.get('id','').startswith('pin-') for a in p.pages[0]+p.pages[1]))
            self.assertEqual([a.get('data-source-index') for a in p.pages[-1][:2]],['41','42'])
            self.assertTrue(all(a['id'].startswith('pin-') for a in p.pages[-1][2:]))
            self.assertIn('id="board-title"',page);self.assertIn('data-title="Bright centered title"',page)
            self.assertIn('position: sticky',page);self.assertIn('#ffff00',page)
            self.assertIn('board.title',archive.INDEX_KEYS)
            for a in p.pages[-1][2:]:
                self.assertTrue((Path(tmp)/a['href'].split('#')[0]).is_file())
                article=(Path(tmp)/a['href'].split('#')[0]).read_text(encoding='utf-8')
                self.assertIn("location.hash === '#sticky'",article)


class ArchiveLayoutTests(unittest.TestCase):
    def test_two_fixed_rows_put_search_before_oldest_and_show_id_only(self):
        class Parser(HTMLParser):
            def __init__(self):super().__init__();self.header=0;self.tools=0;self.in_header=False;self.in_tools=False;self.search_in_header=False;self.order=[]
            def handle_starttag(self,tag,attrs):
                a=dict(attrs)
                if tag=='header' and a.get('class')=='index-top':self.header+=1;self.in_header=True
                if tag=='div' and a.get('class')=='board-tools':self.tools+=1
                if tag=='button' and a.get('class') in ('open-search','oldest','older','newer','latest'):self.order.append(a['class']);self.search_in_header |= self.in_header
            def handle_endtag(self,tag):
                if tag=='header':self.in_header=False
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
            app.save_article(db,'SampleBoard',{'aid':'Sample01','author':'SampleUser (Nickname)','title':'title','full_content':'text','pass_format_check':True},site='PTT2',source_index=1)
            archive.export_html(db,Path(tmp));html=(Path(tmp)/'index.html').read_text(encoding='utf-8');p=Parser();p.feed(html)
            self.assertEqual((p.header,p.tools),(1,1));self.assertFalse(p.search_in_header)
            self.assertEqual(p.order,['open-search','oldest','older','newer','latest'])
            self.assertNotIn('SampleUser (Nickname)',html);self.assertNotIn('日期（年／月／日）',html)
            self.assertIn('height: 30px',html);self.assertIn('flex-wrap: nowrap',html)


class CompactListTests(unittest.TestCase):
    def test_index_only_export_updates_list_without_rendering_or_changing_articles(self):
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
            folder=Path(tmp)
            for index in range(1,4):
                app.save_article(db,'SampleBoard',dict(aid=f'Sample{index:02}',author='SampleUser (KeepNickname)',title='sample',full_content='original body',pass_format_check=True),site='CCNS',source_index=index)
            archive.export_html(db,folder)
            before_rows=db.execute('SELECT aid,title,body,data FROM articles ORDER BY aid').fetchall()
            before_pages={p.name:p.read_bytes() for p in (folder/'articles').glob('*.html')}
            (folder/'index.html').write_text('old list',encoding='utf-8')
            with patch.object(archive,'article_body',side_effect=AssertionError('no article rendering')),patch.object(archive,'color_article',side_effect=AssertionError('no article rendering')):
                stats={};archive.export_html(db,folder,index_only=True,stats=stats)
            self.assertEqual(stats['rendered'],0);self.assertEqual(stats['written'],0)
            self.assertEqual(db.execute('SELECT aid,title,body,data FROM articles ORDER BY aid').fetchall(),before_rows)
            self.assertEqual({p.name:p.read_bytes() for p in (folder/'articles').glob('*.html')},before_pages)
            self.assertNotIn('KeepNickname',(folder/'index.html').read_text(encoding='utf-8'))
            self.assertIn('KeepNickname',(folder/'search-data.js').read_text(encoding='utf-8'))
    def test_index_only_missing_article_is_rejected_without_recreating_it(self):
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
            folder=Path(tmp);app.save_article(db,'SampleBoard',dict(aid='Sample01',title='sample',full_content='original',pass_format_check=True),site='CCNS',source_index=1)
            archive.export_html(db,folder);missing=next((folder/'articles').glob('*.html'));missing.unlink()
            with self.assertRaises(ValueError):archive.export_html(db,folder,index_only=True)
            self.assertFalse(missing.exists())
    def test_author_display_supports_both_parenthesis_formats(self):
        from article_metadata import list_cells
        for author in ('SampleUser (Nickname)','SampleUser（Nickname）'):
            with self.subTest(author=author):
                post=dict(author=author);html=list_cells(1,post,'sample')
                self.assertIn('title="SampleUser">SampleUser</span>',html)
                self.assertNotIn('Nickname',html);self.assertEqual(post['author'],author)
