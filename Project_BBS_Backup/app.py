"""Local PTT and PTT2 downloader."""
import base64
import errno
import hmac
import hashlib
import json
import logging
import secrets
import sqlite3
import socket
import threading
import time
import re
import webbrowser
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from archive import export_html, archive_lock, ArchiveBusyError
import issue_records
from board_session import (ArticleStalled, BoardNavigationError, BoardSession, BoardTemporarilyClosed, BridgeNavigationError,
                           FALLBACK_HEIGHT, LINE_DOWN_INTERVAL, MIN_COMMAND_INTERVAL, PAGE_DOWN_INTERVAL,
                           StationRateLimit, TAIPEI, detect_rate_limit)
from local_state import LOG_DIRECTORY, private_directory, JobLog, load_preferences, load_rate_limits, save_preferences, save_rate_limits
from manual_archive import check_ansi_target, prepare_ansi_article, store_ansi_article

ROOT = Path(__file__).resolve().parent
APP_VERSION = 'v3.2.8'
LOCAL_PORT = 18761
TOKEN = secrets.token_urlsafe(32)
REPAIR_KEY = secrets.token_bytes(32)
MAX_ANSI_BYTES = 4 * 1024 * 1024
STATE = {'running': False, 'message': '尚未登入／實站驗證', 'saved': 0, 'skipped': 0}
LOCK = threading.Lock()
STOP = threading.Event()
READERS = {}
RATE_LIMITS = load_rate_limits()
logging.disable(logging.CRITICAL)


ARTICLE_TABLE = '''CREATE TABLE IF NOT EXISTS articles(
    site TEXT NOT NULL, board TEXT, aid TEXT, title TEXT, body TEXT, data TEXT,
    fetched REAL, source_index INTEGER, PRIMARY KEY(site,board,aid))'''
SITES = {'PTT': 'PTT1', 'PTT2': 'PTT2', 'CCNS': 'CCNS'}

def valid_board(site, board):
    pattern = r'[A-Za-z0-9_.-]{1,30}' if site == 'CCNS' else r'[A-Za-z0-9_-]{1,30}'
    return isinstance(board, str) and re.fullmatch(pattern, board) is not None

DIRECTIONS = {'newest': '新到舊', 'oldest': '舊到新'}
CAPTURE_MODES = {'line': '逐行', 'page': '自動擷取', 'ccns_page': 'CCNS 逐頁核對'}
BACKUP_MODES = {'recheck': '重新核對', 'fill': '補齊備份'}
BEFORE_READ_SECONDS = 1
BETWEEN_ITEMS_SECONDS = 1
ITEMS_BEFORE_REST = 25
REST_SECONDS = 20
BOARD_RECHECK_SECONDS = 180
OPEN_SCREEN_PHASE = '開正文後無法辨識首屏'
# Increment when the stored capture format changes. HTML-only changes can be re-exported.
CAPTURE_VERSION = 1


class ArticleReadError(ValueError):
    """An individual article could not be saved safely."""


class DownloadStopped(Exception):
    """The user stopped an in-progress station wait."""


def database(folder):
    folder.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(folder / 'articles.sqlite3')
    try:
        with db:
            db.execute('BEGIN IMMEDIATE')
            columns = {row[1] for row in db.execute('PRAGMA table_info(articles)')}
            if columns and 'site' not in columns:
                db.execute('ALTER TABLE articles RENAME TO articles_v1')
                db.execute(ARTICLE_TABLE)
                db.execute('''INSERT INTO articles (site,board,aid,title,body,data,fetched)
                              SELECT 'PTT2',board,aid,title,body,data,fetched FROM articles_v1''')
                db.execute('DROP TABLE articles_v1')
            else:
                db.execute(ARTICLE_TABLE)
            db.execute('''CREATE TABLE IF NOT EXISTS failures(
                          board TEXT, idx INTEGER, reason TEXT, created REAL,
                          site TEXT NOT NULL DEFAULT 'PTT2')''')
            if 'site' not in {row[1] for row in db.execute('PRAGMA table_info(failures)')}:
                db.execute("ALTER TABLE failures ADD COLUMN site TEXT NOT NULL DEFAULT 'PTT2'")
            db.execute('''CREATE TABLE IF NOT EXISTS batch_ranges(
                          site TEXT, board TEXT, first_index INTEGER, last_index INTEGER,
                          completed INTEGER NOT NULL DEFAULT 0, direction TEXT NOT NULL DEFAULT 'newest',
                          PRIMARY KEY(site,board))''')
            batch_columns = {row[1] for row in db.execute('PRAGMA table_info(batch_ranges)')}
            if 'completed' not in batch_columns:
                db.execute('ALTER TABLE batch_ranges ADD COLUMN completed INTEGER NOT NULL DEFAULT 0')
            if 'direction' not in batch_columns:
                db.execute("ALTER TABLE batch_ranges ADD COLUMN direction TEXT NOT NULL DEFAULT 'newest'")
            if 'capture_mode' not in batch_columns:
                db.execute("ALTER TABLE batch_ranges ADD COLUMN capture_mode TEXT NOT NULL DEFAULT 'line'")
            if 'backup_mode' not in batch_columns:
                db.execute("ALTER TABLE batch_ranges ADD COLUMN backup_mode TEXT NOT NULL DEFAULT 'recheck'")
            if 'selected_indices' not in batch_columns:
                db.execute('ALTER TABLE batch_ranges ADD COLUMN selected_indices TEXT')
            db.execute('''CREATE TABLE IF NOT EXISTS batch_verified(
                          site TEXT, board TEXT, aid TEXT, PRIMARY KEY(site,board,aid))''')
            db.execute('''CREATE TABLE IF NOT EXISTS batch_line_retries(
                          site TEXT, board TEXT, aid TEXT, PRIMARY KEY(site,board,aid))''')
            db.execute('''CREATE TABLE IF NOT EXISTS batch_unavailable(
                          site TEXT, board TEXT, idx INTEGER, aid TEXT, status TEXT,
                          PRIMARY KEY(site,board,idx))''')
            db.execute('''CREATE TABLE IF NOT EXISTS unavailable_articles(
                          site TEXT, board TEXT, idx INTEGER, aid TEXT, status TEXT,
                          PRIMARY KEY(site,board,idx))''')
            db.execute('''CREATE TABLE IF NOT EXISTS color_line_checks(
                          site TEXT, board TEXT, aid TEXT, idx INTEGER, matched INTEGER, total INTEGER,
                          PRIMARY KEY(site,board,aid))''')
            issue_records.initialize(db)
    except Exception:
        db.close()
        raise
    return db


def save_article(db, board, post, *, site='PTT2', source_index=None, commit=True):
    aid = post.get('aid')
    body = post.get('full_content')
    if not aid or not body or not (post.get('pass_format_check') or post.get('headerless')
                                   or post.get('terminal_verified')):
        raise ValueError('文章缺少 AID、全文或格式檢查未通過')
    db.execute('''INSERT INTO articles VALUES(?,?,?,?,?,?,?,?)
                  ON CONFLICT(site, board, aid) DO UPDATE SET
                  title=excluded.title, body=excluded.body, data=excluded.data,
                  fetched=excluded.fetched, source_index=coalesce(excluded.source_index, articles.source_index)''',
               (site, board, aid, post.get('title',''), body,
                json.dumps(post,ensure_ascii=False), time.time(), source_index))
    if commit:
        db.commit()


def record_failure(db, site, board, index, reason, *, article=False, aid=None):
    db.execute('INSERT INTO failures (site,board,idx,reason,created) VALUES(?,?,?,?,?)',
               (site, board, index, reason, time.time()))
    if article:
        issue_records.record(db, site, board, index, aid, reason)
    db.commit()


def show_issue(index, aid, message, *, notify=False, stage=None, continues=False):
    issues = STATE.setdefault('issues', [])
    issues.append({'index': index, 'aid': aid, 'message': message,
                   'notify': notify, 'stage': stage, 'continues': continues})


def find_pending_range(folder, site, board, *, with_progress=False):
    db_path = folder / 'articles.sqlite3'
    if not db_path.is_file():
        return None
    with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)) as db:
        columns = {row[1] for row in db.execute('PRAGMA table_info(batch_ranges)')}
        if not columns:
            return None
        condition = ' AND completed=0' if 'completed' in columns else ''
        direction = 'direction' if 'direction' in columns else "'newest'"
        pending = db.execute(f'SELECT first_index,last_index,{direction} FROM batch_ranges '
                             'WHERE site=? AND board=?' + condition, (site, board)).fetchone()
        if not pending or not with_progress:
            return pending
        first, last, direction = pending
        has_checkpoints = db.execute("SELECT 1 FROM sqlite_master WHERE name='batch_verified'").fetchone()
        reusable = db.execute('SELECT count(*) FROM batch_verified WHERE site=? AND board=?',
                              (site, board)).fetchone()[0] if has_checkpoints else 0
        capture = 'capture_mode' if 'capture_mode' in columns else "'line'"
        backup = 'backup_mode' if 'backup_mode' in columns else "'recheck'"
        capture_mode, backup_mode = db.execute(f'SELECT {capture},{backup} FROM batch_ranges WHERE site=? AND board=?',
                                              (site, board)).fetchone()
        result = {'first': first, 'last': last, 'direction': direction, 'reusable': reusable,
                  'capture_mode': capture_mode, 'backup_mode': backup_mode}
        if 'selected_indices' in columns:
            selected, = db.execute('SELECT selected_indices FROM batch_ranges WHERE site=? AND board=?',
                                   (site, board)).fetchone()
            if selected:
                result['selected_indices'] = json.loads(selected)
        return result


def stored_article(db, site, board, aid):
    row = db.execute('SELECT data FROM articles WHERE site=? AND board=? AND aid=?',
                     (site, board, aid)).fetchone()
    return json.loads(row[0]) if row else None


START_INPUT_ERROR = '輸入正整數指定起始文章；輸入 0 代表從最新文章開始。多篇請用逗號分隔正整數，清單中不可包含 0。'


def parse_start_input(value):
    if not isinstance(value, str) and type(value) is not int:
        raise ValueError(START_INPUT_ERROR)
    normalized = str(value).translate(str.maketrans('０１２３４５６７８９，', '0123456789,'))
    parts = [part.strip() for part in normalized.split(',')]
    if len(parts) > 10000 or any(not re.fullmatch(r'[0-9]{1,10}', part) for part in parts):
        raise ValueError(START_INPUT_ERROR)
    numbers = [int(part) for part in parts]
    if max(numbers) > 2147483647 or (len(numbers) > 1 and 0 in numbers):
        raise ValueError(START_INPUT_ERROR)
    return numbers[0] if len(numbers) == 1 else list(dict.fromkeys(numbers))


def batch_bounds(newest, requested_start, count, direction):
    """Return the inclusive low and high bounds for a new batch."""
    first = requested_start or newest
    if not 1 <= first <= newest:
        return None
    if direction == 'newest':
        return max(1, first - count + 1), first
    return first, min(newest, first + count - 1)


def active_rate_limits(*, from_disk=False):
    now = datetime.now().astimezone()
    active = {}
    for limits in (RATE_LIMITS, load_rate_limits() if from_disk else {}):
        for site, limit in limits.items():
            if site not in SITES:
                continue
            try:
                deadline = datetime.fromisoformat(limit['until'])
                if deadline > now and (site not in active or deadline > datetime.fromisoformat(active[site]['until'])):
                    active[site] = limit
            except (TypeError, KeyError, ValueError):
                continue
    return active


def resume_checkpoints(db, site, board):
    rows = db.execute('''SELECT a.source_index, min(a.aid) FROM articles a
                         JOIN batch_verified b USING(site,board,aid)
                         WHERE a.site=? AND a.board=?
                         GROUP BY a.source_index HAVING count(*)=1''', (site, board))
    checkpoints = {index: (aid, 'saved') for index, aid in rows if index is not None}
    skipped = db.execute('SELECT idx,aid,status FROM batch_unavailable WHERE site=? AND board=?', (site, board))
    checkpoints.update({index: (aid, status) for index, aid, status in skipped})
    return checkpoints


def pending_open_failures(db, site, board):
    opening_error = f'{OPEN_SCREEN_PHASE} · BoardNavigationError：%'
    return set(db.execute('''SELECT i.idx,i.aid FROM article_issues i
        WHERE i.site=? AND i.board=? AND i.idx IS NOT NULL AND i.aid IS NOT NULL
        AND i.attempts>=2 AND i.reason LIKE ?
        AND (SELECT count(*) FROM failures f WHERE f.site=i.site AND f.board=i.board AND f.idx=i.idx
             AND f.created >= i.first_seen - 1 AND f.reason LIKE ?) >= 2''',
        (site, board, opening_error, opening_error)))


