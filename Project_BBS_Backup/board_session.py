"""Read a board in one terminal session using the pinned PyPtt parser."""

import asyncio
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import re
import time

from PyPtt import _api_get_newest_index, _api_get_post, _api_util
from PyPtt import command, connect_core, data_type, exceptions, lib_util, screens
from PyPtt._api_get_post import AutoJsonEncoder, PostField
import line_reader
from article_frame import ArticleFrame
from websockets.exceptions import ConnectionClosed as SocketClosed


MIN_COMMAND_INTERVAL = 1.0
LINE_DOWN_INTERVAL = 0.1
PAGE_DOWN_INTERVAL = 0.1
END_KEY = '\x1b[4~'
PAGE_DOWN_KEY = '\x1b[6~'
FALLBACK_HEIGHT = 24
FALLBACK_MAX_STEPS = 512
SCROLL_MAX_STEPS = 20000
SCROLL_MAX_SECONDS = 2700
TAIPEI = timezone(timedelta(hours=8))


def article_footer(screen):
    """Shared complete reader status; missing extents are valid only for station personalization."""
    footer=next((row for row in reversed(screen.splitlines()) if row.strip()), '')
    match=re.match(r'^\s*瀏覽\s*第\s*(\d+)(?:\s*/\s*(\d+))?\s*頁\s*\(\s*(\d{1,3})%\s*\)',footer)
    if not match:return None
    page,total,percent=int(match[1]),int(match[2]) if match[2] else None,int(match[3])
    if page<1 or total is not None and (total<page or total<1) or not 0<=percent<=100:return None
    extent=re.search(r'目前顯示.*?第\s*(\d+)\s*~\s*(\d+)\s*行',footer)
    personal='此頁內容會依閱讀者不同' in footer and '原文未必有您的資料' in footer
    movement=bool(re.search(r'▲此頁內容含移位碼[,，]可能會顯示偽造的系統訊息\s*\(←\)離開\s*$',footer))
    if not extent and not personal and not movement:return None
    first,last=map(int,extent.groups()) if extent else (None,None)
    if extent and last<first:return None
    result=dict(footer=footer,page=page,total=total,percent=percent,first=first,last=last,personalized=personal)
    if movement:result['movement_warning']=True
    return result


def animation_notice(screen):
    """Only the existing, explicit station playback question; never login text."""
    if re.search(r'請輸入[^\n]*(?:代號|帳號|密碼)|password\s*:|login\s*:',screen,re.I):return False
    return any(prompt in screen for prompt in screens.Target.Animation)


def empty_article_notice(screen):
    rows=[row.strip() for row in screen.splitlines() if row.strip()]
    return len(rows)==1 and bool(re.fullmatch(r'◆\s*此文章無內容\s*(?:\[\s*按任意鍵繼續\s*\]|按任意鍵繼續)',rows[0]))


class ArticleTargetUnit(connect_core.TargetUnit):
    """Recognize the personalized article footer while keeping SDK target IDs."""
    def __init__(self, target, *, ready=None, **kwargs):
        self.frame_ready = ready
        if isinstance(target, connect_core.TargetUnit):
            self.__dict__.update(target.__dict__)
            self.frame_ready = ready
        else:
            super().__init__(target, **kwargs)

    def is_match(self, screen, cursor):
        if self.frame_ready is not None:
            if not self.frame_ready():
                return False
            if self.detect_target in (screens.Target.InPost, screens.Target.PostEnd):
                footer = screen.rstrip('\n').rsplit('\n', 1)[-1]
                extent = re.search(r'^\s*瀏覽.*?第\s*\d+\s*~\s*\d+\s*行', footer)
                personalized = ('此頁內容會依閱讀者不同' in footer and '原文未必有您的資料' in footer)
                movement = bool((article_footer(screen) or {}).get('movement_warning'))
                # Legacy servers need a complete range or an explicit end footer.
                # A partial "目前顯示: 第 3" is never a complete article response.
                end_footer = ('目前顯示' not in footer and '(h)說明' in footer
                              and re.search(r'^\s*瀏覽.*?\(\s*100%\s*\)', footer))
                if not (extent or personalized or movement or end_footer):
                    return False
        if self._current_match >= self._max_match > 0:
            return False
        if super().is_match(screen, cursor):
            return True
        status=article_footer(screen)
        if not status or not (status['personalized'] or status.get('movement_warning')):return False
        accepted=(self.detect_target==screens.Target.PostEnd and status['percent']==100
                  or self.detect_target==screens.Target.InPost)
        if accepted:
            self._current_match += 1
        return accepted


def query_info_aid(screen, board, host='ptt2.cc', cursor='>'):
    """Identify the complete modern rating-info dialog, bound to its board.

    The new server omits the legacy any-key sentence. Require the actual
    dialog box, AID, board/domain, selected row and complete command footer.
    """
    if not board:return None
    rows=screen.splitlines()
    if not rows or not re.search(r'看板\s*[《〈\[【]\s*'+re.escape(board)+r'\s*[》〉\]】]',rows[0],re.I):return None
    cursor_rows=[row for row in rows if row.lstrip().startswith(cursor)]
    if len(cursor_rows)!=1 or not re.match(r'^\s*'+re.escape(cursor)+r'\s*(?:[0-9]+|[★☆*])\s+',cursor_rows[0]):return None
    found=[]
    for i,row in enumerate(rows):
        match=re.match(r'^\s*│\s*文章代碼\(AID\):\s*#([0-9A-Za-z_-]{8})\s+\(([^)]+)\)\s+\[([^]]+)\]',row)
        if match:found.append((i,match))
    if len(found)!=1:return None
    index,match=found[0]
    if match[2].casefold()!=board.casefold() or match[3].casefold()!=host.casefold():return None
    if index<1 or not re.match(r'^\s*┌─+┐',rows[index-1]):return None
    if not any(re.match(r'^\s*└─+┘',row) for row in rows[index+1:index+5]):return None
    footer=next((row.strip() for row in reversed(rows) if row.strip()),'')
    if not (re.match(r'^(?:文章)?資訊\s+',footer) and re.search(r'Q\)\s*(?:價格|日期)列表',footer)
            and re.search(r'\(?C\)\s*(?:推噓|留言數)列表',footer)):return None
    return match[1]


class QueryPostTarget(connect_core.TargetUnit):
    def __init__(self,target,*,board,host,ready=None):
        super().__init__(target,break_detect=True)
        self.board=board;self.host=host;self.ready=ready
    def is_match(self,screen,cursor):
        if self.ready and not self.ready():return False
        return super().is_match(screen,cursor) or bool(query_info_aid(screen,self.board,self.host,cursor))


class BoardNavigationError(RuntimeError):
    """The terminal did not reach a state in which it is safe to keep sending keys."""


class BridgeNavigationError(BoardNavigationError):
    """A page seam check lost its position before it could return to the list."""


class StationRateLimit(RuntimeError):
    def __init__(self, details):
        super().__init__('站方限制切換看板、搜尋或讀取文章')
        self.details = details


class BoardTemporarilyClosed(RuntimeError):
    """The station explicitly reported a temporary board closure."""


class ArticleNoContent(Exception):
    """The station explicitly displayed its empty-article notice."""


class ArticleStalled(RuntimeError):
    def __init__(self, line, reason=None):
        if reason is None:
            reason = f'文章翻頁停在第 {line} 行' if line else '無法確認文章已完整讀到文末'
        super().__init__(f'{reason}，已回到看板列表')
        self.line = line


