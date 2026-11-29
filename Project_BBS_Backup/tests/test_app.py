import tempfile
import unittest
import sqlite3
import re
import json
from unittest.mock import patch
from pathlib import Path
from contextlib import closing
import app


class StorageTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch('local_state.LOG_DIRECTORY', Path(temporary) / 'log'))
        self.enterContext(patch.object(app, 'BoardSession', side_effect=lambda api: api))

    def test_test_download_endpoint_uses_fresh_folder_and_leaves_main_archive_unchanged(self):
        import io
        from types import SimpleNamespace
        import PyPtt

        with tempfile.TemporaryDirectory() as d, patch.object(app, 'ROOT', Path(d)), \
                patch.object(app, 'STATE', {'running': False}), patch.object(app, 'active_rate_limits', return_value={}), \
                patch.object(PyPtt, 'API') as factory, \
                patch.object(app.threading, 'Thread', side_effect=lambda target, args, **kw:
                             SimpleNamespace(start=lambda: target(*args))), \
                patch('ansi_capture.read_colored_post', return_value={
                    'aid': 'fixture1', 'full_content': '測試正文', 'pass_format_check': True,
                }):
            main = Path(d) / 'PTT_Test'
            with closing(app.database(main)) as db, db:
                db.execute("""INSERT INTO batch_ranges (site,board,first_index,last_index)
                              VALUES ('PTT','Test',1,10)""")
            database_file = main / 'articles.sqlite3'
            before = database_file.read_bytes()
            body = json.dumps(dict(mode='test', site='PTT', board='Test', aid='fixture1',
                                   user='test', password='dummy', short_terminal='on',
                                   capture_mode='page', folder=str(main))).encode()
            request = object.__new__(app.Handler)
            request.path = '/start'
            request.server = SimpleNamespace(server_port=18761)
            request.headers = {'Origin': 'http://127.0.0.1:18761', 'X-Token': app.TOKEN,
                               'Content-Length': str(len(body))}
            request.rfile = io.BytesIO(body)
            replies = []
            request.reply = lambda status, content: replies.append((status, json.loads(content)))
            request.do_POST()
            self.assertEqual(replies[0][0], 200)
            folder = Path(replies[0][1]['folder'])
            self.assertEqual(folder.parent, Path(d) / 'private/test-downloads/PTT_Test/fixture1/page-24')
            self.assertEqual(len(list((folder / 'articles').glob('*.html'))), 1)
            self.assertEqual(factory.call_args.kwargs['screen_height'], 24)
            self.assertEqual(database_file.read_bytes(), before)
            self.assertFalse((main / 'index.html').exists())

    def test_empty_notice_records_status_and_leaves_session_at_verified_list(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from PyPtt import command
        from board_session import BoardSession

        listing = '【板主:tester】 看板《Test》 [i]看板設定\n> 462 test\n文章列表 (b)進板'
        for mode in ('line', 'page'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as d, \
                    closing(app.database(Path(d))) as db, patch.object(app, 'STATE', {}):
                screen = ''
                keys = []

                def send(message, targets):
                    nonlocal screen
                    keys.append(message)
                    screen = ('\n\n ◆ 此文章無內容            [按任意鍵繼續]'
                              if message == command.enter * 2 else listing)
                    return next(i for i, target in enumerate(targets) if target.is_match(screen, '>'))

                config = SimpleNamespace(screen_height=100)
                core = SimpleNamespace(config=config, send=send, _decode_screen=Mock(),
                                       _stream_screen=Mock(), get_screen_queue=lambda: [screen])
                session = BoardSession(SimpleNamespace(connect_core=core, config=config, cursor='>'))
                session.capture_mode = mode
                session.board = 'Test'
                session.view = 'query'
                session.selected = SimpleNamespace(aid='0-x7W9kB', index=462, author='', title='文章',
                                                   url='', money=0, list_date='', push_number=0, lock_post=False)
                app.save_article(db, 'Test', {'aid': '0-x7W9kB', 'full_content': '舊備份',
                                             'pass_format_check': True}, site='PTT', source_index=462)
                outcome, _ = app.download_article(session, db, 'PTT', 'Test', '0-x7W9kB',
                                                  source_index=462, checkpoint=True)
                self.assertEqual(outcome, 'empty')
                self.assertEqual(session.view, 'list')
                self.assertEqual(keys, [command.enter * 2, command.space])
                self.assertEqual(app.resume_checkpoints(db, 'PTT', 'Test')[462], ('0-x7W9kB', 'empty'))
                self.assertEqual(db.execute('SELECT body FROM articles').fetchone(), ('舊備份',))
                app.export_html(db, Path(d))
                self.assertIn('站上無正文', (Path(d) / 'index.html').read_text(encoding='utf-8'))
                screen = '正文提到這句話\n◆ 此文章無內容 [按任意鍵繼續]'
                self.assertFalse(session._is_empty_article_notice())

    def test_page_first_reopens_same_article_once_after_safe_return(self):
        from unittest.mock import Mock
        from board_session import ArticleStalled

        for checkpoint, view, query_aid, succeeds in (
            (True, 'list', 'fixture1', True),
            (True, 'list', 'wrongaid', False),
            (True, 'article', 'fixture1', False),
            (False, 'list', 'fixture1', False),
        ):
            with self.subTest(checkpoint=checkpoint, view=view, query_aid=query_aid):
                with tempfile.TemporaryDirectory() as d, closing(app.database(Path(d))) as db, \
                        patch.object(app, 'STATE', dict(saved=0, skipped=0)), \
                        patch.object(app.STOP, 'is_set', return_value=False):
                    api = Mock(capture_mode='page', view=view)
                    api.get_post.return_value = {'index': 3, 'aid': query_aid}
                    modes = []

                    def read(api, board, aid):
                        modes.append(api.capture_mode)
                        if api.capture_mode == 'page':
                            exc = ArticleStalled(99)
                            exc.capture_diagnostics = {'mode': 'page', 'page_turns': 1}
                            raise exc
                        return {'aid': aid, 'full_content': '逐行正文', 'pass_format_check': True,
                                'ansi_diagnostics': {'mode': 'line'}}

                    args = (api, db, 'PTT', 'Test', 'fixture1')
                    kwargs = dict(source_index=3, checkpoint=checkpoint)
                    with patch('ansi_capture.read_colored_post', side_effect=read):
                        if succeeds:
                            self.assertEqual(app.download_article(*args, **kwargs)[0], 'saved')
                            self.assertEqual(modes, ['page', 'line'])
                            info = app.STATE['ansi_diagnostics']['page_fallback']
                            self.assertEqual(info['capture']['page_turns'], 1)
                            self.assertEqual(info['line_result'], 'read')
                        else:
                            with self.assertRaises((ArticleStalled, app.ArticleReadError)):
                                app.download_article(*args, **kwargs)
                            self.assertEqual(modes, ['page'])
                            self.assertEqual(db.execute('SELECT count(*) FROM articles').fetchone()[0], 0)
                    self.assertEqual(api.capture_mode, 'page')
                    if checkpoint and view == 'list':
                        api.get_post.assert_called_once_with('Test', index=3, query=True)
                    else:
                        api.get_post.assert_not_called()

    def test_unrecognized_bridge_persists_line_retry_until_article_is_saved(self):
        from unittest.mock import Mock
        from board_session import BridgeNavigationError

        with tempfile.TemporaryDirectory() as d, patch.object(app, 'STATE', dict(saved=0, skipped=0)):
            folder = Path(d)
            api = Mock(capture_mode='page', view='query')
            retry = dict(source_index=49, checkpoint=True)
            with closing(app.database(folder)) as db, \
                    patch('ansi_capture.read_colored_post', side_effect=BridgeNavigationError()):
                with self.assertRaises(BridgeNavigationError) as error:
                    app.download_article(api, db, 'PTT2', 'Test', 'fixture1', **retry)
                self.assertTrue(error.exception.capture_diagnostics['line_retry_on_resume'])

            def read(session, board, aid):
                self.assertEqual(session.capture_mode, 'line')
                return {'aid': aid, 'full_content': '正文', 'pass_format_check': True}

            with closing(app.database(folder)) as db, patch('ansi_capture.read_colored_post', side_effect=read):
                self.assertEqual(app.download_article(api, db, 'PTT2', 'Test', 'fixture1', **retry)[0], 'saved')
                self.assertEqual(db.execute('SELECT count(*) FROM batch_line_retries').fetchone()[0], 0)
            self.assertEqual(api.capture_mode, 'page')
            api.get_post.assert_not_called()

    def test_manual_repair_preview_is_bound_to_selected_board_and_file(self):
        import base64
        import issue_records

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for site, board in (('PTT', 'Test'), ('PTT2', 'Test'), ('PTT2', 'Other')):
                with closing(app.database(root / f'{site}_{board}')) as db, db:
                    issue_records.record(db, site, board, 7, 'article1', '待查')
            matches = app.repair_targets(root, 'article1')
            self.assertEqual(len(matches), 3)
            first = next(item for item in matches if item['site'] == 'PTT')
            other_site = next(item for item in matches if item['site'] == 'PTT2' and item['board'] == 'Test')
            other_board = next(item for item in matches if item['board'] == 'Other')
            data = base64.b64encode('作者  Tester  看板 Test\n標題  測試\n\x1b[32m正文\x1b[m'.encode()).decode()
            payload = {**first, 'root': str(root), 'file': data}
            preview = app.repair_article(payload, commit=False)
            self.assertEqual(preview['title'], '測試')
            self.assertFalse((Path(first['folder']) / 'index.html').exists())
            with self.assertRaisesRegex(ValueError, '看板'):
                app.repair_article({**payload, **other_board}, commit=False)
            with self.assertRaisesRegex(ValueError, '目的地已變更'):
                app.repair_article({**payload, **other_site, 'ticket': preview['ticket']}, commit=True)
            changed = base64.b64encode(base64.b64decode(data) + b'changed').decode()
            with self.assertRaisesRegex(ValueError, '檔案或目的地已變更'):
                app.repair_article({**payload, 'file': changed, 'ticket': preview['ticket']}, commit=True)
            with patch.object(app, 'STATE', {'running': False}), patch.object(app, 'READERS', {}):
                result = app.repair_article({**payload, 'ticket': preview['ticket']}, commit=True)
            self.assertTrue(result['index_url'].endswith('/index.html'))
            folder = Path(first['folder'])
            self.assertIn('人工備份', (folder / 'index.html').read_text(encoding='utf-8'))
            self.assertEqual((folder / preview['original']).read_bytes(), base64.b64decode(data))
            self.assertFalse((Path(other_site['folder']) / 'index.html').exists())
            self.assertIn('人工正文可讀；自動讀取歷史待查', (folder / 'ReadMe.html').read_text(encoding='utf-8'))
            self.assertEqual(app.repair_targets(root, 'article1'), [other_board, other_site])

    def test_fill_reuses_exact_aid_and_fetches_missing_article(self):
        import PyPtt
        with tempfile.TemporaryDirectory() as d, patch.object(PyPtt, 'API') as factory, \
                patch.object(app, 'STATE', dict(saved=0, skipped=0, unresolved=0, timed_samples=0)), \
                patch.object(app.STOP, 'wait', return_value=False), \
                patch('ansi_capture.read_colored_post', return_value={
                    'aid': 'fixture2', 'full_content': '新文章', 'pass_format_check': True,
                }) as read:
            folder = Path(d)
            with closing(app.database(folder)) as db:
                app.save_article(db, 'Test', {'aid': 'fixture1', 'full_content': '既有文章',
                                             'pass_format_check': True}, site='PTT', source_index=99)
            api = factory.return_value
            api.get_newest_index.return_value = 2
            api.get_post.side_effect = lambda board, index, query: {'index': index, 'aid': f'fixture{index}'}
            app.work(dict(site='PTT', board='Test', start=1, count=2, direction='oldest',
                          backup_mode='fill', folder=d, user='test', password='dummy'))
            read.assert_called_once_with(api, 'Test', 'fixture2')
            self.assertEqual((app.STATE['reused_local'], app.STATE['saved'], app.STATE.get('skipped', 0)), (1, 1, 0))
            with closing(app.database(folder)) as db:
                self.assertEqual(db.execute('SELECT source_index,body FROM articles ORDER BY source_index').fetchall(),
                                 [(1, '既有文章'), (2, '新文章')])

    def test_offline_search_contains_body_and_structured_comments(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            with closing(app.database(folder)) as db:
                url = 'https://example.com/?a=1&b=2'
                app.save_article(db, 'Example', {
                    'aid': '12345678', 'title': 'Re: 測試主題', 'author': 'Writer (作者)',
                    'full_content': url + '。\n正文測試', 'pass_format_check': True,
                    'ansi_lines': {'0': [[url[:10], ['f2']], [url[10:] + '。', ['f3']]]},
                    'comments': [{'content': '推文測試'}],
                }, site='PTT', source_index=1)
                app.export_html(db, folder)
            data = (folder / 'search-data.js').read_text(encoding='utf-8')
            rows = json.loads(data.removeprefix('window.bbsSearchData = ').removesuffix(';\n'))
            row, = rows['PTT / Example']
            self.assertEqual(row['subject'], '測試主題')
            self.assertIn('正文測試\n推文測試', row['body'])
            article = (folder / 'articles' / (row['key'] + '.html')).read_text(encoding='utf-8')
            self.assertIn('href="https://example.com/?a=1&amp;b=2"', article)
            self.assertIn('class="ansi-run f2"', article)
            self.assertIn('class="ansi-run f3"', article)

    def test_incremental_html_rewrites_neighbors_and_repairs_missing_page(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            stats = {}
            with closing(app.database(folder)) as db:
                def save(index):
                    app.save_article(db, 'Test', {'aid': f'fixture{index}', 'title': f'第 {index} 篇',
                                                 'full_content': '正文', 'pass_format_check': True},
                                     source_index=index)

                for index in (1, 3, 4):
                    save(index)
                app.export_html(db, folder, stats=stats)
                mtimes = {p: p.stat().st_mtime_ns for p in folder.rglob('*.html')}
                app.export_html(db, folder, stats=stats)
                self.assertEqual(stats['written'], 0)
                self.assertEqual(stats['rendered'], 0)
                self.assertEqual({p: p.stat().st_mtime_ns for p in mtimes}, mtimes)
                save(2)
                self.assertEqual(app.export_html(db, folder, stats=stats), 4)
                self.assertEqual(stats['written'], 3)
                self.assertEqual(stats['rendered'], 3)
                missing = next((folder / 'articles').glob('*.html'))
                missing.unlink()
                app.export_html(db, folder, stats=stats)
                self.assertEqual(stats['written'], 1)
                self.assertTrue(missing.is_file())
                app.export_html(db, folder, force=True, stats=stats)
                self.assertEqual(stats['written'], 4)

    def test_issue_history_migrates_only_missing_articles_and_resolves_after_retry(self):
        import issue_records

        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            db = app.database(folder)
            app.save_article(db, 'Test', {'aid': 'restored', 'full_content': '正文',
                                          'pass_format_check': True}, site='PTT', source_index=1)
            app.record_failure(db, 'PTT', 'Test', 1, 'restored 舊失敗')
            app.record_failure(db, 'PTT', 'Test', 1825, '12hJORGg 無法確認文末')
            app.record_failure(db, 'PTT', 'Test', None, '12hJORGg 再次無法確認')
            app.record_failure(db, 'PTT', 'Test', None, 'ConnectionClosed')
            db.execute('DELETE FROM archive_migrations')
            db.commit()
            db.close()
            db = app.database(folder)
            self.addCleanup(db.close)
            self.assertEqual(db.execute('SELECT idx,aid,attempts FROM article_issues').fetchall(),
                             [(1825, '12hJORGg', 2)])
            app.publish_archive(db, folder)
            help_page = (folder / 'ReadMe.html').read_text(encoding='utf-8')
            self.assertIn('1825', help_page)
            self.assertIn('12hJORGg', help_page)
            self.assertNotIn('舊失敗', help_page)
            issue_records.resolve(db, 'PTT', 'Test', 1825, '12hJORGg')
            db.commit()
            # Reopening must not resurrect the old failure after a successful retry.
            issue_records.initialize(db)
            self.assertEqual(db.execute('SELECT count(*) FROM article_issues').fetchone()[0], 0)
            db.close()

    def test_single_failure_still_publishes_report_without_claiming_an_article(self):
        import PyPtt

        with tempfile.TemporaryDirectory() as d, patch.object(PyPtt, 'API'), \
                patch.object(app, 'STATE', dict(saved=0, skipped=0, unresolved=0)), \
                patch('ansi_capture.read_colored_post', side_effect=app.ArticleReadError('未確認文末')):
            app.work(dict(site='PTT', board='Test', aid='12hJORGg',
                          folder=d, user='test', password='dummy'))
            self.assertEqual(app.STATE['result'], 'pending')
            self.assertEqual(app.STATE['exported'], 0)
            self.assertIn('12hJORGg', (Path(d) / 'ReadMe.html').read_text(encoding='utf-8'))
            self.assertEqual(list((Path(d) / 'articles').glob('*.html')), [])

    def test_html_render_failure_falls_back_and_clears_after_local_repair(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            db = app.database(folder)
            self.addCleanup(db.close)
            app.save_article(db, '<Test>', {'aid': 'fixture1', 'full_content': '<正文>',
                                          'pass_format_check': True}, site='PTT', source_index=2)
            db.execute("UPDATE articles SET data='invalid JSON'")
            db.commit()
            self.assertEqual(app.publish_archive(db, folder), 1)
            report = (folder / 'ReadMe.html').read_text(encoding='utf-8')
            self.assertIn('HTML 呈現失敗', report)
            self.assertIn('&lt;Test&gt;', report)
            link = re.search(r'href="(articles/[a-f0-9]+\.html)"', report)[1]
            article = (folder / link).read_text(encoding='utf-8')
            self.assertIn('&lt;正文&gt;', article)
            self.assertIn('改用純文字 HTML', report)
            db.execute("UPDATE articles SET data='{}'")
            db.commit()
            app.publish_archive(db, folder)
            self.assertEqual(db.execute('SELECT count(*) FROM article_issues').fetchone()[0], 0)
            db.close()

    def test_successful_download_clears_read_issue_but_keeps_color_review(self):
        import issue_records

        with tempfile.TemporaryDirectory() as d, \
                patch.object(app, 'STATE', dict(saved=0, skipped=0)), \
                patch('ansi_capture.read_colored_post', return_value={
                    'aid': 'fixture1', 'full_content': '正文\n第二行', 'pass_format_check': True,
                    'ansi_coverage': {'matched': 1, 'total': 2}}):
            db = app.database(Path(d))
            self.addCleanup(db.close)
            app.record_failure(db, 'PTT', 'Test', 3, '未取得 AID', article=True)
            app.record_failure(db, 'PTT', 'Test', 3, '未確認文末', article=True, aid='fixture1')
            self.assertEqual(db.execute('SELECT attempts FROM article_issues').fetchone()[0], 2)
            app.download_article(None, db, 'PTT', 'Test', 'fixture1', source_index=3)
            self.assertEqual(db.execute('SELECT count(*) FROM article_issues').fetchone()[0], 0)
            report = issue_records.report(db)
            self.assertIn('待核色', report)
            self.assertIn('1／2', report)
            self.assertNotIn('未能下載／確認全文', report)
            db.close()

    def test_batch_bounds_start_at_requested_article_in_either_direction(self):
        for newest, start, count, direction, expected in [
            (2218, 2179, 30, 'newest', (2150, 2179)),
            (2218, 2179, 30, 'oldest', (2179, 2208)),
            (2218, 2148, 100, 'newest', (2049, 2148)),
            (2218, 0, 30, 'newest', (2189, 2218)),
            (2218, 0, 30, 'oldest', (2218, 2218)),
            (2218, 12, 30, 'newest', (1, 12)),
            (2218, 2210, 30, 'oldest', (2210, 2218)),
            (2218, 2219, 30, 'newest', None),
            (0, 0, 30, 'newest', None),
        ]:
            with self.subTest(newest=newest, start=start, count=count, direction=direction):
                self.assertEqual(app.batch_bounds(newest, start, count, direction), expected)

    def test_start_input_accepts_single_index_or_comma_separated_indices(self):
        self.assertEqual(app.parse_start_input('０'), 0)
        self.assertEqual(app.parse_start_input(' 2509 '), 2509)
        self.assertEqual(app.parse_start_input('3603，2509, ３４５６,3603'), [3603, 2509, 3456])
        for value in ('', '2509 3456', '2509;3456', '2509,,3456', '2509,', '0,3456',
                      '1.5', '1e3', '-1', '2147483648', True, [2509, 3456]):
            with self.subTest(value=value), self.assertRaises(ValueError):
                app.parse_start_input(value)

    def test_selected_indices_resume_in_input_order_without_scanning_intervening_posts(self):
        import PyPtt

        with tempfile.TemporaryDirectory() as d, patch.object(PyPtt, 'API') as factory, \
                patch.object(app, 'STATE', dict(saved=0, skipped=0, unresolved=0, timed_samples=0)), \
                patch('ansi_capture.read_colored_post') as capture:
            folder = Path(d)
            api = factory.return_value
            api.get_newest_index.return_value = 4000
            api.get_post.side_effect = lambda _board, index, query: {'index': index, 'aid': f'aid{index:05}'}
            capture.side_effect = lambda _api, _board, aid: {
                'aid': aid, 'title': '備份', 'full_content': '正文', 'pass_format_check': True,
                'ansi_coverage': {'matched': 1, 'total': 1, 'colored': 0},
            }
            credentials = dict(site='PTT', board='Test', folder=d, user='test', password='dummy')
            with patch.object(app.STOP, 'wait', side_effect=[False, True]):
                app.work(dict(credentials, mode='new', selected_indices=[3603, 2509, 3456]))
            self.assertEqual(app.find_pending_range(folder, 'PTT', 'Test', with_progress=True)['selected_indices'],
                             [3603, 2509, 3456])
            self.assertEqual(app.STATE['batch_total'], 3)
            with patch.object(app.STOP, 'wait', return_value=False):
                app.work(dict(credentials, mode='resume'))
            self.assertEqual([call.kwargs['index'] for call in api.get_post.call_args_list],
                             [3603, 3603, 2509, 3456])
            self.assertEqual([call.args[2] for call in capture.call_args_list],
                             ['aid03603', 'aid02509', 'aid03456'])
            self.assertEqual(app.STATE['result'], 'done')
            self.assertIsNone(app.find_pending_range(folder, 'PTT', 'Test'))

    def test_all_articles_uses_live_board_end_above_manual_count_limit(self):
        import PyPtt

        with tempfile.TemporaryDirectory() as d, patch.object(PyPtt, 'API') as factory, \
                patch.object(app, 'STATE', dict(saved=0, skipped=0, unresolved=0, timed_samples=0)), \
                patch.object(app.STOP, 'wait', side_effect=[False, True]), \
                patch('ansi_capture.read_colored_post', return_value={
                    'aid': 'fixture1', 'full_content': '正文', 'pass_format_check': True,
                    'ansi_coverage': {'matched': 1, 'total': 1, 'colored': 0},
                }):
            api = factory.return_value
            api.get_newest_index.return_value = 15001
            api.get_post.return_value = {'aid': 'fixture1', 'index': 15001}
            app.work(dict(site='PTT', board='Test', all_articles=True, direction='newest',
                          folder=d, user='test', password='dummy'))
            self.assertEqual(app.find_pending_range(Path(d), 'PTT', 'Test'), (1, 15001, 'newest'))
            api.get_post.assert_called_once_with('Test', index=15001, query=True)
            self.assertEqual(factory.call_args.kwargs['screen_height'], 100)

    def test_compatibility_single_article_starts_at_24_rows(self):
        import PyPtt

        with tempfile.TemporaryDirectory() as d, patch.object(PyPtt, 'API') as factory, \
                patch.object(app, 'STATE', dict(saved=0, skipped=0, unresolved=0)), \
                patch('ansi_capture.read_colored_post', return_value={
                    'aid': 'fixture1', 'full_content': '正文', 'pass_format_check': True,
                    'ansi_coverage': {'matched': 1, 'total': 1, 'colored': 0},
                }):
            app.work(dict(site='PTT', board='Test', aid='fixture1', short_terminal=True,
                          folder=d, user='test', password='dummy'))
            self.assertEqual(factory.call_args.kwargs['screen_height'], 24)
            self.assertEqual(app.STATE['exported'], 1)

    def test_board_screen_diagnostic_distinguishes_headers_and_access_without_screen_text(self):
        from types import SimpleNamespace

        core = SimpleNamespace(last_timeout_was_silent=False)
        api = SimpleNamespace(connect_core=core, cursor='>')
        for screen, kind, flexible in [
            ('看板 SampleBoard\n編號  日  期 作 者\n> private-title', 'article_list', True),
            ('★ 您沒有權限進入此看板\nprivate-notice', 'access_notice', False),
            ('查無此看板', 'missing_board_notice', False),
        ]:
            with self.subTest(kind=kind):
                core.get_screen_queue = lambda: [screen]
                diagnostic = app.board_screen_diagnostic(api)
                self.assertEqual(diagnostic['screen_kind'], kind)
                self.assertEqual(diagnostic['flexible_board_header'], flexible)
                self.assertFalse(diagnostic['strict_board_header'])
                self.assertNotIn('private-', json.dumps(diagnostic))

    def test_trailing_terminal_padding_does_not_extend_article(self):
        from archive import article_body

        self.assertEqual(article_body('正文\n\n  \x08\n', None),
                         '<pre style="--frame-rows: 22; --frame-padding: 21lh">\n正文</pre>')
        color_lines = {'1': [('  ', ('b6',))], '2': [('  ', ('b0',))]}
        colored = article_body('正文\n  \n  \n\n', color_lines)
        self.assertTrue(colored.endswith('<span class="ansi-run b6">  </span></pre>'))
        self.assertNotIn('class="ansi-run b0"', colored)

    def test_destination_creates_board_path_and_recognizes_matching_legacy_archive(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            child = root / 'PTT_SampleBoard'
            self.assertEqual(app.archive_destination(root, 'PTT', 'SampleBoard'), child)
            self.assertEqual(app.archive_destination(child, 'PTT', 'SampleBoard'), child)
            db = sqlite3.connect(root / 'articles.sqlite3')
            db.execute('''CREATE TABLE batch_ranges(site TEXT, board TEXT, first_index INTEGER,
                          last_index INTEGER, completed INTEGER, PRIMARY KEY(site,board))''')
            db.execute("INSERT INTO batch_ranges VALUES('PTT','SampleBoard',1,10,0)")
            db.commit()
            db.close()
            self.assertEqual(app.archive_destination(root, 'PTT', 'SampleBoard'), root)
            self.assertEqual(app.archive_destination(root, 'PTT2', 'SampleBoard'), root / 'PTT2_SampleBoard')
            self.assertEqual(app.find_pending_range(root, 'PTT', 'SampleBoard'), (1, 10, 'newest'))
            db = app.database(root)
            self.assertEqual(db.execute('SELECT direction FROM batch_ranges').fetchone(), ('newest',))
            db.close()

    def test_ansi_cursor_gaps_stay_black_but_authored_spaces_keep_color(self):
        from ansi_capture import ColorScreen

        raw = ('\x1b[1;33;41m\x1b[1;6H這是測試\x1b[m\n'
               '\x1b[37;41m  有底色的空白\x1b[m\n'
               '\x1b[30;46m\x1b[3;14H█').encode()
        lines = ColorScreen(3).replay(raw, 'utf-8')
        self.assertEqual(lines[0].runs(), [('     ', ()), ('這是測試', ('f3', 'b1', 'hl'))])
        self.assertEqual(lines[1].runs(), [('  有底色的空白', ('f7', 'b1'))])
        self.assertEqual(lines[2].runs(), [('             ', ()), ('█', ('f0', 'b6'))])

    def test_ansi_capture_and_archive_preserve_two_pages(self):
        from types import SimpleNamespace
        from PyPtt import command, screens
        from PyPtt.connect_core import TargetUnit
        from ansi_capture import read_colored_post
        from board_session import BoardSession, PAGE_DOWN_KEY

        class FakeCore:
            config = SimpleNamespace(screen_height=5)
            current_encoding = 'utf-8'
            pages = [
                '\x1b[H\x1b[2J標題\n\x1b[1;33;41m彩色\x1b[m\n\n重疊列\n瀏覽 第 1/2 頁 目前顯示: 第 1~4 行',
                '\x1b[H\x1b[2J重疊列\n\x1b[36;44m████\x1b[m\n末段\n\n瀏覽 第 2/2 頁 (100%) 目前顯示: 第 4~6 行',
            ]

            def __init__(self, *, pages=None, height=5):
                self.responses = iter(self.pages if pages is None else pages)
                self.config = SimpleNamespace(screen_height=height)
                self.sent = []

            def _decode_screen(self, screen):
                return screen

            def send(self, message, targets):
                self.sent.append(message)
                self._stream_parsers = {}
                data = next(self.responses).encode('utf-8')
                self._stream_screen('utf-8', data[:13])
                self._screen = self._stream_screen('utf-8', data[13:])
                expected = screens.Target.PostEnd if '(100%)' in self._screen else screens.Target.InPost
                return next(i for i, target in enumerate(targets) if target.get_detect_target() == expected)

            def _stream_screen(self, encoding, data):
                if encoding not in self._stream_parsers:
                    self._stream_parsers[encoding] = screens.IncrementalScreen(encoding, self.config.screen_height)
                parser = self._stream_parsers[encoding]
                parser.feed(data)
                return parser.screen

            def get_screen_queue(self):
                return [self._screen]

        core = FakeCore()

        def get_post(board, aid):
            core.send('', [TargetUnit(screens.Target.InPost)])
            core.send('', [TargetUnit(screens.Target.PostEnd)])
            return {'aid': aid, 'title': '標題', 'full_content': '標題\n彩色\n重疊列\n████\n末段',
                    'pass_format_check': True}

        api = SimpleNamespace(connect_core=core, get_post=get_post)
        post = read_colored_post(api, 'Test', '1AdzogFB')
        self.assertEqual(post['full_content'], '標題\n彩色\n\n重疊列\n████\n末段')
        self.assertEqual(post['ansi_coverage'], {'matched': 6, 'total': 6, 'colored': 2})
        diagnostics = post['ansi_diagnostics']
        self.assertTrue(diagnostics['reached_end'])
        self.assertEqual(diagnostics['assembly'], 'numbered')
        self.assertEqual(diagnostics['sdk_lines'], 5)
        self.assertEqual(diagnostics['selected_blank_lines'], 1)
        self.assertEqual(diagnostics['first_changed_line'], 3)
        self.assertEqual(post['ansi_lines']['1'], [('彩色', ('f3', 'b1', 'hl'))])
        self.assertEqual(post['ansi_lines']['4'], [('████', ('f6', 'b4'))])
        self.assertEqual(core.send.__func__, FakeCore.send)
        page_core = FakeCore()
        session = BoardSession(SimpleNamespace(connect_core=page_core))
        session.capture_mode = 'page'
        session.board = 'Test'
        session.view = 'query'
        session.selected = SimpleNamespace(aid='1AdzogFB', index=1, author='', title='標題',
                                           url='', money=0, list_date='', push_number=0, lock_post=False)
        page_post = read_colored_post(session, 'Test', '1AdzogFB')
        for field in ('full_content', 'ansi_lines', 'ansi_coverage'):
            self.assertEqual(page_post[field], post[field])
        self.assertEqual(page_core.sent, [command.enter * 2, PAGE_DOWN_KEY])
        self.assertEqual(page_post['ansi_diagnostics']['page_turns'], 1)

        # A single-screen status can report fewer lines than the actual
        # display, including a meaningful final line before the padding.
        first_screen = '\n'.join([
            '\x1b[H\x1b[2J標題', '\x1b[1;33;41m彩色\x1b[m', '', '末行',
            *([''] * 95), '瀏覽 第 1/1 頁 (100%) 目前顯示: 第 1~3 行',
        ])
        captures = []
        for mode in ('line', 'page'):
            test_core = FakeCore(pages=[first_screen], height=100)
            test_session = BoardSession(SimpleNamespace(connect_core=test_core, config=test_core.config))
            test_session.capture_mode = mode
            test_session.board = 'Test'
            test_session.view = 'query'
            test_session.selected = session.selected
            captures.append(read_colored_post(test_session, 'Test', '1AdzogFB'))
            self.assertEqual(test_core.sent, [command.enter * 2])
        direct, automatic = captures
        for field in ('full_content', 'ansi_lines', 'ansi_coverage'):
            self.assertEqual(automatic[field], direct[field])
        self.assertEqual(automatic['full_content'].split('\n')[:4], ['標題', '彩色', '', '末行'])
        self.assertEqual(automatic['ansi_diagnostics']['assembly'], 'single_screen')
        self.assertEqual(automatic['ansi_diagnostics']['page_turns'], 0)

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            db = app.database(folder)
            app.save_article(db, 'Test', post)
            app.export_html(db, folder)
            db.close()
            result = next((folder / 'articles').glob('*.html')).read_text(encoding='utf-8')
        self.assertIn('<span class="ansi-run f3 b1 hl">彩色</span>', result)
        self.assertEqual(result.count('<span class="block-cell">█</span>'), 4)
        self.assertIn('彩色</span>\n\n重疊列', result)
        self.assertEqual(result.count('重疊列'), 1)

    def test_numbered_article_rejects_gaps_and_conflicting_overlaps(self):
        from ansi_capture import NumberedArticle

        article = NumberedArticle()
        article.observe(['one', ''], '瀏覽 第 1/3 頁 目前顯示: 第 1~2 行', at_end=False, styled=None)
        article.observe(['four', 'five'], '瀏覽 第 3/3 頁 目前顯示: 第 4~5 行', at_end=True, styled=None)
        self.assertIsNone(article.assemble())
        self.assertEqual(article.diagnostics()['missing_ranges_sample'], [[3, 3]])
        article.observe(['different', 'three'], '瀏覽 第 2/3 頁 目前顯示: 第 2~3 行', at_end=False, styled=None)
        self.assertIsNone(article.assemble())
        self.assertEqual(article.diagnostics()['first_conflict_line'], 2)

    def test_osc8_chunks_preserve_screen_text_ansi_and_full_html_target(self):
        from ansi_capture import ColorScreen
        from archive import article_body
        from PyPtt import screens
        from terminal_links import TerminalLinks

        target = (b'http://www.taiwannews.com.tw/etn/news_content.php'
                  b'?id=823527&lang=tc_news&cate_img=257.jpg&cate_rss=news_PD')
        label = target.split(b'&cate_img=')[0]
        start = b'\x1b[Hsource\r\n\x1b[33m'
        tail = b'\x1b[m\r\nfollowing text'
        expected = start + label + tail
        for terminator in (b'\x07', b'\x1b\\'):
            wire = start + b'\x1b]8;;' + target + terminator + label + b'\x1b]8;;' + terminator + tail
            for size in (1, 2, 5, len(wire)):
                with self.subTest(terminator=terminator, chunk_size=size):
                    decoder = TerminalLinks()
                    result = b''.join(decoder.feed(wire[i:i + size]) for i in range(0, len(wire), size))
                    self.assertEqual(result, expected)
                    frame = ColorScreen(24).replay(result, 'ascii')
                    self.assertEqual('\n'.join(frame), screens.VT100Parser(expected, 'ascii').screen)
                    self.assertEqual(frame[1].runs(), [(label.decode(), ('f3',))])
                    self.assertEqual(frame[2], 'following text')
                    aliases = {name: next(iter(values)) for name, values in decoder.links.items()}
                    html = article_body(str(frame[1]), {'0': frame[1].runs()}, targets=aliases)
                    self.assertIn('href="' + target.decode().replace('&', '&amp;') + '"', html)
                    self.assertIn(label.decode().replace('&', '&amp;'), html)

    def test_first_wrapped_page_retains_extra_row_only_after_verified_overlap(self):
        from ansi_capture import CapturedLine, NumberedArticle

        plain = [CapturedLine(f'原文第 {i} 行', ()) for i in range(1, 8)]
        prefix = '甲' * 39
        folded = CapturedLine(prefix + '\\', ((prefix, ()), ('\\', ('f7', 'hl'))))
        continuation = CapturedLine('續行', ())
        for extra in (CapturedLine('', ()), plain[4]):
            with self.subTest(extra=extra):
                article = NumberedArticle(page_mode=True, allow_wrapping=True)
                first = [plain[0], folded, continuation, plain[2], plain[3], extra]
                second = [plain[2], plain[3], extra, plain[5], plain[6]]
                article.observe(first, '瀏覽 第 1/2 頁 (49%) 第 1~4 行', at_end=False, styled=first)
                self.assertIsNone(article.assemble())
                article.observe(second, '瀏覽 第 2/2 頁 (100%) 第 2~6 行', at_end=True, styled=second)
                self.assertEqual(article.page_line_offset, 1)
                self.assertEqual(article.assemble().split('\n'),
                                 [plain[0], prefix + continuation, plain[2], plain[3], extra, *plain[5:]])

    def test_after_unknown_page_only_exits_from_confirmed_article(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from ansi_capture import NumberedArticle
        from board_session import BoardNavigationError, BoardSession, ArticleStalled, PAGE_DOWN_KEY

        for confirmed in (False, True):
            with self.subTest(confirmed=confirmed):
                numbering = NumberedArticle(page_mode=True)
                session = BoardSession(SimpleNamespace(connect_core=SimpleNamespace(
                    _decode_screen=Mock(), send=Mock()), cursor='>'))

                def send(key):
                    if key == PAGE_DOWN_KEY:
                        raise BoardNavigationError()
                    rows = ['首行', '正文']
                    numbering.observe(rows, '瀏覽 第 1/2 頁 (49%) 第 1~2 行', at_end=False, styled=None)
                    session.view = 'article'
                    return 1

                with patch.object(session, '_send_article_key', side_effect=send), \
                        patch.object(session, '_confirm_article_screen', return_value=confirmed), \
                        patch.object(session, '_return_to_list') as exit_article:
                    with self.assertRaises(ArticleStalled if confirmed else BoardNavigationError):
                        session._read_article_pages(lambda: numbering)
                self.assertEqual(exit_article.call_count, int(confirmed))

    def test_near_edge_tail_on_second_screen_is_kept_until_continuation_is_verified(self):
        from ansi_capture import CapturedLine, NumberedArticle

        blank = CapturedLine('', ())
        earlier = '前' * 39
        first_piece = CapturedLine(earlier + '\\', ((earlier, ()), ('\\', ('f7', 'hl'))))
        prior_end = CapturedLine('前段續行', ())
        prefix = '甲' * 38 + 'a'
        tail = CapturedLine(prefix + '\\', ((prefix + '\\', ('f7', 'hl')),))
        continuation = CapturedLine('同一行結尾', (('同一行結尾', ('f2',)),))
        earlier_frames = [CapturedLine(f'原文 {i}', ()) for i in range(1, 18)]
        earlier_frames.append(blank)
        first = [*earlier_frames, first_piece, prior_end, blank]
        second = [*earlier_frames[1:], first_piece, prior_end, blank, tail]
        for suffix in (continuation, CapturedLine('另一段', ())):
            with self.subTest(suffix=suffix):
                article = NumberedArticle(allow_wrapping=True)
                article.observe(first, '瀏覽 第 1/3 頁 (10%) 第 1~19 行', at_end=False, styled=first)
                article.observe(second, '瀏覽 第 1/3 頁 (12%) 第 2~20 行', at_end=False, styled=second)
                self.assertEqual(article.tail_wrap_hints, 1)
                self.assertEqual(article.pending_wrap, (20, prefix))
                self.assertIsNone(article.assemble())
                final_tail = tail if suffix is continuation else CapturedLine('不相符的上一個片段', ())
                final = [first_piece, prior_end, final_tail, suffix]
                last = 20 if suffix is continuation else 21
                article.observe(final, f'瀏覽 第 3/3 頁 (100%) 第 19~{last} 行', at_end=True, styled=final)
                if suffix is continuation:
                    self.assertEqual(article.assemble().split('\n')[-1], prefix + continuation)
                    self.assertEqual(article.colors[20], ((prefix, ('f7', 'hl')), (continuation, ('f2',))))
                else:
                    self.assertIsNone(article.assemble())

    def test_linked_wrapped_first_screen_in_line_mode_uses_verified_overlap(self):
        from ansi_capture import CapturedLine, NumberedArticle

        normal = [CapturedLine(f'原文 {i}', ()) for i in range(1, 8)]
        label = 'http://example.test/' + 'x' * 59
        first_piece = CapturedLine(label + '\\', ((label, ()), ('\\', ('f7', 'hl'))))
        tail = CapturedLine('/完整網址尾段', ())
        first = [normal[0], first_piece, tail, *normal[2:5]]
        second = [*normal[2:7]]
        for linked in (False, True):
            with self.subTest(linked=linked):
                article = NumberedArticle(allow_wrapping=True)
                article.observe(first, '瀏覽 第 1/4 頁 (20%) 第 1~4 行',
                                at_end=False, styled=first, linked_screen=linked)
                self.assertIsNone(article.assemble())
                article.observe(second, '瀏覽 第 4/4 頁 (100%) 第 2~6 行', at_end=True, styled=second)
                if linked:
                    self.assertEqual(article.page_line_offset, 1)
                    self.assertEqual(article.assemble().split('\n'), [normal[0], label + tail, *normal[2:]])
                else:
                    self.assertIsNone(article.assemble())

    def test_line_reader_uses_down_after_signature_until_confirmed_end(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from contextlib import nullcontext
        from PyPtt import command, screens
        import line_reader

        frames = iter([
            ('正文\n' + screens.Target.content_end_list[0] + '\n瀏覽 第 1/3 頁 (50%) 第 1~2 行', 2),
            (screens.Target.content_end_list[0] + '\n推文甲\n瀏覽 第 2/3 頁 (75%) 第 2~3 行', 2),
            ('推文甲\n推文乙\n瀏覽 第 3/3 頁 (100%) 第 3~4 行', 1),
        ])
        queue = []
        def send(_key, _targets):
            screen, matched = next(frames)
            queue.append(screen)
            return matched
        transport = Mock(side_effect=send)
        api = SimpleNamespace(connect_core=SimpleNamespace(send=transport, get_screen_queue=lambda: queue))
        with patch.object(line_reader, 'expanded_screen', return_value=nullcontext()):
            body, _ = line_reader.get_content(api)
        self.assertEqual([call.args[0] for call in transport.call_args_list],
                         [command.enter * 2, command.down, command.down])
        self.assertIn('正文', body)
        self.assertIn('推文甲', body)
        self.assertTrue(body.endswith('推文乙'))

    def test_line_body_at_end_can_save_when_number_mapping_needs_review(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from ansi_capture import read_colored_post
        from board_session import BoardSession
        from PyPtt import command

        queue = []
        transport = Mock(return_value=0)
        core = SimpleNamespace(_decode_screen=Mock(), _stream_screen=Mock(), send=transport,
                               config=SimpleNamespace(screen_height=100), current_encoding='utf-8',
                               get_screen_queue=lambda: queue)
        session = BoardSession(SimpleNamespace(connect_core=core, cursor='>'))

        def get_post(*_args, **_kwargs):
            queue.append('正文\n推文仍保留\n瀏覽 第 1/1 頁 (100%) 第 1~1 行')
            core.send(command.enter * 2, session._article_targets())
            return {'full_content': '正文\n推文仍保留'}
        with patch.object(session, 'get_post', side_effect=get_post):
            post = read_colored_post(session, 'Test', 'fixture1')
        self.assertEqual(post['full_content'], '正文\n推文仍保留')
        self.assertEqual(post['ansi_diagnostics']['assembly'], 'sdk')
        self.assertTrue(post['ansi_diagnostics']['reached_end'])
        path = Path(post['ansi_diagnostics']['reading_capture'])
        self.assertTrue(path.is_file())
        self.assertIn('推文仍保留', path.read_text(encoding='utf-8'))
        self.assertEqual(json.loads(path.with_suffix('.json').read_text(encoding='utf-8'))['aid'], 'fixture1')

    def test_reading_capture_preserves_colors_raw_bytes_and_escaped_text(self):
        from base64 import b64decode
        from local_state import save_reading_capture
        from ansi_capture import ColorScreen

        wire = b'\x1b[H\x1b[33m<script>&\x1b[m\r\nend'
        frame = ColorScreen(24).replay(wire, 'ascii')
        sample = dict(screen='\n'.join(frame), encoding='ascii', height=24, key='down', at_end=True,
                      linked_screen=False, colors=[line.runs() for line in frame[:-1]], raw=wire)
        path = save_reading_capture('Test', 'fixture1', 'line', [sample], {'reached_end': True}, 'review')
        html = path.read_text(encoding='utf-8')
        self.assertIn('&lt;script&gt;&amp;', html)
        self.assertNotIn('<script>', html)
        self.assertIn('ansi-run f3', html)
        data = json.loads(path.with_suffix('.json').read_text(encoding='utf-8'))
        replay = ColorScreen(data['frames'][0]['height']).replay(
            b64decode(data['frames'][0]['raw']), data['frames'][0]['encoding'])
        self.assertEqual('\n'.join(replay), sample['screen'])

    def test_short_reader_recognizes_animation_prompt_and_uses_numbered_source(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from ansi_capture import NumberedArticle
        from board_session import BoardSession
        from PyPtt import command, screens

        article = NumberedArticle(allow_wrapping=True)
        session = BoardSession(SimpleNamespace(connect_core=SimpleNamespace(
            _decode_screen=Mock(), send=Mock()), cursor='>'))

        def send(key, targets):
            if key == command.enter * 2:
                self.assertEqual(targets[-1].get_detect_target(), screens.Target.Animation)
                return 4
            self.assertEqual(key, 'n')
            article.observe(['已核對的原始正文'], '瀏覽 第 1/1 頁 (100%) 第 1~1 行',
                            at_end=True, styled=None)
            return 0

        with patch.object(session, '_checked_send', side_effect=send) as transport:
            self.assertEqual(session._read_numbered_article(lambda: article), '已核對的原始正文')
        self.assertEqual([call.args[0] for call in transport.call_args_list], [command.enter * 2, 'n'])

    def test_short_reader_does_not_probe_end_while_reported_start_advances(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from ansi_capture import NumberedArticle
        from board_session import BoardSession
        from PyPtt import command

        article = NumberedArticle()
        session = BoardSession(SimpleNamespace(connect_core=SimpleNamespace(
            _decode_screen=Mock(), send=Mock()), cursor='>'))
        frames = iter([
            (1, 3, ['首行', '第二行', '第三行'], False),
            (2, 3, ['第二行', '第三行'], False),
            (2, 4, ['第二行', '第三行', '文末'], True),
        ])

        def send(_key):
            first, last, rows, end = next(frames)
            article.observe(rows, f'瀏覽 第 1/2 頁 (5%) 第 {first}~{last} 行', at_end=end, styled=None)
            return 0 if end else 1

        with patch.object(session, '_send_article_key', side_effect=send) as keys:
            self.assertEqual(session._read_numbered_article(lambda: article), '首行\n第二行\n第三行\n文末')
        self.assertEqual([call.args[0] for call in keys.call_args_list], [command.enter * 2, command.down, command.down])

    def test_near_edge_marker_remains_valid_when_tail_moves_up_a_row(self):
        from ansi_capture import CapturedLine, NumberedArticle

        def marker(text):
            return CapturedLine(text + '\\', ((text, ('f3',)), ('\\', ('f7', 'hl'))))

        blank = CapturedLine('', ())
        rows = [CapturedLine(f'原文 {i}', ()) for i in range(1, 18)]
        earlier = marker('前' * 39)
        earlier_end = CapturedLine('前段續行', ())
        prefix = '甲' * 38 + 'a'
        next_piece = '乙' * 39
        final_piece = CapturedLine('末段', (('末段', ('f2',)),))
        frames = [
            (1, 19, [*rows, earlier, earlier_end, blank, blank]),
            (2, 20, [*rows[1:], earlier, earlier_end, blank, blank, marker(prefix)]),
            (3, 20, [*rows[2:], earlier, earlier_end, blank, blank, marker(prefix), marker(next_piece)]),
            (18, 20, [earlier, earlier_end, blank, marker(prefix), marker(next_piece), final_piece]),
        ]
        article = NumberedArticle(allow_wrapping=True)
        for i, (first, last, frame) in enumerate(frames):
            article.observe(frame, f'瀏覽 第 1/3 頁 ({10 + i}%) 第 {first}~{last} 行',
                            at_end=i == 3, styled=frame)
            if i == 2:
                self.assertEqual(article.pending_wrap, (20, prefix + next_piece))
        self.assertEqual(article.assemble().split('\n')[-2:], ['', prefix + next_piece + final_piece])
        self.assertEqual(article.width_mismatches, 0)

    def test_short_screen_can_verify_a_persistent_extra_row_without_a_hyperlink(self):
        from ansi_capture import CapturedLine, NumberedArticle

        rows = [CapturedLine(f'原文 {i}', ()) for i in range(1, 8)]
        for corroborated in (True, False):
            with self.subTest(corroborated=corroborated):
                article = NumberedArticle(allow_wrapping=True, short_wrap_retry=True)
                article.observe(rows[:5], '瀏覽 第 1/3 頁 (5%) 第 1~4 行', at_end=False, styled=rows[:5])
                article.observe(rows[1:6], '瀏覽 第 1/3 頁 (5%) 第 2~5 行', at_end=False, styled=rows[1:6])
                self.assertEqual(len(article.scrolling.rows), 6)
                self.assertIsNone(article.scrolling.result)
                self.assertIsNone(article.assemble())
                final = rows[2:] if corroborated else [*rows[2:5], CapturedLine('不同的續文', ()), rows[6]]
                article.observe(final, '瀏覽 第 3/3 頁 (100%) 第 3~7 行', at_end=True, styled=final)
                self.assertEqual(article.assemble(), '\n'.join(rows) if corroborated else None)

    def test_wrapped_page_keeps_new_fragments_when_reported_end_stays_the_same(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from ansi_capture import CapturedLine, NumberedArticle
        from board_session import BoardSession, PAGE_DOWN_KEY
        from PyPtt import command

        def wrap(text, style):
            return CapturedLine(text + '\\', ((text, (style,)), ('\\', ('f7', 'hl'))))

        lines = [CapturedLine(f'原文第 {number} 行', ()) for number in range(1, 20)]
        lines[5] = CapturedLine('', ())
        pieces = [wrap(char * 39, style) for char, style in zip('甲乙丙', ('f1', 'f2', 'f3'))]
        end = CapturedLine('長句結尾', (('長句結尾', ('f4',)),))
        frames = iter([
            (1, 19, 10, lines),
            (4, 20, 15, [*lines[3:], pieces[0]]),
            (5, 20, 18, [*lines[4:], *pieces]),
            (16, 21, 100, [*lines[15:], *pieces, end, CapturedLine('真正文末', ())]),
        ])
        numbering = NumberedArticle(page_mode=True, allow_wrapping=True)
        session = BoardSession(SimpleNamespace(connect_core=SimpleNamespace(
            _decode_screen=Mock(), send=Mock()), cursor='>'))

        def send(_key):
            first, last, percent, rows = next(frames)
            at_end = percent == 100
            numbering.observe(rows, f'瀏覽 第 1/3 頁 ({percent}%) 第 {first}~{last} 行',
                              at_end=at_end, styled=rows)
            if percent == 18:
                self.assertEqual(numbering.pending_wrap[0], 20)
                self.assertEqual(len(numbering.pending_wrap[1]), 117)
                self.assertEqual(numbering.last_window[1], 19)
            return 0 if at_end else 1

        with patch.object(session, '_send_article_key', side_effect=send) as keys:
            body = session._read_article_pages(lambda: numbering)
        self.assertEqual([call.args[0] for call in keys.call_args_list], [command.enter * 2, *[PAGE_DOWN_KEY] * 3])
        self.assertEqual(body.split('\n'), [*lines, '甲' * 39 + '乙' * 39 + '丙' * 39 + end, '真正文末'])
        self.assertEqual(numbering.colors[20], (('甲' * 39, ('f1',)), ('乙' * 39, ('f2',)),
                                               ('丙' * 39, ('f3',)), ('長句結尾', ('f4',))))

    def test_24_row_capture_joins_wrapped_line_that_continues_on_next_screen(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from ansi_capture import CapturedLine, NumberedArticle
        from board_session import BoardSession
        from PyPtt import command

        prefix = '字' * 38 + '開'
        wrapped = CapturedLine(prefix + chr(92), ((prefix, ('f3',)), (chr(92), ('f7', 'hl'))))
        marker_missing = CapturedLine(prefix, ((prefix, ('f3',)),))
        marker_repainted = CapturedLine(prefix + chr(92), ((prefix + chr(92), ('f3',)),))
        continuation = CapturedLine('機被鎖定。', (('機被鎖定。', ('f2',)),))
        plain = [CapturedLine(f'原文第 {number} 行', ()) for number in range(1, 23)]
        blank = CapturedLine('', ())
        plain[8] = blank
        plain[9] = CapturedLine(' ', ((' ', ('b2',)),))
        last = CapturedLine(r'C:\literal\path', ())
        tail = [last, *(CapturedLine(f'原文第 {number} 行', ()) for number in range(25, 45))]
        frames = iter([
            (1, 22, 10, [*plain, blank]),
            (2, 23, 11, [*plain[1:], blank, wrapped]),
            (3, 23, 12, [*plain[2:9], blank, *plain[9:], marker_missing, continuation]),
            (4, 24, 13, [*plain[3:], marker_repainted, continuation, last, blank]),
            (5, 26, 14, [*plain[5:], blank, wrapped, continuation, *tail[:3]]),
            (7, 28, 15, [*plain[6:], wrapped, continuation, *tail[:5]]),
            (22, 43, 21, [blank, wrapped, continuation, *tail[:-1]]),
            (23, 44, 100, [wrapped, continuation, *tail]),
        ])
        numbered = NumberedArticle(allow_wrapping=True)
        session = BoardSession(SimpleNamespace(connect_core=SimpleNamespace(
            _decode_screen=Mock(), send=Mock()), cursor='>'))

        def send(_key):
            first, end, percent, rows = next(frames)
            done = percent == 100
            numbered.observe(rows, f'瀏覽 第 1/8 頁 ({percent}%) 第 {first}~{end} 行',
                             at_end=done, styled=rows)
            if percent == 11:
                self.assertEqual(numbered.diagnostics()['pending_wrap_line'], 23)
                self.assertIn((23, 0, prefix), numbered.wrap_markers)
            return 0 if done else 1

        with patch.object(session, '_send_article_key', side_effect=send) as keys:
            body = session._read_numbered_article(lambda: numbered)
        self.assertEqual([call.args[0] for call in keys.call_args_list], [command.enter * 2, *[command.down] * 7])
        self.assertEqual(body.split('\n'), [*plain, prefix + continuation, *tail])
        self.assertEqual(numbered.colors[23], ((prefix, ('f3',)), ('機被鎖定。', ('f2',))))
        self.assertEqual(numbered.width_mismatches, 0)
        self.assertEqual(numbered.diagnostics()['wrapped_screens'], 7)
        self.assertEqual(numbered.diagnostics()['wrap_markers_reused'], 6)
        check, leading_check = numbered.diagnostics()['wrap_window_checks']
        self.assertEqual(check['reported_range'], [5, 26])
        self.assertEqual(check['selected_start'], 6)
        self.assertEqual(leading_check['reported_range'], [22, 43])
        self.assertEqual(leading_check['selected_start'], 23)
        self.assertTrue(leading_check['leading_row_padding'])
        self.assertEqual(numbered.rows[22], plain[21])
        alignment = numbered.diagnostics()['wrap_alignments'][0]
        self.assertEqual((alignment['expected_marker_row'], alignment['observed_marker_row']), (21, 22))
        self.assertTrue(alignment['aligned'])
        self.assertEqual(numbered.colors[10], ((' ', ('b2',)),))

    def test_24_row_capture_preserves_literal_backslash_and_rejects_unconfirmed_wrap(self):
        from ansi_capture import CapturedLine, NumberedArticle

        prefix = '字' * 39
        literal = CapturedLine(prefix + chr(92), ((prefix + chr(92), ('f7', 'hl')),))
        wrapped = CapturedLine(literal, ((prefix, ()), (chr(92), ('f7', 'hl'))))
        article = NumberedArticle(allow_wrapping=True)
        article.observe([literal], '瀏覽 第 1/1 頁 (100%) 第 1~1 行', at_end=True, styled=[literal])
        self.assertEqual(article.assemble(), literal)

        article = NumberedArticle(allow_wrapping=True)
        rows = [CapturedLine('正文', ()), wrapped, CapturedLine('', ())]
        article.observe(rows, '瀏覽 第 1/2 頁 (50%) 第 1~2 行', at_end=False, styled=rows)
        self.assertEqual(article.diagnostics()['pending_wrap_line'], 2)
        rows = [CapturedLine('無法核對的下一屏', ())]
        article.observe(rows, '瀏覽 第 2/2 頁 (100%) 第 2~2 行', at_end=True, styled=rows)
        self.assertIsNone(article.assemble())
        self.assertEqual(article.width_mismatches, 1)
        self.assertEqual(article.width_sample[-1]['pending_prefix_rows'], [])

    def test_24_row_capture_keeps_unverified_extra_rows_pending(self):
        from ansi_capture import CapturedLine, NumberedArticle

        prefix = '字' * 39
        marker = CapturedLine(prefix + chr(92), ((prefix, ()), (chr(92), ('f7', 'hl'))))
        first, second = [CapturedLine(text, ()) for text in ('第一行', '第二行')]
        blank = CapturedLine('', ())
        for extra in (CapturedLine('未見過的正文', ()), CapturedLine(' ', ((' ', ('b2',)),))):
            with self.subTest(extra=repr(extra)):
                article = NumberedArticle(allow_wrapping=True)
                rows = [first, second, marker, blank]
                article.observe(rows, '瀏覽 第 1/2 頁 (50%) 第 1~3 行', at_end=False, styled=rows)
                rows = [second, extra, marker, CapturedLine('續行', ())]
                article.observe(rows, '瀏覽 第 1/2 頁 (60%) 第 2~3 行', at_end=False, styled=rows)
                self.assertIsNone(article.assemble())
                self.assertEqual(article.width_mismatches, 1)
                alignment, = article.diagnostics()['wrap_alignments']
                self.assertEqual(alignment['matching_drop_rows'], [2])
                self.assertFalse(alignment['aligned'])

    def test_headerless_article_requires_confirmed_end(self):
        post = {'aid': '1DTwb0l7', 'title': 'Animation', 'full_content': '第一格\n第二格',
                'pass_format_check': False, 'ansi_coverage': {'matched': 1, 'total': 2, 'colored': 0}}
        with tempfile.TemporaryDirectory() as tmp, patch.object(app, 'STATE', {'saved': 0}), \
                patch('ansi_capture.read_colored_post') as capture:
            folder = Path(tmp)
            db = app.database(folder)
            capture.return_value = dict(post, ansi_diagnostics={'reached_end': False})
            with self.assertRaises(app.ArticleReadError):
                app.download_article(None, db, 'PTT', 'Test', post['aid'])
            capture.return_value = dict(post, ansi_diagnostics={'reached_end': True})
            outcome, verified = app.download_article(None, db, 'PTT', 'Test', post['aid'])
            self.assertEqual(outcome, 'saved')
            self.assertFalse(verified)
            self.assertEqual(app.export_html(db, folder), 1)
            db.close()
            article = next((folder / 'articles').glob('*.html')).read_text(encoding='utf-8')
            self.assertIn('第一格\n第二格</pre>', article)

    def test_archive_pages_follow_fixed_number_ranges_even_with_gaps(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            db = app.database(folder)
            for index in range(45, 0, -1):
                if index in (17, 22):
                    continue
                app.save_article(db, 'Test', {
                    'aid': f'aid{index}', 'title': f'Article {index}',
                    'full_content': 'Example', 'pass_format_check': True,
                }, site='PTT', source_index=index)
            app.export_html(db, folder)
            db.close()

            index_page = (folder / 'index.html').read_text(encoding='utf-8')
            pages = re.findall(r'<ul class="entries"( hidden)?>(.*?)</ul>', index_page)
            self.assertEqual([bool(hidden) for hidden, _ in pages], [True, True, False])
            numbers = [[int(number) for number in re.findall(r'data-source-index="(\d+)"', body)]
                       for _, body in pages]
            self.assertEqual(numbers, [
                [n for n in range(1, 21) if n != 17],
                [n for n in range(21, 41) if n != 22],
                list(range(41, 46)),
            ])

            links = dict((int(number), path) for path, number in re.findall(
                r'href="(articles/[^\"]+)" data-source-index="(\d+)"', index_page))
            boundary = (folder / links[21]).read_text(encoding='utf-8')
            self.assertIn(f'id="previous" href="{Path(links[20]).name}"', boundary)
            self.assertIn(f'id="next" href="{Path(links[23]).name}"', boundary)
            latest = (folder / links[45]).read_text(encoding='utf-8')
            self.assertNotIn('id="next"', latest)

    def test_dedup_export_and_partial_rejection(self):
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d)
            db=app.database(folder)
            post={'aid':'example','title':'<script>','full_content':'中文\n推 test: 重複\n推 test: 重複','pass_format_check':True}
            app.save_article(db,'Test',post)
            app.save_article(db,'Test',post)
            self.assertEqual(db.execute('SELECT count(*) FROM articles').fetchone()[0],1)
            with self.assertRaises(ValueError):
                app.save_article(db,'Test',{'aid':'bad','full_content':'partial'})
            app.export_html(db,folder)
            result=(folder/'index.html').read_text(encoding='utf-8')
            self.assertIn('&lt;script&gt;',result)
            self.assertNotIn('推 test: 重複',result)
            article, = (folder/'articles').glob('*.html')
            self.assertIn(f'articles/{article.name}',result)
            self.assertEqual(article.read_text(encoding='utf-8').count('推 test: 重複'),2)
            db.close()

    def test_existing_ptt2_archive_and_same_aid_on_ptt(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            old = sqlite3.connect(folder / 'articles.sqlite3')
            old.execute('CREATE TABLE articles(board TEXT, aid TEXT, title TEXT, body TEXT, data TEXT, fetched REAL, PRIMARY KEY(board, aid))')
            old.execute("INSERT INTO articles VALUES ('Test', 'sameAid', '舊文章', '舊內文', '{}', 1)")
            old.execute('CREATE TABLE failures(board TEXT, idx INTEGER, reason TEXT, created REAL)')
            old.execute("INSERT INTO failures VALUES ('Test', 1, '舊紀錄', 1)")
            old.commit()
            old.close()
            db = app.database(folder)
            post = {'aid': 'sameAid', 'title': '新文章', 'full_content': '新內文', 'pass_format_check': True}
            app.save_article(db, 'Test', post, site='PTT', source_index=2)
            app.save_article(db, 'Test', {**post, 'aid': 'olderAid'}, site='PTT', source_index=1)
            self.assertEqual(db.execute('SELECT site FROM failures').fetchone(), ('PTT2',))
            self.assertEqual(app.export_html(db, folder), 3)
            db.close()
            pages = [f.read_text(encoding='utf-8') for f in (folder / 'articles').glob('*.html')]
            self.assertEqual(len(pages), 3)
            self.assertTrue(any('舊內文' in page for page in pages))
            self.assertEqual(sum('id="next"' in page for page in pages), 1)
            self.assertEqual(sum('id="previous"' in page for page in pages), 1)

    def test_ptt_new_batch_rereads_and_detects_edits(self):
        import PyPtt

        with tempfile.TemporaryDirectory() as d, patch.object(PyPtt, 'API') as factory, \
                patch.object(app.STOP, 'wait', return_value=False), patch.object(app, 'STATE', {}), \
                patch('ansi_capture.read_colored_post', side_effect=lambda api, board, aid: api.get_post(board, aid=aid)):
            api = factory.return_value
            api.get_newest_index.return_value = 1
            api.get_post.return_value = {
                'aid': 'someAid', 'title': '標題', 'full_content': '中文', 'pass_format_check': True,
                'ansi_coverage': {'total': 1, 'matched': 1, 'colored': 0},
            }
            config = dict(site='PTT', board='Test', start=0, count=5, folder=d, user='test', password='dummy')
            for local, saved, skipped, body, color, aid in [
                (0, 1, 0, '中文', 'f1', ''),
                (1, 0, 1, '中文', 'f1', 'someAid'),
                (1, 1, 0, '中文', 'f2', ''),
                (1, 1, 0, '作者已編輯', 'f2', ''),
            ]:
                api.get_post.return_value.update(full_content=body, ansi_lines={'0': [[body, [color]]]})
                app.STATE.update(updated=0, saved=0, skipped=0, unresolved=0, timed_samples=0)
                app.work(dict(config, aid=aid))
                self.assertEqual((app.STATE['saved'], app.STATE['skipped']), (saved, skipped))
                self.assertEqual((app.STATE['local_count'], app.STATE['updated']), (local, saved))
            self.assertEqual(factory.call_args.kwargs['host'], PyPtt.HOST.PTT1)
            self.assertEqual(api.get_post.call_count, 7)
            db = app.database(Path(d))
            self.assertEqual(db.execute('SELECT body FROM articles').fetchone(), ('作者已編輯',))
            db.close()

    def test_resume_retains_range_and_direction_after_new_articles_arrive(self):
        import PyPtt

        with tempfile.TemporaryDirectory() as d, patch.object(PyPtt, 'API') as factory, \
                patch.object(app.STOP, 'wait', side_effect=[False, True, False, False, False]), \
                patch.object(app, 'STATE', {}), \
                patch('ansi_capture.read_colored_post', side_effect=lambda api, board, aid: api.get_post(board, aid=aid)):
            api = factory.return_value
            api.get_newest_index.side_effect = [10, 12]

            def get_post(board, *, index=None, aid=None, query=False):
                return {'aid': f'aid{index}' if query else aid, 'title': '標題',
                        'full_content': '中文', 'pass_format_check': True,
                        'ansi_coverage': {'total': 1, 'matched': 1, 'colored': 0}}

            api.get_post.side_effect = get_post
            config = dict(site='PTT', board='Test', start=9, count=2, folder=d, user='test', password='dummy')
            for resumed, expected in [(False, (1, 0, 1)), (True, (1, 0, 2))]:
                app.STATE.update(saved=0, skipped=0, unresolved=0, timed_samples=0, resumed=False, resumed_verified=0)
                if resumed:
                    # Simulate an unfinished batch created when line mode was selectable.
                    with closing(sqlite3.connect(Path(d) / 'articles.sqlite3')) as db, db:
                        db.execute("UPDATE batch_ranges SET capture_mode='line'")
                app.work(dict(config, direction='newest' if resumed else 'oldest',
                              backup_mode='recheck' if resumed else 'fill', capture_mode='line'))
                self.assertEqual(api.capture_mode, 'page')
                self.assertEqual((app.STATE['batch_start'], app.STATE['batch_end']), (9, 10))
                self.assertEqual((app.STATE['saved'], app.STATE['skipped'], app.STATE['scanned']), expected)
                self.assertEqual(app.STATE['resumed'], resumed)
                self.assertEqual(app.STATE['direction'], 'oldest')
                self.assertEqual(app.STATE['resumed_verified'], int(resumed))
            queries = [call.kwargs['index'] for call in api.get_post.call_args_list if call.kwargs.get('query')]
            self.assertEqual(queries, [9, 9, 10])
            with closing(sqlite3.connect(Path(d) / 'articles.sqlite3')) as db:
                self.assertEqual(db.execute('SELECT capture_mode,backup_mode FROM batch_ranges').fetchone(),
                                 ('page', 'fill'))

    def test_legacy_pending_batch_can_read_stored_capture_mode(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            with closing(sqlite3.connect(folder / 'articles.sqlite3')) as db, db:
                db.execute('CREATE TABLE batch_ranges (site, board, first_index, last_index, completed, direction)')
                db.execute("INSERT INTO batch_ranges VALUES ('PTT','Test',1,10,0,'newest')")
            self.assertEqual(app.find_pending_range(folder, 'PTT', 'Test', with_progress=True)['capture_mode'], 'line')
            with closing(app.database(folder)) as db:
                self.assertEqual(db.execute('SELECT capture_mode FROM batch_ranges').fetchone(), ('line',))

    def test_preferences_exclude_password_and_logs_exclude_exception_text(self):
        from local_state import JobLog, load_preferences, save_preferences

        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            with patch('local_state.SETTINGS', folder / 'form.json'):
                save_preferences({'site': 'PTT', 'user': 'example', 'password': 'secret-password',
                                  'board': 'Test', 'aid': 'someAid1'})
                self.assertEqual(load_preferences(), {'site': 'PTT', 'user': 'example', 'board': 'Test'})
                self.assertNotIn('secret-password', (folder / 'form.json').read_text())
            job = JobLog(folder)
            try:
                raise ValueError('secret-password and private screen contents')
            except ValueError as exc:
                job.error('read_article', exc, index=2213, aid='example')
            log = job.path.read_text(encoding='utf-8')
            self.assertIn('read_article', log)
            self.assertIn('2213', log)
            self.assertNotIn('secret-password', log)

    def test_batch_resumes_text_only_articles_and_retries_uncertain_results(self):
        import PyPtt
        from PyPtt import exceptions

        with tempfile.TemporaryDirectory() as d, patch.object(PyPtt, 'API') as factory, \
                patch.object(app.STOP, 'wait', return_value=False), patch.object(app, 'STATE', {}), \
                patch('ansi_capture.read_colored_post') as capture:
            api = factory.return_value
            api.cursor = '>'
            api.get_newest_index.return_value = 7
            bodies = []

            def query(board, *, index, query):
                if index in (4, 6) and attempt < 2:
                    # A stale normal listing must never be accepted as a deletion.
                    screen = '> 4 11/10 - □ (本文已被刪除)' if index == 4 else '> 6 11/10 Test □ Normal'
                    api.connect_core.get_screen_queue.return_value = [screen]
                    return {'post_status': 'DELETED_BY_UNKNOWN'}
                if index == 4:
                    api.connect_core.get_screen_queue.return_value = ['> 4 11/10 - □ (本文已被刪除)']
                    return {'post_status': 'DELETED_BY_UNKNOWN'}
                return {'aid': f'article{index}', 'index': index, 'is_lock': index == 5}

            def read(api, board, aid):
                index = int(aid[-1])
                bodies.append((attempt, index))
                if index == 3 and attempt == 0:
                    raise exceptions.ConnectionClosed.__new__(exceptions.ConnectionClosed)
                if index == 7 and attempt == 1:
                    return {'aid': aid, 'index': index}
                return {'aid': aid, 'index': index, 'title': aid, 'full_content': '正文',
                        'pass_format_check': True,
                        'ansi_coverage': {'matched': int(index != 2), 'total': 1, 'colored': 0}}

            api.get_post.side_effect = query
            capture.side_effect = read
            folder = Path(d)
            config = dict(site='PTT', board='Test', start=1, count=7, direction='oldest',
                          folder=d, user='test', password='dummy')
            for attempt, result, expected in [
                (0, 'disconnected', (2, 0, 0, 0, 1)),
                (1, 'pending', (1, 2, 2, 2, 0)),
                (2, 'done', (2, 3, 2, 0, 0)),
            ]:
                app.STATE.clear()
                app.STATE.update(saved=0, skipped=0, unresolved=0, timed_samples=0)
                app.work(dict(config, mode='resume' if attempt else 'new'))
                self.assertEqual(app.STATE['result'], result, app.STATE['message'])
                self.assertEqual(tuple(app.STATE.get(key, 0) for key in (
                    'saved', 'resumed_verified', 'unavailable', 'unresolved', 'ansi_review')), expected)
                self.assertEqual(bool(app.find_pending_range(folder, 'PTT', 'Test')), attempt < 2)
                events = [json.loads(line) for line in
                          Path(app.STATE['log_path']).read_text(encoding='utf-8').splitlines()]
                plan = next(event for event in events if event['event'] == 'range')
                self.assertEqual((plan['first_scan'], plan['last_scan'], plan['planned_count']), (1, 7, 7))
                self.assertEqual(events[-1]['remaining_scan'], 5 if not attempt else 0)
                articles = [event for event in events if event['event'] == 'article']
                self.assertTrue(all('seconds' in item and 'query_seconds' in item for item in articles))
                if not attempt:
                    self.assertEqual((articles[-1]['index'], articles[-1]['error']), (3, 'ConnectionClosed'))
                    self.assertEqual(events[-1]['pending_color'], 1)

            self.assertEqual(bodies, [(0, 1), (0, 2), (0, 3), (1, 3), (1, 7), (2, 6), (2, 7)])
            self.assertEqual(app.STATE['exported'], 5)
            index = (folder / 'index.html').read_text(encoding='utf-8')
            for text in ('article2', '（被刪除）', '（已鎖定）'):
                self.assertIn(text, index)
            self.assertIn('2\tarticle2\t0/1', (folder / 'color_line_check.txt').read_text(encoding='utf-8-sig'))

    def test_batch_refreshes_legacy_article_without_ansi_capture(self):
        import PyPtt

        with tempfile.TemporaryDirectory() as d, patch.object(PyPtt, 'API') as factory, \
                patch.object(app.STOP, 'wait', return_value=False), patch.object(app, 'STATE', {}), \
                patch('ansi_capture.read_colored_post') as capture:
            folder = Path(d)
            post = {'aid': 'sample', 'title': '標題', 'full_content': '中文', 'pass_format_check': True}
            db = app.database(folder)
            app.save_article(db, 'Test', post, site='PTT')
            db.close()
            api = factory.return_value
            api.get_newest_index.return_value = 1
            api.get_post.return_value = {'aid': 'sample'}
            capture.return_value = dict(post, ansi_coverage={'total': 1, 'matched': 1, 'colored': 1},
                                        ansi_lines={'0': [('中文', ('f3',))]})
            app.STATE.update(saved=0, skipped=0, unresolved=0, timed_samples=0)
            app.work(dict(site='PTT', board='Test', start=0, count=1, folder=d, user='test', password='dummy'))
            capture.assert_called_once_with(api, 'Test', 'sample')
            self.assertEqual(app.STATE['ansi_colored'], 1)
            self.assertEqual(len(list((folder / 'articles').glob('*.html'))), 1)

    def test_automatic_rest_can_stop_and_resume_past_a_persistent_gap(self):
        import PyPtt

        with tempfile.TemporaryDirectory() as d, patch.object(PyPtt, 'API') as factory, \
                patch.object(app.STOP, 'wait') as wait, patch.object(app, 'STATE', {}), \
                patch('ansi_capture.read_colored_post') as capture:
            api = factory.return_value
            api.get_newest_index.return_value = 52
            api.get_post.side_effect = lambda board, index, query: {'aid': f'article{index}' if index != 1 else None}
            capture.side_effect = lambda api, board, aid: {
                'aid': aid, 'full_content': '正文', 'pass_format_check': True,
                'ansi_coverage': {'matched': 1, 'total': 1, 'colored': 0},
            }
            config = dict(site='PTT', board='Test', start=1, count=52, direction='oldest',
                          folder=d, user='test', password='dummy')
            for stop_at_rest, expected, rests in [(True, ('stopped', 24), 1), (False, ('pending', 51), 1)]:
                app.STATE.clear()
                app.STATE.update(saved=0, skipped=0, unresolved=0, timed_samples=0)
                wait.side_effect = lambda seconds: stop_at_rest and seconds == app.REST_SECONDS
                app.work(config.copy())
                self.assertEqual((app.STATE['result'], app.STATE['exported']), expected)
                rows = [json.loads(line) for line in
                        Path(app.STATE['log_path']).read_text(encoding='utf-8').splitlines()]
                self.assertEqual(rows[-1]['rest_count'], rests)
                self.assertEqual(sum(row['event'] == 'pacing_rest' for row in rows), rests)
            self.assertEqual(capture.call_count, 51)
            self.assertEqual(api.login.call_count, 2)

    def test_rate_limit_preserves_batch_and_closes_without_logout_keys(self):
        from datetime import datetime, timedelta
        import PyPtt
        from board_session import StationRateLimit, TAIPEI

        with tempfile.TemporaryDirectory() as d, patch.object(PyPtt, 'API') as factory, \
                patch.object(app, 'STATE', dict(saved=0, skipped=0, unresolved=0)), \
                patch.object(app, 'RATE_LIMITS', {}), patch('local_state.RATE_LIMIT_FILE', Path(d) / 'limits.json'):
            api = factory.return_value
            api.get_newest_index.return_value = 2
            deadline = (datetime.now(TAIPEI) + timedelta(hours=1)).isoformat(timespec='seconds')
            limit = {'until': deadline, 'station_board_entries': 2666}
            api.get_post.side_effect = StationRateLimit(limit)
            app.work(dict(site='PTT', board='Test', start=0, count=2, direction='newest',
                          folder=d, user='test', password='dummy'))
            self.assertEqual(app.STATE['result'], 'rate_limited')
            self.assertEqual(app.find_pending_range(Path(d), 'PTT', 'Test'), (1, 2, 'newest'))
            self.assertEqual(app.active_rate_limits()['PTT'], limit)
            self.assertEqual(json.loads((Path(d) / 'limits.json').read_text()), {'PTT': limit})
            api.logout.assert_not_called()
            api.connect_core.close.assert_called_once()

    def test_batch_continues_after_a_safely_recovered_stall(self):
        import PyPtt
        from board_session import ArticleStalled

        with tempfile.TemporaryDirectory() as d, patch.object(PyPtt, 'API') as factory, \
                patch.object(app.STOP, 'wait', return_value=False), \
                patch.object(app, 'STATE', dict(saved=0, skipped=0, unresolved=0, timed_samples=0)), \
                patch('ansi_capture.read_colored_post') as capture:
            api = factory.return_value
            api.get_newest_index.return_value = 3
            api.get_post.side_effect = lambda board, index, query: {'aid': f'article{index}', 'index': index}

            def read(api, board, aid):
                if aid == 'article2':
                    exc = ArticleStalled(103)
                    exc.capture_diagnostics = {'reached_end': False}
                    raise exc
                return {'aid': aid, 'full_content': '正文', 'pass_format_check': True,
                        'ansi_coverage': {'matched': 1, 'total': 1, 'colored': 0}}

            capture.side_effect = read
            app.work(dict(site='PTT', board='Test', start=1, count=3, direction='oldest',
                          folder=d, user='test', password='dummy'))
            self.assertEqual((app.STATE['result'], app.STATE['scanned'], app.STATE['exported']), ('pending', 3, 2))
            self.assertEqual(app.find_pending_range(Path(d), 'PTT', 'Test'), (1, 3, 'oldest'))
            rows = [json.loads(line) for line in Path(app.STATE['log_path']).read_text(encoding='utf-8').splitlines()]
            self.assertEqual(next(row['stalled_line'] for row in rows if row.get('outcome') == 'unreadable'), 103)
            api.login.assert_called_once()

    def test_resume_defers_only_repeated_open_failures_with_the_same_aid(self):
        import PyPtt

        with tempfile.TemporaryDirectory() as d, patch.object(PyPtt, 'API') as factory, \
                patch.object(app.STOP, 'wait', return_value=False), \
                patch.object(app, 'STATE', dict(saved=0, skipped=0, unresolved=0, timed_samples=0)), \
                patch('ansi_capture.read_colored_post') as capture:
            folder = Path(d)
            with closing(app.database(folder)) as db, db:
                db.execute("""INSERT INTO batch_ranges(site,board,first_index,last_index,direction,capture_mode,backup_mode)
                              VALUES('PTT','Test',509,512,'oldest','page','fill')""")
                reason = f'{app.OPEN_SCREEN_PHASE} · BoardNavigationError：測試'
                for index, aid, attempts in ((509, 'Test0509', 1), (510, 'Test0510', 2), (511, 'WrongAID', 2)):
                    for _ in range(attempts):
                        app.record_failure(db, 'PTT', 'Test', index, reason, article=True, aid=aid)
                self.assertEqual(app.pending_open_failures(db, 'PTT', 'Test'),
                                 {(510, 'Test0510'), (511, 'WrongAID')})
            api = factory.return_value
            api.get_newest_index.return_value = 512
            api.get_post.side_effect = lambda board, index, query: {'index': index, 'aid': f'Test{index:04d}'}
            capture.side_effect = lambda api, board, aid: {
                'aid': aid, 'full_content': '正文', 'pass_format_check': True,
                'ansi_coverage': {'matched': 1, 'total': 1, 'colored': 0}}
            app.work(dict(site='PTT', board='Test', mode='resume', folder=d, user='test', password='dummy'))
            self.assertEqual([call.args[2] for call in capture.call_args_list],
                             ['Test0509', 'Test0511', 'Test0512'])
            self.assertEqual((app.STATE['result'], app.STATE['scanned'], app.STATE['unresolved']), ('done', 4, 1))
            self.assertIsNone(app.find_pending_range(folder, 'PTT', 'Test'))
            self.assertIn('Test0510', (folder / 'ReadMe.html').read_text(encoding='utf-8'))

    def test_shorter_interval_applies_only_to_article_line_down(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from PyPtt import command, connect_core, screens
        from board_session import BoardSession, PAGE_DOWN_KEY

        session = BoardSession(SimpleNamespace(connect_core=SimpleNamespace(_decode_screen=Mock(), send=Mock())))
        session.pacing = True
        article = [connect_core.TargetUnit(screens.Target.PostEnd)]
        board = [connect_core.TargetUnit(screens.Target.InBoard)]
        for mode, key, targets, wait in (
                ('line', command.down, article, .05), ('line', command.down, board, .95),
                ('page', PAGE_DOWN_KEY, article, .05), ('line', command.enter * 2, article, .95)):
            with self.subTest(mode=mode, key=key, targets=targets):
                session.capture_mode = mode
                session.last_sent = 10.0
                with patch('board_session.time.monotonic', return_value=10.05), \
                        patch('board_session.time.sleep') as sleep:
                    session._send(key, targets)
                sleep.assert_called_once()
                self.assertAlmostEqual(sleep.call_args.args[0], wait)


class BoardSessionTests(unittest.TestCase):
    def test_page_capture_checks_continuity_and_stops_at_captured_end(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from ansi_capture import CapturedLine, NumberedArticle
        from board_session import ArticleStalled, BoardSession, PAGE_DOWN_KEY
        from PyPtt import command

        core = SimpleNamespace(_decode_screen=Mock(), send=Mock())
        session = BoardSession(SimpleNamespace(connect_core=core))
        session._screen = Mock(return_value='')
        for label, last_rows, span, result, reason in (
            ('complete', ['', 'same', 'last', '   '], '2~4', 0, None),
            ('gap', ['last'], '5~5', 0, '缺少第 4～4 行'),
            ('conflict', ['changed', 'last'], '3~4', 0, '重疊行正文不一致'),
            ('duplicate', ['first', '', 'same'], '1~3', 1, '未取得新的正文行'),
            ('no end', [], '', 2, '確認文末前回到看板'),
            ('extra text', ['same', 'last', 'extra'], '3~4', 0, '無法核對畫面列'),
        ):
            with self.subTest(label=label):
                numbered = NumberedArticle(page_mode=True)

                def send(key):
                    if key == command.enter * 2:
                        numbered.observe(['first', '', 'same'], '瀏覽 第 1/2 頁 (66%) 第 1~3 行',
                                         at_end=False, styled=None)
                        return 1
                    if result != 2:
                        styled = [CapturedLine(row, ()) for row in last_rows]
                        numbered.observe(last_rows, f'瀏覽 第 2/2 頁 (100%) 第 {span} 行',
                                         at_end=result == 0, styled=styled)
                    return result

                with patch.object(session, '_return_to_list') as back, \
                        patch.object(session, '_send_article_key', side_effect=send) as keys:
                    if reason:
                        with self.assertRaisesRegex(ArticleStalled, reason):
                            session._read_article_pages(lambda: numbered)
                        back.assert_called_once()
                    else:
                        self.assertEqual(session._read_article_pages(lambda: numbered), 'first\n\nsame\nlast')
                        back.assert_not_called()
                    self.assertEqual([call.args[0] for call in keys.call_args_list],
                                     [command.enter * 2, PAGE_DOWN_KEY])

    def test_page_capture_reconciles_one_extra_first_row_only_with_unique_overlap(self):
        from ansi_capture import CapturedLine, NumberedArticle

        for tail, expected in (
            (['C', '', 'D', 'E'], 'A\n\nB\nC\n\nD\nE'),
            (['unexpected', '', 'D', 'E'], None),
        ):
            with self.subTest(tail=tail):
                numbered = NumberedArticle(page_mode=True)
                first = ['A', '', 'B', 'C']
                colors = [CapturedLine(row, ()) for row in first]
                numbered.observe(first, '瀏覽 第 1/2 頁 (50%) 第 1~3 行', at_end=False, styled=colors)
                self.assertTrue(numbered.extra_first_row)
                self.assertEqual(numbered.last_window[:2], (1, 4))
                self.assertIsNone(numbered.assemble())
                numbered.observe(tail, '瀏覽 第 2/2 頁 (100%) 第 3~6 行', at_end=True, styled=None)
                self.assertEqual(numbered.assemble(), expected)
                if expected:
                    self.assertEqual(numbered.page_line_offset, 1)
                    self.assertEqual(numbered.page_ranges[-1]['mapped'], [4, 7])

    def test_page_capture_keeps_blank_row_when_second_screen_proves_shift(self):
        from ansi_capture import CapturedLine, NumberedArticle

        body = ['' if index % 2 else f'正文 {index}' for index in range(1, 174)]
        for expected_offset in (0, 1):
            with self.subTest(offset=expected_offset):
                numbered = NumberedArticle(page_mode=True)
                first = body[:99]
                colored = [('色', ('f3',))]
                styles = [CapturedLine(row, colored if index == 1 else ())
                          for index, row in enumerate(first)]
                numbered.observe(first, '瀏覽 第 1/2 頁 (58%) 第 1~98 行', at_end=False, styled=styles)
                self.assertFalse(numbered.extra_first_row)
                last = body[73 + expected_offset:172 + expected_offset]
                numbered.observe(last, '瀏覽 第 2/2 頁 (100%) 第 74~172 行', at_end=True, styled=None)
                self.assertEqual(numbered.page_line_offset, expected_offset)
                self.assertEqual(numbered.assemble(), '\n'.join(body[:172 + expected_offset]))
                self.assertEqual(numbered.colors[2], colored)
                self.assertEqual(numbered.extra_first_row, bool(expected_offset))

    def test_page_capture_moves_up_only_far_enough_to_verify_blank_overlap(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from ansi_capture import NumberedArticle
        from board_session import ArticleStalled, BoardSession, PAGE_DOWN_KEY
        from PyPtt import command

        session = BoardSession(SimpleNamespace(connect_core=SimpleNamespace(_decode_screen=Mock(), send=Mock())))
        for distance, moves, formal in ((1, True, False), (6, True, False), (1, False, False), (1, False, True)):
            with self.subTest(distance=distance, moves=moves, formal=formal):
                session.prefer_line_at_uncertain_seam = formal
                session.view = 'article'
                numbered = NumberedArticle(page_mode=True)
                body = [f'正文 {i}' for i in range(1, 227)]
                body[99-distance:99] = [''] * distance
                position = 98

                def send(key):
                    nonlocal position
                    if key == command.enter * 2:
                        numbered.observe(body[:99], '瀏覽 第 1/3 頁 (40%) 第 1~98 行',
                                         at_end=False, styled=None)
                        return 1
                    if key == command.up and moves:
                        position -= 1
                    if key == PAGE_DOWN_KEY and numbered.bridge_result == 'aligned':
                        numbered.observe(body[-99:], '瀏覽 第 3/3 頁 (100%) 第 127~225 行',
                                         at_end=True, styled=None)
                        return 0
                    numbered.observe(body[position:position+99], f'瀏覽 第 2/3 頁 (84%) 第 {position}~{position+98} 行',
                                     at_end=False, styled=None)
                    return 1

                with patch.object(session, '_return_to_list') as back, \
                        patch.object(session, '_log_bridge_screen') as log, \
                        patch.object(session, '_send_article_key', side_effect=send) as keys:
                    if formal:
                        with self.assertRaisesRegex(ArticleStalled, '接縫無法直接核對'):
                            session._read_article_pages(lambda: numbered)
                        back.assert_called_once()
                        log.assert_called_once_with('return_left_before_bridge', 2)
                        expected = [command.enter * 2, PAGE_DOWN_KEY]
                    elif moves:
                        self.assertEqual(session._read_article_pages(lambda: numbered), '\n'.join(body))
                        self.assertEqual(numbered.bridge_result, 'aligned')
                        self.assertEqual(numbered.bridge_moves, distance)
                        back.assert_not_called()
                        expected = [command.enter * 2, PAGE_DOWN_KEY] + [command.up] * distance + [PAGE_DOWN_KEY]
                    else:
                        with self.assertRaisesRegex(ArticleStalled, '未按預期上移'):
                            session._read_article_pages(lambda: numbered)
                        back.assert_called_once()
                        expected = [command.enter * 2, PAGE_DOWN_KEY, command.up]
                    self.assertEqual([call.args[0] for call in keys.call_args_list], expected)

    def test_resize_reuses_drained_list_redraw_without_ctrl_l(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import Mock
        from board_session import BoardSession

        listing = '【板主:tester】 看板《Test》 [i]看板設定\n> 9 test\n文章列表 (b)進板'
        output = [listing]
        redraw = ('\x1b[?2026h\x1b[H\x1b[2J' + listing + '\x1b[?2026l').encode()
        chunks = iter([redraw[:12], redraw[12:]])

        async def recv():
            return next(chunks)

        async def drain():
            await core._recv()
            await core._recv()

        core = SimpleNamespace(_decode_screen=Mock(), send=Mock(), _recv=recv, _pending=[],
                               current_encoding='utf-8', _RDQ=SimpleNamespace(add=output.append),
                               set_screen_height=lambda height: asyncio.run(drain()),
                               get_screen_queue=lambda: output[-1:])
        session = BoardSession(SimpleNamespace(connect_core=core, cursor='>'))
        session._resize_list(24)
        self.assertEqual(session.operations['resize_redraws_verified'], 1)
        self.assertEqual(session._cursor_row()[0], 9)
        self.assertIs(core._recv, recv)
        session.send.assert_not_called()

    def test_end_fallback_requires_contiguous_rows_and_a_real_round_trip(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from ansi_capture import NumberedArticle
        from board_session import BoardSession, END_KEY
        from PyPtt import command

        core = SimpleNamespace(_decode_screen=Mock(), send=Mock())
        session = BoardSession(SimpleNamespace(connect_core=core, cursor='>'))
        for end_returns in (True, False):
            with self.subTest(end_returns=end_returns):
                numbering = NumberedArticle()
                numbering.observe(['one', '', 'three'], '瀏覽 第 1/2 頁 (66%) 第 1~3 行',
                                  at_end=False, styled=None)
                numbering.observe(['', 'three', 'four'], '瀏覽 第 2/2 頁 (83%) 第 2~4 行',
                                  at_end=False, styled=None)

                def send(key):
                    final = key == END_KEY and end_returns
                    numbering.observe(['', 'three', 'four'] if final else ['one', '', 'three'],
                                      '瀏覽 第 2/2 頁 (83%) 第 2~4 行' if final
                                      else '瀏覽 第 1/2 頁 (66%) 第 1~3 行', at_end=False, styled=None)
                    return 1

                with patch.object(session, '_send_article_key', side_effect=send) as keys:
                    body = session._verify_end(lambda: numbering)
                self.assertEqual([call.args[0] for call in keys.call_args_list], [command.up, END_KEY])
                self.assertEqual(body, 'one\n\nthree\nfour' if end_returns else None)
                self.assertEqual(numbering.end_evidence, 'end_key_round_trip' if end_returns else None)

    def test_conflicting_tall_capture_retries_once_at_24_rows_and_restores_height(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from ansi_capture import NumberedArticle
        from board_session import BoardSession, END_KEY
        from PyPtt import command, exceptions

        config = SimpleNamespace(screen_height=100)

        def resize(height):
            config.screen_height = height

        core = SimpleNamespace(_decode_screen=Mock(), send=Mock(), config=config, set_screen_height=Mock(side_effect=resize),
                               get_screen_queue=lambda: ['瀏覽 第 2/2 頁 (83%) 目前顯示: 第 2~4 行'])
        session = BoardSession(SimpleNamespace(connect_core=core, cursor='>'))
        selected = SimpleNamespace(aid='12hJORGg', index=1825, lock_post=False)
        numbering = NumberedArticle()
        numbering.observe(['one', '', 'three'], '瀏覽 第 1/2 頁 (66%) 第 1~3 行', at_end=False, styled=None)
        numbering.observe(['conflict', 'three', 'four'], '瀏覽 第 2/2 頁 (83%) 第 2~4 行', at_end=False, styled=None)
        attempts = []

        def send(key):
            nonlocal numbering
            if key == command.enter * 2:
                numbering = NumberedArticle()
            if key in (command.enter * 2, command.up):
                numbering.observe(['one', '', 'three'], '瀏覽 第 1/2 頁 (66%) 第 1~3 行', at_end=False, styled=None)
            else:
                numbering.observe(['', 'three', 'four'], '瀏覽 第 2/2 頁 (83%) 第 2~4 行', at_end=False, styled=None)
            return 1

        with patch.object(session, '_return_to_list'), patch.object(session, '_resize_list', side_effect=core.set_screen_height), \
                patch.object(session, '_position'), patch.object(session, '_query', return_value=selected), \
                patch.object(session, '_send_article_key', side_effect=send) as keys:
            body = session._recover_stalled_article(exceptions.UnknownError('get_content: stuck at line 4'),
                                                    selected, lambda: numbering, attempts)
        self.assertEqual(body, 'one\n\nthree\nfour')
        self.assertEqual([call.args[0] for call in core.set_screen_height.call_args_list], [24, 100])
        self.assertEqual([call.args[0] for call in keys.call_args_list],
                         [command.enter * 2, command.down, command.down, command.up, END_KEY])
        self.assertEqual([attempt['verified'] for attempt in attempts], [False, True])

    def test_station_wait_retries_once_with_no_relogin(self):
        from datetime import datetime, timedelta
        from unittest.mock import Mock
        from board_session import StationRateLimit, TAIPEI

        until = datetime.now(TAIPEI) + timedelta(minutes=5)
        notice = StationRateLimit({'until': until.isoformat()})
        session = Mock(notice=notice)
        session.recover_notice.return_value = True
        action = Mock(side_effect=notice)
        retry = Mock(return_value='same connection')
        log = Mock()
        with patch.object(app, 'STATE', {'phase': 'download'}), patch.object(app, 'RATE_LIMITS', {}), \
                patch.object(app, 'save_rate_limits'), patch.object(app, 'load_rate_limits', return_value={}):
            self.assertEqual(app.station_action(session, 'Test', 'PTT', log, action, retry=retry),
                             'same connection')
            self.assertEqual(app.STATE['phase'], 'download')
            self.assertIsNone(app.STATE['wait_until'])
        session.recover_notice.assert_called_once_with('Test', until, app.STOP)
        action.assert_called_once()
        retry.assert_called_once()

    def test_recover_notice_waits_on_same_socket_before_acknowledging(self):
        import asyncio
        import threading
        from datetime import datetime, timedelta
        from types import SimpleNamespace
        from unittest.mock import Mock
        from board_session import BoardSession, BoardTemporarilyClosed, TAIPEI
        from PyPtt import command

        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        events = []
        listing = '【板主:tester】 看板《Test》 [i]看板設定\n> 9 test\n文章列表 (b)進板'

        async def recv():
            events.append('receive')
            await asyncio.sleep(5)

        def send(keys, targets, **kwargs):
            events.append(keys)
            return 0

        core = SimpleNamespace(_decode_screen=Mock(), send=send, _recv=recv,
                               _get_event_loop=lambda: loop, get_screen_queue=lambda: [listing])
        session = BoardSession(SimpleNamespace(connect_core=core, cursor='>'))
        with self.assertRaises(BoardTemporarilyClosed):
            core._decode_screen('看板暫時關閉\n請按任意鍵繼續')
        until = datetime.now(TAIPEI) - timedelta(seconds=1)
        self.assertTrue(session.recover_notice('Test', until, threading.Event()))
        self.assertEqual(events, ['receive', command.enter])
        self.assertEqual((session.board, session.view), ('Test', 'list'))

    def test_bridge_up_receives_partial_response_before_considering_redraw(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from board_session import BoardNavigationError, BoardSession
        from PyPtt import command

        initial = '瀏覽 第 2/3 頁 (84%) 第 98~196 行'
        shifted = '瀏覽 第 2/3 頁 (83%) 第 97~195 行'
        for case in ('receive', 'redraw', 'unrecognized', 'reader_footer'):
            with self.subTest(case=case):
                screen = initial
                keys = []

                def send(key, targets, **kwargs):
                    nonlocal screen
                    keys.append(key)
                    if key == command.up:
                        screen = {'redraw': shifted, 'reader_footer': '瀏覽 第 2/3 頁 (83%) ←[q]離開'}.get(
                            case, 'partial')
                        return -1
                    if key is None and case != 'receive':
                        return -1
                    if key == command.left:
                        screen = 'board list'
                        return 0
                    screen = shifted
                    return 1

                core = SimpleNamespace(_decode_screen=Mock(), send=send, last_timeout_was_silent=False,
                                       get_screen_queue=lambda: [screen])
                session = BoardSession(SimpleNamespace(connect_core=core, cursor='>'))
                session.capture_mode = 'page'
                if case == 'unrecognized':
                    with self.assertRaises(BoardNavigationError):
                        session._send_article_key(command.up)
                elif case == 'reader_footer':
                    from board_session import ArticleStalled
                    with patch('board_session._api_util.is_article_list', side_effect=lambda api, text: text == 'board list'):
                        with self.assertRaises(ArticleStalled):
                            session._send_article_key(command.up)
                    self.assertEqual(session.view, 'list')
                    self.assertEqual(session.bridge_events[-1]['action'], 'return_left')
                else:
                    self.assertEqual(session._send_article_key(command.up), 1)
                    self.assertEqual(session.bridge_events[-1]['range'], [97, 195])
                expected = [command.up, None] + ([command.refresh] if case == 'redraw' else [])
                if case == 'reader_footer':
                    expected.append(command.left)
                self.assertEqual(keys, expected)
                self.assertEqual(session.bridge_events[0]['received_data'], True)
                self.assertNotIn('partial', json.dumps(session.bridge_events))

    def test_recovering_known_stall_sends_one_left_and_requires_list(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from board_session import ArticleStalled, BoardSession
        from PyPtt import command, exceptions

        frames = ['瀏覽 第 1/2 頁 目前顯示: 第 5~103 行']
        keys = []

        def send(message, targets):
            keys.append(message)
            frames[-1] = '【板主:tester】 看板《Test》 [i]看板設定\n> 9 test\n文章列表 (b)進板'
            return 0

        core = SimpleNamespace(_decode_screen=Mock(), send=send, get_screen_queue=lambda: frames)
        session = BoardSession(SimpleNamespace(connect_core=core, cursor='>'))
        from ansi_capture import NumberedArticle

        session.index_mode = True
        core.config = SimpleNamespace(screen_height=100)
        with patch.object(session, '_read_at_fallback_height') as resize, self.assertRaises(ArticleStalled) as caught:
            session._recover_stalled_article(exceptions.UnknownError('get_content: stuck at line 103'),
                                            SimpleNamespace(index=1825), NumberedArticle, [])
        resize.assert_not_called()
        self.assertEqual(caught.exception.line, 103)
        self.assertEqual(keys, [command.left])
        self.assertEqual(session.view, 'list')

    def test_reads_adjacent_articles_with_one_board_entry_and_no_aid_search(self):
        from types import SimpleNamespace
        import PyPtt
        from PyPtt import command, connect_core, screens
        from board_session import BoardSession

        class Terminal:
            last_timeout_was_silent = False

            def __init__(self):
                self.keys = []
                self.index = 12
                self.screen = ''

            def send(self, keys, targets, **kwargs):
                self.keys.append(keys)
                if keys == command.up:
                    self.index -= 1
                if keys == 'Q':
                    self.screen = '文章代碼(AID):\n文章網址:\n請按任意鍵繼續'
                elif keys == command.enter * 2:
                    self.screen = '瀏覽 第 1/1 頁 (100%) 目前顯示: 第 1~1 行'
                else:
                    self.screen = f'【板主:tester】 看板《Test》 [i]看板設定\n> {self.index} test\n文章列表 (b)進板'
                self._decode_screen(self.screen)
                return next((i for i, target in enumerate(targets) if target.is_match(self.screen, '>')), -1)

            def _decode_screen(self, screen):
                return screen

            def get_screen_queue(self):
                return [self.screen]

        api = PyPtt.API(check_update=False, screen_height=100)
        api.cursor = '>'
        api.connect_core = core = Terminal()
        session = BoardSession(api)

        def selected(*args):
            return SimpleNamespace(index=core.index, aid=f'item{core.index}', author='tester',
                                   title='article', url=None, money=0, list_date=None,
                                   push_number=None, lock_post=False)

        def content(reader):
            reader.connect_core.send(command.enter * 2, [connect_core.TargetUnit(screens.Target.PostEnd)])
            reader.Unconfirmed = False
            return '正文', False

        with patch('board_session.MIN_COMMAND_INTERVAL', 0), \
                patch('board_session._api_get_newest_index._get_newest_index', return_value=12), \
                patch('board_session._api_util.parse_query_post', side_effect=selected), \
                patch('board_session.line_reader.get_content', side_effect=content):
            self.assertEqual(session.get_newest_index(None, board='Test'), 12)
            for index in (12, 11):
                post = session.get_post('Test', index=index, query=True)
                self.assertEqual(post['aid'], f'item{index}')
                self.assertEqual(session.get_post('Test', aid=post['aid'])['full_content'], '正文')
        self.assertEqual(session.operations['board_entries'], 1)
        self.assertEqual(session.operations['board_searches'], 1)
        self.assertEqual(session.operations['aid_searches'], 0)
        self.assertEqual(session.operations['article_opens'], 2)
        self.assertEqual(core.keys[1:], ['$', 'Q', command.enter * 2, command.left, command.up,
                                        'Q', command.enter * 2])

    def test_rate_limit_is_intercepted_before_automatic_response(self):
        from datetime import datetime
        from types import SimpleNamespace
        from unittest.mock import Mock
        from board_session import BoardSession, StationRateLimit, TAIPEI, detect_rate_limit

        screen = ('使用限制   限速中\n切換看板、搜尋和閱讀文章暫時限速中，預計 11/10 17:03 恢復\n'
                  '紀錄：1.0小時內進入看板2666次、搜尋337次\n請按任意鍵繼續')
        limit = detect_rate_limit(screen, datetime(2026, 11, 10, 16, 30, tzinfo=TAIPEI))
        self.assertEqual(limit['until'], '2026-11-10T17:04:00+08:00')
        self.assertEqual((limit['station_board_entries'], limit['station_searches']), (2666, 337))
        decode, send = Mock(), Mock()
        core = SimpleNamespace(_decode_screen=decode, send=send)
        BoardSession(SimpleNamespace(connect_core=core))
        with self.assertRaises(StationRateLimit):
            core._decode_screen(screen)
        with self.assertRaises(StationRateLimit):
            core.send(' ', [])
        decode.assert_not_called()
        send.assert_not_called()