def repeated_read_failures(db, site, board, directory):
    repeated = {identity: OPEN_SCREEN_PHASE for identity in pending_open_failures(db, site, board)}
    issues = {(index, aid): (first, last) for index, aid, first, last in db.execute(
        'SELECT idx,aid,first_seen,last_seen FROM article_issues WHERE site=? AND board=? AND attempts>=2',
        (site, board)) if index is not None and aid}
    if not issues:
        return repeated
    signatures = {}
    for path in sorted(directory.glob('*.log')):
        try:
            with path.open(encoding='utf-8') as log:
                start = json.loads(next(log, '{}'))
                if (start.get('site'), start.get('board'), start.get('mode')) not in (
                        (site, board, 'new'), (site, board, 'resume')):
                    continue
                for line in log:
                    event = json.loads(line)
                    key = event.get('index'), event.get('aid')
                    if key not in issues or event.get('event') != 'article' or event.get('stage') != 'read_article':
                        continue
                    stamp = datetime.fromisoformat(event['time']).timestamp()
                    first, last = issues[key]
                    if not first - 1 <= stamp <= last + 1:
                        continue
                    capture = event.get('capture') or {}
                    visible = (capture.get('numbering') or {}).get('last_range')
                    mode, error = capture.get('mode'), event.get('error')
                    if not visible or capture.get('reached_end'):
                        continue
                    if error == 'BoardNavigationError' and mode == 'page' and capture.get('page_turns'):
                        phase = '逐頁翻頁後無法辨識畫面'
                    elif error == 'ConnectionClosed' and mode == 'line' and capture.get('frames', 0):
                        phase = '逐行讀取在同一位置中斷'
                    else:
                        continue
                    signatures.setdefault(key, []).append((stamp, path.name, (phase, tuple(visible))))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    for key, attempts in signatures.items():
        attempts.sort()
        if len(attempts) >= 2 and attempts[-1][0] >= issues[key][1] - 3 and attempts[-1][2] == attempts[-2][2]:
            repeated[key] = attempts[-1][2][0]
    return repeated


def confirmed_deleted(api, query, index):
    # The SDK can report DELETED on a timeout with a stale listing. Require the
    # actual selected row, index and explicit BBS deletion marker.
    if query.get('aid') or not str(query.get('post_status', '')).upper().startswith('DELETED_BY_'):
        return False
    queue = api.connect_core.get_screen_queue()
    if not queue:
        return False
    pattern = rf'\s*0*{index}\s+.*?\d{{1,2}}/\d{{1,2}}\s+-\s+□\s*[（(]本文已被(?:刪除|吃掉)[）)]'
    return any(row.startswith(api.cursor) and re.match(pattern, row[len(api.cursor):])
               for row in queue[-1].splitlines())


def board_screen_diagnostic(api):
    """Classify the last screen without persisting any terminal text."""
    from PyPtt import _api_util, screens

    core = api.connect_core
    queue = core.get_screen_queue()
    screen = queue[-1] if queue else ''
    rows = screen.splitlines()
    strict_header = any('作  者' in row and '日 期' in row for row in rows)
    flexible_header = any(re.search(r'作\s*者', row) and re.search(r'日\s*期', row)
                          for row in rows)
    if screens.in_board_setting(screen):
        kind = 'board_settings'
    elif _api_util.is_article_list(api, screen) or flexible_header:
        kind = 'article_list'
    elif any(re.match(r'^\s*[★※＊!！]*\s*(?:您|你)?(?:沒有權限|無權|不允許|無法)進入(?:此|本|該|這個)?看板', row)
             for row in rows):
        kind = 'access_notice'
    elif any(re.match(r'^\s*[★※＊!！]*\s*(?:查無此看板|無此看板|找不到(?:此|該)看板|看板不存在)', row)
             for row in rows):
        kind = 'missing_board_notice'
    elif any('主功能表' in row for row in rows[:5]):
        kind = 'main_menu'
    else:
        kind = 'unrecognized' if rows else 'empty'
    return {'screen_kind': kind, 'screen_rows': len(rows),
            'strict_board_header': strict_header, 'flexible_board_header': flexible_header,
            'silent_timeout': getattr(core, 'last_timeout_was_silent', False) is True}


def note_unavailable(db, site, board, index, aid, status, *, checkpoint=False):
    with db:
        issue_records.resolve(db, site, board, index, aid)
        db.execute('DELETE FROM batch_line_retries WHERE site=? AND board=? AND aid=?', (site, board, aid))
        if index is not None:
            db.execute('INSERT OR REPLACE INTO unavailable_articles VALUES(?,?,?,?,?)',
                       (site, board, index, aid, status))
            if checkpoint:
                db.execute('INSERT OR REPLACE INTO batch_unavailable VALUES(?,?,?,?,?)',
                           (site, board, index, aid, status))
    STATE['unavailable'] = STATE.get('unavailable', 0) + 1
    label = {'deleted': '（被刪除）', 'locked': '（已鎖定）', 'empty': '（站上無正文）'}[status]
    show_issue(index, aid, label)


def publish_color_checks(db, folder):
    path = folder / 'color_line_check.txt'
    rows = db.execute('''SELECT site,board,idx,aid,matched,total FROM color_line_checks
                         ORDER BY site,board,idx,aid''').fetchall()
    if not rows and not path.exists():
        return
    lines = ['站台\t看板\t編號\tAID\t配色對齊行數']
    lines.extend(f'{site}\t{board}\t{idx if idx is not None else "編號未取得"}\t{aid}\t{matched}/{total}'
                 for site, board, idx, aid, matched, total in rows)
    temp = path.with_suffix('.txt.tmp')
    temp.write_text('\n'.join(lines) + '\n', encoding='utf-8-sig')
    temp.replace(path)


def archive_destination(root, site, board):
    name = f'{site}_{board}'
    if root.name.casefold() == name.casefold():
        return root
    destination = root / name
    if (destination / 'articles.sqlite3').is_file():
        return destination
    legacy = root / 'articles.sqlite3'
    if legacy.is_file():
        # Keep a matching older archive in place so its pending batch remains usable.
        with closing(sqlite3.connect(legacy.as_uri() + '?mode=ro', uri=True)) as db:
            columns = {row[1] for row in db.execute('PRAGMA table_info(articles)')}
            if 'site' in columns:
                match = db.execute('SELECT 1 FROM articles WHERE site=? AND board=? COLLATE NOCASE LIMIT 1',
                                   (site, board)).fetchone()
            elif columns and site == 'PTT2':
                match = db.execute('SELECT 1 FROM articles WHERE board=? COLLATE NOCASE LIMIT 1', (board,)).fetchone()
            else:
                match = None
            has_batches = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='batch_ranges'").fetchone()
            if match or (has_batches and db.execute(
                    'SELECT 1 FROM batch_ranges WHERE site=? AND board=? COLLATE NOCASE LIMIT 1',
                    (site, board)).fetchone()):
                return root
    return destination


def test_destination(site, board, aid, capture_mode, short_terminal):
    height = FALLBACK_HEIGHT if short_terminal else 100
    return (private_directory(ROOT) / 'test-downloads' / f'{site}_{board}' / aid
            / f'{capture_mode or "line"}-{height}' / ('run-' + secrets.token_hex(6)))


def repair_root(value):
    root = Path(value).expanduser()
    if not root.is_absolute() or not root.is_dir():
        raise ValueError('請輸入既有的備份根目錄')
    return root.resolve()