def is_temporary_closure(screen):
    rows = [row.strip() for row in screen.splitlines() if row.strip()]
    if not rows:
        return False
    candidates = rows[:4] if rows[-1] in ('請按任意鍵繼續', '任意鍵繼續') else rows[:1]
    return any(re.match(r'^[★※＊!！]*\s*(?:本|此|該)?(?:看板|版面)(?:目前)?(?:已)?暫時關閉', row)
               for row in candidates)


def detect_rate_limit(screen, now=None):
    header = next((line for line in screen.splitlines() if line.strip()), '')
    if not re.match(r'^\s*使用限制\s+限速中', header) and not re.search(
            r'^\s*[★※＊!！]*\s*程式耗用過多', header):
        return None
    now = now or datetime.now(TAIPEI)
    match = re.search(r'預計\s*(\d{1,2})/(\d{1,2})\s+(\d{1,2}):(\d{2})\s*恢復', screen)
    resume_at = None
    if match:
        month, day, hour, minute = map(int, match.groups())
        try:
            resume_at = datetime(now.year, month, day, hour, minute, tzinfo=TAIPEI)
            if month == 1 and now.month == 12:
                resume_at = resume_at.replace(year=now.year + 1)
        except ValueError:
            pass
    counts = re.search(r'進入看板\s*([\d,]+)\s*次\s*[、,，]\s*搜尋\s*([\d,]+)\s*次', screen)
    return {
        'until': (resume_at + timedelta(minutes=1) if resume_at and resume_at + timedelta(minutes=1) > now
                  else now + timedelta(hours=1)).isoformat(timespec='seconds'),
        'station_resume_at': resume_at.isoformat(timespec='minutes') if resume_at else None,
        'station_board_entries': int(counts[1].replace(',', '')) if counts else None,
        'station_searches': int(counts[2].replace(',', '')) if counts else None,
    }


