"""Import a locally saved ANSI article into an existing board backup."""

import argparse
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from ansi_capture import ColorScreen, SGR


def parse_ansi_article(data, *, require_header=True):
    try:
        text = data.decode('utf-8-sig')
        encoding = 'UTF-8'
    except UnicodeDecodeError:
        from PyPtt import screens as _codecs
        text = data.decode('big5uao', errors='strict')
        encoding = 'Big5-UAO'
    plain = SGR.sub('', text)
    if any(ord(char) < 32 and char not in '\r\n\t' for char in plain):
        raise ValueError('此 ANSI 檔含有 SGR 配色以外的終端控制碼')
    header = plain.splitlines()
    if require_header and len(header) < 2:
        raise ValueError('ANSI 檔缺少文章標頭')
    if not plain.strip():raise ValueError('ANSI 檔沒有可保存的正文')
    author = re.match(r'^\s*作者\s*[:：]?\s*(\S.*)', header[0]) if header else None
    title = re.match(r'^\s*標題\s*[:：]?\s*(\S.*)', header[1]) if len(header)>1 else None
    if require_header and (not author or not title):
        raise ValueError('無法從 ANSI 檔開頭確認作者和標題')
    author_text = author[1].strip() if author else ''
    board = re.search(r'\s+(?:看板|站內)\s*[:：]?\s*([A-Za-z0-9_.-]+)\s*$', author_text)

    palette = ColorScreen(24)
    lines = []
    colors = {}
    for index, line in enumerate(text.splitlines()):
        runs = []
        start = 0
        for match in SGR.finditer(line):
            if match.start() > start:
                runs.append((line[start:match.start()], palette.classes))
            palette.sgr(match[1])
            start = match.end()
        if start < len(line):
            runs.append((line[start:], palette.classes))
        lines.append(''.join(value for value, _ in runs))
        if any(style for _, style in runs):
            colors[str(index)] = runs
    post = {'author': author_text[:board.start()].rstrip() if board else author_text,
            'title': title[1].strip() if title else '', 'full_content': '\n'.join(lines),
            'ansi_lines': colors, 'pass_format_check': True, 'terminal_verified': True,
            'manual_ansi': {'encoding': encoding, 'decode_replacements': text.count('\ufffd')}}
    if len(header)>2:
        from article_metadata import parse_date
        date=re.fullmatch(r'\s*時間\s*[:：]?\s*(.*?)\s*',header[2])
        if date and parse_date(date[1]):post['date']=date[1]
    return board[1] if board else None, post


def check_digest_target(db, site, board, path, fingerprint, original=None):
    """Bind an import to the current directory identity, never a guessed AID."""
    import digest_archive as store
    if store.parse_paths(path)!=[path] or not re.fullmatch(r'[0-9a-f]{64}',fingerprint):
        raise ValueError('精華區數字路徑或項目識別無效')
    node=next((n for n in store.entries(db,site,board) if n['path']==path),None)
    if not node or node['fingerprint']!=fingerprint or node['kind']!='article':
        raise ValueError('精華區項目已變更，請重新查找並預覽')
    if node['reason']=='索引建立，尚未核對實際目錄' or not db.execute('SELECT 1 FROM digest_directories WHERE site=? AND board=? AND path=? AND complete=1',(site,board,node['parent'])).fetchone():
        raise ValueError('請先更新並核對此項目的實際目錄')
    old=store.body(db,site,board,node)
    same=bool(old and (old.get('manual_ansi') or {}).get('original')==original)
    if node.get('recovered_locally') or node.get('offline_versions') or (node['status'] not in ('failed','discovered') and not same):
        raise ValueError('請先核對實際目錄；只能匯入目前待查或缺正文的文章')
    if old and not old.get('manual_ansi'):
        raise ValueError('已有自動備份正文，人工匯入不覆蓋它')
    return node