def repair_targets(root, aid):
    """One inventory of missing bodies, failed rereads and pending colors."""
    targets = []
    for folder in (root, *(path for path in root.iterdir() if path.is_dir() and not path.is_symlink())):
        if not (folder / 'articles.sqlite3').is_file(): continue
        with closing(sqlite3.connect((folder / 'articles.sqlite3').as_uri() + '?mode=ro', uri=True)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='article_issues'").fetchone(): continue
            records = {}
            for site, board, index, record_aid, reason in db.execute(
                    'SELECT site,board,idx,aid,reason FROM article_issues WHERE (?=\'\' OR aid=?)', (aid, aid)):
                records[site, board, record_aid, index] = reason
            for site, board, index, record_aid, matched, total in db.execute(
                    'SELECT site,board,idx,aid,matched,total FROM color_line_checks WHERE (?=\'\' OR aid=?)', (aid, aid)):
                key = (site, board, record_aid, index)
                records[key] = records.get(key, '') + f' 配色對齊 {matched}／{total} 行'
            for (site, board, record_aid, index), reason in records.items():
                saved = db.execute('SELECT data FROM articles WHERE site=? AND board=? AND aid=?', (site, board, record_aid)).fetchone()
                post = json.loads(saved[0]) if saved else {}
                if post.get('manual_ansi'): continue
                if record_aid is None and index is not None:
                    matches = db.execute('SELECT aid,data FROM articles WHERE site=? AND board=? AND source_index=?', (site, board, index)).fetchall()
                    historical = len(matches) == 1 and complete_capture(json.loads(matches[0][1]))
                else: historical = False
                color = db.execute('SELECT 1 FROM color_line_checks WHERE site=? AND board=? AND aid=?', (site,board,record_aid)).fetchone()
                status = ('待核色／重讀待查' if color and reason.strip() and '讀取' in reason else '待核色') if color else ('重讀待查（保留舊文）' if saved else '缺正文')
                targets.append({'site':site,'board':board,'index':index,'aid':record_aid,'folder':str(folder),
                                'reason':reason.strip(),'status':'歷史讀取紀錄（已有完整備份）' if historical else status,'has_backup':bool(saved),
                                'repairable':isinstance(index,int) and index>0 and bool(record_aid)})
    return sorted(targets, key=lambda item:(item['site'],item['board'].casefold(),item['index'] or 0,item['folder']))


def repair_article(data, *, commit):
    if data.get('content_kind')=='digest':return repair_digest_article(data,commit=commit)
    root = repair_root(data['root'])
    folder = Path(data['folder']).resolve()
    site, board, index, aid = (data[key] for key in ('site', 'board', 'index', 'aid'))
    if (folder != root and folder.parent != root) or not (folder / 'articles.sqlite3').is_file():
        raise ValueError('所選文章的備份資料夾已無法辨識')
    if (site not in SITES or not valid_board(site, board) or type(index) is not int
            or not re.fullmatch(r'[A-Za-z0-9_-]{8}', aid)):
        raise ValueError('待查文章的站台、看板、篇號或 AID 無效')
    raw = base64.b64decode(data['file'], validate=True)
    if not 0 < len(raw) <= MAX_ANSI_BYTES:
        raise ValueError('請選擇 4 MB 以下的 ANSI 檔')
    filename = data.get('filename', '')
    post = prepare_ansi_article(raw, board, site=site, index=index, aid=aid, filename=filename)
    original = post['manual_ansi']['original']
    identity = json.dumps([str(root), str(folder), site, board, index, aid, filename, original]).encode()
    ticket = hmac.digest(REPAIR_KEY, identity, 'sha256').hex()
    if not commit:
        with closing(sqlite3.connect((folder / 'articles.sqlite3').as_uri() + '?mode=ro', uri=True)) as db:
            check_ansi_target(db, site, board, index, aid, original)
        return {'ticket': ticket, 'title': post['title'], 'folder': str(folder), **post['manual_ansi']}
    if not isinstance(data.get('ticket'), str) or not hmac.compare_digest(data['ticket'], ticket):
        raise ValueError('檔案或目的地已變更，請重新預覽')
    with LOCK:
        if STATE['running']:
            return None
        with closing(database(folder)) as db:
            store_ansi_article(db, raw, post, folder, site, board, index, aid, save_article=save_article)
            try:
                export_html(db, folder, issue_evidence=issue_records.log_evidence(db, LOG_DIRECTORY))
                from archive_maintenance import close_manually_fulfilled_batches
                close_manually_fulfilled_batches(db,folder)
            except (OSError, sqlite3.Error):
                return {'index_url': None, 'folder': str(folder)}
        reader = secrets.token_urlsafe(24)
        READERS[reader] = folder
    return {'index_url': f'/reader/{reader}/index.html', 'folder': str(folder)}


def repair_digest_article(data, *, commit):
    from manual_archive import check_digest_target,prepare_digest_ansi,store_digest_ansi
    import digest_archive as store
    root=repair_root(data['root']);folder=Path(data['folder']).resolve()
    site,board,path,fp=(data.get(key) for key in ('site','board','path','fingerprint'))
    if (folder!=root and folder.parent!=root) or not (folder/'articles.sqlite3').is_file():raise ValueError('所選文章的備份資料夾已無法辨識')
    if site not in SITES or not isinstance(board,str) or not valid_board(site,board) or not isinstance(path,str) or not isinstance(fp,str):raise ValueError('精華區匯入目標無效')
    raw=base64.b64decode(data['file'],validate=True)
    if not 0<len(raw)<=MAX_ANSI_BYTES:raise ValueError('請選擇 4 MB 以下的 ANSI 檔')
    filename=data.get('filename','')
    with closing(sqlite3.connect((folder/'articles.sqlite3').as_uri()+'?mode=ro',uri=True)) as db:
        db.execute('BEGIN')
        node=check_digest_target(db,site,board,path,fp,'manual-ansi/'+hashlib.sha256(raw).hexdigest()+'.ans')
    post=prepare_digest_ansi(raw,site,board,node,filename=filename)
    identity=json.dumps(['digest',str(root),str(folder),site,board,path,fp,filename,post['manual_ansi']['original']]).encode()
    ticket=hmac.digest(REPAIR_KEY,identity,'sha256').hex()
    if not commit:
        lines=post['full_content'].splitlines()
        excerpt='\n'.join(lines if len(lines)<=18 else lines[:12]+['〔中間省略；原檔會完整保留〕']+lines[-6:])
        return dict(ticket=ticket,title=node.get('display_title') or node['title'],folder=str(folder),line_count=len(lines),preview_content=excerpt[:3000],**post['manual_ansi'])
    if not isinstance(data.get('ticket'),str) or not hmac.compare_digest(data['ticket'],ticket):raise ValueError('檔案或目的地已變更，請重新預覽')
    with LOCK:
        if STATE['running']:return None
        with closing(database(folder)) as db:
            store.schema(db);db.commit()
            store_digest_ansi(db,raw,post,folder,site,board,path,fp)
            job=JobLog();job.event('start',version=APP_VERSION,operation='digest_manual_import',site=site,board=board,path=path)
            job.event('digest_manual_import',path=path,fingerprint=fp,original=post['manual_ansi']['original'],automatic_verification=False)
            try:
                result=store.refresh_offline(db,folder,site,board)
                publish_library_portal(folder,job)
                nodes=store.entries(db,site,board);issues=[dict(index=n['path'],stage='精華區',message=n['reason']) for n in nodes if n['status']=='failed']
                STATE.update(result,digest_nodes=nodes,digest_revision=STATE.get('digest_revision',0)+1,
                    operation='digest',content_kind='digest_refresh',phase='done',task_id=secrets.token_urlsafe(12),result='pending' if issues else 'done',
                    digest_context=dict(site=site,board=board,folder=str(root)),folder=str(folder),log_path=str(job.path),
                    saved=0,updated=1,skipped=0,scanned=0,unresolved=len(issues),issues=issues,
                    digest_last_failed_path=None,digest_last_failed_reason=None,digest_last_failed_targets=[],
                    message='已匯入人工 ANSI 並完成離線內容重整；此篇未經自動全文讀取核對')
                job.event('finish',result=STATE['result'],manual_imported=1,unresolved=len(issues))
            except (OSError,sqlite3.Error) as exc:
                job.error('digest_manual_export',exc);job.event('finish',result='export_failed',manual_imported=1)
                return dict(index_url=None,folder=str(folder))
        reader=secrets.token_urlsafe(24);READERS[reader]=folder
        STATE.update(index_path=str(folder/'index.html'),index_url=f'/reader/{reader}/index.html')
    return dict(index_url=f'/reader/{reader}/index.html',folder=str(folder))


def digest_export_progress(stage,done,total):
    if STATE.get('export_stage')!=stage:
        timings=dict(STATE.get('export_timings') or {})
        previous=STATE.get('export_stage');began=STATE.get('export_stage_started')
        if previous in ('articles','index','portal') and began is not None:timings[previous]=round(time.monotonic()-began,3)
        STATE.update(export_stage_started=time.monotonic(),export_timings=timings)
    STATE.update(export_stage=stage,digest_exported=done,digest_export_total=total)


def publish_library_portal(folder,job=None):
    import archive_output
    started=time.monotonic();digest_export_progress('portal',STATE.get('digest_exported',0),STATE.get('digest_export_total',0))
    try:
        result=archive_output.build_portal(Path(folder).resolve().parent)
        STATE.update(portal_path=result['file'],portal_warning=None)
        if job:job.event('library_portal',seconds=round(time.monotonic()-started,3),libraries=result['libraries'])
    except Exception as exc:
        STATE['portal_warning']='統一首頁未更新：'+str(exc)
        if job:job.event('library_portal_warning',error=type(exc).__name__,reason=str(exc))
    finally:
        digest_export_progress('complete',STATE.get('digest_exported',0),STATE.get('digest_export_total',0))
        if job:job.event('offline_export_stages',seconds=STATE.get('export_timings',{}))


def export_progress(done, total):
    STATE.update(exported=done, export_total=total)


def publish_archive(db, folder, job=None, *, force=False):
    STATE['phase'] = 'export'
    publish_color_checks(db, folder)
    stats = {}
    from archive_maintenance import resolve_fulfilled_read_issues
    fulfilled=resolve_fulfilled_read_issues(db,folder)
    if job and fulfilled:job.event('fulfilled_read_issues_resolved',articles=fulfilled)
    evidence = issue_records.log_evidence(db, job.path.parent if job else LOG_DIRECTORY)
    issue_records.resolve_stale_index_issues(db, evidence)
    resolved=issue_records.resolve_stale_ccns_local_issues(db,evidence,job.path.parent if job else LOG_DIRECTORY)
    if job and resolved:job.event('ccns_local_issues_resolved',articles=resolved)
    count = export_html(db, folder, progress=export_progress, force=force, stats=stats,
                        issue_evidence=evidence,digest_progress=digest_export_progress)
    publish_library_portal(folder,job)
    STATE['html_written'] = stats['written']
    STATE['html_rendered'] = stats['rendered']
    if job:
        job.event('archive_dates', sources=stats.get('date_sources', {}), unknown=stats.get('date_unknown', []))
        for site, board, index, aid, reason, attempts in db.execute(
                'SELECT site,board,idx,aid,reason,attempts FROM article_issues ORDER BY site,board,idx,aid'):
            job.event('offline_issue', site=site, board=board, index=index, aid=aid,
                      reason=reason, attempts=attempts)
        current_issues=db.execute('SELECT site,board,idx,aid FROM article_issues').fetchall()
        readable_history=0
        for issue_site,issue_board,issue_idx,issue_aid in current_issues:
            post=stored_article(db,issue_site,issue_board,issue_aid) if issue_aid else None
            if not issue_aid and issue_idx is not None:
                candidates=db.execute('SELECT data FROM articles WHERE site=? AND board=? AND source_index=? LIMIT 2',(issue_site,issue_board,issue_idx)).fetchall()
                if len(candidates)==1:post=json.loads(candidates[0][0])
            readable_history+=bool(post and post.get('full_content') and post.get('capture_status')!='page_facsimile')
        job.event('offline_records', unreadable=len(current_issues)-readable_history, readable_with_history=readable_history, history_issues=len(current_issues),
                  color_checks=db.execute('SELECT count(*) FROM color_line_checks').fetchone()[0],
                  unavailable=db.execute('SELECT count(*) FROM unavailable_articles').fetchone()[0])
    STATE['index_path'] = str(folder / 'index.html')
    reader = secrets.token_urlsafe(24)
    READERS[reader] = folder.resolve()
    STATE['index_url'] = f'/reader/{reader}/index.html'
    return count


def export_existing(folder, content_kind="articles", site=None, board=None, *, confirmations=()):
    job = None
    result = 'failed'
    try:
        STATE['folder'] = str(folder)
        STATE['content_kind']='digest_refresh' if content_kind=='digest' else 'articles'
        STATE.update(export_stage='prepare',export_stage_started=time.monotonic(),export_timings={},digest_exported=0,digest_export_total=0,portal_warning=None)
        if not (folder / 'articles.sqlite3').is_file():
            STATE['message'] = '找不到 articles.sqlite3，請選擇先前的備份資料夾。'
            return
        job = JobLog()
        STATE['log_path'] = str(job.path)
        STATE['content_kind']='digest_refresh' if content_kind=='digest' else 'articles'
        job.event('start', version=APP_VERSION, operation='refresh_offline', content_kind=content_kind, site=site, board=board)
        with closing(database(folder)) as db:
            STATE['local_count'] = db.execute('SELECT count(*) FROM articles').fetchone()[0]
            if content_kind=='digest':
                context=STATE['digest_context'] if confirmations else dict(site=site,board=board,folder=str(folder.parent))
                STATE.update(digest_nodes=[],digest_revision=0,digest_context=context)
                import digest_archive
                STATE['phase']='export'
                result_stats=digest_archive.refresh_offline(db,folder,site,board,force=True,confirmations=confirmations,progress=digest_export_progress)
                STATE.update(result_stats);count=result_stats['exported']
                STATE.update(digest_nodes=digest_archive.entries(db,site,board),digest_revision=1)
                publish_library_portal(folder,job)
                token=secrets.token_urlsafe(24);READERS[token]=folder.resolve()
                STATE.update(index_path=str(folder/'index.html'),index_url=f'/reader/{token}/index.html')
            else:count = publish_archive(db, folder, job=job, force=True)
        STATE['message'] = '離線內容重整完成。'
        if content_kind=='digest':
            recovery=STATE.get('offline_restoration',{})
            STATE['message']+=' 恢復正文入口 '+str(recovery.get('restored_articles',0))+' 項、階層 '+str(recovery.get('restored_directories',0))+' 項；舊版本連結 '+str(recovery.get('linked_versions',0))+' 份。'
            STATE['message']+=' 已修復目錄狀態 '+str(len(recovery.get('finalized_directories') or []))+' 個。'
            if recovery.get('confirmed_restrictions'):STATE['message']+=' 已套用使用者確認的無權限項目 '+str(len(recovery['confirmed_restrictions']))+' 項。'
            job.event('offline_restoration',**recovery)
        result = 'done'
        job.event('finish', exported=count, html_written=STATE['html_written'], content_kind=content_kind, digest_offline_items=STATE.get('digest_offline_items') if content_kind=='digest' else None)
    except Exception as exc:
        STATE['message'] = str(exc) if isinstance(exc,ArchiveBusyError) or (confirmations and isinstance(exc,ValueError)) else f'離線內容重整失敗：{type(exc).__name__}'
        if job:
            job.error('refresh_offline', exc)
    finally:
        STATE.update(running=False, phase='done', result=result)


def complete_capture(post):
    if post.get('capture_status') == 'page_facsimile':return False
    coverage = post.get('ansi_coverage') or {}
    return (post.get('capture_version') == CAPTURE_VERSION and coverage.get('total', 0) > 0
            and coverage.get('matched') == coverage['total'])


def manual_capture_issues(post):
    diagnostic = post.get('ansi_diagnostics') or {}
    body = post.get('full_content') or ''
    coverage = post.get('ansi_coverage') or {}
    mapped = set((post.get('link_targets') or {}).values())
    mapped.update(link['target'] for link in post.get('link_occurrences', []))
    known = diagnostic.get('hyperlink_targets') or []
    issues = []
    if not complete_capture(post):
        issues.append({'code': 'coverage_incomplete',
                       'message': f"畫面／配色對齊 {coverage.get('matched', 0)}／{coverage.get('total', 0)} 行，尚未完整"})
    if diagnostic.get('reached_end') is not True:
        issues.append({'code': 'end_unconfirmed', 'message': '尚未確認文末'})
    if '8;;' in body:
        issues.append({'code': 'control_code_residue', 'message': '正文仍殘留 8;; 控制碼文字'})
    missing = sorted({target for target in known if target not in body and target not in mapped})
    if missing:
        issues.append({'code': 'unmapped_url_targets', 'message': f'{len(missing)} 個完整網址尚未對應正文',
                       'targets': missing})
    return issues


def manual_capture_ready(post):
    return not manual_capture_issues(post)


def preserve_article_version(db, site, board, aid, post, role):
    """Keep previous/candidate data in the same backup transaction as the decision."""
    db.execute('CREATE TABLE IF NOT EXISTS article_revisions(site TEXT,board TEXT,aid TEXT,created REAL,data TEXT)')
    # Keep the original five-column table compatible with earlier versions.
    db.execute('CREATE TABLE IF NOT EXISTS article_revision_roles(revision_id INTEGER PRIMARY KEY,role TEXT NOT NULL)')
    row = db.execute('INSERT INTO article_revisions(site,board,aid,created,data) VALUES(?,?,?,?,?)',
                     (site, board, aid, time.time(), json.dumps(post, ensure_ascii=False)))
    db.execute('INSERT INTO article_revision_roles(revision_id,role) VALUES(?,?)', (row.lastrowid, role))


def download_article(api, db, site, board, aid, *, source_index=None, existing=None, checkpoint=False):
    from ansi_capture import read_colored_post

    if site == 'CCNS':
        read_colored_post = lambda session, board, aid: session.read_colored_post(board, aid)

    read_started = time.monotonic()
    retry_key = (site, board, aid)
    page_first = checkpoint and source_index is not None and getattr(api, 'capture_mode', None) == 'page'
    resume_line = page_first and db.execute(
        'SELECT 1 FROM batch_line_retries WHERE site=? AND board=? AND aid=?', retry_key).fetchone() is not None
    if resume_line:
        STATE['message'] = f'編號 {source_index} 上次逐頁接縫中斷，本次直接逐行讀取'
        api.capture_mode = 'line'
        api.wrapped_line_retry = True
    from board_session import BoardSession as SessionType
    shared_retry = site != 'CCNS' and isinstance(api, SessionType)
    if resume_line and shared_retry:STATE['message'] = f'編號 {source_index} 使用共用24列讀取接回未完成文章'
    try:
        post = api.read_shared_colored_post(board, aid, source_index=source_index) if resume_line and shared_retry else read_colored_post(api, board, aid)
    except BridgeNavigationError as exc:
        if page_first:
            with db:
                db.execute('INSERT OR IGNORE INTO batch_line_retries VALUES(?,?,?)', retry_key)
            exc.capture_diagnostics = dict(getattr(exc, 'capture_diagnostics', {}),
                                           line_retry_on_resume=True)
        raise
    except ArticleStalled as exc:
        # Only formal page-first jobs retry, and only after a verified return to the list.
        if not page_first or resume_line or getattr(api, 'view', None) != 'list':
            raise
        failed_page = {'reason': str(exc), 'capture': getattr(exc, 'capture_diagnostics', {}),
                       'page_seconds': round(time.monotonic() - read_started, 3)}
        if STOP.is_set():
            raise DownloadStopped() from exc
        STATE['message'] = f'編號 {source_index} 逐頁未通過，正在使用共用24列讀取' if shared_retry else f'編號 {source_index} 逐頁未通過，正在改用逐行重讀'
        retry_started = time.monotonic()
        api.wrapped_line_retry = True
        failed_page['retry_reader'] = 'shared_24_page_then_overlap' if shared_retry else 'screen_overlap_24'
        try:
            api.capture_mode = 'line'
            current = api.get_post(board, index=source_index, query=True)
            if current.get('index') != source_index or current.get('aid') != aid or current.get('is_lock'):
                raise ArticleReadError('改用逐行前無法確認仍為同一篇可讀文章')
            post = api.read_shared_colored_post(board, aid, source_index=source_index) if shared_retry else read_colored_post(api, board, aid)
        except Exception as retry_error:
            failed_page.update(line_result='failed', line_seconds=round(time.monotonic() - retry_started, 3))
            retry_error.capture_diagnostics = dict(getattr(retry_error, 'capture_diagnostics', {}),
                                                   page_fallback=failed_page)
            raise
        finally:
            api.capture_mode = 'page'
            api.wrapped_line_retry = False
        failed_page.update(line_result='read', line_seconds=round(time.monotonic() - retry_started, 3))
        post.setdefault('ansi_diagnostics', {})['page_fallback'] = failed_page
    except Exception as exc:
        if resume_line:
            exc.capture_diagnostics = dict(getattr(exc, 'capture_diagnostics', {}),
                                           line_retry_on_resume=True)
        raise
    finally:
        if resume_line:
            api.capture_mode = 'page'
            api.wrapped_line_retry = False
    if resume_line:
        post.setdefault('ansi_diagnostics', {})['line_retry_on_resume'] = True
    STATE['ansi_diagnostics'] = post.get('ansi_diagnostics', {})
    if existing and existing.get('full_content'):
        previous_rows = existing['full_content'].split('\n')
        STATE['ansi_diagnostics'].update(previous_lines=len(previous_rows),
                                         previous_blank_lines=sum(not row.strip() for row in previous_rows))
    if post.get('aid') != aid:
        raise ArticleReadError('文章代碼和要求的 AID 不一致')
    if getattr(api, 'sticky_capture', False):
        post['sticky_capture'] = True
    if source_index is None and not post.get('sticky_capture') and type(post.get('index')) is int and post['index'] > 0:
        source_index = post['index']
    if post.get('is_lock'):
        note_unavailable(db, site, board, source_index, aid, 'locked', checkpoint=checkpoint)
        return 'locked', False
    if post.get('no_content'):
        STATE['ansi_coverage'] = {}
        note_unavailable(db, site, board, source_index, aid, 'empty', checkpoint=checkpoint)
        return 'empty', False
    if not post.get('full_content'):
        raise ArticleReadError('終端未回傳可保存的正文，未建立本次文章 HTML')
    if not post.get('pass_format_check'):
        body = post['full_content']
        header = ('作者  ', '標題  ', '時間  ')
        has_metadata = any(line.lstrip().startswith(header) for line in body.split('\n', 3)[:3])
        reached_end = post.get('ansi_diagnostics', {}).get('reached_end')
        if not reached_end or not body.strip():
            raise ArticleReadError('正文格式未通過，且無法確認已讀到文末')
        post['terminal_verified'] = True
        if not has_metadata:
            post['headerless'] = True
    post['capture_version'] = CAPTURE_VERSION
    if post.get('capture_status') == 'page_facsimile':
        from archive_maintenance import save_fallback_diagnostic
        diagnostic=save_fallback_diagnostic(site,board,aid,post)
        with db:
            issue_records.record(db,site,board,source_index,aid,'自動完整讀取待查；容錯資料僅供診斷，既有閱讀正文保留')
        STATE['diagnostic_saved'] = STATE.get('diagnostic_saved',0)+1
        STATE['unresolved'] = STATE.get('unresolved',0)+1
        STATE['ansi_diagnostics']['diagnostic_file']=str(diagnostic)
        show_issue(source_index,aid,'自動完整讀取待查；診斷已另存，閱讀正文維持原版本')
        return 'diagnostic_saved', False
    verified = complete_capture(post)
    replacing_manual = bool(existing and existing.get('manual_ansi'))
    if replacing_manual:
        issues = manual_capture_issues(post)
        diagnostic = post.setdefault('ansi_diagnostics', {})
        diagnostic['manual_replacement_check'] = {'passed': not issues, 'issues': issues}
        if issues:
            error = ArticleReadError('人工備份保留：' + '；'.join(issue['message'] for issue in issues))
            error.capture_diagnostics = diagnostic
            raise error
    STATE['ansi_samples'] = STATE.get('ansi_samples', 0) + 1
    STATE['ansi_colored'] = STATE.get('ansi_colored', 0) + bool(post.get('ansi_lines'))
    STATE['ansi_coverage'] = post.get('ansi_coverage', {})
    fields = ('title', 'author', 'date', 'full_content', 'ansi_lines', 'comments', 'link_targets', 'link_occurrences', 'soft_wrap_lines', 'personalized_capture')
    unchanged = verified and existing and complete_capture(existing) and all(
        json.dumps(post.get(key), sort_keys=True) == json.dumps(existing.get(key), sort_keys=True)
        for key in fields)
    keep_previous = bool(not verified and existing and existing.get('full_content'))
    if keep_previous:
        post.setdefault('ansi_diagnostics', {})['version_decision'] = 'candidate_saved_previous_kept'
    coverage = STATE['ansi_coverage']
    matched = coverage.get('matched', 0)
    total = coverage.get('total') or post['full_content'].count('\n') + 1
    with db:
        issue_records.resolve(db, site, board, source_index, aid)
        db.execute('DELETE FROM batch_line_retries WHERE site=? AND board=? AND aid=?', retry_key)
        if keep_previous:
            preserve_article_version(db, site, board, aid, post, 'candidate')
        if unchanged or keep_previous:
            db.execute('UPDATE articles SET source_index=coalesce(?,source_index) WHERE site=? AND board=? AND aid=?',
                       (source_index, site, board, aid))
        else:
            if existing and existing.get('full_content'):
                preserve_article_version(db, site, board, aid, existing, 'previous')
            if replacing_manual:
                post['replaces_manual'] = existing['manual_ansi']
            save_article(db, board, post, site=site, source_index=source_index, commit=False)
            if site=='CCNS' and verified and post.get('identity_kind')=='ccns_e_without_aid':
                # Retire the old v2.28.7 local key only after the same complete body was saved.
                old_rows=db.execute('SELECT aid,data FROM articles WHERE site=? AND board=? AND source_index=? AND aid<>?',
                                    (site,board,source_index,aid)).fetchall()
                for old_aid,old_data in old_rows:
                    previous=json.loads(old_data)
                    if (old_aid.startswith('CCNS-E-') and previous.get('identity_kind')=='ccns_e_without_aid'
                            and previous.get('full_content')==post['full_content']):
                        preserve_article_version(db,site,board,old_aid,previous,'previous')
                        db.execute('DELETE FROM articles WHERE site=? AND board=? AND aid=?',(site,board,old_aid))

        db.execute('DELETE FROM unavailable_articles WHERE site=? AND board=? AND (idx=? OR aid=?)',
                   (site, board, source_index, aid))
        retained_coverage = existing.get('ansi_coverage', {}) if keep_previous else coverage
        retained_complete = complete_capture(existing) if keep_previous else verified
        if retained_complete:
            db.execute('DELETE FROM color_line_checks WHERE site=? AND board=? AND aid=?', (site, board, aid))
        else:
            db.execute('''INSERT INTO color_line_checks VALUES(?,?,?,?,?,?)
                          ON CONFLICT(site,board,aid) DO UPDATE SET idx=coalesce(excluded.idx,idx),
                          matched=excluded.matched,total=excluded.total''',
                       (site, board, aid, source_index, retained_coverage.get('matched', 0),
                        retained_coverage.get('total') or total))
        if checkpoint:
            db.execute('INSERT OR IGNORE INTO batch_verified VALUES(?,?,?)', (site, board, aid))
            db.execute('DELETE FROM batch_unavailable WHERE site=? AND board=? AND idx=?',
                       (site, board, source_index))
    if unchanged:
        STATE['skipped'] += 1
        return 'unchanged', verified
    if keep_previous:
        STATE['kept_previous'] = STATE.get('kept_previous', 0) + 1
        STATE['ansi_review'] = STATE.get('ansi_review', 0) + 1
        show_issue(source_index, aid, f'保留舊備份；本次待查版本已另存歷史，配色對齊 {matched}／{total} 行')
        return 'kept_previous_color', verified
    if replacing_manual:
        STATE['manual_replaced'] = STATE.get('manual_replaced', 0) + 1
    STATE['saved'] += 1
    STATE['updated'] = STATE['saved']
    if not verified:
        STATE['ansi_review'] = STATE.get('ansi_review', 0) + 1
        show_issue(source_index, aid, f'已存正文，配色對齊 {matched}／{total} 行')
    return 'saved', verified


def sync_board_info_enabled(config):
    if config.get('mode') == 'info':return True
    if 'sync_board_info' in config:return bool(config['sync_board_info'])
    return any(bool(config.get(k)) for k in ('refresh_board_info','refresh_title','refresh_pins','capture_entrance'))


def refresh_board_info(session, db, site, board, job, *, snapshot=None, capture_only=False, update_title=True, update_pins=True):
    import board_metadata
    from PyPtt import command, lib_util
    STATE['message'] = '正在同步看板資訊…'
    if snapshot is None:
        snapshot = session.capture_board_metadata(board)
        if site=='CCNS':
            from board_sync import sync_list_rows
            def resolve_list_identity(index):
                STATE['message']=f'同步看板資訊：核對列表識別（第 {index} 篇）…'
                try:return session.get_post(board,index=index,query=True)
                except DownloadStopped:raise
                except Exception as exc:
                    job.error('list_identity',exc)
                    if not session.confirm_list(board):raise
                    return None
            stats=sync_list_rows(db,site,board,snapshot,check_stop=session.check_stop,resolve_identity=resolve_list_identity)
            STATE.update(board_info_updated=stats['updated'],board_info_matched=stats['matched'],board_info_blank=stats['station_blank'],board_info_unmatched=len(stats['unmatched']),board_info_missing=stats['missing_rows'])
            job.event('list_metadata_sync',**stats)
        board_metadata.save_selected(db,site,board,snapshot,update_title=update_title,update_pins=update_pins)
        STATE['board_info_error']=None
        job.event('board_metadata', title=snapshot['title'], pins=len(snapshot['pins']), complete=True,updated_title=update_title,updated_pins=update_pins)
    if capture_only or not update_pins:
        return snapshot
    if site == 'CCNS':
        for pin in snapshot['pins']:
            if stored_article(db,site,board,pin['aid']):continue
            if STOP.is_set():raise DownloadStopped()
            try:
                outcome, verified=download_article(session,db,site,board,pin['aid'],source_index=pin['index'])
                job.event('sticky_article',aid=pin['aid'],outcome=outcome,verified=verified)
            except BoardNavigationError as exc:
                if not session.recover_list_after_read_error(board):raise
                record_failure(db,site,board,pin['index'],str(exc),article=True,aid=pin['aid'])
                job.event('sticky_article',aid=pin['aid'],outcome='unreadable',reason=str(exc))
        return snapshot
    for pin in snapshot['pins']:
        if stored_article(db, site, board, pin['aid']): continue
        if STOP.is_set(): raise DownloadStopped()
        session._return_to_list()
        session.index_mode = False
        # Query by AID; index fields for starred rows can contain a date.
        session._query(lib_util.check_aid(pin['aid']) + command.enter)
        if session.selected.aid != pin['aid']: raise BoardNavigationError()
        original = session.selected
        from dataclasses import replace, is_dataclass
        if is_dataclass(original): session.selected = replace(original, index=0)
        elif hasattr(original, '_replace'): session.selected = original._replace(index=0)
        else: original.index = 0
        session.sticky_capture = True
        previous_mode = session.capture_mode
        try:
            try:
                outcome, verified = download_article(session, db, site, board, pin['aid'])
            except ArticleStalled:
                if session.view != 'list': raise
                session.capture_mode = 'line'
                session.wrapped_line_retry = True
                outcome, verified = download_article(session, db, site, board, pin['aid'])
            if outcome == 'saved': STATE['sticky_saved'] = STATE.get('sticky_saved', 0) + 1
            job.event('sticky_article', aid=pin['aid'], outcome=outcome, verified=verified)
        except ArticleStalled as exc:
            if session.view != 'list': raise
            record_failure(db, site, board, None, str(exc), article=True, aid=pin['aid'])
            job.event('sticky_article', aid=pin['aid'], outcome='unreadable', capture=getattr(exc,'capture_diagnostics',{}))
        finally:
            session.sticky_capture = False
            session.capture_mode = previous_mode
            session.wrapped_line_retry = False


def record_rate_limit(site, limit, job):
    RATE_LIMITS[site] = limit
    job.event('rate_limit', **limit)
    try:
        save_rate_limits(active_rate_limits(from_disk=True))
    except OSError as exc:
        job.error('save_rate_limit', exc)


def station_action(session, board, site, job, action, *, retry=None):
    try:
        return action()
    except (StationRateLimit, BoardTemporarilyClosed) as exc:
        # Only wait when the terminal itself recognized the prompt and saved its state.
        if session.notice is not exc:
            raise
        limited = isinstance(exc, StationRateLimit)
        if limited:
            record_rate_limit(site, exc.details, job)
            until = datetime.fromisoformat(exc.details['until'])
        else:
            until = datetime.now(TAIPEI) + timedelta(seconds=BOARD_RECHECK_SECONDS)
        kind = 'rate_limit' if limited else 'board_closed'
        phase = STATE.get('phase', 'prepare')
        label = '站方限速' if limited else '看板暫時關閉'
        STATE.update(phase='station_wait', wait_kind=kind, wait_until=until.isoformat(timespec='seconds'),
                     message=f'{label}，保留連線等到 {until:%m/%d %H:%M} 再確認一次。')
        job.event('station_wait', kind=kind, until=STATE['wait_until'])
        try:
            if not session.recover_notice(board, until, STOP):
                raise DownloadStopped()
        finally:
            STATE.update(phase=phase, wait_kind=None, wait_until=None)
        job.event('station_recovered', kind=kind)
        STATE['message'] = '站方畫面已恢復，正在接續原批次。'
        return (retry or action)()


def work(config):
    api = None
    session = None
    db = None
    idx = None
    aid = None
    job = None
    stage = 'prepare'
    stage_started = started = time.monotonic()
    article_started = None
    query_seconds = None
    result = 'done'
    info_only = config.get('mode') == 'info'
    info_changed = False
    cursor = None
    board = config['board']
    site = config['site']
    fresh_seconds = 0.0
    rest_count = 0
    rest_seconds = 0.0
    try:
        import PyPtt

        folder = Path(config['folder']).expanduser().resolve()
        STATE['folder'] = str(folder)
        db = database(folder)
        STATE['local_count'] = db.execute('SELECT count(*) FROM articles').fetchone()[0]
        job = JobLog()
        STATE['log_path'] = str(job.path)
        mode = config.get('mode', 'new')
        if config.get('aid') and mode not in ('test', 'info'):
            mode = 'single'
        if mode=='continue':
            from continuation import Cursor
            cursor=Cursor(db,site,board,'articles',task_id=config.get('continuation_id'))
            config.update(cursor.config)
            config['sync_board_info']=False
        capture_mode = (config.get('capture_mode') or 'line') if config.get('aid') else 'page'
        backup_mode = config.get('backup_mode', 'recheck')
        height = 24 if site == 'CCNS' else (FALLBACK_HEIGHT if config.get('aid') and config.get('short_terminal') else 100)
        if site == 'CCNS':
            capture_mode = 'ccns_page'
        all_articles = mode == 'new' and config.get('all_articles', False)
        selected_indices = config.get('selected_indices')
        sync_info=sync_board_info_enabled(config)
        job.event('start', version=APP_VERSION, site=site, board=board, capture_version=CAPTURE_VERSION,
                  mode=mode, requested_aid=config.get('aid') or None,
                  requested_start=config.get('start') if mode == 'new' else None,
                  requested_count=config.get('count') if mode == 'new' else None,
                  requested_direction=config.get('direction', 'newest') if mode == 'new' else None,
                  requested_capture_mode=capture_mode,
                  backup_mode=backup_mode if mode == 'new' else None,
                  all_articles=all_articles, selected_indices=selected_indices, terminal_height=height,
                  sync_board_info=sync_info,
                  local_count=STATE['local_count'], before_read_seconds=BEFORE_READ_SECONDS,
                  between_items_seconds=BETWEEN_ITEMS_SECONDS, min_command_seconds=MIN_COMMAND_INTERVAL,
                  line_down_seconds=LINE_DOWN_INTERVAL, page_down_seconds=PAGE_DOWN_INTERVAL,
                  items_before_rest=ITEMS_BEFORE_REST, rest_seconds=REST_SECONDS)
        stage = 'login'
        stage_started = time.monotonic()
        STATE['message'] = f'正在登入 {site}…'
        if site == 'CCNS':
            from ccns_session import CCNSSession
            def station_event(event,**details):
                job.event(event,**details)
                if event=='ccns_board_scan':
                    STATE.update(board_info_scanned=details['scanned'],board_info_total=details['total'],message=f"同步看板資訊：列表盤點 {details['scanned']}／{details['total']}")
            api = session = CCNSSession(event=station_event)
            height = 24
            session.capture_entrance = sync_info
        else:
            api = PyPtt.API(host=getattr(PyPtt.HOST, SITES[site]), log_level=PyPtt.LogLevel.SILENT,
                            check_update=False, verify_ssl=True, screen_height=height)
            session = BoardSession(api)
        session.capture_mode = 'ccns_page' if site == 'CCNS' else capture_mode
        session.prefer_line_at_uncertain_seam = mode != 'test'
        def check_stop():
            if STOP.is_set():
                raise DownloadStopped()
        session.check_stop = check_stop
        api.login(config.pop('user'), config.pop('password'), kick_other_session=False)
        job.event('login', seconds=round(time.monotonic() - stage_started, 3))
        def run_station(action, *, retry=None):
            return station_action(session, board, site, job, action, retry=retry)

        def query_article_index(index):
            try:
                return run_station(lambda: session.get_post(board,index=index,query=True))
            except BoardNavigationError as exc:
                if site!='CCNS' or not session.recover_list_after_read_error(board):
                    raise
                diagnostic=getattr(exc,'capture_diagnostics',{})
                reason=str(exc)
                job.event('ccns_query_recovered',index=index,error=type(exc).__name__,
                          reason=reason,capture=diagnostic,continued=True)
                return dict(index=index,query_error=reason,query_diagnostics=diagnostic)


        if STOP.is_set():
            result = 'stopped'
            STATE['message'] = '已中止。'
            return
        if sync_info:
            try:
                pages=run_station(lambda: session.capture_board_entrance(board))
                from screen_backup import save_entrance
                digest=save_entrance(db,site,board,pages)
                info_changed = True
                STATE['entrance_status']=session.entrance_status
                job.event('board_entrance',pages=len(pages),digest=digest,status=session.entrance_status)
            except DownloadStopped:raise
            except Exception as entrance_error:
                job.error('board_entrance',entrance_error)
                job.event('board_entrance_failed',reason=str(entrance_error),view=str(getattr(session,'view','unknown')),verified_list=bool(session.confirm_list(board)),diagnostic=getattr(entrance_error,'entrance_diagnostics',None))
                STATE['entrance_status']='failed'
                if not session.confirm_list(board):raise
        board_snapshot = None
        if mode != 'test' and sync_info:
            stage = 'board_metadata'
            stage_started = time.monotonic()
            STATE.update(phase='board_info',message='正在同步看板資訊：列表盤點…')
            try:
                board_snapshot = run_station(lambda: refresh_board_info(session, db, site, board, job, capture_only=True))
                info_changed = True
            except DownloadStopped:
                raise
            except Exception as metadata_error:
                job.error('board_metadata', metadata_error)
                job.event('board_metadata_failure',reason=str(metadata_error),capture=getattr(metadata_error,'capture_diagnostics',None))
                STATE['board_info_error'] = type(metadata_error).__name__
                # Continue only from a verified list; never send article keys blindly.
                if not session.confirm_list(board): raise
        if info_only:
            if STATE.get('entrance_status') == 'failed' or STATE.get('board_info_error'):
                result = 'pending'
                STATE['message'] = '看板資訊更新未完成，已保留取得的資料；未下載文章正文。'
            else:
                STATE['message'] = '看板資訊更新完成（標題、置底清單、進版畫面）；未下載文章正文。'
            job.event('board_info_only', complete=result == 'done', article_bodies_downloaded=0)
            return
        if config.get('aid'):
            STATE.update(phase='download', scanned=0, batch_total=1)
            aid = config['aid']
            stage = 'read_article'
            article_started = stage_started = time.monotonic()
            STATE['message'] = f'正在讀取 {board} #{aid}…'
            try:
                outcome, _ = run_station(lambda: download_article(
                    session, db, site, board, aid, existing=stored_article(db, site, board, aid)))
            except (ArticleReadError, ArticleStalled) as exc:
                result = 'pending'
                STATE.update(scanned=1, unresolved=1)
                show_issue(None, aid, str(exc))
                job.event('article', aid=aid, outcome='unreadable', reason=str(exc),
                          capture=getattr(exc, 'capture_diagnostics', STATE.get('ansi_diagnostics')),
                          stalled_line=getattr(exc, 'line', None), seconds=round(time.monotonic() - article_started, 3))
                STATE['message'] = f'指定文章待查（AID {aid}）：{exc}。'
                record_failure(db, site, board, None, str(exc), article=True, aid=aid)
                return
            job.event('article', aid=aid, outcome=outcome, coverage=STATE.get('ansi_coverage', {}),
                      capture=STATE['ansi_diagnostics'], seconds=round(time.monotonic() - article_started, 3))
            STATE['scanned'] = 1
            STATE['message'] = '指定文章處理完畢。'
            return
        stage = 'read_board_range'
        stage_started = time.monotonic()
        newest = run_station(lambda: session.get_newest_index(PyPtt.NewIndex.BOARD, board=board))
        board_query_seconds = round(time.monotonic() - stage_started, 3)
        pending = db.execute('''SELECT first_index,last_index,direction,backup_mode,selected_indices FROM batch_ranges
                                WHERE site=? AND board=? AND completed=0''', (site, board)).fetchone()
        resumed = pending is not None and not config.get('new_batch')
        if mode=='continue':
            start,original_end=cursor.config['first'],cursor.config['last']
            direction=cursor.config['direction'];backup_mode=cursor.config['backup_mode']
            selected_indices=cursor.config.get('selected_indices')
            if newest<original_end:raise BoardNavigationError('站上編號範圍已改變，請改用登入新下載確認範圍')
            end=original_end;expected_count=len(selected_indices) if selected_indices else end-start+1
            resumed=True
        elif resumed:
            start, original_end, direction, backup_mode, selected = pending
            selected_indices = json.loads(selected) if selected else None
            end = min(newest, original_end)
            expected_count = original_end - start + 1
        else:
            direction = config.get('direction', 'newest')
            if selected_indices:
                start, end = min(selected_indices), max(selected_indices)
                expected_count = len(selected_indices)
            else:
                expected_count = newest if all_articles else config['count']
                bounds = (1, newest) if all_articles else batch_bounds(newest, config['start'], expected_count, direction)
                start, end = bounds if bounds is not None else (1, 0)
            original_end = end
        if selected_indices:
            invalid = [index for index in selected_indices if index > newest]
            if invalid:
                result = 'pending' if resumed else 'failed'
                job.event('range', newest=newest, resumed=resumed, reason='selected_above_newest', invalid=invalid)
                shown = '、'.join(map(str, invalid[:5])) + ('等' if len(invalid) > 5 else '')
                STATE['message'] = f'指定編號 {shown} 超過站上最新編號 {newest}。請修正清單後再開始。'
                return
            expected_count = len(selected_indices)
        if start > end:
            result = 'pending' if resumed else 'failed'
            job.event('range', newest=newest, direction=direction, resumed=resumed,
                      planned_count=0, expected_count=expected_count, reason='no_range',
                      board_query_seconds=board_query_seconds)
            STATE['message'] = f'沒有可讀取的編號範圍，站上最新編號為 {newest}。'
            return
        stage = 'persist_batch'
        stage_started = time.monotonic()
        if mode=='new':
            if STOP.is_set():
                result='stopped'
                STATE['message']='已停止，保留原有接續紀錄。'
                return
            from continuation import Cursor
            cursor=Cursor(db,site,board,'articles',dict(first=start,last=original_end,direction=direction,backup_mode=backup_mode,selected_indices=selected_indices,capture_mode=session.capture_mode),replace_id=config.get('replace_continuation_id'))
        with db:
            if not resumed:
                db.execute('DELETE FROM batch_verified WHERE site=? AND board=?', (site, board))
                db.execute('DELETE FROM batch_unavailable WHERE site=? AND board=?', (site, board))
            db.execute('''INSERT OR REPLACE INTO batch_ranges
                          (site,board,first_index,last_index,direction,capture_mode,backup_mode,selected_indices)
                          VALUES(?,?,?,?,?,?,?,?)''', (site, board, start, original_end, direction,
                                                      session.capture_mode, backup_mode,
                                                      json.dumps(selected_indices) if selected_indices else None))
        indices = selected_indices or (range(end, start - 1, -1) if direction == 'newest' else range(start, end + 1))
        planned_count = len(indices)
        resume_position=cursor.progress.get('position',0) if mode=='continue' else 0
        if mode=='continue' and resume_position and not (cursor.progress.get('anchor') or {}).get('aid'):
            raise BoardNavigationError('舊進度沒有可核對的文章身分，請以登入新下載補齊備份')
        if mode=='continue' and cursor.progress.get('anchor'):
            anchor=cursor.progress['anchor'];check=query_article_index(anchor['index'])
            if (anchor.get('aid') and check.get('aid')!=anchor['aid']) or (check.get('index') not in (None,anchor['index'])):
                raise BoardNavigationError('接續定位的文章身分已改變，請改用登入新下載')
            job.event('continuation_anchor',index=anchor['index'],matched=True)
        if cursor and resume_position>=planned_count:
            cursor.finish();STATE['message']='原任務範圍已處理完畢；失敗項仍保留待查。';return
        job.event('range', start=start, end=end, direction=direction, resumed=resumed,
                  capture_mode=session.capture_mode, backup_mode=backup_mode,
                  newest=newest, first_scan=indices[0], last_scan=indices[-1], planned_count=planned_count,
                  expected_count=expected_count, clipped_count=expected_count - planned_count,
                  saved_end=original_end, board_query_seconds=board_query_seconds, selected_indices=selected_indices)
        STATE.update(phase='download', batch_start=start, batch_end=end, scanned=0, batch_total=planned_count,
                     direction=direction, resumed=resumed, site=site, board=board, selected_indices=selected_indices)
        checkpoints = resume_checkpoints(db, site, board) if resumed and mode!='continue' else {}
        deferred_failures = repeated_read_failures(db, site, board, job.path.parent) if resumed and mode!='continue' else {}
        deferred_open = 0
        checked_until = skip_until = items_since_rest = 0
        if mode=='continue':STATE['scanned']=resume_position
        for position, idx in enumerate(indices):
            if position<resume_position:continue
            if STOP.is_set():
                result = 'stopped'
                STATE['message'] = '已停止；已完成的文章已保存。'
                break
            if position < skip_until:
                continue
            if items_since_rest >= ITEMS_BEFORE_REST:
                stage = 'pacing_rest'
                stage_started = time.monotonic()
                STATE['message'] = f'已處理 {items_since_rest} 筆，休息 {REST_SECONDS} 秒後自動繼續。'
                job.event('pacing_rest', next_index=idx, scanned=STATE['scanned'],
                          scheduled_seconds=REST_SECONDS, operations=dict(session.operations))
                interrupted = STOP.wait(REST_SECONDS)
                rest_count += 1
                rest_seconds += time.monotonic() - stage_started
                items_since_rest = 0
                if interrupted:
                    result = 'stopped'
                    STATE['message'] = '已中止。下次登入同一看板會接回這批。'
                    break
            if position >= checked_until and idx in checkpoints:
                checked_until = position + 1
                while (not selected_indices and checked_until < len(indices)
                       and indices[checked_until] in checkpoints):
                    checked_until += 1
                anchor_index = indices[checked_until - 1]
                anchor_aid, status = checkpoints[anchor_index]
                stage = 'resume_anchor'
                stage_started = time.monotonic()
                aid = anchor_aid
                idx = anchor_index
                anchor = query_article_index(anchor_index)
                idx = indices[position]
                matches_aid = anchor.get('aid') == anchor_aid and anchor.get('index') in (None, anchor_index)
                if status == 'deleted':
                    matched = confirmed_deleted(session, anchor, anchor_index)
                else:
                    matched = matches_aid and bool(anchor.get('is_lock')) == (status == 'locked')
                candidates = checked_until - position
                job.event('resume_anchor', index=anchor_index, aid=anchor_aid, matched=matched,
                          candidates=candidates, status=status)
                if matched:
                    skipped = sum(checkpoints[index][1] != 'saved' for index in indices[position:checked_until])
                    STATE['scanned'] += candidates
                    STATE['resumed_verified'] = STATE.get('resumed_verified', 0) + candidates - skipped
                    STATE['unavailable'] = STATE.get('unavailable', 0) + skipped
                    skip_until = checked_until
                    continue
            order_label = '依輸入順序' if selected_indices else DIRECTIONS[direction]
            STATE['message'] = f'正在讀取編號 {idx}（{order_label} · {CAPTURE_MODES[session.capture_mode]}）'
            article_started = stage_started = time.monotonic()
            query_seconds = None
            body_seconds = None
            details = {}
            added = False
            stage = 'query_article'
            aid = None
            query = query_article_index(idx)
            query_seconds = round(time.monotonic() - stage_started, 3)
            aid = query.get('aid')
            if mode=='continue' and position==resume_position and cursor.progress.get('active'):
                active=cursor.progress['active']
                if active['index']!=idx or (active.get('aid') and active['aid']!=aid):raise BoardNavigationError('未完成文章身分已變動，請改用登入新下載')
            if cursor:cursor.update(active=dict(index=idx,aid=aid))
            query_index = query.get('index')
            wrong_index = bool(query_index and query_index != idx)
            existing = stored_article(db, site, board, aid) if aid and not wrong_index else None
            if site == 'CCNS' and existing and 'ccns_sticky' in query:
                existing['ccns_sticky'] = query['ccns_sticky']
                existing['push_number'] = query.get('push_number')
                with db:
                    db.execute('UPDATE articles SET data=? WHERE site=? AND board=? AND aid=?',
                               (json.dumps(existing,ensure_ascii=False),site,board,aid))
            locked = not wrong_index and query.get('is_lock') and (aid or query_index == idx)
            if confirmed_deleted(session, query, idx) or locked:
                status = 'locked' if locked else 'deleted'
                note_unavailable(db, site, board, idx, aid, status, checkpoint=True)
                outcome = status
            elif not aid or wrong_index:
                reason = '站方回傳的編號與要求不符' if wrong_index else query.get('query_error','未取得 AID')
                record_failure(db, site, board, idx, f'查詢文章：{reason}', article=True)
                STATE['unresolved'] += 1
                show_issue(idx, aid, reason, notify=True, stage='查詢文章', continues=True)
                outcome = 'wrong_index' if wrong_index else 'no_aid'
                details['reason'] = reason
                if query.get('query_diagnostics'):details['capture']=query['query_diagnostics']
            elif existing and ((backup_mode == 'fill' and existing.get('full_content')) or mode!='continue' and db.execute(
                    'SELECT 1 FROM batch_verified WHERE site=? AND board=? AND aid=?', (site, board, aid)).fetchone()):
                with db:
                    if backup_mode == 'recheck':
                        issue_records.resolve(db, site, board, idx, aid)
                    elif query_index == idx:
                        issue_records.resolve_index_query(db, site, board, idx)
                    db.execute('UPDATE articles SET source_index=? WHERE site=? AND board=? AND aid=?',
                               (idx, site, board, aid))
                    db.execute('INSERT OR IGNORE INTO batch_verified VALUES(?,?,?)', (site, board, aid))
                    db.execute('DELETE FROM unavailable_articles WHERE site=? AND board=? AND (idx=? OR aid=?)',
                               (site, board, idx, aid))
                    db.execute('DELETE FROM batch_unavailable WHERE site=? AND board=? AND idx=?',
                               (site, board, idx))
                if backup_mode == 'fill':
                    STATE['reused_local'] = STATE.get('reused_local', 0) + 1
                    outcome = 'reused_local'
                    if existing.get('manual_ansi'):
                        details['manual_backup'] = True
                        details['read_performed'] = False
                        STATE['message'] = f'編號 {idx}：沿用人工正文，本次未執行自動讀取'
                else:
                    STATE['resumed_verified'] = STATE.get('resumed_verified', 0) + 1
                    outcome = 'verified_earlier_in_batch'
            elif query_index == idx and (idx, aid) in deferred_failures:
                phase = deferred_failures[idx, aid]
                reason = '多次讀取中斷，保留待查供單篇重試'
                deferred_open += 1
                STATE['unresolved'] += 1
                show_issue(idx, aid, reason, notify=True, stage=phase, continues=True)
                outcome = 'deferred_open_failure' if phase == OPEN_SCREEN_PHASE else 'deferred_read_failure'
                details['reason'] = reason
            else:
                if STOP.wait(BEFORE_READ_SECONDS):
                    result = 'stopped'
                    STATE['message'] = '已停止；已完成的文章已保存。'
                    job.event('article', index=idx, aid=aid, outcome='stopped_before_read',
                              query_seconds=query_seconds, seconds=round(time.monotonic() - article_started, 3))
                    break
                stage = 'read_article'
                stage_started = time.monotonic()
                def read_article():
                    return download_article(session, db, site, board, aid, source_index=idx,
                                            existing=existing, checkpoint=True)

                def retry_article():
                    current = session.get_post(board, index=idx, query=True)
                    if current.get('aid') != aid:
                        raise ArticleReadError('恢復後文章代碼已變動，保留待查')
                    return read_article()

                try:
                    outcome, _ = run_station(read_article, retry=retry_article)
                except (ArticleReadError, ArticleStalled, BoardNavigationError) as exc:
                    if isinstance(exc, BoardNavigationError):
                        if not session.recover_list_after_read_error(board):
                            raise
                        if session.retry_height is not None:
                            session._restore_height()
                        reason = '讀取文章時無法核對終端畫面，已確認回到看板列表'
                    else:
                        reason = str(exc)
                    record_failure(db, site, board, idx, f'讀取正文：{reason}', article=True, aid=aid)
                    STATE['unresolved'] += 1
                    show_issue(idx, aid, reason, notify=True, stage='讀取正文', continues=True)
                    outcome = 'unreadable'
                    details.update(reason=reason, capture=getattr(exc, 'capture_diagnostics',
                                                                     STATE.get('ansi_diagnostics')))
                    if isinstance(exc, ArticleStalled):
                        details['stalled_line'] = exc.line
                else:
                    details.update(coverage=STATE.get('ansi_coverage', {}), capture=STATE['ansi_diagnostics'])
                    added = outcome != 'diagnostic_saved'
                body_seconds = round(time.monotonic() - stage_started, 3)
            if cursor:cursor.update(position=position+1,active=None,anchor=dict(index=idx,aid=aid) if aid else cursor.progress.get('anchor'))
            STATE['scanned'] += 1
            items_since_rest += 1
            job.event('article', index=idx, aid=aid, outcome=outcome, position=STATE['scanned'],
                      returned_index=query_index, had_backup=existing is not None,
                      query_seconds=query_seconds, body_seconds=body_seconds,
                      seconds=round(time.monotonic() - article_started, 3), **details)
            interrupted = STOP.wait(BETWEEN_ITEMS_SECONDS)
            if added and not interrupted:
                fresh_seconds += time.monotonic() - article_started
                STATE['timed_samples'] += 1
                STATE['seconds_per_article'] = round(fresh_seconds / STATE['timed_samples'], 1)
            STATE['elapsed'] = round(time.monotonic() - started)
            if interrupted and STATE['scanned'] < STATE['batch_total']:
                result = 'stopped'
                STATE['message'] = '已停止。下次登入同一看板會接回這批。'
                break
        else:
            if cursor:cursor.finish()
            if STATE['unresolved'] > deferred_open:
                result = 'pending'
                STATE['message'] = '已掃完範圍，仍有文章待查。可登入續傳。'
            else:
                stage = 'complete_batch'
                stage_started = time.monotonic()
                with db:
                    db.execute('UPDATE batch_ranges SET completed=1 WHERE site=? AND board=?', (site, board))
                STATE['message'] = (f'本次範圍處理完畢，{deferred_open} 篇讀取待查。可用「單篇測試修正」重試。'
                                    if deferred_open else '本次範圍處理完畢。')
        if mode=='continue' and result in ('done','pending'):
            STATE['message']+=' 先前已處理的待查項目未重試，可另行填入待查後登入新下載。'
        if sync_info and result not in ('stopped', 'failed', 'disconnected') and not STOP.is_set():
            stage = 'board_metadata'
            stage_started = time.monotonic()
            try:
                refresh_board_info(session, db, site, board, job, snapshot=board_snapshot)
            except DownloadStopped:
                raise
            except Exception as metadata_error:
                job.error('board_metadata', metadata_error)
                job.event('board_metadata_failure',reason=str(metadata_error),capture=getattr(metadata_error,'capture_diagnostics',None))
                STATE['board_info_error'] = type(metadata_error).__name__
                STATE['message'] += '\n看板資訊或置底更新未完成，既有正文保留。'
    except DownloadStopped:
        result = 'stopped'
        STATE['message'] = '已中止，已完成的進度已保存。'
    except Exception as exc:
        # Never echo exception text: libraries may include screen/account data.
        name = type(exc).__name__
        result = 'disconnected' if name == 'ConnectionClosed' else 'failed'
        if job:
            job.error(stage, exc, index=idx, aid=aid)
            job.event('stage_failed', stage=stage, seconds=round(time.monotonic() - stage_started, 3))
            if article_started is not None and stage in ('query_article', 'read_article'):
                job.event('article', index=idx, aid=aid, outcome='interrupted',
                          stage=stage, error=name, query_seconds=query_seconds,
                          seconds=round(time.monotonic() - article_started, 3),
                          capture=getattr(exc, 'capture_diagnostics', None))
        detail = str(exc) if isinstance(exc, ArticleReadError) else {
            'ConnectionClosed': '等網路恢復後，重新登入同一看板即可接續。',
            'CCNSError': 'CCNS 畫面尚未通過辨識或接合核對，請提供本次 log 及文章診斷。',
            'BoardNavigationError': '終端位置無法確認，已停止送鍵。原批次可稍後續傳。',
            'BridgeNavigationError': '逐頁接縫後終端位置無法確認，已停止送鍵。登入續傳會對這篇改用逐行。',
            'BoardTemporarilyClosed': '看板仍暫時關閉，已保留進度。',
            'TwoFactorAuthRequired': '此版尚未支援輸入二階段驗證碼。',
        }.get(name, '請查看程式 log 資料夾內的診斷紀錄。')
        if site == 'CCNS':
            from ccns_session import CCNSError
            if isinstance(exc, CCNSError):
                phase = {'main': '已登入，停在主選單／進板操作。',
                         'list': '已登入並進入看板，停在列表定位或查詢。',
                         'query': '已登入並進入看板，停在文章資訊查詢。',
                         'article': '已登入並進入看板，停在正文讀取核對。'}.get(getattr(session,'view',None),'登入流程尚未完成。')
                detail = phase + str(exc)
        if isinstance(exc, StationRateLimit) or name == 'UseTooManyResources':
            result = 'rate_limited'
            limit = exc.details if isinstance(exc, StationRateLimit) else detect_rate_limit('程式耗用過多')
            if job:
                record_rate_limit(site, limit, job)
            until = datetime.fromisoformat(limit['until']).strftime('%m/%d %H:%M')
            detail = f'已保留批次並停止送鍵。最早可在 {until} 後手動續傳。'
        if name == 'NoSuchBoard' and api is not None:
            try:
                diagnostic = board_screen_diagnostic(api)
            except Exception as diagnostic_error:
                if job:
                    job.error('board_diagnostic', diagnostic_error)
                diagnostic = {}
            if job:
                job.event('board_diagnostic', stage=stage, **diagnostic)
            detail = {
                'article_list': '收到類似文章列表的畫面，但 SDK 未能完成看板辨識。請手動確認看板可讀。',
                'access_notice': '終端出現看板進入限制提示，請用同一帳號手動確認站方訊息。',
                'missing_board_notice': '終端出現找不到看板的提示，請確認站台、板名及閱讀權限。',
            }.get(diagnostic.get('screen_kind'),
                  '已登入，但未能辨識看板畫面。請用同一帳號手動確認能否進板，再按登入續傳。')
        STATE['message'] = f'站方限速。{detail}' if result == 'rate_limited' else f'已停止：{name}。{detail}'
        phase = None
        if stage in ('query_article', 'read_article') and (idx is not None or aid):
            article = ' · '.join(part for part in (f'第 {idx} 篇' if idx is not None else '',
                                                   f'AID {aid}' if aid else '') if part)
            phase = '查詢文章' if stage == 'query_article' else '讀取正文'
            diagnostics = getattr(exc, 'capture_diagnostics', {})
            if stage == 'read_article' and diagnostics.get('open_screen_unrecognized'):
                phase = OPEN_SCREEN_PHASE
            STATE['message'] += f'\n{article} · {phase}'
            if result == 'failed':
                show_issue(idx, aid, detail, stage=phase)
        if db:
            try:
                reason = f'{phase} · {name}：{detail}' if phase else f'{name}：{detail}'
                record_failure(db, site, board, idx, reason,
                               article=stage in ('query_article', 'read_article'), aid=aid)
            except sqlite3.Error:
                STATE['message'] += ' 無法寫入失敗紀錄。'
    finally:
        config.clear()
        if db:
            STATE['archive_pending_color'] = db.execute(
                'SELECT count(*) FROM color_line_checks WHERE site=? AND board=?', (site, board)).fetchone()[0]
        if api:
            logout_started = time.monotonic()
            logout_error = None
            try:
                api.connect_core.close()
            except Exception as exc:
                logout_error = type(exc).__name__
            if job:
                job.event('logout', method='transport_close',
                          seconds=round(time.monotonic() - logout_started, 3), error=logout_error)
        if db:
            if ((info_only and info_changed) or any(STATE.get(key) for key in ('saved', 'skipped', 'resumed_verified', 'reused_local',
                                               'kept_previous', 'unavailable', 'unresolved'))
                    or db.execute('SELECT 1 FROM article_issues LIMIT 1').fetchone()):
                message = STATE['message']
                STATE['message'] = '正在建立離線頁面…'
                export_started = time.monotonic()
                try:
                    count = publish_archive(db, folder, job=job)
                    if job:
                        job.event('export', seconds=round(time.monotonic() - export_started, 3), html_count=count,
                                  html_written=STATE['html_written'], article_pages_rendered=STATE['html_rendered'])
                    STATE['message'] = message
                except Exception as exc:
                    if result == 'done':
                        result = 'failed'
                    STATE['message'] = f'{message}\n建立離線頁面失敗：{type(exc).__name__}。可使用「離線內容重整」。'
                    if job:
                        job.error('export', exc)
                        job.event('stage_failed', stage='export', seconds=round(time.monotonic() - export_started, 3))
            db.close()
        STATE['elapsed'] = round(time.monotonic() - started)
        if job:
            if session:
                job.event('terminal_operations', **dict(session.operations))
            job.event('finish', elapsed=STATE['elapsed'], local_count=STATE.get('local_count'),
                      scanned=STATE.get('scanned', 0), updated=STATE.get('updated', 0),
                      planned_count=STATE.get('batch_total', 0),
                      remaining_scan=STATE.get('batch_total', 0) - STATE.get('scanned', 0),
                      pending_color=STATE.get('ansi_review', 0),
                      archive_pending_color=STATE.get('archive_pending_color'), timed_samples=STATE.get('timed_samples', 0),
                      rest_count=rest_count, rest_seconds=round(rest_seconds, 3),
                      average_seconds=STATE.get('seconds_per_article'),
                      saved=STATE['saved'], unchanged=STATE['skipped'],
                      reused_local=STATE.get('reused_local', 0),
                      resumed=STATE.get('resumed_verified', 0), unresolved=STATE['unresolved'],
                      unavailable=STATE.get('unavailable', 0), kept_previous=STATE.get('kept_previous', 0),
                      diagnostic_saved=STATE.get('diagnostic_saved',0), manual_replaced=STATE.get('manual_replaced', 0), sticky_saved=STATE.get('sticky_saved',0),
                      exported=STATE.get('exported', 0), result=result)
        STATE.update(running=False, phase='done', result=result)

class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def reply(self, code, body, kind='application/json'):
        data = body.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type',kind+'; charset=utf-8')
        self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Referrer-Policy','no-referrer')
        if kind == 'text/html':
            self.send_header('Content-Security-Policy', "connect-src 'self'; form-action 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(data)
    def do_GET(self):
        if self.headers.get('Host') != f'127.0.0.1:{self.server.server_port}':
            return self.reply(403,'{}')
        if self.path in ('/', '/index.html'):
            html = (ROOT/'web.html').read_text(encoding='utf-8')
            return self.reply(200, html.replace('__TOKEN__', TOKEN).replace('__APP_VERSION__', APP_VERSION), 'text/html')
        if self.path in ('/downloader-guide.html', '/ReadMe.html', '/help.html'):
            return self.reply(200, (ROOT / 'downloader-guide.html').read_text(encoding='utf-8'), 'text/html')
        if self.path == '/status' or self.path.startswith('/status?'):
            from urllib.parse import urlsplit,parse_qs
            snapshot=dict(STATE)
            query=parse_qs(urlsplit(self.path).query)
            known=query.get('digest',[''])[0]
            revision=str(snapshot.get('task_id',''))+':'+str(snapshot.get('digest_revision',''))
            delta=snapshot.pop('digest_tree_delta',None)
            if query.get('tree')==['1']:
                use_delta=bool(known and delta and known==delta['base'] and revision.startswith(known.rsplit(':',1)[0]+':'))
                return self.reply(200,json.dumps(dict(task_id=snapshot.get('task_id'),
                    digest_revision=snapshot.get('digest_revision'),digest_context=snapshot.get('digest_context'),
                    digest_delta=delta if use_delta else None,
                    digest_nodes=snapshot.get('digest_nodes') if known!=revision and not use_delta else None),ensure_ascii=False))
            if query.get('summary')==['1'] or known and known==revision:snapshot.pop('digest_nodes',None)
            return self.reply(200,json.dumps({**snapshot, 'version': APP_VERSION, 'source_version': source_version(), 'rate_limits': active_rate_limits()},ensure_ascii=False))
        if self.path == '/preferences':
            return self.reply(200,json.dumps(load_preferences(),ensure_ascii=False))
        reader = re.fullmatch(
            r'/reader/([A-Za-z0-9_-]+)/(index\.html|ReadMe\.html|help\.html|search-data\.js|(?:articles|digest)/[0-9a-f]{64}\.html|digest/[0-9a-f]{64}\.js)',
            self.path.split('?',1)[0])
        if reader and reader[1] in READERS:
            folder = READERS[reader[1]]
            path = (folder / reader[2]).resolve()
            if path.is_relative_to(folder) and path.is_file():
                kind = 'text/javascript' if path.suffix == '.js' else 'text/html'
                content=path.read_text(encoding='utf-8')
                if reader[2]=='index.html':
                    import archive_output,sys
                    content=archive_output.portal_for_http(sys.modules[__name__],folder,content)
                return self.reply(200,content,kind)
        self.reply(404,'{}')
    def do_POST(self):
        expected=f'http://127.0.0.1:{self.server.server_port}'
        if self.headers.get('Origin') != expected or self.headers.get('X-Token') != TOKEN:
            return self.reply(403,'{}')
        try:
            size=int(self.headers.get('Content-Length','0'))
            limit = 6 * 1024 * 1024 if self.path in ('/repair-preview', '/repair-import') else 1024 * 1024 if self.path=='/digest/start' else 16384
            if not 0 <= size <= limit: raise ValueError()
            data=json.loads(self.rfile.read(size) or b'{}')
            if not isinstance(data, dict):
                raise ValueError()
            if self.path=='/continuation':
                import continuation
                site,board=data.get('site'),data.get('board','')
                if site not in SITES or not valid_board(site,board):raise ValueError()
                kind=data.get('content_kind','articles')
                if kind not in ('articles','digest'):raise ValueError()
                root=Path(data['folder']).expanduser()
                if not root.is_absolute():raise ValueError()
                folder=archive_destination(root.resolve(),site,board)
                tasks=continuation.pending_all(folder,site,board,kind)
                return self.reply(200,json.dumps(dict(pending=tasks[0] if tasks else None,tasks=tasks,reason='' if tasks else '沒有可接續的下載。'),ensure_ascii=False))
            if self.path=='/output':
                import archive_output,sys
                return archive_output.handle(sys.modules[__name__],self,data)
            if self.path in ('/digest/start','/digest/tree','/digest/annotate'):
                import digest_jobs,sys
                return digest_jobs.handle(sys.modules[__name__],self,data)
            if self.path == '/preferences':
                save_preferences(data)
                return self.reply(200,'{}')
            if self.path == '/shutdown':
                with LOCK:
                    if STATE['running']:return self.reply(409,json.dumps({'error':'請先停止任務並等候離線頁面建立完成'}))
                    STOP.set()
                    STATE['running']=True
                    STATE['message']='程式正在結束'
                    self.reply(200,'{}')
                    threading.Thread(target=self.server.shutdown,daemon=True).start()
                return
            if self.path == '/stop':
                STOP.set()
                return self.reply(200,'{}')
            if self.path in ('/repair-targets', '/repair-preview', '/repair-import'):
                try:
                    if self.path == '/repair-targets':
                        if data.get('content_kind')=='digest':
                            from manual_archive import digest_import_targets
                            return self.reply(200,json.dumps(dict(targets=digest_import_targets(repair_root(data['root']))),ensure_ascii=False))
                        aid = data.get('aid', '').strip().removeprefix('#')
                        if aid and not re.fullmatch(r'[A-Za-z0-9_-]{8}', aid):
                            raise ValueError('請輸入 8 碼 AID，或留空顯示全部')
                        result = {'targets': repair_targets(repair_root(data['root']), aid)}
                    else:
                        result = repair_article(data, commit=self.path == '/repair-import')
                    if result is None:
                        return self.reply(409, json.dumps({'error': '請等目前的備份或重整完成再匯入'}))
                    return self.reply(200, json.dumps(result, ensure_ascii=False))
                except ValueError as exc:
                    return self.reply(400, json.dumps({'error': str(exc)}, ensure_ascii=False))
            if self.path not in ('/start', '/export', '/pending'):
                return self.reply(404,'{}')
            site, board = data.get('site'), data.get('board', '')
            if site not in SITES or not valid_board(site, board):
                raise ValueError()
            mode = data.get('mode', 'new') if self.path == '/start' else None
            if mode != 'test':
                folder = Path(data['folder']).expanduser()
                if not folder.is_absolute():
                    raise ValueError()
                folder = folder.resolve()
                if folder.name.casefold() == f'{site}_{board}'.casefold() and not (folder / 'articles.sqlite3').exists():
                    folder = folder.parent
                folder = archive_destination(folder, site, board)
            if self.path == '/pending':
                return self.reply(200, json.dumps({'folder': str(folder), 'pending': find_pending_range(
                    folder, site, board, with_progress=True)}))
            if self.path == '/start':
                if mode not in ('new', 'resume', 'test', 'info', 'continue'):
                    raise ValueError()
                if mode=='continue':
                    import continuation
                    task_id=data.get('continuation_id')
                    saved=continuation.pending(folder,site,board,'articles',task_id) if task_id else None
                    if not saved:return self.reply(409,json.dumps({'error':'接續任務已變動，請重新查詢。'},ensure_ascii=False))
                    data['backup_mode']=saved['config']['backup_mode']
                    data['sync_board_info']=False
                aid = ''
                if mode == 'test':
                    aid = data['aid'].strip().removeprefix('#') if isinstance(data['aid'], str) else ''
                    if not re.fullmatch(r'[A-Za-z0-9_-]{8}', aid):
                        raise ValueError()
                data['sync_board_info']=sync_board_info_enabled(data)
                data['aid'] = aid
                data['new_batch'] = mode == 'new'
                data['short_terminal'] = bool(aid) and data.get('short_terminal') == 'on'
                if site == 'CCNS':
                    data['short_terminal'] = bool(aid)
                    data['capture_mode'] = 'page'
                if mode == 'test':
                    capture_mode = data.get('capture_mode') or 'line'
                    if capture_mode not in ('line', 'page'):
                        raise ValueError()
                    data['capture_mode'] = capture_mode
                    folder = test_destination(site, board, aid, capture_mode, data['short_terminal'])
                data['folder'] = str(folder)
                data.pop('selected_indices', None)
                data['all_articles'] = mode == 'new' and data.get('all_articles') == 'on'
                if mode == 'new':
                    data['backup_mode'] = data.get('backup_mode', 'fill')
                    if data['backup_mode'] not in BACKUP_MODES:
                        raise ValueError()
                    data['direction'] = data.get('direction', 'newest')
                    if data['direction'] not in DIRECTIONS:
                        raise ValueError()
                    if data['all_articles']:
                        data['count'] = data['start'] = None
                    else:
                        try:
                            start = parse_start_input(data.get('start'))
                        except ValueError as exc:
                            return self.reply(400, json.dumps({'error': str(exc)}, ensure_ascii=False))
                        if isinstance(start, list):
                            data.update(start=None, count=None, direction='newest', selected_indices=start)
                        else:
                            data.pop('selected_indices', None)
                            data['start'] = start
                            data['count'] = int(data['count'])
                            if not 1 <= data['count'] <= 10000:
                                raise ValueError()
                if not all(isinstance(data[key], str) and data[key] for key in ('user', 'password')):
                    raise ValueError()
                target, args = work, (data,)
            else:
                target, args = export_existing, (folder, 'digest' if data.get('content_kind')=='digest' else 'articles', site, board)
            with LOCK:
                if STATE['running']: return self.reply(409,'{}')
                if self.path == '/start':
                    limit = active_rate_limits(from_disk=True).get(site)
                    if limit:
                        RATE_LIMITS[site] = limit
                        return self.reply(429, json.dumps({'rate_limit': limit}))
                if self.path == '/start' and mode == 'resume' and not find_pending_range(folder, site, board):
                    return self.reply(409, '{"no_pending": true}')
                if self.path=='/start' and mode=='new':
                    import continuation
                    tasks=continuation.pending_all(folder,site,board,'articles')
                    replace_id=data.get('replace_continuation_id')
                    error=continuation.creation_error(tasks,replace_id)
                    if error:return self.reply(409,json.dumps(dict(error=error,replace_tasks=tasks if replace_id is None else None),ensure_ascii=False))
                STATE.update(running=True, message='正在啟動…', saved=0, skipped=0,
                             unresolved=0, timed_samples=0, seconds_per_article=None, elapsed=0,
                             ansi_samples=0, ansi_colored=0, ansi_coverage={}, ansi_review=0, archive_pending_color=None, resumed=False, scanned=0,
                             batch_total=0, batch_start=None, batch_end=None, direction=None, phase='prepare', selected_indices=None,
                             exported=0, export_total=0, index_path=None, index_url=None, log_path=None,
                             resumed_verified=0, local_count=None, updated=0, issues=[], folder=str(folder),
                             unavailable=0, kept_previous=0, entrance_status=None, board_info_error=None,board_info_scanned=0,board_info_total=0,board_info_updated=None,board_info_matched=None,board_info_blank=None,board_info_unmatched=None,board_info_missing=None, sticky_saved=0, reused_local=0, html_written=0,
                             result=None, wait_kind=None, wait_until=None,
                             manual_replaced=0, facsimile_saved=0, diagnostic_saved=0, task_id=secrets.token_urlsafe(12),
                             content_kind=None,digest_progress={},digest_offline_items=0,
                             operation=('test' if mode == 'test' else 'board_info' if mode == 'info' else 'download') if self.path == '/start' else ('digest' if data.get('content_kind')=='digest' else 'export'))
                STOP.clear()
                threading.Thread(target=target,args=args,daemon=True).start()
            self.reply(200,json.dumps({'folder': str(folder)}))
        except (ValueError,KeyError,TypeError,sqlite3.Error,OSError): self.reply(400,'{}')

class LocalHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = not hasattr(socket, 'SO_EXCLUSIVEADDRUSE')

    def server_bind(self):
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def create_server():
    # Browsers remember notification permission per origin, including the port.
    try:
        return LocalHTTPServer(('127.0.0.1', LOCAL_PORT), Handler)
    except OSError as exc:
        if exc.errno not in (errno.EADDRINUSE, errno.EACCES) and getattr(exc, 'winerror', None) not in (10048, 10013):
            raise
        return LocalHTTPServer(('127.0.0.1', 0), Handler)


def source_version():
    try:
        match=re.search(r"^APP_VERSION = '([^']+)'",Path(__file__).read_text(encoding='utf-8'),re.M)
        return match[1] if match else APP_VERSION
    except OSError:return APP_VERSION


def existing_runtime_version(url):
    from urllib.request import urlopen
    try:
        with urlopen(url+'/',timeout=2) as response:html=response.read().decode('utf-8')
        match=re.search(r'<span class="version">([^<]+)</span>',html)
        return match[1] if match else '未知版本'
    except (OSError,ValueError):return '未知版本'


def existing_downloader_url():
    from urllib.request import urlopen
    url=f'http://127.0.0.1:{LOCAL_PORT}'
    try:
        with urlopen(url+'/status',timeout=2) as response:status=json.load(response)
        with urlopen(url+'/',timeout=2) as response:html=response.read().decode('utf-8')
        if isinstance(status,dict) and 'running' in status and 'BBS文章備份程式' in html:return url
    except (OSError,ValueError):pass
    return None


def main():
    existing=existing_downloader_url()
    if existing:
        running_version=existing_runtime_version(existing)
        if running_version!=APP_VERSION:
            print(f'版本不同：背景執行中為 {running_version}，本次啟動為 {APP_VERSION}。請在任務結束後關閉原程式，再啟動新版。',flush=True)
        print('程式已在執行，沿用現有視窗；不停止下載或離線更新：',existing,flush=True)
        webbrowser.open(existing)
        return
    try:
        with archive_lock(ROOT/'program-instance'):
            serve_local_app()
    except ArchiveBusyError:
        print('程式已在啟動或執行中，請沿用原視窗；下載及離線更新不受影響。',flush=True)


def serve_local_app():
    server=create_server()
    url=f'http://127.0.0.1:{server.server_port}'
    print('PTT / PTT2 / CCNS downloader:',url,flush=True)
    webbrowser.open(url)
    try: server.serve_forever()
    except KeyboardInterrupt: STOP.set()
    finally:server.server_close()


if __name__ == '__main__':main()