class BoardSession:
    """One entry into the board, then read only from verified list/article states."""

    def __init__(self, api, *, persistent_terminal=False):
        self.api = api
        self.connect_core = api.connect_core
        self.board = None
        self.view = None
        self.selected = None
        self.query_exit_key = command.enter
        self._open_from_list = False
        self.index_mode = False
        self.operations = Counter()
        self.notice = None
        self.notice_screen = ''
        self.retry_height = None
        self.last_sent = None
        self.pacing = False
        self.capture_mode = 'line'
        self.wrapped_line_retry = False
        self.prefer_line_at_uncertain_seam = False
        self.bridge_events = []
        self.check_stop = None
        self.send = self.connect_core.send
        self.decode = self.connect_core._decode_screen
        self.connect_core.send = self._send
        self.connect_core._decode_screen = self._decode
        self._screen_frames={}
        self._screen_raw={}
        self.stream=getattr(self.connect_core,'_stream_screen',None)
        if callable(self.stream):self.connect_core._stream_screen=self._observe_stream
        self.terminal_state=None
        self._terminal_screen_active=False
        self._terminal_recv=None
        if persistent_terminal:
            from terminal_state import TerminalState
            self.terminal_state=TerminalState(self.connect_core.config.screen_height)
            recv=getattr(self.connect_core,'_recv',None)
            if callable(recv):
                self._terminal_recv=recv
                self.connect_core._recv=self._receive_terminal

    def activate_terminal_state(self):
        # Login keeps the established SDK matching rules. Its incoming bytes
        # were observed passively so navigation starts with actual prior cells.
        if self.terminal_state is not None:self._terminal_screen_active=True

    async def _receive_terminal(self):
        chunk=await self._terminal_recv()
        self.terminal_state.feed_all(chunk)
        return chunk

    @property
    def cursor(self):
        return self.api.cursor

    def _observe_stream(self, encoding, chunk):
        self._screen_frames.setdefault(encoding,ArticleFrame()).feed(chunk)
        raw=self._screen_raw.setdefault(encoding,bytearray())
        if len(raw)+len(chunk)<=512_000:raw.extend(chunk)
        if self.terminal_state is not None:
            if self.connect_core.config.screen_height!=self.terminal_state.height:
                raise BoardNavigationError('持續終端模式不允許未核對的尺寸變更')
            if self._terminal_recv is None:self.terminal_state.feed_one(encoding,chunk)
            if not self._terminal_screen_active:return self.stream(encoding,chunk)
            parser=self.terminal_state.parser(encoding)
            self.connect_core._stream_parsers[encoding]=parser
            return parser.screen
        return self.stream(encoding,chunk)

    def _list_screen_ready(self, board, screen):
        if not board or not self._matches_board_list(board,screen):return False
        frame=self._screen_frames.get(getattr(self.connect_core,'current_encoding',None))
        if frame and not frame.ready():return False
        if frame and frame.starts:return True
        # Legacy servers have no synchronized frame markers: retain a footer
        # boundary check, while modern servers are gated by the actual frame.
        footer=next((row.strip() for row in reversed(screen.splitlines()) if row.strip()),'')
        return (_api_util.is_article_list(self.api,screen) or
                bool(re.match(r'^(?:文章選讀|文章列表|列表|選讀)',footer)))

    def _decode(self, screen, *args, **kwargs):
        self._check_notice(screen)
        return self.decode(screen, *args, **kwargs)

    def _check_notice(self, screen):
        limit = detect_rate_limit(screen)
        notice = StationRateLimit(limit) if limit else BoardTemporarilyClosed() if is_temporary_closure(screen) else None
        if notice:
            self.notice = notice
            self.notice_screen = screen
            raise notice

    def _send(self, message, targets, *args, **kwargs):
        if message is not None:
            self._screen_frames.clear();self._screen_raw.clear()
        if self.notice:
            raise self.notice
        if self.pacing and message is None:
            self.operations['receive_only_waits'] += 1
        if self.pacing and message:
            article_step = any(t.get_detect_target() == screens.Target.PostEnd for t in targets)
            interval = MIN_COMMAND_INTERVAL
            if (article_step and self.capture_mode == 'line'
                    and (message == command.down or (message == command.refresh and getattr(self, 'refresh_each_line', False)))):
                interval = LINE_DOWN_INTERVAL
            elif article_step and self.capture_mode == 'page' and message == PAGE_DOWN_KEY:
                interval = PAGE_DOWN_INTERVAL
            if self.last_sent is not None:
                remaining = interval - (time.monotonic() - self.last_sent)
                if remaining > 0:
                    time.sleep(remaining)
            self.last_sent = time.monotonic()
            self.operations['terminal_requests'] += 1
            if message.startswith(command.go_main_menu + 'qs'):
                if self.operations['board_entries']:
                    self.operations['board_entry_retries'] += 1
                self.operations.update(('board_entries', 'board_searches'))
            elif message == command.enter * 2:
                self.operations['article_opens'] += 1
            elif article_step:
                self.operations['article_steps'] += 1
        if message == command.enter * 2 and getattr(self,'_open_from_list',False):
            # The modern menu was already closed and the list verified. Open
            # once; preserve the logical open command seen by color capture.
            self._open_from_list=False
            message=command.enter
        return self.send(message, targets, *args, **kwargs)

    def _screen(self):
        queue = self.connect_core.get_screen_queue()
        return queue[-1] if queue else ''

    def _list_targets(self, board=None):
        session=self;expected=board or self.board
        class VerifiedListTarget(connect_core.TargetUnit):
            def __init__(self):super().__init__(screens.Target.InBoard,break_detect=True)
            def is_match(self,screen,cursor):
                return session._list_screen_ready(expected,screen) if expected else super().is_match(screen,cursor)
        return [VerifiedListTarget()]

    def _checked_send(self, keys, targets, **kwargs):
        result = self.connect_core.send(keys, targets, **kwargs)
        if result < 0:
            if self.connect_core.last_timeout_was_silent:
                raise exceptions.ConnectionClosed()
            error=BoardNavigationError('等待畫面未通過辨識')
            if self.board and any(t.get_detect_target()==screens.Target.InBoard for t in targets):
                screen=self._screen()
                label=r'看板\s*[《〈\[【]\s*'+re.escape(self.board)+r'\s*[》〉\]】]'
                if re.search(label,screen.split('\n',1)[0],re.I):
                    from local_state import LOG_DIRECTORY
                    from pathlib import Path
                    import base64
                    folder=Path(LOG_DIRECTORY)/'navigation-diagnostics';folder.mkdir(parents=True,exist_ok=True)
                    path=folder/(str(time.time_ns())+'.json')
                    path.write_text(json.dumps(dict(board=self.board,key=keys,screen=screen,
                        encoding=getattr(self.connect_core,'current_encoding',None),
                        frames={key:value.diagnostics() for key,value in self._screen_frames.items()},
                        raw={key:base64.b64encode(value).decode() for key,value in self._screen_raw.items()}),ensure_ascii=False),encoding='utf-8')
                    error.capture_diagnostics=dict(reader='board_navigation',path=str(path))
            raise error
        return result

    def _require_list(self, board=None):
        screen = self._screen()
        if re.search(r'^\s*│\s*文章代碼\(AID\)',screen,re.M):raise BoardNavigationError('文章資訊尚未關閉，不能當作列表')
        board = board or self.board
        if not (self._list_screen_ready(board,screen) if board else _api_util.is_article_list(self.api,screen)):
            raise BoardNavigationError()
        self.view = 'list'
        self.selected = None

    def confirm_list(self, board):
        screen = self._screen()
        if not board or self.board != board or not self._list_screen_ready(board, screen):
            return False
        self.view = 'list'
        self.selected = None
        return True

    def recover_list_after_read_error(self, board):
        if self.confirm_list(board):
            return True
        if self.check_stop:
            self.check_stop()
        try:
            self._checked_send(None, self._list_targets(), screen_timeout=1)
        except (exceptions.ConnectionClosed,BoardNavigationError):
            return False
        return self.confirm_list(board)

    def _matches_board_list(self, board, screen):
        if re.search(r'^\s*│\s*文章代碼\(AID\)',screen,re.M):return False
        rows = screen.splitlines()
        if not rows:
            return False
        heading = rows[0]
        board_label = rf'看板\s*[《〈\[【]\s*{re.escape(board)}\s*[》〉\]】]'
        if not re.search(board_label, heading, re.I) or screens.in_board_setting(screen):
            return False
        if _api_util.is_article_list(self.api, screen):
            return True
        return (len(rows) >= 3 and bool(re.match(r'^\s*【\s*板主', heading))
                and '[i]' in rows[1] and '閱讀' in rows[1]
                and bool(re.search(r'編號\s*(?:日\s*期|價\s*格)\s*作\s*者\s*文\s*章\s*標\s*題', rows[2])))

    def _enter(self, board):
        if self.board is not None:
            if board != self.board:
                raise BoardNavigationError()
            return
        self.pacing = True
        _api_util.goto_board(self.api, board)
        screen = self._screen()
        if not self._list_screen_ready(board,screen):
            # The SDK may recognize the board header before the list redraw finishes.
            self._checked_send(None, self._list_targets(board))
        self._require_list(board)
        self.board = board

    def _return_to_list(self):
        if self.view == 'query':
            self._checked_send(getattr(self,'query_exit_key',command.enter), self._list_targets(),refresh=False)
        elif self.view == 'article':
            self._checked_send(command.left, self._list_targets())
        self._require_list()

    def _refresh_list(self):
        self._checked_send(command.refresh, self._list_targets())
        self._require_list()

    def _resize_list(self, height):
        self._require_list()
        core = self.connect_core
        recv = core._recv
        chunks = []

        async def capture_redraw():
            chunk = await recv()
            chunks.append(chunk)
            return chunk

        core._recv = capture_redraw
        try:
            core.set_screen_height(height)
        finally:
            core._recv = recv
        # PyPtt drains the resize redraw before returning. Verify that actual
        # response first, rather than depending on a second Ctrl-L redraw.
        if chunks and core._pending and core._pending[0] is chunks[-1]:
            chunks.pop()
        redraw = b''.join(chunks)
        clear = redraw.find(b'\x1b[2J')
        if clear >= 0:
            start = redraw.rfind(b'\x1b[?2026h', 0, clear + 1)
            if start < 0:
                start = clear
            end = redraw.find(b'\x1b[?2026l', clear)
            parser = screens.IncrementalScreen(core.current_encoding, height)
            parser.feed(redraw[start:end + len(b'\x1b[?2026l')] if end >= 0 else redraw[start:])
            screen = parser.screen
            self._check_notice(screen)
            if (start == clear or end >= 0) and (
                    _api_util.is_article_list(self.api, screen) or self._matches_board_list(self.board, screen)):
                core._RDQ.add(screen)
                self._require_list()
                self.operations['resize_redraws_verified'] += 1
                return
        self.operations['resize_refreshes'] += 1
        try:
            self._refresh_list()
        except BoardNavigationError:
            if not self.confirm_list(self.board):
                raise

    def _restore_height(self):
        if self.retry_height is not None:
            self._resize_list(self.retry_height)
            self.retry_height = None

    def recover_notice(self, board, until, stop):
        """Wait on the existing socket, then acknowledge one recognized prompt."""
        async def wait():
            screen = self.notice_screen
            while not stop.is_set():
                remaining = (until - datetime.now(TAIPEI)).total_seconds()
                # Read briefly even at the deadline to catch any queued state change.
                try:
                    chunk = await asyncio.wait_for(self.connect_core._recv(), min(1, max(0.1, remaining)))
                except TimeoutError:
                    if remaining <= 0:
                        return screen
                except SocketClosed as exc:
                    raise exceptions.ConnectionClosed() from exc
                else:
                    screen = self.connect_core._stream_screen(self.connect_core.current_encoding, chunk)
                    if remaining <= 0:
                        return screen
            return None

        screen = self.connect_core._get_event_loop().run_until_complete(wait())
        if screen is None or stop.is_set():
            return False
        limit = detect_rate_limit(screen)
        if (limit and limit['station_resume_at']
                and datetime.fromisoformat(limit['station_resume_at']) + timedelta(minutes=1) > until):
            raise StationRateLimit(limit)
        self.notice = None
        menu = connect_core.TargetUnit(screens.Target.MainMenu, break_detect=True)
        if limit or is_temporary_closure(screen):
            if not any(row.strip() in ('請按任意鍵繼續', '任意鍵繼續') for row in screen.splitlines()):
                raise BoardNavigationError()
            self.operations['notice_acknowledgements'] += 1
            self._checked_send(command.enter, self._list_targets() + [menu], refresh=False)
            screen = self._screen()
        elif _api_util.is_article_list(self.api, screen):
            self._checked_send(command.refresh, self._list_targets())
            screen = self._screen()
        if menu.is_match(screen, self.cursor):
            self.board = None
            self._enter(board)
        else:
            if not _api_util.is_article_list(self.api, screen):
                raise BoardNavigationError()
            self._require_list()
            self.board = board
        self._restore_height()
        return True

    def _is_empty_article_notice(self):
        return empty_article_notice(self._screen())

    def _acknowledge_empty_article(self):
        if not self._is_empty_article_notice():
            raise BoardNavigationError()
        if self.check_stop:
            self.check_stop()
        self._checked_send(command.space, self._list_targets())
        self._require_list()
        self._restore_height()
        self.operations['empty_articles'] += 1

    def _article_targets(self):
        return [ArticleTargetUnit(screens.Target.PostEnd, break_detect=True),
                ArticleTargetUnit(screens.Target.InPost, break_detect=True),
                *self._list_targets(),
                connect_core.TargetUnit(screens.Target.PostNoContent, break_detect=True)]

    def _send_article_key(self, key):
        targets = self._article_targets()
        if key == command.enter * 2:
            targets.append(connect_core.TargetUnit(screens.Target.Animation, break_detect=True))
        if self.capture_mode == 'page' and key == command.up:
            result = self._send_bridge_up(targets)
        else:
            result = self._checked_send(key, targets)
        if result == 2:
            self._require_list()
        elif result == 3:
            if not self._is_empty_article_notice():
                raise BoardNavigationError()
            raise ArticleNoContent()
        elif result in (0, 1):
            self.view = 'article'
        return result

    def _log_bridge_screen(self, action, result):
        screen = self._screen()
        footer = screen.rstrip('\n').rsplit('\n', 1)[-1]
        span = re.search(r'^\s*瀏覽.*?第\s*(\d+)\s*~\s*(\d+)\s*行', footer)
        reader_footer = re.match(r'^\s*瀏覽\s+第\s*\d+\s*/\s*\d+\s*頁\s*\(\s*\d+\s*%\s*\)', footer)
        if _api_util.is_article_list(self.api, screen):
            kind = 'list'
        elif span or (reader_footer and re.search(r'目前顯示|←[^\n]{0,10}離開', footer)):
            kind = 'article'
        else:
            kind = 'unrecognized'
        self.bridge_events.append({
            'action': action, 'target': result if result >= 0 else None, 'screen_kind': kind,
            'range': [int(span[1]), int(span[2])] if span else None,
            'received_data': result >= 0 or not self.connect_core.last_timeout_was_silent,
        })
        return kind

    def _send_bridge_up(self, targets):
        before = self._screen()
        result = self.connect_core.send(command.up, targets)
        self._log_bridge_screen('up', result)
        if result >= 0:
            return result
        if self.connect_core.last_timeout_was_silent:
            raise exceptions.ConnectionClosed()
        if self.check_stop:
            self.check_stop()
        # Keep the decoder and the pending bytes from this same response.
        result = self.connect_core.send(None, targets, screen_timeout=1)
        kind = self._log_bridge_screen('receive_only', result)
        if result >= 0:
            return result
        if self._screen() != before:
            if kind == 'list':
                return 2
            if kind == 'article' and self.bridge_events[-1]['range']:
                if self.check_stop:
                    self.check_stop()
                result = self.connect_core.send(command.refresh, targets)
                kind = self._log_bridge_screen('redraw', result)
                if result >= 0:
                    return result
                if kind == 'list' and not self.connect_core.last_timeout_was_silent:
                    return 2
            if kind == 'article' and self._screen() != before:
                if self.check_stop:
                    self.check_stop()
                try:
                    result = self._checked_send(command.left, self._list_targets())
                    self._log_bridge_screen('return_left', result)
                    self._require_list()
                except BoardNavigationError as exc:
                    self._log_bridge_screen('return_left_failed', -1)
                    raise BridgeNavigationError() from exc
                raise ArticleStalled(None, '逐頁接縫補查無法核對行號')
        raise BridgeNavigationError()

    def _confirm_article_screen(self):
        screen = self._screen()
        return any(ArticleTargetUnit(target).is_match(screen, self.cursor)
                   for target in (screens.Target.InPost, screens.Target.PostEnd))

    def _verify_end(self, get_numbering):
        numbering = get_numbering()
        end = numbering.last_window
        if not end or not numbering.covers(end[1]) or numbering.color_conflicts:
            return None
        if self._send_article_key(command.up) == 2:
            return None
        earlier = numbering.last_window
        if not earlier or earlier[1] >= end[1]:
            return None
        self.operations['end_checks'] += 1
        if self._send_article_key(END_KEY) == 2:
            return None
        return numbering.confirm_end(end)

    def _verify_scroll_end(self, get_numbering):
        """Prove EOF with a colored End/Up/End round trip, independent of percent."""
        from scroll_capture import visible_row
        from ansi_capture import CapturedLine
        n = get_numbering()
        sc = n.scrolling
        footer = self._screen().rsplit('\n', 1)[-1]
        pages = re.search(r'瀏覽\s*第\s*(\d+)\s*/\s*(\d+)\s*頁', footer)
        if (sc is None or sc.revision < 3 or sc.error or sc.waiting or not sc.last_range
                or not pages or int(pages[1]) != int(pages[2])): return None
        original_range, original = tuple(sc.last_range), sc.previous[:]
        def snapshot():
            match = re.search(r'第\s*(\d+)\s*~\s*(\d+)\s*行', self._screen().rsplit('\n',1)[-1])
            frame = getattr(self, 'last_article_frame', None)
            return (tuple(map(int, match.groups())) if match else None,
                    [visible_row(row) for row in frame] if frame is not None else None)
        self.probing_scroll_end = True
        try:
            if self._send_article_key(END_KEY) not in (0,1): return None
            if snapshot() != (original_range, original): return None
            if self._send_article_key(command.up) not in (0,1): return None
            earlier, _ = snapshot()
            if not earlier or not (earlier[0] < original_range[0] and earlier[1] <= original_range[1]): return None
            if self._send_article_key(END_KEY) not in (0,1): return None
            if snapshot() != (original_range, original): return None
        finally:
            self.probing_scroll_end = False
        styled = [CapturedLine(text, runs) for text, runs in original]
        n._observe_scrolling(styled, *original_range, True)
        if n.assemble() is not None:
            n.end_evidence = 'colored_end_up_end_round_trip'
            self.operations['end_checks'] += 1
        return n.assemble()

    def _read_numbered_article(self, get_numbering):
        selected = getattr(self, 'selected', None)
        body = self._read_numbered_pass(get_numbering)
        if body is not None or not selected or get_numbering().scrolling is None: return body
        # One same-session retry, verified by AID, with complete redraws.
        self._return_to_list()
        current = self._query(lib_util.check_aid(selected.aid) + command.enter)
        if current.aid != selected.aid or current.lock_post: return None
        self.full_redraw_initial_failure = get_numbering().diagnostics()
        self.operations['full_redraw_retries'] += 1
        self.refresh_each_line = True
        try:
            return self._read_numbered_pass(get_numbering)
        finally:
            self.refresh_each_line = False

    def _read_numbered_pass(self, get_numbering):
        self._prepare_query_article()
        result = self._send_article_key(command.enter * 2)
        if result == 4:
            # Match the page reader: use the numbered source view.
            self.operations['animation_prompts_declined'] += 1
            result = self._send_article_key('n')
        if result in (0,1) and getattr(self, 'refresh_each_line', False):
            result = self._send_article_key(command.refresh)
        numbering = get_numbering()
        limit = SCROLL_MAX_STEPS if numbering.scrolling is not None else FALLBACK_MAX_STEPS
        started = time.monotonic()
        for step in range(limit + 1):
            if result == 0:
                return numbering.assemble() if not numbering.color_conflicts else None
            if numbering.scrolling is not None:
                if result == 2 or step == limit or time.monotonic() - started >= SCROLL_MAX_SECONDS or numbering.scrolling.waiting >= 6:
                    if step == limit:
                        numbering.scrolling.error = 'screen_safety_limit'
                    elif time.monotonic() - started >= SCROLL_MAX_SECONDS:
                        numbering.scrolling.error = 'reading_time_limit'
                    break
                if self.check_stop:
                    self.check_stop()
                revision = numbering.scrolling.revision
                previous_range = numbering.last_range
                result = self._send_article_key(command.down)
                if result in (0,1) and getattr(self, 'refresh_each_line', False):
                    result = self._send_article_key(command.refresh)
                if (result == 1 and numbering.scrolling.revision == revision
                        and numbering.scrolling.waiting == 0 and numbering.last_range == previous_range):
                    return self._verify_scroll_end(get_numbering)
                continue
            previous = numbering.last_window
            if (result == 2 or step == FALLBACK_MAX_STEPS or previous is None
                    or not numbering.covers_prefix(previous[1]) or numbering.color_conflicts):
                break
            if self.check_stop:
                self.check_stop()
            pending = numbering.pending_wrap
            reported = numbering.last_range
            result = self._send_article_key(command.down)
            current_window = numbering.last_window
            if result == 1 and current_window and current_window[1] <= previous[1]:
                advanced = reported and numbering.last_range and any(
                    new > old for old, new in zip(reported, numbering.last_range))
                if advanced or numbering.extends_pending_wrap(pending):
                    continue
                return self._verify_end(get_numbering)
        return None

    def _read_article_pages(self, get_numbering):
        """Read one screen per Page Down and stop on the captured end screen."""
        self._prepare_query_article()
        key = command.enter * 2
        last = 0
        previous_start = 0
        pending = None
        while True:
            if self.check_stop:
                self.check_stop()
            seen = get_numbering().seen
            try:
                result = self._send_article_key(key)
            except BoardNavigationError as exc:
                if key == command.enter * 2 and seen == 0:
                    exc.open_screen_unrecognized = True
                elif key == PAGE_DOWN_KEY and self.view == 'article' and self._confirm_article_screen():
                    self._return_to_list()
                    raise ArticleStalled(last or None, '翻頁回應無法辨識，已從正文安全退出') from exc
                raise
            if result == 4:
                # Decline automatic playback so each screen advances on one key.
                self.operations['animation_prompts_declined'] += 1
                key = 'n'
                continue
            numbered = get_numbering()
            window = numbered.last_window
            if result == 0 and numbered.single_screen_body is not None:
                return numbered.single_screen_body
            if result == 2:
                reason = '逐頁擷取在確認文末前回到看板'
            elif numbered.bridge_remaining and numbered.seen > seen:
                if not self.prefer_line_at_uncertain_seam:
                    key = command.up
                    continue
                if self.view != 'article':
                    raise BridgeNavigationError()
                if self.check_stop:
                    self.check_stop()
                try:
                    self._return_to_list()
                except (BoardNavigationError, exceptions.ConnectionClosed) as exc:
                    raise BridgeNavigationError() from exc
                self._log_bridge_screen('return_left_before_bridge', 2)
                raise ArticleStalled(last or None, '逐頁接縫無法直接核對')
            elif numbered.bridge_result == 'unexpected_position':
                reason = '補查逐頁接縫時，畫面未按預期上移'
            elif not window or numbered.width_mismatches or numbered.unnumbered:
                reason = '逐頁擷取無法核對畫面列與站方行號'
            elif window[0] > last + 1:
                reason = f'逐頁擷取缺少第 {last + 1}～{window[0] - 1} 行'
            elif numbered.conflicts:
                reason = '逐頁擷取的重疊行正文不一致'
            elif window[1] <= last and not (
                    numbered.extends_pending_wrap(pending)
                    or (pending is None and numbered.pending_wrap is not None
                        and numbered.pending_wrap[0] + numbered.page_line_offset == last + 1
                        and window[1] == last)):
                footer = self._screen().rsplit('\n',1)[-1]
                pages = re.search(r'瀏覽\s*第\s*(\d+)\s*/\s*(\d+)\s*頁', footer)
                if pages and int(pages[1]) == int(pages[2]):
                    verified = self._verify_end(get_numbering)
                    if verified is not None: return verified
                reason = '逐頁擷取未取得新的正文行'
            elif result == 0:
                body = numbered.assemble()
                if body is not None and not (self.prefer_line_at_uncertain_seam and numbered.color_conflicts):
                    return body
                reason = ('逐頁正文已完整，但配色衝突需相容讀取' if body is not None
                          else '逐頁擷取已到文末，但未能核對完整正文')
            elif (previous_start and window[0] - previous_start == 1
                  and not numbered.wrapped_screens):
                reason = 'Page Down 只前進一行，無法確認整頁位移'
            else:
                previous_start, last = window[:2]
                pending = numbered.pending_wrap
                key = PAGE_DOWN_KEY
                continue
            self._return_to_list()
            raise ArticleStalled(window[1] if window else last or None, reason)

    def _read_at_fallback_height(self, selected, get_numbering, attempt=None):
        if attempt is None:
            attempt = {}
        self._return_to_list()
        self.retry_height = self.connect_core.config.screen_height
        try:
            attempt['stage'] = 'resize_list'
            self._resize_list(FALLBACK_HEIGHT)
            attempt['stage'] = 'verify_selected_article'
            if selected.index > 0:
                self._position(selected.index)
                current = self._query('')
            else:
                current = self._query(lib_util.check_aid(selected.aid) + command.enter)
            body = None
            if (current.aid == selected.aid and (selected.index <= 0 or current.index == selected.index)
                    and not current.lock_post):
                attempt['stage'] = 'read_numbered_article'
                body = self._read_numbered_article(get_numbering)
            self._return_to_list()
        except BoardNavigationError:
            attempt['height_on_error'] = self.connect_core.config.screen_height
            if self.confirm_list(self.board):
                self._restore_height()
            raise
        attempt['stage'] = 'restore_height'
        self._restore_height()
        attempt['stage'] = 'finished'
        return body

    def read_shared_colored_post(self, board, aid, *, source_index=None):
        """Use the digest-proven 24-row reader, retaining board AID navigation.

        Each attempt re-queries the same AID. No reconnect, login, or credential
        persistence is performed, and the caller still validates manual replacement.
        """
        from digest_session import DigestSession, reader
        from terminal_links import TerminalLinks
        class BoardReaderTransport(DigestSession):
            def __init__(owner,*args):
                super().__init__(*args);owner.link_decoders={};owner.link_bytes={};owner.link_frames=[]
            def capture(owner,encoding,chunk):
                decoder=owner.link_decoders.setdefault(encoding,TerminalLinks())
                visible=decoder.feed(chunk);owner.link_bytes.setdefault(encoding,bytearray()).extend(visible)
                return super().capture(encoding,chunk)
            def send(owner,key,accept):
                owner.link_bytes={}
                for decoder in owner.link_decoders.values():decoder.reset_frame()
                text=super().send(key,accept);encoding=owner.core.current_encoding
                decoder=owner.link_decoders.get(encoding)
                if decoder and decoder.occurrences and reader(text):
                    from link_positions import frame_links
                    rows=text.splitlines()[:-1]
                    marks=frame_links(bytes(owner.link_bytes.get(encoding,b'')),encoding,FALLBACK_HEIGHT,decoder.occurrences,rows)
                    if marks:owner.link_frames.append(dict(rows=rows,links=marks))
                return text
        stop=self.check_stop or (lambda:None)
        if self.board!=board:raise BoardNavigationError('共用讀取前看板身分不符')
        self._return_to_list()
        self.retry_height=self.connect_core.config.screen_height
        events=[];attempts=[];post=None;selected=None
        def event(name,**details):
            events.append(dict(event=name,**{k:v for k,v in details.items() if k in ('reason','method','pass_no','seconds','rows','steps')}))
            if len(events)>24:del events[0]
        try:
            self._resize_list(FALLBACK_HEIGHT)
            for attempt in range(2):
                stop();self._return_to_list()
                selected=self._query(lib_util.check_aid(aid)+command.enter)
                if selected.aid!=aid or selected.lock_post or source_index is not None and selected.index!=source_index:
                    raise BoardNavigationError('共用讀取前文章代碼或編號不符')
                self._prepare_query_article()
                transport=BoardReaderTransport(self,board,stop,event)
                transport.path='#'+aid
                key=command.enter if getattr(self,'_open_from_list',False) else command.enter*2
                self._open_from_list=False
                # Seed a fresh article terminal only after AID/list navigation.
                # The opening response must supply the source; no local body is replayed.
                from terminal_state import TerminalState
                original_terminal=self.terminal_state;original_active=self._terminal_screen_active
                self.terminal_state=TerminalState(FALLBACK_HEIGHT);self._terminal_screen_active=True
                transport.install();began=time.monotonic()
                try:
                    transport.send(key,reader);self.view='article'
                    post=transport.read_pass(dict(path='#'+aid,title=selected.title),attempt+1)
                    attempts.append(dict(pass_no=attempt+1,method=transport.last_read_method,seconds=round(time.monotonic()-began,3),outcome='read_complete'))
                except (ValueError,BoardNavigationError) as exc:
                    # Retry only from an identifiable article/list screen.
                    if self.view=='article' or reader(self._screen()):self.view='article'
                    elif isinstance(exc,BoardNavigationError) and not self.confirm_list(board):raise
                    attempts.append(dict(pass_no=attempt+1,method=getattr(transport,'last_read_method','unknown'),seconds=round(time.monotonic()-began,3),outcome='rejected',reason=str(exc)))
                    if attempt:
                        error=ArticleStalled(None,'共用24列讀取未通過完整核對，人工及既有正文保留')
                        error.capture_diagnostics=dict(reader='shared_24_page_then_overlap',attempts=attempts,events=events,reached_end=False)
                        raise error from exc
                finally:
                    transport.restore()
                    self.terminal_state=original_terminal;self._terminal_screen_active=original_active
                self._return_to_list()
                if post is not None:break
            # A verified return and same identity bracket the entire body capture.
            current=self._query(lib_util.check_aid(aid)+command.enter)
            if current.aid!=aid or current.index!=selected.index:raise BoardNavigationError('共用讀取後文章身分已變動')
            self._return_to_list()
            decoder=transport.link_decoders.get(self.connect_core.current_encoding)
            if decoder:
                post['ansi_diagnostics']['hyperlink_targets']=sorted(decoder.targets)
                targets={label:next(iter(values)) for label,values in decoder.links.items() if len(values)==1 and label in post['full_content']}
                if targets:post['link_targets']=targets
                if transport.link_frames:
                    from link_positions import resolve_links
                    mapped=resolve_links(post['full_content'],transport.link_frames)
                    if mapped:post['link_occurrences']=mapped
            post.pop('digest_path',None)
            post.update(board=board,aid=aid,index=selected.index,author=selected.author,title=selected.title,
                        url=selected.url,money=selected.money,list_date=selected.list_date,push_number=selected.push_number,
                        is_lock=False,post_status=data_type.PostStatus.EXISTS,comments=[],pass_format_check=False)
            rows=post['full_content'].splitlines()
            if len(rows)>=3 and all(rows[i].lstrip().startswith(label) for i,label in enumerate(('作者','標題','時間'))):
                post=_api_get_post._parse_post_content(self.api,post,board,post['full_content'])
            else:post.update(terminal_verified=True,headerless=True)
            post.setdefault('ansi_diagnostics',{}).update(reader='shared_24_page_then_overlap',read_attempts=len(attempts),attempts=attempts,events=events,identity_verified=True)
            return json.loads(json.dumps(post,cls=AutoJsonEncoder))
        finally:
            # Do not guess navigation after a lost connection or unknown screen.
            if self.confirm_list(board):self._restore_height()

    def _recover_stalled_article(self, exc, selected=None, get_numbering=None, fallback_attempts=None):
        match = re.fullmatch(r'get_content: stuck at line (\d+)', str(exc))
        if not match:
            return
        screen = self._screen()
        if _api_util.is_article_list(self.api, screen):
            self._require_list()
        elif any(connect_core.TargetUnit(target).is_match(screen, self.cursor)
                 for target in (screens.Target.InPost, screens.Target.PostEnd)):
            self.view = 'article'
            if get_numbering is not None:
                attempt = {'height': self.connect_core.config.screen_height, 'method': 'end_round_trip'}
                fallback_attempts.append(attempt)
                body = self._verify_end(get_numbering)
                attempt.update(verified=body is not None, numbering=get_numbering().diagnostics())
                if body:
                    return body
            self._return_to_list()
        else:
            return
        # A verified return to the list is enough to defer the article in a batch.
        # Changing terminal height here can lose that verified position.
        if (not self.index_mode and get_numbering is not None and selected.index > 0
                and self.connect_core.config.screen_height > FALLBACK_HEIGHT):
            self.operations['short_terminal_retries'] += 1
            attempt = {'height': FALLBACK_HEIGHT, 'method': 'short_terminal'}
            fallback_attempts.append(attempt)
            body = self._read_at_fallback_height(selected, get_numbering)
            attempt.update(verified=body is not None, numbering=get_numbering().diagnostics())
            if body:
                return body
        self.operations['stalled_articles'] += 1
        raise ArticleStalled(int(match[1])) from exc

    def _cursor_row(self):
        for line in self._screen().splitlines():
            if line.startswith(self.cursor):
                match = re.match(r'\s*(\d+)\s', line[len(self.cursor):])
                if match:
                    return int(match[1]), line
        return None, ''

    def _position(self, index):
        current, row = self._cursor_row()
        if current == index:
            return row
        if current is not None and abs(current - index) == 1:
            self.operations['cursor_moves'] += 1
            self._checked_send(command.up if index < current else command.down, self._list_targets())
            current, row = self._cursor_row()
            if current == index:
                return row
        self.operations['number_jumps'] += 1
        self._checked_send(str(index) + command.enter, self._list_targets())
        current, row = self._cursor_row()
        if current != index:
            raise BoardNavigationError()
        return row

    def get_newest_index(self, index_type, *, board):
        self._enter(board)
        self.operations['newest_checks'] += 1
        targets = self._list_targets() + [connect_core.TargetUnit('沒有文章...', break_detect=True)]
        if self._checked_send('$', targets) == 1:
            return 0
        self._require_list()
        return _api_get_newest_index._get_newest_index(self.api)

    def capture_board_entrance(self, board):
        return capture_ptt_entrance(self, board)

    def capture_board_metadata(self, board):
        """Walk sticky rows by cursor, query AIDs, and restore a verified list."""
        from board_metadata import heading, sticky_line
        self._enter(board)
        self._return_to_list()
        self._checked_send('$', self._list_targets())
        self._require_list()
        title = heading(self._screen(), board)
        rows = self._screen().splitlines()
        sticky_rows = [i for i, row in enumerate(rows) if sticky_line(row, self.cursor)]
        cursor_rows = [i for i, row in enumerate(rows) if row.lstrip().startswith(self.cursor)]
        if len(cursor_rows) != 1: raise BoardNavigationError('Board cursor cannot be verified')
        if sticky_rows and cursor_rows[0] < sticky_rows[-1]:
            # Some clients put '$' on the newest numbered item, above stickies.
            for _ in range(sticky_rows[-1]-cursor_rows[0]):
                self._checked_send(command.down, self._list_targets())
                self._require_list()
            if not any(row.lstrip().startswith(self.cursor) and sticky_line(row,self.cursor) for row in self._screen().splitlines()):
                raise BoardNavigationError('Cannot reach sticky rows')
        pins = []
        seen = set()
        # '$' selects the final entry. Collect backwards, then restore screen order.
        for _ in range(100):
            if self.check_stop: self.check_stop()
            row = next((r for r in self._screen().splitlines() if r.lstrip().startswith(self.cursor)), '')
            if not row:
                raise BoardNavigationError('Sticky cursor not visible')
            if not sticky_line(row, self.cursor):
                break
            selected = self._query('')
            if not re.fullmatch(r'[A-Za-z0-9_-]{8}', selected.aid) or selected.aid in seen:
                raise BoardNavigationError('Sticky identity cannot be confirmed')
            seen.add(selected.aid)
            pins.append({'aid': selected.aid, 'title': selected.title, 'author': selected.author,
                         'push_number': getattr(selected, 'push_number', None)})
            self._return_to_list()
            restored = next((r for r in self._screen().splitlines() if r.lstrip().startswith(self.cursor)), '')
            if restored.strip() != row.strip(): raise BoardNavigationError('Sticky cursor moved during query')
            self._checked_send(command.up, self._list_targets())
            self._require_list()
        else:
            raise BoardNavigationError('Sticky scan limit reached')
        self._checked_send('$', self._list_targets())
        self._require_list()
        return {'board': board, 'title': title, 'pins': list(reversed(pins)), 'complete': True}

    def _query(self, keys):
        self._open_from_list=False
        self.operations['post_queries'] += 1
        target = screens.Target.PTT1_QueryPost if self.api.config.host == data_type.HOST.PTT1 else screens.Target.PTT2_QueryPost
        core=self.connect_core
        stream=getattr(core,'_stream_screen',None);raw={};frames={}
        host='ptt.cc' if self.api.config.host==data_type.HOST.PTT1 else 'ptt2.cc'
        def capture(encoding,chunk):
            data=raw.setdefault(encoding,bytearray())
            if len(data)+len(chunk)>512_000:raise BoardNavigationError('文章查詢畫面超過診斷上限')
            data.extend(chunk)
            frames.setdefault(encoding,ArticleFrame()).feed(chunk)
            return stream(encoding,chunk)
        if callable(stream):core._stream_screen=capture
        def ready():
            frame=frames.get(getattr(core,'current_encoding',None))
            return frame.ready() if frame else True
        try:
            # q opens an any-key dialog. An appended Ctrl-L can dismiss it.
            self._checked_send(keys + command.query_post, [QueryPostTarget(target,board=self.board,host=host,ready=ready)],refresh=False)
            self.view = 'query'
            modern_aid=query_info_aid(self._screen(),self.board,host,self.cursor)
            self.selected = _api_util.parse_query_post(self.api, self._screen())
            if modern_aid and self.selected.aid!=modern_aid:raise BoardNavigationError('文章資訊 AID 解析核對不符')
            # Official postinfo command table: LEFT closes the new info menu.
            self.query_exit_key=command.left if modern_aid else command.enter
            return self.selected
        except BoardNavigationError as exc:
            if raw and self.board:
                from local_state import LOG_DIRECTORY
                from pathlib import Path
                import base64
                folder=Path(LOG_DIRECTORY)/'query-diagnostics';folder.mkdir(parents=True,exist_ok=True)
                path=folder/(str(time.time_ns())+'.json')
                path.write_text(json.dumps(dict(board=self.board,screen=self._screen(),height=core.config.screen_height,
                    encoding=core.current_encoding,raw={key:base64.b64encode(value).decode() for key,value in raw.items()}),ensure_ascii=False),encoding='utf-8')
                exc.capture_diagnostics=dict(reader='post_query',path=str(path))
            raise
        finally:
            if callable(stream):core._stream_screen=stream

    def get_post(self, board, *, index=None, aid=None, query=False, get_numbering=None, fallback_attempts=None):
        self._enter(board)
        if index is not None and query:
            self.index_mode = True
            self._return_to_list()
            row = self._position(index)
            if re.search(r'\d{1,2}/\d{1,2}\s+-\s+□\s*[（(]本文已被(?:刪除|吃掉)[）)]', row):
                return {'index': index, 'post_status': 'DELETED_BY_UNKNOWN'}
            selected = self._query('')
            if selected.index != index:
                raise BoardNavigationError()
            return {'aid': selected.aid, 'index': selected.index, 'is_lock': selected.lock_post}

        if self.view == 'query' and self.selected.aid == aid:
            selected = self.selected
        else:
            if self.index_mode:
                raise BoardNavigationError()
            self._return_to_list()
            self.operations['aid_searches'] += 1
            selected = self._query(lib_util.check_aid(aid) + command.enter)
        if selected.aid != aid:
            return {'aid': selected.aid}
        post = {
            PostField.board: board, PostField.aid: aid, PostField.index: selected.index,
            PostField.author: selected.author, PostField.title: selected.title,
            PostField.url: selected.url, PostField.money: selected.money,
            PostField.list_date: selected.list_date, PostField.push_number: selected.push_number,
            PostField.is_lock: selected.lock_post, PostField.pass_format_check: selected.lock_post,
            PostField.post_status: data_type.PostStatus.EXISTS, PostField.comments: [],
        }
        if not selected.lock_post:
            try:
                body, has_control_code = self._read_selected_body(selected, get_numbering, fallback_attempts)
            except ArticleNoContent:
                self._acknowledge_empty_article()
                post['no_content'] = True
            else:
                post.update({PostField.full_content: body, PostField.has_control_code: has_control_code,
                             PostField.is_unconfirmed: self.api.Unconfirmed})
                if len(body.split('\n', 3)) >= 3:
                    post = _api_get_post._parse_post_content(self.api, post, board, body)
        return json.loads(json.dumps(post, cls=AutoJsonEncoder))

    def _prepare_query_article(self):
        if getattr(self,'view',None)=='query' and getattr(self,'query_exit_key',command.enter)==command.left:
            selected=self.selected
            self._return_to_list()
            self.selected=selected
            self._open_from_list=True

    def _read_selected_body(self, selected, get_numbering, fallback_attempts):
        self._prepare_query_article()
        if self.capture_mode == 'page':
            body = self._read_article_pages(get_numbering)
            self.api.Unconfirmed = False
            return body, False
        if get_numbering is not None and self.connect_core.config.screen_height == FALLBACK_HEIGHT:
            body = self._read_numbered_article(get_numbering)
            numbering = get_numbering()
            fallback_attempts.append({'height': FALLBACK_HEIGHT, 'method': 'short_terminal_from_login',
                                      'verified': body is not None, 'numbering': numbering.diagnostics()})
            if body is None:
                self._return_to_list()
                if numbering.wrap_failure == 'overlap_not_verified':
                    raise ArticleStalled(numbering.last_range[1] if numbering.last_range else None,
                                         '24 列讀取無法核對折行後的重疊正文')
                if numbering.width_mismatches:
                    raise ArticleStalled(numbering.last_range[1] if numbering.last_range else None,
                                         '24 列讀取無法核對畫面折行與文章行號')
                raise ArticleStalled(numbering.last_window[1] if numbering.last_window else None)
            self.api.Unconfirmed = False
            return body, False
        if (get_numbering is not None and self.wrapped_line_retry
                and self.connect_core.config.screen_height > FALLBACK_HEIGHT):
            attempt = {'height': FALLBACK_HEIGHT, 'method': 'wrapped_page_retry'}
            fallback_attempts.append(attempt)
            try:
                body = self._read_at_fallback_height(selected, get_numbering, attempt)
            finally:
                attempt['numbering'] = get_numbering().diagnostics()
            attempt['verified'] = body is not None
            if body is None:
                raise ArticleStalled(get_numbering().last_range[1] if get_numbering().last_range else None,
                                     '相容讀取無法核對折行後的完整正文')
            self.api.Unconfirmed = False
            return body, False
        try:
            body, has_control_code = line_reader.get_content(self.api)
        except exceptions.UnknownError as exc:
            body = self._recover_stalled_article(exc, selected, get_numbering, fallback_attempts)
            if body is None:
                raise
            return body, False
        if body is None:
            if self._is_empty_article_notice():
                raise ArticleNoContent()
            raise BoardNavigationError()
        self.view = 'article'
        return body, has_control_code