def digest_import_targets(root):
    import sqlite3
    import digest_archive as store
    targets=[]
    for folder in (root,*(p for p in root.iterdir() if p.is_dir() and not p.is_symlink())):
        if not (folder/'articles.sqlite3').is_file():continue
        with closing(sqlite3.connect((folder/'articles.sqlite3').as_uri()+'?mode=ro',uri=True)) as db:
            db.execute('BEGIN')
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='digest_entries'").fetchone():continue
            contexts=db.execute('SELECT DISTINCT site,board FROM digest_entries').fetchall()
            for site,board in contexts:
                for node in store.entries(db,site,board):
                    if node['kind']!='article' or node['status'] not in ('failed','discovered'):continue
                    try:check_digest_target(db,site,board,node['path'],node['fingerprint'])
                    except ValueError:continue
                    targets.append(dict(content_kind='digest',site=site,board=board,path=node['path'],fingerprint=node['fingerprint'],
                        title=node.get('display_title') or node['title'],folder=str(folder),status='精華區待查／缺正文',reason=node['reason'],repairable=True))
    return sorted(targets,key=lambda n:(n['site'],n['board'].casefold(),tuple(map(int,n['path'].split('-'))),n['folder']))


def prepare_digest_ansi(data, site, board, node, *, filename):
    expected=f"{site}_{board}_digest_{node['path']}.ans"
    if filename!=expected:raise ValueError('請核對來源並將檔名命名為 '+expected)
    source,post=parse_ansi_article(data,require_header=False)
    post.update(digest_path=node['path'],title=post['title'] or node['title'])
    post['manual_ansi'].update(kind='digest',site=site,target_board=board,path=node['path'],fingerprint=node['fingerprint'],
        source_board=source,forwarded=bool(source and source.casefold()!=board.casefold()),
        content_sha256=sha256(post['full_content'].encode()).hexdigest(),original=f'manual-ansi/{sha256(data).hexdigest()}.ans')
    return post


def store_digest_ansi(db, data, post, folder, site, board, path, fingerprint):
    import digest_archive as store
    original=folder/post['manual_ansi']['original']
    with db:
        db.execute('BEGIN IMMEDIATE')
        node=check_digest_target(db,site,board,path,fingerprint,post['manual_ansi']['original'])
        original.parent.mkdir(exist_ok=True)
        if original.exists() and original.read_bytes()!=data:raise ValueError('原始 ANSI 檔核對失敗')
        if not original.exists():
            with NamedTemporaryFile(dir=original.parent,delete=False) as stream:
                temp=Path(stream.name);stream.write(data)
            try:temp.replace(original)
            finally:temp.unlink(missing_ok=True)
        store.preserve_body(db,site,board,node)
        db.execute('INSERT OR REPLACE INTO digest_bodies VALUES(?,?,?,?,?)',(site,board,path,fingerprint,json.dumps(post,ensure_ascii=False)))
        db.execute('INSERT OR REPLACE INTO digest_manual_imports VALUES(?,?,?,?,?)',(site,board,path,fingerprint,post['manual_ansi']['original']))
        db.execute("UPDATE digest_entries SET status='saved',reason='人工 ANSI 匯入；未經自動全文讀取核對' WHERE site=? AND board=? AND path=?",(site,board,path))
    return original


def check_ansi_target(db, site, board, index, aid, original):
    if index < 1 or not re.fullmatch(r'[A-Za-z0-9_-]{8}', aid):
        raise ValueError('請輸入有效的文章編號與 AID')
    issue = db.execute('SELECT 1 FROM article_issues WHERE site=? AND board=? AND idx=? AND aid=?',
                       (site, board, index, aid)).fetchone()
    existing = db.execute('SELECT data FROM articles WHERE site=? AND board=? AND aid=?',
                          (site, board, aid)).fetchone()
    same_source = bool(existing and (json.loads(existing[0]).get('manual_ansi') or {}).get('original') == original)
    color = db.execute('SELECT 1 FROM color_line_checks WHERE site=? AND board=? AND idx=? AND aid=?', (site,board,index,aid)).fetchone()
    if not issue and not color and not same_source:
        raise ValueError('這份備份沒有同編號與 AID 的待查紀錄')
    if existing and not same_source and not (issue or color):
        raise ValueError('此 AID 已有另一份正文')
    if db.execute('SELECT 1 FROM articles WHERE site=? AND board=? AND source_index=? AND aid<>?',
                  (site, board, index, aid)).fetchone():
        raise ValueError('這個文章編號已有不同的 AID')
    return same_source