def capture_ptt_entrance(session, board):
    """Capture board-owned static memo screens, then verify return to that board.

    Hook only the memo request, never login. No article keys are sent from an
    unknown screen, and no version is published before returning to the list.
    """
    import re
    from PyPtt import connect_core, screens, command
    from ansi_capture import ColorScreen
    from article_frame import ArticleFrame
    session._enter(board)
    session._require_list(board)
    core=session.connect_core
    height=core.config.screen_height
    stream=core._stream_screen
    buffers={};frames={};pages=[]

    def capture(encoding,chunk):
        buf=buffers.setdefault(encoding,bytearray())
        if len(buf)+len(chunk)>512_000:raise BoardNavigationError('進版畫面超過擷取上限')
        buf.extend(chunk)
        frames.setdefault(encoding,ArticleFrame()).feed(chunk)
        return stream(encoding,chunk)

    def memo(screen):
        footer=next((line.strip() for line in reversed(screen.splitlines()) if line.strip()),'')
        return bool(re.search(r'請?按?任意鍵.*(?:繼續|返回|離開)',footer))

    class MemoTarget(connect_core.TargetUnit):
        def __init__(self):super().__init__(screens.Target.AnyKey,break_detect=True)
        def is_match(self,screen,cursor):
            frame=frames.get(core.current_encoding)
            return bool(frame and frame.ready() and memo(screen))

    def targets():return [MemoTarget()]+session._list_targets()
    core._stream_screen=capture
    try:
        # Replay a verified list redraw too, retaining inherited SGR state.
        session._checked_send(command.refresh,session._list_targets())
        session._require_list(board)
        session._checked_send('b',targets(),refresh=False)
        for step in range(16):
            if session.check_stop:session.check_stop()
            screen=session._screen()
            if session.confirm_list(board):
                session.entrance_status='saved' if pages else 'not_present'
                return pages
            if not memo(screen):raise BoardNavigationError('無法確認進版畫面；未送出下一個按鍵')
            session.view='entrance'
            if re.search(r'^(?:本板|本看板|此看板).*(?:尚未|沒有|未設).*(?:進板|進版)',screen.strip()):
                session._checked_send(command.space,session._list_targets(),refresh=False)
                if not session.confirm_list(board):raise BoardNavigationError('進版返回看板核對失敗')
                session.entrance_status='not_configured';return []
            data=bytes(buffers.get(core.current_encoding,b''))
            if b'\x1b[2J' not in data:raise BoardNavigationError('進版未取得完整清屏畫面')
            rows=ColorScreen(height).replay(data,core.current_encoding)
            plain='\n'.join(str(row) for row in rows)
            def normalize(value):
                lines=[row.rstrip() for row in value.split('\n')]
                while lines and not lines[-1]:lines.pop()
                return lines
            if '\ufffd' in plain or normalize(plain)!=normalize(screen):
                raise BoardNavigationError('進版配色畫面與終端文字核對不符')
            if len(rows)!=height:raise BoardNavigationError('進版畫面高度核對失敗')
            # Remove only unused rows below the footer. Interior blank space,
            # painted backgrounds and all source positions remain intact.
            last=max((i for i,row in enumerate(rows) if str(row).strip() or
                      any(any(str(c).startswith('b') for c in style) for _,style in row.runs())),default=-1)+1
            rows=rows[:last]
            runs=[row.runs() for row in rows]
            page=dict(rows=runs,screen='\n'.join(map(str,rows)),capture_height=height)
            if pages and page==pages[-1]:raise BoardNavigationError('進版重複畫面，未確認返回列表')
            pages.append(page)
            session._checked_send(command.space,targets(),refresh=False)
        raise BoardNavigationError('進版超過靜態畫面頁數上限')
    except Exception as exc:
        # This hook starts only after a verified board entry; never captures login.
        from local_state import LOG_DIRECTORY
        from pathlib import Path
        import base64,time
        folder=Path(LOG_DIRECTORY)/'entrance-diagnostics';folder.mkdir(parents=True,exist_ok=True)
        path=folder/(str(time.time_ns())+'.json')
        diagnostic=dict(board=board,height=height,view=session.view,encoding=core.current_encoding,
                        screen=session._screen(),reason=str(exc),raw={key:base64.b64encode(value).decode() for key,value in buffers.items()})
        path.write_text(json.dumps(diagnostic,ensure_ascii=False),encoding='utf-8')
        exc.entrance_diagnostics=str(path)
        raise
    finally:
        core._stream_screen=stream
        # A known memo can be dismissed safely. Unknown screens are left alone.
        if not session.confirm_list(board) and memo(session._screen()):
            session._checked_send(command.space,session._list_targets(),refresh=False)