def prepare_ansi_article(data, board, *, site, index, aid, filename=''):
    file_board, post = parse_ansi_article(data)
    match = re.fullmatch(r'(CCNS|PTT2?)_([A-Za-z0-9_.-]+)_(\d+)_([A-Za-z0-9_-]{8})\.ans', filename, re.I)
    if match and (match[1].upper(), match[2].casefold(), int(match[3]), match[4]) != (
            site, board.casefold(), index, aid):
        raise ValueError('ANSI 檔名的站台、看板、篇號或 AID 與所選紀錄不同')
    if not file_board and not match:
        raise ValueError(f'ANSI 標頭缺少看板。請核對來源，將檔名命名為 {site}_{board}_{index}_{aid}.ans 後再預覽')
    different_board = bool(file_board and file_board.casefold() != board.casefold())
    if different_board and not (site == 'CCNS' and match):
        raise ValueError('ANSI 檔的來源看板與指定看板不同；CCNS 轉錄文章請使用包含目標站台、看板、篇號及 AID 的完整檔名後再預覽')
    post['original_header_board'] = file_board
    post['manual_ansi'].update(source_board=file_board, target_board=board, forwarded=different_board)
    post['manual_ansi']['identity_from_filename'] = not file_board or different_board
    post['manual_ansi']['original'] = f'manual-ansi/{sha256(data).hexdigest()}.ans'
    return post


def store_ansi_article(db, data, post, folder, site, board, index, aid, *, save_article):
    original_name = post['manual_ansi']['original']
    original = folder / original_name
    post['aid'] = aid
    with db:
        db.execute('BEGIN IMMEDIATE')
        same_source = check_ansi_target(db, site, board, index, aid, original_name)
        original.parent.mkdir(exist_ok=True)
        if not original.exists():
            with NamedTemporaryFile(dir=original.parent, delete=False) as copy:
                temp = Path(copy.name)
                copy.write(data)
            try:
                temp.replace(original)
            finally:
                temp.unlink(missing_ok=True)
        if not same_source:
            previous = db.execute('SELECT data FROM articles WHERE site=? AND board=? AND aid=?',(site,board,aid)).fetchone()
            from app import preserve_article_version
            from archive_maintenance import reading_rank
            if previous and reading_rank(json.loads(previous[0]))==2:
                preserve_article_version(db,site,board,aid,post,'manual')
            else:
                if previous:preserve_article_version(db,site,board,aid,json.loads(previous[0]),'previous')
                save_article(db, board, post, site=site, source_index=index, commit=False)
                db.execute('DELETE FROM color_line_checks WHERE site=? AND board=? AND aid=?',(site,board,aid))
    return original


def import_ansi_article(source, folder, site, board, index, aid):
    import app

    if not (folder / 'articles.sqlite3').is_file():
        raise ValueError('找不到既有的備份資料庫')
    data = source.read_bytes()
    post = prepare_ansi_article(data, board, site=site, index=index, aid=aid, filename=source.name)
    with closing(app.database(folder)) as db:
        original = store_ansi_article(db, data, post, folder, site, board, index, aid,
                                      save_article=app.save_article)
        app.publish_archive(db, folder)
        from archive_maintenance import close_manually_fulfilled_batches
        close_manually_fulfilled_batches(db,folder)
    return original


if __name__ == '__main__':
    import app

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('folder', type=Path)
    parser.add_argument('site', choices=app.SITES)
    parser.add_argument('board')
    parser.add_argument('index', type=int)
    parser.add_argument('aid')
    args = parser.parse_args()
    original = import_ansi_article(args.source, args.folder, args.site, args.board, args.index, args.aid)
    print(original)
