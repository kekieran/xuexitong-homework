"""Incremental homework sync. No answer submission endpoints are used here."""
from __future__ import annotations
import base64
import hashlib
import html
import json
import os
import re
import subprocess
import threading
import time
import unicodedata
import ctypes
from contextlib import ExitStack, contextmanager
from concurrent.futures import ThreadPoolExecutor, as_completed
import copy
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit
from playwright.sync_api import sync_playwright
import homework_courses as courses
import homework_docs as docs
import homework_dom as dom
import homework_http as http_pool
import homework_runtime as runtime
import homework_shared as shared
import homework_lab as lab
import homework_school as school
from homework_navigation import IDENTITY_MISMATCH, LIST_ENTRY_ERRORS

_DEFAULT_SYNC_PLAYWRIGHT = sync_playwright

DATA_DIR = runtime.DATA_DIR
PROFILE_DIR = runtime.PROFILE_DIR
CHAOXING_CDP_URL = os.environ.get('CHAOXING_CDP_URL', 'http://127.0.0.1:9222')
STATE_FILE = DATA_DIR / 'state.json'
DRAFTS_FILE = DATA_DIR / 'answer_drafts.json'
OVERRIDES_FILE = DATA_DIR / 'assignment_overrides.json'
_OVERRIDES_CACHE = (None, {})
LOG_FILE = DATA_DIR / 'reminder.log'
LATEST_FILE = DATA_DIR / 'latest_assignments.txt'
CONTENT_DIR = DATA_DIR / 'homework_content'
NOTICE_URL = 'https://notice.chaoxing.com/pc/notice/myNotice'
NOTICE_API_URL = 'https://notice.chaoxing.com/pc/notice/getNoticeList'
COURSES_URL = 'https://mooc1-2.chaoxing.com/course/phone/courselistdata?courseFolderId=0&isFiled=0&query='
_DEFAULT_COURSES_URL = COURSES_URL
STATE_LOCK = threading.RLock()
CONNECTED_BROWSER = None
BACKGROUND_CONTEXTS = {}
PROGRESS = lambda message: None
CONTENT_VERSION = 2
ERROR_BACKOFF = timedelta(minutes=30)   # a failed read is not retried before this
# Which build of the program is running (taken at import, so editing a file
# later does not change it). A failure left by another build may be fixed now.
CODE_STAMP = str(max(p.stat().st_mtime_ns for p in Path(__file__).resolve().parent.glob('*.py')))
METADATA_MAX_AGE = timedelta(hours=6)   # cached deadline/status is refreshed after this
ACTIVE_LOOKBACK_DAYS = 75
HISTORY_FOLD_DAYS = 45
TOAST_APP_ID = r'{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'

def now_iso():
    """当前本地时间戳（秒精度），委托 homework_shared 统一实现。"""
    return shared.iso_timestamp()

def normalize(value):
    """NFKC 归一化（全角转半角等）后再按 shared.compact_title 去掉标点比较。"""
    return shared.compact_title(unicodedata.normalize('NFKC', value or ''))

_SENSITIVE_QS_RE = re.compile(r'([?&](?:enc|token|password|passwd|pwd|cookie|sessionid|jsessionid|uname|username|account|phone|mobile)=)([^&#\s"\']+)', re.I)
_SENSITIVE_HDR_RE = re.compile(r'((?:Cookie|Set-Cookie|Authorization)\s*:\s*)([^\r\n]+)', re.I)
_SENSITIVE_KV_RE = re.compile(r'((?:password|passwd|pwd|cookie|uname|username|account|phone|mobile)\s*=\s*)([^\s,;]+)', re.I)


def redact_sensitive(text):
    value = str(text or '')
    value = _SENSITIVE_QS_RE.sub(r'\1[REDACTED]', value)
    value = _SENSITIVE_HDR_RE.sub(r'\1[REDACTED]', value)
    value = _SENSITIVE_KV_RE.sub(r'\1[REDACTED]', value)
    return value


def safe_error(exc):
    # Playwright request exceptions can include authentication headers in Call log.
    line = str(exc).split('Call log:')[0].splitlines()
    return redact_sensitive(re.sub(r'https?://\S+', '[请求地址]', line[0] if line else type(exc).__name__))[:180]

def log(message):
    cleaned = redact_sensitive(message)
    with LOG_FILE.open('a', encoding='utf-8') as f:
        f.write(f'[{now_iso()}] {cleaned}\n')
    PROGRESS(cleaned)

def read_json(path, fallback):
    """读取 JSON 文件；文件不存在返回 fallback，损坏时抛出（委托 homework_shared）。"""
    return shared.read_json_file(path, fallback)

def write_json(path, value):
    """在 STATE_LOCK 内原子写入 JSON；临时名与缩进格式沿用既有约定。

    实际落盘由 homework_shared.write_json_file 完成（临时文件 + 整体替换），
    但写锁语义仍由本模块的 STATE_LOCK 提供，调用方无需额外加锁。
    """
    with STATE_LOCK:
        shared.write_json_file(path, value)

@contextmanager
def process_transaction(name, wait_ms=0):
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p)
    kernel.CreateMutexW.restype = ctypes.c_void_p
    kernel.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_ulong)
    kernel.ReleaseMutex.argtypes = (ctypes.c_void_p,)
    kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
    handle = kernel.CreateMutexW(None, 0, name)
    if not handle:
        raise RuntimeError('无法建立同步锁，请稍后重试')
    acquired = kernel.WaitForSingleObject(handle, wait_ms) in (0, 128)
    try:
        if not acquired:
            raise RuntimeError('另一个作业刷新或填入操作正在进行，请稍后重试')
        yield
    finally:
        if acquired:
            kernel.ReleaseMutex(handle)
        kernel.CloseHandle(handle)

def browser_operation(wait_ms=30000):
    return process_transaction('Local\\ChaoxingHomeworkBrowserOperation_' + runtime.PROJECT_ID, wait_ms)

def draft_transaction():
    return process_transaction('Local\\ChaoxingHomeworkDraftTransaction_' + runtime.PROJECT_ID, 10000)

def parse_datetime(value):
    """Canonical parser for stored and scraped timestamps.

    Timezone-aware input is converted to local naive time so every comparison in
    this module uses one clock. Two callers intentionally keep their own deadline
    handling: homework_fill._deadline_reason accepts a trailing 'Z' and compares
    timezone-aware, homework_workspace.dashboard normalises only aware values.
    Merge them only after checking those comparisons.
    """
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(value)
        return parsed.astimezone().replace(tzinfo=None) if parsed.tzinfo else parsed
    except (ValueError, TypeError):
        return None

def standard_time(value, reference=None):
    if not value:
        return None
    found = re.search(r'(?:(\d{4})[-/.])?(\d{1,2})[-/.](\d{1,2})[ T\s]+(\d{1,2}):(\d{2})(?::(\d{2}))?', str(value).replace('年', '-').replace('月', '-').replace('日', ''))
    if not found:
        return None
    year, month, day, hour, minute, sec = found.groups()
    ref = parse_datetime(reference) or datetime.now()
    try:
        candidate = datetime(int(year or ref.year), int(month), int(day), int(hour), int(minute), int(sec or 0))
        if not year and not reference and candidate > ref + timedelta(days=180):
            candidate = candidate.replace(year=candidate.year - 1)
        if not year and reference:
            candidates = []
            for y in (ref.year - 1, ref.year, ref.year + 1):
                try:
                    candidates.append(candidate.replace(year=y))
                except ValueError:
                    pass
            candidate = min(candidates, key=lambda x: abs(x - ref))
        return candidate.isoformat(timespec='minutes')
    except ValueError:
        return None

def time_fields(text, reference=None):
    def pick(labels):
        m = re.search(r'(?<!补交)(?:' + labels + r')\s*[：:]\s*([^\r\n]+)', text)
        return standard_time(m.group(1), reference) if m else None
    start, end = pick('开始时间|发布时间'), pick('截止时间|结束时间|截止日期')
    date_pattern = r'(?:\d{4}[-/.])?\d{1,2}[-/.]\d{1,2}\s+\d{1,2}:\d{2}(?::\d{2})?'
    interval = re.search(
        r'(?:作答时间|考试时间)\s*[：:|]?\s*(' + date_pattern + r')\s*(?:至|~|～|—|-|到)\s*(' + date_pattern + ')',
        text,
    )
    if interval:
        start = standard_time(interval.group(1), reference)
        end = standard_time(interval.group(2), start or reference)
    return start, end

def load_state():
    """Load and normalise every stored record.

    Write-only fields: identity_source, source_notice_ids, last_seen,
    deadline_reason, question_count, requirements, content_images and the
    legacy_* snapshots are written for provenance (and read by older builds),
    but no decision in this codebase reads them back - retention.summary() only
    carries them through history compaction. Keep them unless the on-disk format
    is deliberately migrated; they are not dead code to delete.
    """
    with STATE_LOCK:
        state = read_json(STATE_FILE, {'version': 2, 'assignments': {}})
    if isinstance(state.get('course_meta'), dict):
        state['course_meta'].pop('course_meta', None)
    for key, r in state.setdefault('assignments', {}).items():
        r['key'] = key
        r.setdefault('identities', dom.url_identity(r.get('work_url')))
        r.setdefault('entry_url', r.get('work_url'))
        r.setdefault('deadline_kind', 'known' if parse_datetime(r.get('deadline')) else 'unknown')
        if r.get('source_kind') == 'exam' and r.get('readonly'):
            r.pop('readonly', None)
        if not isinstance(r.get('questions'), list):
            r['questions'] = []
        if r.get('content_version') != CONTENT_VERSION:
            r.setdefault('content_status', '待重新读取原题')
        for field in ('content_images', 'attachments', 'source_notice_ids'):
            if not isinstance(r.get(field), list):
                r[field] = []
    return state

def save_state(state):
    state['version'] = 2
    write_json(STATE_FILE, state)


def checkpoint_state(state):
    """Save mid-sync progress; a failed save must never abort the sync.

    The records stay in memory and _save_after_sync writes them at the end,
    where a persistent disk problem is still reported.
    """
    try:
        save_state(state)
    except OSError as exc:
        log(f'中途保存进度失败，继续读取：{safe_error(exc)}')


def resolve_alias(aliases, key):
    """Follow a record-alias chain to its final key.

    Pure and in-memory on purpose: callers pass the alias map they already hold,
    so a merge published by another process mid-pass cannot desynchronise them.
    """
    seen = set()
    while key in aliases and key not in seen:
        seen.add(key)
        key = aliases[key]
    return key


def local_overrides():
    """Local choices are independent of crawled metadata and survive key aliases."""
    global _OVERRIDES_CACHE
    with STATE_LOCK:
        def stamp(path):
            st = path.stat() if path.exists() else None
            return str(path), st.st_mtime_ns if st else None, st.st_size if st else None
        signature = (stamp(OVERRIDES_FILE), stamp(STATE_FILE))
        if signature != _OVERRIDES_CACHE[0]:
            aliases = read_json(STATE_FILE, {}).get('record_aliases', {})
            resolved = {}
            for key, value in read_json(OVERRIDES_FILE, {}).items():
                key = resolve_alias(aliases, key)
                if key not in resolved or value.get('updated_at', '') > resolved[key].get('updated_at', ''):
                    resolved[key] = value
            _OVERRIDES_CACHE = (signature, resolved)
        return _OVERRIDES_CACHE[1]


def effective_record(item, overrides=None):
    result = dict(item)
    local = (local_overrides() if overrides is None else overrides).get(item.get('key'), {})
    result['local_settings'] = dict(local)
    if local.get('deadline'):
        result.update(deadline=local['deadline'], deadline_kind='known', deadline_source='local')
    return result


VALID_RESOLUTIONS = frozenset(('confirm_active', 'mark_completed', 'dismiss_notice'))


def set_local_override(key, completed=None, deadline=None, resolution=None):
    global _OVERRIDES_CACHE
    if resolution is not None:
        if resolution not in VALID_RESOLUTIONS:
            raise ValueError('无效的核实处理方式')
        if resolution == 'mark_completed':
            completed = True
        elif completed is None:
            completed = False
    elif completed is None:
        completed = False
    if not isinstance(completed, bool):
        raise ValueError('完成状态格式不正确')
    if deadline is not None and (not isinstance(deadline, str) or not parse_datetime(deadline)):
        raise ValueError('请选择有效的截止日期和时间')
    with STATE_LOCK:
        key = canonical_key(key)
        if key not in load_state().get('assignments', {}):
            raise ValueError('找不到这份作业，请刷新列表')
        values = dict(local_overrides())
        if completed or deadline or resolution:
            entry = {
                'completed': completed,
                'deadline': shared.iso_timestamp(parse_datetime(deadline), timespec='minutes') if deadline else None,
                'updated_at': shared.iso_timestamp(timespec='microseconds'),
            }
            if resolution:
                entry['resolution'] = resolution
            values[key] = entry
        else:
            values.pop(key, None)
        write_json(OVERRIDES_FILE, values)
        _OVERRIDES_CACHE = (None, {})
    return dict(values.get(key, {}))


def infer_record_state(item, now=None):
    """Cross-validate multiple signals to infer status when authoritative status is unknown.

    Returns a dict of inferred fields (empty if no safe inference can be made).
    """
    if not isinstance(item, dict):
        return {}
    now = now or datetime.now()
    status = item.get('status') or 'unknown'
    deadline = parse_datetime(item.get('deadline'))
    start = parse_datetime(item.get('start'))
    lifecycle = item.get('lifecycle_status') or ''
    if lifecycle in {'not_started', 'redo', 'overdue_open', 'closed_unsubmitted', 'submitted'}:
        return {}
    if start and now < start and status in {'pending', 'not_started', 'unknown'}:
        return {
            'status': 'not_started',
            'lifecycle_status': 'not_started',
            'availability': 'not_started',
            'status_source': 'inferred',
            'inferred_basis': '开始时间尚未到达',
            'status_label': f'未开始 · {start.month:02d}月{start.day:02d}日 {start:%H:%M} 开放',
        }
    if status in {'pending', 'submitted', 'not_started'}:
        return {}
    # 禁入项 3：读取失败 / 超时 / 登录失效不进 review，依据已有信号推断
    if item.get('content_error'):
        if deadline and deadline <= now:
            return {
                'status_source': 'inferred',
                'inferred_basis': '已过截止时间（读取失败待重试）',
                'lifecycle_status': 'inferred',
                'status_label': '推断（依据：已过截止时间，读取失败待重试）',
                '_inferred_group': 'history',
            }
        if deadline and deadline > now:
            return {
                'status': 'pending',
                'status_source': 'inferred',
                'inferred_basis': '距截止时间未到（读取失败待重试）',
                'lifecycle_status': 'inferred',
                'status_label': '推断（依据：距截止时间未到，读取失败待重试）',
                '_inferred_group': 'active',
            }
        if item.get('deadline_kind') == 'none':
            return {
                'status': 'pending',
                'status_source': 'inferred',
                'inferred_basis': '平台无截止时间（读取失败待重试）',
                'lifecycle_status': 'inferred',
                'status_label': '推断（依据：平台无截止时间，读取失败待重试）',
                '_inferred_group': 'active',
            }
        notice_dt = parse_datetime(item.get('notice_sent'))
        if notice_dt and (now - notice_dt) > timedelta(days=14):
            return {
                'status_source': 'inferred',
                'inferred_basis': '通知已超14天且读取失败',
                'lifecycle_status': 'inferred',
                'status_label': '推断（依据：通知已超14天且读取失败）',
                '_inferred_group': 'history',
            }
    # 多路径交叉验证推断
    urls = [str(item.get(k) or '').lower() for k in ('work_url', 'answer_url', 'entry_url')]
    if any('/selectworkquestionyipiyue' in u or '/preview' in u or '/view' in u for u in urls):
        return {
            'status': 'submitted',
            'status_source': 'inferred',
            'inferred_basis': '仅含只读查看/批阅链接',
            'lifecycle_status': 'inferred',
            'status_label': '推断（依据：仅含只读查看/批阅链接）',
            '_inferred_group': 'history',
        }
    if any('/dohomework' in u or '/dowork' in u for u in urls):
        if deadline and deadline <= now:
            return {
                'status_source': 'inferred',
                'inferred_basis': '已过截止时间',
                'lifecycle_status': 'inferred',
                'status_label': '推断（依据：已过截止时间）',
                '_inferred_group': 'history',
            }
        return {
            'status': 'pending',
            'status_source': 'inferred',
            'inferred_basis': '存在可作答入口链接',
            'lifecycle_status': 'inferred',
            'status_label': '推断（依据：存在可作答入口链接）',
            '_inferred_group': 'active',
        }
    if deadline and deadline > now:
        return {
            'status': 'pending',
            'status_source': 'inferred',
            'inferred_basis': '截止时间尚未到来',
            'lifecycle_status': 'inferred',
            'status_label': '推断（依据：截止时间尚未到来）',
            '_inferred_group': 'active',
        }
    if deadline and deadline <= now:
        return {
            'status_source': 'inferred',
            'inferred_basis': '截止时间已过',
            'lifecycle_status': 'inferred',
            'status_label': '推断（依据：截止时间已过）',
            '_inferred_group': 'history',
        }
    if item.get('deadline_kind') == 'none':
        return {
            'status': 'pending',
            'status_source': 'inferred',
            'inferred_basis': '已核实无截止常规作业',
            'lifecycle_status': 'inferred',
            'status_label': '推断（依据：已核实无截止常规作业）',
            '_inferred_group': 'active',
        }
    return {}


def review_diagnostics(item, now=None):
    """Evaluate strict review entry conditions (section 5) and four forbidden categories.

    Returns None if the item does NOT belong in review; otherwise returns
    {'reason': ..., 'prompt': ...}.
    """
    eff = effective_record(item)
    local = eff.get('local_settings') or {}
    if local.get('completed') or local.get('resolution') in VALID_RESOLUTIONS:
        return None
    now = now or datetime.now()
    deadline = parse_datetime(eff.get('deadline'))
    start = parse_datetime(eff.get('start'))
    lifecycle = eff.get('lifecycle_status') or ''
    status = eff.get('status') or 'unknown'
    # 四类禁入项
    if lifecycle == 'not_started' or status == 'not_started' or (start and now < start):
        return None
    if eff.get('deadline_kind') == 'none' and status in {'pending', 'unknown'}:
        return None
    if eff.get('content_error') and not eff.get('status_conflict'):
        return None
    if status == 'submitted' or eff.get('availability') in {'closed', 'overdue_open'} or lifecycle in {'redo', 'overdue_open', 'closed_unsubmitted'}:
        return None
    if deadline and deadline <= now and not eff.get('status_conflict') and not eff.get('review_required'):
        return None
    if status == 'pending' and deadline and deadline > now and not eff.get('status_conflict') and not eff.get('review_required'):
        return None

    # 三大准入条件
    if eff.get('status_conflict'):
        return {
            'reason': 'conflict',
            'prompt': '不同页面返回的提交状态不一致，请确认是否仍需完成或已提交。',
        }
    if eff.get('review_required'):
        return {
            'reason': 'manual_check',
            'prompt': str(eff.get('review_prompt') or '平台状态存在异常，请核对后选择处理方式。'),
        }
    if status == 'unknown' and not deadline and eff.get('deadline_kind') != 'none':
        inferred = infer_record_state(eff, now=now)
        if inferred:
            return None
        return {
            'reason': 'ambiguous_notice',
            'prompt': '仅收到通知且无截止时间与作答入口，请确认是否仍需完成。',
        }
    if status == 'pending' and not deadline and eff.get('deadline_kind') != 'none':
        return {
            'reason': 'deadline',
            'prompt': '平台未提供截止时间，请设置截止时间或确认处理方式。',
        }
    return None


def record_group(item):
    item = effective_record(item)
    local = item['local_settings']
    if local.get('completed') or local.get('resolution') in {'mark_completed', 'dismiss_notice'}:
        return 'history'
    # 旧学期的作业归入历史；用户手动确认仍需完成的除外。
    if item.get('past_semester') and local.get('resolution') != 'confirm_active':
        return 'history'
    if item.get('status') == 'submitted' or item.get('availability') == 'closed' or item.get('lifecycle_status') == 'closed_unsubmitted':
        return 'history'
    if item.get('lifecycle_status') == 'redo':
        return 'active'
    if item.get('lifecycle_status') == 'overdue_open' or item.get('availability') == 'overdue_open':
        return 'active'
    if item.get('lifecycle_status') == 'not_started' or item.get('status') == 'not_started':
        return 'active'
    if local.get('resolution') == 'confirm_active':
        return 'active'
    if (item.get('status_conflict') or item.get('review_required')) and review_diagnostics(item) is not None:
        return 'review'
    now = datetime.now()
    start = parse_datetime(item.get('start'))
    if start and now < start and item.get('status') in {'pending', 'not_started', 'unknown'}:
        return 'active'
    deadline = parse_datetime(item.get('deadline'))
    if deadline and deadline <= now:
        return 'history'
    if item.get('status') == 'pending' and (deadline or item.get('deadline_kind') == 'none'):
        return 'active'
    if item.get('lifecycle_status') == 'ongoing' and ((deadline and deadline > now) or item.get('deadline_kind') == 'none'):
        return 'active'
    inferred = infer_record_state(item, now=now)
    if inferred.get('_inferred_group'):
        return inferred['_inferred_group']
    if review_diagnostics(item, now=now) is not None:
        return 'review'
    return 'active' if (deadline and deadline > now) or item.get('deadline_kind') == 'none' else 'history'

def active_pending(state):
    return sorted([effective_record(a) for a in state.get('assignments', {}).values() if record_group(a) == 'active'], key=lambda a: a.get('deadline') or '9999')

def match_record(records, candidate):
    identities = set(candidate.get('identities') or [])
    if identities:
        matches = [k for k, r in records.items() if identities.intersection(r.get('identities') or [])]
        if len(matches) == 1:
            return matches[0]
    pair = normalize(candidate.get('course')), normalize(candidate.get('title'))
    matches = []
    for key, r in records.items():
        if (candidate.get('source_kind') == lab.SOURCE_KIND) != (r.get('source_kind') == lab.SOURCE_KIND):
            continue
        if (normalize(r.get('course')), normalize(r.get('title'))) != pair:
            continue
        old = r.get('identities') or []
        # Reused titles must not merge different courses, classes, or IDs of the same type.
        conflict = False
        if identities and old:
            # Only an observed redirect/form can prove taskrefId -> workId aliases.
            if not identities.intersection(old):
                conflict = True
            if not any(a.split(':')[:3] == b.split(':')[:3] for a in identities for b in old):
                conflict = True
            if any(a.rsplit(':', 1)[0] == b.rsplit(':', 1)[0] and a != b for a in identities for b in old):
                conflict = True
        if not conflict:
            matches.append(key)
    return matches[0] if len(matches) == 1 else None

def merge_record(records, candidate):
    """Merge one crawled candidate into `records`, mutating it in place.

    Returns the stored record for convenience; both call sites rely on the
    in-place update, which is why the return value is not read there.
    """
    key = match_record(records, candidate)
    if not key:
        identity = '|'.join(sorted(candidate.get('identities') or [])) or normalize(candidate['course']) + '|' + normalize(candidate['title'])
        key = 'work:' + hashlib.sha256(identity.encode()).hexdigest()[:24]
        records.setdefault(key, {'key': key, 'first_seen': now_iso(), 'questions': [], 'status': 'unknown'})
    record = records[key]
    # A verified removal of the deadline must clear an older date. Historical
    # reminder messages cannot change current platform metadata.
    if (candidate.get('source_kind') == lab.SOURCE_KIND
            and candidate.get('deadline_source') == 'detail'
            and candidate.get('deadline_kind') == 'none'):
        record.update(deadline=None, deadline_kind='none', deadline_source='detail')
        record.pop('availability', None)
    incoming_notice = parse_datetime(candidate.get('notice_sent'))
    known_notice = parse_datetime(record.get('deadline_notice_time') or record.get('notice_sent'))
    stale_notice = bool(incoming_notice and known_notice and incoming_notice < known_notice)
    candidate_deadline = candidate.get('deadline')
    accept_deadline = bool(candidate_deadline)
    if candidate.get('deadline_source') == 'notice' and (record.get('deadline')
            or (record.get('source_kind') == lab.SOURCE_KIND and record.get('deadline_source') == 'detail')):
        if stale_notice:
            accept_deadline = False
        checked = parse_datetime(record.get('metadata_checked_at'))
        if record.get('deadline_source') == 'detail' and (not incoming_notice or (checked and incoming_notice <= checked)):
            accept_deadline = False
    if accept_deadline and record.get('deadline') and candidate_deadline != record['deadline']:
        record['metadata_needs_check'] = True
        record.pop('overdue_probe_deadline', None)
        if (parse_datetime(candidate_deadline) or datetime.min) > datetime.now():
            record.pop('availability', None)
            if record.get('lifecycle_status') in {'closed_unsubmitted', 'overdue_open'}:
                record['lifecycle_status'] = 'ongoing'
    for field in ('identities', 'source_notice_ids'):
        record[field] = sorted(set(record.get(field) or []) | set(candidate.get(field) or []))
    for field, value in candidate.items():
        if field in {'identities', 'source_notice_ids', 'key', 'first_seen'} or value is None or value == '' or value == []:
            continue
        if field == 'status' and value == 'unknown' and record.get('status') in {'pending', 'submitted', 'not_started'}:
            continue
        if field in {'deadline', 'deadline_source'} and not accept_deadline:
            continue
        if (field == 'deadline_kind' and candidate.get('source_kind') == lab.SOURCE_KIND
                and ((candidate.get('deadline_source') == 'notice' and not accept_deadline)
                     or (value == 'unknown' and record.get(field) in {'known', 'none'}))):
            continue
        if field == 'course' and not courses.is_valid_course_name(value) and courses.is_valid_course_name(record.get('course')):
            continue
        if field in {'entry_url', 'notice_sent'} and stale_notice and record.get(field):
            continue
        if field == 'start' and stale_notice and record.get('start'):
            continue
        if field == 'lab_report':
            record[field] = dict(record.get(field) or {}, **{k: v for k, v in value.items() if v not in (None, '')})
            continue
        record[field] = value
    if parse_datetime(record.get('deadline')):
        record['deadline_kind'] = 'known'
    if accept_deadline and incoming_notice:
        record['deadline_notice_time'] = candidate.get('notice_sent')
    if candidate.get('list_checked_at') or candidate.get('status_checked_at'):
        record['list_checked_at'] = candidate.get('list_checked_at') or candidate.get('status_checked_at')
    record['last_seen'] = now_iso()
    update_field_sources(record)
    return record


def update_field_sources(record):
    """Maintain per-field provenance (course/title/deadline/status/content)."""
    if not isinstance(record, dict):
        return {}
    sources = dict(record.get('field_sources') or {})
    now = now_iso()

    def _entry(source, state, updated_at=''):
        return {'source': source, 'state': state, 'updated_at': updated_at or now}

    course_val = str(record.get('course') or '').strip()
    sources['course'] = _entry(
        'course_catalog' if courses.is_valid_course_name(course_val) else 'unknown',
        'verified' if courses.is_valid_course_name(course_val) else 'missing',
        record.get('list_checked_at') or record.get('last_seen') or now,
    )
    title_val = str(record.get('title') or '').strip()
    sources['title'] = _entry(
        record.get('source_kind') or 'platform',
        'verified' if title_val else 'missing',
        record.get('list_checked_at') or record.get('last_seen') or now,
    )
    dl_kind = record.get('deadline_kind')
    dl_src = record.get('deadline_source') or ('detail' if record.get('deadline') else 'unknown')
    dl_state = 'verified' if (record.get('deadline') or dl_kind == 'none') else 'missing'
    sources['deadline'] = _entry(dl_src, dl_state, record.get('metadata_checked_at') or record.get('list_checked_at') or now)

    st_val = record.get('status') or 'unknown'
    sources['status'] = _entry(
        'local_override' if record.get('status_source') == 'local' else ('inferred' if record.get('status_source') == 'inferred' else 'platform_list'),
        'verified' if st_val in {'pending', 'submitted', 'not_started'} else ('inferred' if record.get('status_source') == 'inferred' else 'missing'),
        record.get('list_checked_at') or record.get('status_checked_at') or now,
    )
    has_content = bool(record.get('questions') or record.get('instructions_text') or record.get('extracted_docs'))
    content_state = 'verified' if (has_content and record.get('content_complete') is not False) else ('partial' if has_content else 'missing')
    sources['content'] = _entry(
        'lab_api' if record.get('source_kind') == lab.SOURCE_KIND else ('l4_render' if record.get('l4_rendered') else 'http_dom'),
        content_state,
        record.get('content_last_read') or now,
    )
    record['field_sources'] = sources
    return sources


def summarize_field_completeness(assignments):
    """Aggregate field completeness rates across active/review assignments for last_stats."""
    fields_list = ('course', 'title', 'deadline', 'status', 'content')
    counts = {f: {'verified': 0, 'total': 0} for f in fields_list}
    for rec in (assignments or {}).values():
        if not isinstance(rec, dict) or record_group(rec) == 'history':
            continue
        fs = rec.get('field_sources') or update_field_sources(rec)
        for f in fields_list:
            counts[f]['total'] += 1
            if (fs.get(f) or {}).get('state') in {'verified', 'partial'}:
                counts[f]['verified'] += 1
    rates = {}
    total_v = 0
    total_n = 0
    for f, c in counts.items():
        total_v += c['verified']
        total_n += c['total']
        rates[f] = round(c['verified'] / c['total'], 3) if c['total'] else 1.0
    rates['overall'] = round(total_v / total_n, 3) if total_n else 1.0
    return rates


def merge_draft_answers(base, incoming, *, incoming_wins=False):
    """Merge answer maps with an explicit conflict policy."""
    merged = dict(base or {})
    for qid, answer in (incoming or {}).items():
        if incoming_wins or qid not in merged:
            merged[qid] = answer
    return merged


def merge_draft_records(base, incoming, *, incoming_wins=False):
    """Merge two draft records (answers and legacy_text) with an explicit conflict policy."""
    merged = dict(base or {})
    merged['answers'] = merge_draft_answers(
        merged.get('answers'), (incoming or {}).get('answers'), incoming_wins=incoming_wins)
    old_text = (incoming or {}).get('legacy_text') or ''
    if old_text and old_text not in (merged.get('legacy_text') or ''):
        merged['legacy_text'] = ((merged.get('legacy_text') or '') + '\n\n' + old_text).strip()
    return merged

def reconcile_aliases(state):
    """Coalesce only identities proven by observed URL/form fields; preserve originals."""
    records = state['assignments']
    changed = True
    while changed:
        changed = False
        keys = list(records)
        for index, key in enumerate(keys):
            if key not in records:
                continue
            r = records[key]
            ids = set(r.get('identities') or [])
            for other in keys[index + 1:]:
                if other not in records or not ids.intersection(records[other].get('identities') or []):
                    continue
                pair = [key, other]
                # Legacy keys keep existing answer_drafts links and original image paths valid.
                pair.sort(key=lambda k: (k.startswith('work:'), records[k].get('first_seen') or '9999', k))
                keep, remove = pair
                a, b = records[keep], records[remove]
                # Choose sources before filling missing fields, otherwise copied timestamps
                # can make stale data appear equally fresh.
                best_content = dict(max((a, b), key=lambda x: (bool(x.get('content_complete')), x.get('content_last_read') or '')))
                newest = dict(max((a, b), key=lambda x: x.get('metadata_checked_at') or ''))
                newest_status = dict(max((a, b), key=lambda x: x.get('status_checked_at') or ''))
                state.setdefault('merged_records', {}).setdefault(remove, dict(b))
                state.setdefault('record_aliases', {})[remove] = keep
                for field, value in b.items():
                    if field not in a or a[field] in (None, '', []):
                        a[field] = value
                for field in ('identities', 'source_notice_ids', 'content_images'):
                    a[field] = sorted(set(a.get(field) or []) | set(b.get(field) or []))
                for field in ('questions', 'question_count', 'content_version', 'content_status', 'content_complete', 'content_last_read', 'content_entry_checked', 'requirements', 'answer_url', 'content_warnings', 'attachments'):
                    if field in best_content:
                        a[field] = best_content[field]
                if newest.get('metadata_checked_at'):
                    a.pop('availability', None)
                for field in ('deadline', 'deadline_kind', 'deadline_source', 'metadata_checked_at', 'availability'):
                    if field in newest:
                        a[field] = newest[field]
                if newest_status.get('status') in {'pending', 'submitted'}:
                    a['status'] = newest_status['status']
                    if newest_status.get('status_checked_at'):
                        a['status_checked_at'] = newest_status['status_checked_at']
                entries = [x for x in (a.get('entry_url'), b.get('entry_url')) if x]
                if entries:
                    a['entry_url'] = max(entries, key=lambda u: 'intoexamorwork' in u.lower())
                a['key'] = keep
                with STATE_LOCK, draft_transaction():
                    drafts = read_json(DRAFTS_FILE, {})
                    source = drafts.get(remove)
                    if source:
                        existing = merge_draft_records(load_draft(keep), load_draft(remove))
                        existing.setdefault('merged_drafts', {})[remove] = source
                        store_draft(keep, existing)
                    del records[remove]
                    # Publish the alias while holding the same short cross-process
                    # draft transaction. Autosave must not target a removed key in
                    # the gap between draft migration and state publication.
                    save_state(state)
                changed = True
                break
            if changed:
                break

def open_context(playwright, headless=True):
    global CONNECTED_BROWSER
    if headless:
        # Never read or log in through a visible window, even when CDP exists.
        browser = playwright.chromium.launch(headless=True,
            executable_path=str(runtime.find_browser()), args=['--no-proxy-server'])
        try:
            state = read_json(DATA_DIR / 'browser_session.json', None)
            context = browser.new_context(storage_state=state, viewport={'width': 1440, 'height': 960})
        except Exception:
            browser.close()
            raise
        BACKGROUND_CONTEXTS[id(context)] = browser
        return context
    try:
        browser = runtime.connect_browser_direct(playwright, CHAOXING_CDP_URL, timeout=2500)
    except Exception:
        browser = None
    if browser and browser.contexts:
        runtime.verify_browser_profile(browser)
        CONNECTED_BROWSER = browser
        context = browser.contexts[0]
        state = read_json(DATA_DIR / 'browser_session.json', {})
        if state.get('cookies'):
            context.add_cookies(state['cookies'])
        return context
    CONNECTED_BROWSER = None
    return playwright.chromium.launch_persistent_context(str(PROFILE_DIR), headless=headless,
        executable_path=str(runtime.find_browser()), viewport={'width': 1440, 'height': 960},
        args=['--no-proxy-server', '--profile-directory=Default', *runtime.PROFILE_CACHE_ARGS])

def close_context(context):
    global CONNECTED_BROWSER
    if getattr(context, 'is_fast_http_context', False) is True:
        if getattr(context, '_is_shared_pool', False):
            if hasattr(context, 'flush_cookies'):
                context.flush_cookies()
            return
        context.close()
        return
    owner = BACKGROUND_CONTEXTS.pop(id(context), None)
    if owner is not None:
        try:
            write_json(DATA_DIR / 'browser_session.json', context.storage_state())
        finally:
            owner.close()
        return
    if CONNECTED_BROWSER is None:
        context.close()
    CONNECTED_BROWSER = None

_DEFAULT_OPEN_CONTEXT = open_context
_DEFAULT_CLOSE_CONTEXT = close_context

def request(context, url, **kwargs):
    """GET ``url``; one retry after 0.5 s for failures that may pass on a second try.

    * HTTP 429/503, and risk errors raised by the client: retried once, then raised
      as RateLimitedError / ChallengeRequiredError.
    * Other HTTP 4xx except 408: fail at once (retrying cannot help).
    * HTTP 5xx, 408 and network errors: retried once, then RuntimeError with a
      redacted message (safe_error), never the raw client error.
    """
    for attempt in range(2):
        response = None
        try:
            response = context.request.get(url, timeout=15000, **kwargs)
            status = response.status
        except (http_pool.RateLimitedError, http_pool.ChallengeRequiredError):
            if attempt:
                raise
            time.sleep(0.5)
            continue
        except Exception as exc:
            http_pool.dispose_response(response)
            if attempt:
                raise RuntimeError(safe_error(exc)) from None
            time.sleep(0.5)
            continue
        if status < 400:
            return response
        http_pool.dispose_response(response)
        if status in (429, 503):
            if attempt:
                raise http_pool.RateLimitedError(f'请求过于频繁（HTTP {status}）')
        elif (400 <= status < 500 and status != 408) or attempt:
            raise RuntimeError(f'服务器返回 HTTP {status}')
        time.sleep(0.5)

def fetch_html(context, url):
    if not dom.platform_url(url):
        raise ValueError('作业地址不属于已支持的学习通平台')
    response = request(context, url)
    try:
        markup, final = response.text(), response.url
    finally:
        http_pool.dispose_response(response)
    http_pool.raise_for_risk(200, markup, final, rate_limited_message='请求过于频繁，请稍后再试')
    if dom.is_login(markup, final):
        raise RuntimeError('LOGIN_REQUIRED:' + (urlsplit(url).hostname or ''))
    if not markup.strip():
        raise RuntimeError('服务器返回空页面')
    return markup, final


_DEFAULT_FETCH_HTML = fetch_html

def parse_notice_attachment(raw):
    """Return the work entry URL carried by a notice attachment, if present."""
    try:
        entries = json.loads(raw) if isinstance(raw, str) else raw or []
    except ValueError:
        return None
    url = None
    for entry in entries if isinstance(entries, list) else []:
        web = entry.get('att_web', {}) if isinstance(entry, dict) else {}
        if isinstance(web, dict) and str(web.get('examOrWork', '')).lower() == 'work':
            url = web.get('url') or url
    return url

def _nonempty_draft_keys():
    """Return canonical assignment keys that currently have saved answers or attachments."""
    drafts = read_json(DRAFTS_FILE, {})
    if not isinstance(drafts, dict):
        return set()
    keys = set()
    for k, v in drafts.items():
        if isinstance(v, str) and v.strip():
            keys.add(k)
        elif isinstance(v, dict) and (v.get('answers') or v.get('legacy_text') or v.get('attachments')):
            keys.add(k)
    return keys


def is_stale_old_row(item, *, now=None, days=HISTORY_FOLD_DAYS, lookback_days=ACTIVE_LOOKBACK_DAYS):
    """True when an unmatched incoming item is an old completed/expired row outside active windows."""
    if not isinstance(item, dict):
        return False
    now = now or datetime.now()
    dl = parse_datetime(item.get('deadline'))
    if dl and dl > now:
        return False
    if (item.get('status') or 'unknown') == 'submitted':
        ref = dl or parse_datetime(item.get('start')) or parse_datetime(item.get('notice_sent'))
        return bool(ref and (now - ref) > timedelta(days=days))
    if dl and dl <= now:
        return (now - dl) > timedelta(days=days)
    ref = parse_datetime(item.get('start')) or parse_datetime(item.get('notice_sent'))
    return bool(ref and (now - ref) > timedelta(days=lookback_days))


def _is_record_active_or_protected(record, key=None, *, now=None, draft_keys=None, overrides=None):
    """True when an existing assignment must not be skipped or pruned as stale history."""
    now = now or datetime.now()
    eff = effective_record(record, overrides)
    if record_group(eff) != 'history':
        return True
    dl = parse_datetime(eff.get('deadline')) or parse_datetime(record.get('deadline'))
    if dl and dl > now:
        return True
    if draft_keys and key and key in draft_keys:
        return True
    return False


def _apply_renwu_fallback(record, fallback):
    record['source_kind'] = 'renwu_task'
    record['renwu_task'] = fallback.get('renwu_task') or {}
    answer_url = fallback.get('answer_url') or record.get('work_url') or record.get('entry_url') or ''
    if answer_url:
        record['answer_url'] = answer_url
        record['work_url'] = answer_url
    if fallback.get('title'):
        record['title'] = fallback['title']
    if fallback.get('start'):
        record['start'] = fallback['start']
    if fallback.get('deadline'):
        record['deadline'] = fallback['deadline']
        record['deadline_kind'] = 'known'
        record['deadline_reason'] = None
        record['deadline_source'] = 'page'
    card_status = fallback.get('card_status')
    if card_status == 'submitted':
        record['status'] = 'submitted'
    elif card_status == 'pending' and record.get('status') in {None, '', 'unknown'}:
        record['status'] = 'pending'
    elif record.get('status') in {None, '', 'unknown'}:
        record['status'] = 'pending'
    if fallback.get('identity'):
        record['identities'] = sorted(set(record.get('identities') or []) | {fallback['identity']})
    q = fallback.get('question')
    if q:
        record['questions'] = [q]
        record['requirements'] = q.get('text') or ''
        record['question_count'] = 1
    record['attachments'] = list(fallback.get('attachments') or [])
    record['content_version'] = CONTENT_VERSION
    record['content_status'] = 'ready'
    record['content_complete'] = True
    record['content_warnings'] = []
    now_stamp = now_iso()
    record['content_last_read'] = now_stamp
    record['metadata_checked_at'] = now_stamp
    record.pop('metadata_needs_check', None)


def _handle_read_error(state, record, key, exc, verified_sites, stats):
    from homework_navigation import NotInClassError
    if isinstance(exc, NotInClassError):
        try:
            import homework_accounts as accounts
            import homework_retention as retention
            if accounts.is_isolated() and verified_sites.get(retention.platform(record)):
                draft = None
                with STATE_LOCK, draft_transaction():
                    drafts = read_json(DRAFTS_FILE, {})
                    draft = drafts.pop(key, None)
                    if draft is not None:
                        write_json(DRAFTS_FILE, drafts)
                accounts.archive_quarantined_record(key, copy.deepcopy(record), draft)
                state['assignments'].pop(key, None)
                aliases = state.get('record_aliases') or {}
                for alias_key, target in list(aliases.items()):
                    if target == key:
                        aliases.pop(alias_key, None)
                stats['warnings'].append(f'已清理非当前账号课程作业：{record.get("course")} / {record.get("title")}')
                return
        except Exception:
            pass
    reason = safe_error(exc)
    if is_transient_network_error(reason):
        # A dropped connection or slow server says nothing about the
        # assignment itself: keep what was read before, retry next refresh,
        # and keep it out of the island's failure summary.
        if not record.get('questions'):
            record['content_error'] = reason
        elif is_transient_network_error(record.get('content_error')):
            record.pop('content_error', None)
        return
    if 'LOGIN_REQUIRED' in reason:
        reason = '该课程的平台需要重新登录'
    elif reason in LIST_ENTRY_ERRORS and _is_overdue_pending(record):
        reason = OVERDUE_UNVERIFIABLE
    record['content_error'] = reason
    _note_read_failure(record, reason)
    stats['warnings'].append(read_warning(record, reason))


TRANSIENT_NETWORK_ERROR = re.compile(
    r'连接失败，请检查网络|读取超时|UNEXPECTED_EOF|EOF occurred|Connection reset|ConnectionReset'
    r'|RemoteDisconnected|Connection aborted|WinError 1005[34]|连接被中断|timed out', re.I)


def is_transient_network_error(reason):
    return bool(TRANSIENT_NETWORK_ERROR.search(str(reason or '')))


OVERDUE_UNVERIFIABLE = '已过截止时间，课程作业列表里找不到这份作业的可用入口，暂时无法核实是否已提交，请在学习通原网页确认'
REPEATED_ERROR_BACKOFF = timedelta(hours=24)  # the same failure twice in a row waits this long


def read_warning(record, reason):
    """`课程：原因【作业标题】`; the UI splits on the first full-width colon."""
    title = re.sub(r'[【】]', '', str(record.get('title') or '')).strip()
    return f'{record.get("course")}：{reason}' + (f'【{title}】' if title else '')


def _is_overdue_pending(record):
    deadline = parse_datetime(record.get('deadline'))
    return record.get('status') == 'pending' and deadline is not None and deadline <= datetime.now()


def _note_read_failure(record, reason):
    previous = record.get('read_failure') or {}
    same = previous.get('error') == reason and previous.get('deadline') == record.get('deadline')
    record['read_failure'] = {
        'error': reason,
        'deadline': record.get('deadline'),
        'count': (int(previous.get('count') or 0) + 1) if same else 1,
        'at': now_iso(),
    }


def repeated_failure_backoff(record, now=None):
    """True when the same read error happened twice in a row recently.

    Such an error is deterministic (the page simply cannot be verified), so it
    is retried once a day instead of on every pass and every pass's warning.
    Login errors are excluded: they are cleared as soon as the user logs in.
    """
    failure = record.get('read_failure') or {}
    error = record.get('content_error')
    if not error or failure.get('error') != error or '登录' in error:
        return False
    if failure.get('deadline') != record.get('deadline') or int(failure.get('count') or 0) < 2:
        return False
    at = parse_datetime(failure.get('at'))
    return bool(at and (now or datetime.now()) - at < REPEATED_ERROR_BACKOFF)


def collect_notices(context, state, stats, *, _sink=None):
    seen = set(state.get('notice_seen') or [])
    cursor, used, fresh_ids = '', set(), []
    page_limit = 15 if not state.get('notice_backfilled') else 5
    ended = False
    lab_replay = not state.get('lab_notices_scanned')
    lab_cutoff = datetime.now() - timedelta(days=30)
    lookback_cutoff = datetime.now() - timedelta(days=ACTIVE_LOOKBACK_DAYS)
    course_meta = state.setdefault('course_meta', {})
    pending_cursors = list(state.get('notice_pending_cursors') or [])
    if state.get('notice_backfill_cursor') and state['notice_backfill_cursor'] not in pending_cursors:
        pending_cursors.append(state['notice_backfill_cursor'])
    school_discovered = False
    for page_index in range(page_limit):
        try:
            response = context.request.post(NOTICE_API_URL, form={
                'type': '0', 'notice_type': '0', 'lastValue': cursor, 'sort': '0', 'folderUUID': '',
                'kw': '', 'startTime': '', 'endTime': '', 'gKw': '', 'gName': '', 'year': '', 'tag': '',
                'fidsCode': '', 'filterSenderPuids': '', 'filterTags': ''}, timeout=18000,
                headers={'Origin': 'https://notice.chaoxing.com', 'Referer': NOTICE_URL, 'X-Requested-With': 'XMLHttpRequest'})
        except Exception as exc:
            if not fresh_ids:
                raise RuntimeError(safe_error(exc)) from None
            stats['warnings'].append('通知分页暂未完成，下次从中断位置继续')
            break
        stats['notice_pages'] += 1
        try:
            payload = response.json()
        except Exception:
            raise RuntimeError('通知读取失败，可能需要重新登录') from None
        finally:
            http_pool.dispose_response(response)
        container = payload.get('notices') if isinstance(payload, dict) else None
        # The real API terminates pagination with {"status": true}, without a
        # notices object. Only accept that form after a nonempty cursor.
        if cursor and isinstance(payload, dict) and payload.get('status') is True and container is None:
            container = {'list': [], 'lastPage': 1}
        if not isinstance(payload, dict) or not payload.get('status') or not isinstance(container, dict):
            raise RuntimeError('通知读取失败，可能需要重新登录')
        notices = container.get('list') or []
        ids = [str(n.get('idCode')) for n in notices if n.get('idCode')]
        for n in notices:
            candidate = lab.parse_notice(n)
            if candidate:
                if _sink is not None:
                    _sink.append(('lab', candidate))
                else:
                    existing = match_record(state['assignments'], candidate)
                    if lab.should_import(candidate, existing=bool(existing)):
                        merge_record(state['assignments'], candidate)
                continue
            content = str(n.get('content') or '')
            def field(label):
                m = re.search(re.escape(label) + r'\s*[：:]\s*([^\r\n]+)', content)
                return m.group(1).strip() if m else ''
            is_exam_notice = (str(n.get('examOrWork') or '').lower() == 'exam'
                              or str(n.get('type') or '').lower() == 'exam'
                              or bool(field('考试名称')))
            course = field('课程名称')
            title = field('考试名称') if is_exam_notice else field('作业名称')
            if not title and is_exam_notice:
                title = str(n.get('title') or '').strip()
            if not title:
                continue
            url = parse_notice_attachment(n.get('attachment'))
            notice_class_ids = n.get('noticeMoocClassIds')
            if not courses.is_valid_course_name(course):
                if not url and not notice_class_ids:
                    continue
                c_id_n, cl_id_n = dom.course_class_pair(url) if url else ('', '')
                course = courses.resolve_course_name(
                    api_name=course,
                    course_id=c_id_n,
                    clazz_id=cl_id_n,
                    notice_mooc_class_ids=notice_class_ids,
                    catalog=(state.get('course_catalog') or {}).get('courses') if isinstance(state.get('course_catalog'), dict) else None,
                    course_meta=course_meta,
                    assignments=state.get('assignments'),
                    log_fn=log,
                )
            if url:
                if school.note_notice_url(url, context):
                    school_discovered = True
            start, deadline = time_fields(content)
            item = {'course': course, 'title': title, 'start': start, 'deadline': deadline,
                    'deadline_source': 'notice' if deadline else None,
                    'notice_sent': standard_time(n.get('sendTime')), 'entry_url': url,
                    'identities': dom.url_identity(url),
                    'source_notice_ids': [str(n['idCode'])] if n.get('idCode') else [], 'status': 'unknown',
                    'list_checked_at': now_iso()}
            if is_exam_notice:
                item['source_kind'] = 'exam'
            existing = match_record(state['assignments'], item)
            if not existing and is_stale_old_row(item):
                continue
            c_id, cl_id = course_ids(item) or ('', '')
            if c_id and cl_id and _sink is None:
                cm = course_meta.get(f'{c_id}:{cl_id}')
                if isinstance(cm, dict):
                    cm['dormant'] = False
                    cm['empty_streak'] = 0
                if isinstance(state.get('course_catalog'), dict) and not courses.catalog_has_course(state, c_id, cl_id):
                    state['course_catalog'].pop('fetched_at', None)
            if _sink is not None:
                _sink.append(('work', item))
            else:
                merge_record(state['assignments'], item)
        fresh_ids.extend(ids)
        sent = [parse_datetime(standard_time(n.get('sendTime'))) for n in notices]
        valid_sent = [t for t in sent if t]
        old_cutoff_reached = bool(valid_sent) and all(t < lookback_cutoff for t in valid_sent)
        if lab_replay and (not notices or (sent and all(t and t < lab_cutoff for t in sent))
                           or str(container.get('lastPage')) == '1' or old_cutoff_reached):
            lab_replay = False
            state['lab_notices_scanned'] = True
        page_known = bool(ids) and all(i in seen for i in ids)
        at_end = not notices or str(container.get('lastPage')) == '1' or (old_cutoff_reached and not lab_replay)
        next_cursor = str(container.get('lastGetId') or '')
        if (page_known or at_end) and pending_cursors:
            next_cursor = pending_cursors.pop(0)
        elif at_end or (state.get('notice_backfilled') and page_known and not lab_replay):
            ended = True
            break
        if not next_cursor or next_cursor in used:
            ended = True
            break
        used.add(next_cursor)
        cursor = next_cursor
    state['notice_seen'] = list(dict.fromkeys(fresh_ids + list(seen)))[:1200]
    if ended:
        state['notice_backfilled'] = True
        state.pop('notice_backfill_cursor', None)
        state.pop('notice_pending_cursors', None)
    else:
        state['notice_backfill_cursor'] = cursor
        state['notice_pending_cursors'] = list(dict.fromkeys([cursor] + pending_cursors))
        stats['warnings'].append('通知较多，本次达到分页上限，已有作业仍保留。')
    if school_discovered:
        try:
            import homework_auth
            homework_auth.status(restore=True, context=context, progress=PROGRESS)
        except Exception:
            pass

def course_ids(record):
    """(courseId, classId) of the course that owns this record, or None."""
    for name in ('entry_url', 'work_url', 'list_url', 'answer_url'):
        course, clazz = dom.course_class_pair(record.get(name))
        if course and clazz:
            return course, clazz
    return None


def _collect_lab_targets_flat(context, state, records_view, work_items, *, _sink=None):
    """Run lab status queries in one flat HTTP-pooled executor and skip redundant cold-course submitted scans."""
    now = datetime.now()
    active_courses = set()
    for record in records_view.values():
        if record.get('source_kind') == lab.SOURCE_KIND and record_group(record) != 'history':
            info = record.get('lab_report') or {}
            active_courses.add((str(info.get('fid') or ''), str(info.get('course_id') or '0')))
    lab_meta = state.get('lab_meta') if isinstance(state.get('lab_meta'), dict) else {}

    flat_jobs = []
    submitted_requested = set()
    for idx, (target, origin) in enumerate(work_items):
        trusted = lab.trusted_origin(origin)
        fid = lab._identifier(target.get('fid'))
        course_id = lab._identifier(target.get('course_id'))
        if not trusted or not fid:
            continue
        meta_key = f'{fid}:{course_id}'
        meta_entry = lab_meta.get(meta_key) if isinstance(lab_meta.get(meta_key), dict) else {}
        prev_submitted = parse_datetime(meta_entry.get('submitted_checked_at'))
        filters = ['2']
        if course_id == '0' or (fid, course_id) in active_courses or not prev_submitted or (now - prev_submitted) > METADATA_MAX_AGE:
            filters.append('1')
            submitted_requested.add(idx)
        for sf in filters:
            flat_jobs.append((idx, trusted, fid, course_id, sf))

    def _run_job(job):
        idx, trusted, fid, course_id, sf = job
        try:
            rows_out, job_warnings = lab._collect_status_pages(context, trusted, fid, course_id, sf, None)
            return idx, sf, rows_out, job_warnings, None
        except Exception as exc:
            return idx, sf, [], [], safe_error(exc)

    grouped = {idx: {'rows': [], 'warnings': [], 'err': ''} for idx in range(len(work_items))}
    if flat_jobs:
        with ThreadPoolExecutor(max_workers=min(6, len(flat_jobs))) as pool:
            for idx, sf, rows_out, job_warnings, exc_msg in pool.map(_run_job, flat_jobs):
                bucket = grouped[idx]
                bucket['rows'].extend(rows_out)
                bucket['warnings'].extend(job_warnings)
                if exc_msg and not bucket['err']:
                    bucket['err'] = exc_msg

    checked_iso = now_iso()
    results = []
    for idx, (target, _origin) in enumerate(work_items):
        bucket = grouped[idx]
        candidates = {}
        for cand in bucket['rows']:
            canonical = cand['identities'][0]
            prev = candidates.get(canonical)
            if not prev or cand['status'] == 'submitted' or prev['status'] != 'submitted':
                candidates[canonical] = cand
        warnings = list(dict.fromkeys(bucket['warnings']))
        err_msg = bucket['err'] or (warnings[0] if warnings else '')
        if idx in submitted_requested and not err_msg:
            fid = lab._identifier(target.get('fid'))
            course_id = lab._identifier(target.get('course_id'))
            meta_key = f'{fid}:{course_id}'
            if _sink is not None:
                _sink.append(('lab_meta', (meta_key, checked_iso)))
            else:
                state.setdefault('lab_meta', {})[meta_key] = {'submitted_checked_at': checked_iso}
        results.append((target, list(candidates.values()), warnings, err_msg))
    return results


LAB_SCHOOL_UNREACHABLE = '学校站点当前无法访问，实验报告暂不更新'


def _school_site_unreachable():
    try:
        import homework_auth
        return homework_auth.is_unreachable('school')
    except Exception:
        return False


def _is_school_origin(origin):
    host = (urlsplit(str(origin or '')).hostname or '').lower()
    return bool(host) and school.is_school_host(host)


def collect_lab_reports(context, state, stats, only=None, *, _snapshot=None, _sink=None):
    """Use the ordinary assignment store; only eligible reports get details."""
    from homework_lab_auth import ensure_session
    import homework_lab_courses as lab_courses
    targets = {}
    records_view = _snapshot if _snapshot is not None else state['assignments']

    def add(target):
        origin, fid = lab.trusted_origin(target.get('origin')), str(target.get('fid') or '')
        if origin and fid:
            key = (origin, fid, str(target.get('course_id') or '0'))
            prev = targets.get(key)
            merged = dict(prev or {})
            for k, v in target.items():
                if k == 'course':
                    if courses.is_valid_course_name(v):
                        merged['course'] = v
                elif v not in (None, ''):
                    merged[k] = v
            merged['origin'] = origin
            merged['fid'] = fid
            targets[key] = merged

    if not only:
        if lab_courses.discover_courses is getattr(lab_courses, '_DEFAULT_DISCOVER_COURSES', lab_courses.discover_courses):
            try:
                catalog_items, cat_warnings = courses.get_course_catalog(context, state)
                stats['warnings'].extend(cat_warnings)
                s_origin = school.school_origin('')
                s_host = urlsplit(s_origin).hostname if s_origin else ''
                for item in catalog_items:
                    if s_host and item.get('host') == s_host:
                        add({
                            'origin': item.get('origin') or s_origin,
                            'fid': item.get('fid') or school.school_fid(''),
                            'course_id': item.get('course_id'),
                            'course': item.get('course_name') or '',
                            'title': item.get('course_name') or '',
                        })
            except Exception as exc:
                stats['warnings'].append(safe_error(exc))
        else:
            discovered, warnings = lab_courses.discover_courses(context)
            stats['warnings'].extend(warnings)
            for target in discovered:
                add(target)
        active_origin = school.school_origin('')
        active_fid = school.school_fid('')
        if active_origin and active_fid:
            add({'origin': active_origin, 'fid': active_fid, 'course_id': '0'})
    for key, record in records_view.items():
        if only and key != only:
            continue
        if record.get('source_kind') == lab.SOURCE_KIND:
            lab_info = dict(record.get('lab_report') or {})
            if courses.is_valid_course_name(record.get('course')):
                lab_info['course'] = record['course']
            add(lab_info)
        elif not only:
            for field in ('entry_url', 'work_url', 'list_url', 'answer_url'):
                raw = record.get(field) or ''
                course_id = dom.query_params(raw).get('courseid')
                host = urlsplit(raw).hostname
                if school.is_school_host(host) and course_id and school.school_fid(''):
                    add({'origin': f'https://{host}', 'fid': school.school_fid(''),
                         'course_id': course_id, 'course': record.get('course', '')})

    session_keys = list(dict.fromkeys((t['origin'], t['fid']) for t in targets.values()))
    if _school_site_unreachable():
        # Every school-hosted report signs in through the school site; while it
        # is unreachable, keep the last known reports instead of failing each.
        down = {sk for sk in session_keys if _is_school_origin(sk[0])}
        if down:
            session_keys = [sk for sk in session_keys if sk not in down]
            targets = {k: t for k, t in targets.items() if (t['origin'], t['fid']) not in down}
            stats['warnings'].append(LAB_SCHOOL_UNREACHABLE)
    sessions = {}
    if http_pool.supports_concurrency(context) and len(session_keys) > 1:
        def _resolve_session(sk):
            try:
                return ensure_session(context, *sk)
            except Exception as exc:
                return RuntimeError(safe_error(exc))
        with ThreadPoolExecutor(max_workers=min(4, len(session_keys))) as pool:
            for sk, res in zip(session_keys, pool.map(_resolve_session, session_keys)):
                sessions[sk] = res
    else:
        for sk in session_keys:
            try:
                sessions[sk] = ensure_session(context, *sk)
            except Exception as exc:
                sessions[sk] = RuntimeError(safe_error(exc))

    checked, work_items, pre_errors = set(), [], []
    for target in targets.values():
        res = sessions[(target['origin'], target['fid'])]
        if isinstance(res, Exception):
            pre_errors.append((target, safe_error(res)))
            continue
        origin = res
        course_key = (origin, target['fid'], str(target.get('course_id') or '0'))
        if course_key in checked:
            continue
        checked.add(course_key)
        work_items.append((target, origin))

    def _collect_one(target, origin):
        try:
            candidates, warnings = lab.collect_reports(context, [dict(target, origin=origin)])
            return target, candidates, warnings, (warnings[0] if warnings else '')
        except Exception as exc:
            return target, [], [], safe_error(exc)

    if (
        not only
        and http_pool.supports_concurrency(context)
        and len(work_items) > 1
        and lab.collect_reports is getattr(lab, '_DEFAULT_COLLECT_REPORTS', lab.collect_reports)
    ):
        results = _collect_lab_targets_flat(context, state, records_view, work_items, _sink=_sink)
    elif http_pool.supports_concurrency(context) and len(work_items) > 1:
        with ThreadPoolExecutor(max_workers=min(4, len(work_items))) as pool:
            results = list(pool.map(lambda pair: _collect_one(*pair), work_items))
    else:
        results = [_collect_one(target, origin) for target, origin in work_items]

    for target, candidates, warnings, err_msg in results:
        stats['course_lists'] += 1
        stats['warnings'].extend(warnings)
        for candidate in candidates:
            if not courses.is_valid_course_name(candidate.get('course')):
                info = candidate.get('lab_report') or {}
                candidate['course'] = courses.resolve_course_name(
                    api_name=target.get('course') or target.get('title') or '',
                    course_id=str(info.get('course_id') or target.get('course_id') or ''),
                    report_id=str(info.get('report_id') or ''),
                    catalog=(state.get('course_catalog') or {}).get('courses') if isinstance(state.get('course_catalog'), dict) else None,
                    course_meta=state.get('course_meta'),
                    assignments=records_view,
                    log_fn=log,
                )
            if _sink is not None:
                _sink.append(('lab_row', candidate))
            else:
                existing = match_record(state['assignments'], candidate)
                if only and existing != only:
                    continue
                if lab.should_import(candidate, existing=bool(existing)):
                    merge_record(state['assignments'], candidate)
        if err_msg:
            reason = '该课程的平台需要重新登录' if 'LOGIN_REQUIRED' in err_msg else err_msg
            if not warnings or reason != warnings[0]:
                stats['warnings'].append(reason)
            if _sink is not None:
                _sink.append(('lab_err', (target, reason)))
            else:
                _mark_lab_error(state['assignments'], target, reason)

    for target, reason in pre_errors:
        reason = '该课程的平台需要重新登录' if 'LOGIN_REQUIRED' in reason else reason
        # One sign-in serves all of that school's courses: report it once.
        if reason not in stats['warnings']:
            stats['warnings'].append(reason)
        if _sink is not None:
            _sink.append(('lab_err', (target, reason)))
        else:
            _mark_lab_error(state['assignments'], target, reason)


def _mark_lab_error(assignments, target, reason):
    """Attach a lab-report read failure to that course's unfinished lab records."""
    for record in assignments.values():
        info = record.get('lab_report') or {}
        if (record.get('source_kind') == lab.SOURCE_KIND and record_group(record) != 'history'
                and info.get('fid') == target['fid']
                and str(info.get('course_id') or '0') == str(target.get('course_id') or '0')):
            record['content_error'] = reason


def _active_school_course_links(records):
    """Yield (host, course_id, clazz_id, course_name) for school-hosted links of non-history records."""
    for r in records.values():
        if record_group(r) == 'history':
            continue
        for name in ('entry_url', 'work_url', 'list_url', 'answer_url'):
            raw = r.get(name) or ''
            host = urlsplit(raw).hostname
            course, clazz = dom.course_class_pair(raw)
            if school.is_school_host(host) and course and clazz:
                yield host, course, clazz, r.get('course', '')


def _known_targets_for_only(records_view, only):
    """Resolve `(host, cid, clazz) -> course_name` from local records for single-course refresh."""
    targets = {}
    for r in records_view.values():
        if course_ids(r) != only:
            continue
        for name in ('list_url', 'work_url', 'answer_url', 'entry_url'):
            raw = r.get(name) or ''
            u = urlsplit(raw)
            host = u.hostname or ''
            if not host or 'notice.' in host or 'passport' in host:
                continue
            if host == 'mooc1.chaoxing.com' or school.is_school_host(host):
                targets[(host, only[0], only[1])] = r.get('course', '') or targets.get((host, only[0], only[1]), '')
                break
    return targets


def _extract_total_pages(markup: str) -> int:
    m = re.search(r'<input[^>]+(?:id|name)=["\']totalPage["\'][^>]+value=["\'](\d+)["\']', markup, re.I)
    if not m:
        m = re.search(r'<input[^>]+value=["\'](\d+)["\'][^>]+(?:id|name)=["\']totalPage["\']', markup, re.I)
    if not m:
        m = re.search(r'\btotalPage\s*[:=]\s*(\d+)\b', markup)
    if not m:
        return 1
    try:
        return max(1, min(20, int(m.group(1))))
    except ValueError:
        return 1


def collect_course_rows(context, state, stats, only=None, *, _snapshot=None, _sink=None, _meta_out=None):
    """Read course task lists; `only` restricts it to one (courseId, classId)."""
    records_view = _snapshot if _snapshot is not None else state['assignments']
    now = datetime.now()
    draft_keys = _nonempty_draft_keys()
    overrides = local_overrides()
    protected_course_keys = set()
    existing_latest_by_course = {}
    for k, r in records_view.items():
        c_id, cl_id = course_ids(r) or ('', '')
        if not c_id or not cl_id:
            continue
        ck = f'{c_id}:{cl_id}'
        if _is_record_active_or_protected(r, k, now=now, draft_keys=draft_keys, overrides=overrides):
            protected_course_keys.add(ck)
        for d_str in (r.get('deadline'), r.get('start'), r.get('notice_sent')):
            dt = parse_datetime(d_str)
            if dt and (ck not in existing_latest_by_course or dt > existing_latest_by_course[ck]):
                existing_latest_by_course[ck] = dt

    known_only = _known_targets_for_only(records_view, only) if only is not None else {}
    catalog_courses: list[dict] = []
    if known_only:
        targets = known_only
    elif fetch_html is _DEFAULT_FETCH_HTML and COURSES_URL == _DEFAULT_COURSES_URL and only is None:
        catalog_courses, cat_warnings = courses.get_course_catalog(context, state)
        stats['warnings'].extend(cat_warnings)
        term_start, current_label = courses.calibrate_term_start(catalog_courses, now=now)
        targets = {}
        for item in catalog_courses:
            host = item.get('host') or ''
            cid = item.get('course_id') or ''
            clazz = item.get('clazz_id') or ''
            if not host or not cid or not clazz:
                continue
            ck = f'{cid}:{clazz}'
            has_task = ck in protected_course_keys
            if not courses.is_current_semester_course(
                item, term_start=term_start, now=now, current_label=current_label, has_current_task=has_task
            ):
                continue
            targets[(host, cid, clazz)] = item.get('course_name') or ''
        # Preserve any active/protected school or chaoxing course not yet in catalog.
        for host, course, clazz, name in _active_school_course_links(records_view):
            targets.setdefault((host, course, clazz), name)
        if not targets and not catalog_courses:
            raise RuntimeError('课程列表结构无法识别，请检查登录状态')
    else:
        try:
            markup, _ = fetch_html(context, COURSES_URL)
            course_nodes = dom.parse(markup).all('li', attr='courseid')
        except Exception:
            # A one-course refresh may target a school-hosted course; that write
            # must not depend on the separate chaoxing course list.
            if only is None:
                raise
            course_nodes = []
        if not course_nodes and only is None:
            raise RuntimeError('课程列表结构无法识别，请检查登录状态')
        targets = {}
        for course in course_nodes:
            cid, clazz = course.attrs.get('courseid'), course.attrs.get('clazzid')
            if cid and clazz:
                targets[('mooc1.chaoxing.com', cid, clazz)] = dom.clean_text(course.first('dt') or course)
        for host, course, clazz, name in _active_school_course_links(records_view):
            targets[(host, course, clazz)] = name

    lookback_cutoff = now - timedelta(days=ACTIVE_LOOKBACK_DAYS)
    course_meta = state.setdefault('course_meta', {})
    course_items = []
    for (host, cid, clazz), name in targets.items():
        if only and (cid, clazz) != only:
            continue
        ck = f'{cid}:{clazz}'
        meta = course_meta.get(ck) if isinstance(course_meta.get(ck), dict) else {}
        meta_latest = parse_datetime(meta.get('latest_activity_at'))
        if only is None and meta.get('dormant') and ck not in protected_course_keys and meta_latest and meta_latest < lookback_cutoff:
            if _meta_out is not None:
                _meta_out.setdefault('skipped_dormant', set()).add((cid, clazz))
            continue
        resolved_name = name if courses.is_valid_course_name(name) else courses.resolve_course_name(
            api_name=name,
            course_id=cid,
            clazz_id=clazz,
            catalog=catalog_courses or ((state.get('course_catalog') or {}).get('courses') if isinstance(state.get('course_catalog'), dict) else None),
            course_meta=course_meta,
            assignments=records_view,
            log_fn=log,
        )
        course_items.append(((host, cid, clazz), resolved_name))
    total = len(course_items)

    def _parse_task_rows(page_markup: str, base_url: str, course_name: str, seen_urls: set[str]) -> list[dict]:
        parsed_rows = []
        for n in dom.parse(page_markup).all('li', attr='data'):
            url = html.unescape(urljoin(base_url, n.attrs['data']))
            if 'type=work' not in url or url in seen_urls:
                continue
            seen_urls.add(url)
            title = dom.clean_text(n.first('p') or n)
            status = dom.explicit_status('\n'.join(dom.clean_text(s) for s in n.all('span')))
            candidate = {'course': course_name, 'title': title, 'status': status, 'list_url': url,
                         'identities': dom.url_identity(url), 'status_checked_at': now_iso(),
                         'list_checked_at': now_iso()}
            start, deadline = time_fields(dom.clean_text(n))
            candidate.update(start=start, deadline=deadline)
            if status == 'not_started':
                candidate['lifecycle_status'] = 'not_started'
                candidate['availability'] = 'not_started'
                start_dt = parse_datetime(start)
                candidate['status_label'] = f'未开始 · {start_dt.month:02d}月{start_dt.day:02d}日 {start_dt:%H:%M} 开放' if start_dt else '未开始'
            parsed_rows.append(candidate)
        return parsed_rows

    def _fetch_course(item):
        (host, cid, clazz), name = item
        try:
            first_url = f'https://{host}/work/task-list?courseId={cid}&classId={clazz}&vx=1'
            markup, base = fetch_html(context, first_url)
            seen_urls: set[str] = set()
            rows = _parse_task_rows(markup, base, name, seen_urls)
            total_pages = _extract_total_pages(markup)
            for page_num in range(2, total_pages + 1):
                http_pool.sleep_jitter(0.02, 0.08)
                page_url = f'{first_url}&pageNum={page_num}'
                page_markup, page_base = fetch_html(context, page_url)
                page_rows = _parse_task_rows(page_markup, page_base, name, seen_urls)
                if not page_rows:
                    break
                rows.extend(page_rows)
            return (host, cid, clazz), name, rows, None
        except Exception as exc:
            return (host, cid, clazz), name, None, f'{name}：{safe_error(exc)}'

    ordered_results = [None] * total
    if http_pool.supports_concurrency(context) and total > 1:
        progress_lock = threading.Lock()
        done_count = 0
        with ThreadPoolExecutor(max_workers=min(8, total)) as pool:
            future_map = {pool.submit(_fetch_course, item): idx for idx, item in enumerate(course_items)}
            for fut in as_completed(future_map):
                idx = future_map[fut]
                res = fut.result()
                ordered_results[idx] = res
                item_name = course_items[idx][1]
                with progress_lock:
                    done_count += 1
                    if only is None and total > 1 and item_name:
                        PROGRESS(f'正在核对课程（{done_count}/{total}）：{item_name}')
    else:
        for idx, item in enumerate(course_items):
            name = item[1]
            if only is None and total > 1 and name:
                PROGRESS(f'正在核对课程（{idx + 1}/{total}）：{name}')
            ordered_results[idx] = _fetch_course(item)

    meta_target = _meta_out.setdefault('course_meta', {}) if _meta_out is not None else course_meta
    for (_host, cid, clazz), _name, rows, warn in ordered_results:
        if warn:
            stats['warnings'].append(warn)
            continue
        stats['course_lists'] += 1
        ck = f'{cid}:{clazz}'
        row_dates = [dt for row in rows for dt in (parse_datetime(row.get('deadline')), parse_datetime(row.get('start'))) if dt]
        latest_dt = max(row_dates) if row_dates else existing_latest_by_course.get(ck)
        prev_meta = course_meta.get(ck) if isinstance(course_meta.get(ck), dict) else {}
        has_active_row = any(
            (row.get('status') or 'unknown') != 'submitted' and not is_stale_old_row(row, now=now)
            for row in rows
        )
        is_protected = ck in protected_course_keys or has_active_row
        dormant = bool(only is None and not is_protected and latest_dt and latest_dt < lookback_cutoff)
        meta_target[ck] = {
            'name': _name or prev_meta.get('name') or '',
            'latest_activity_at': shared.iso_timestamp(latest_dt) if latest_dt else prev_meta.get('latest_activity_at', ''),
            'last_checked_at': now_iso(),
            'empty_streak': 0,
            'dormant': dormant,
        }
        for candidate in rows:
            existing = match_record(records_view, candidate)
            if only is None and not existing and is_stale_old_row(candidate, now=now):
                continue
            if _sink is not None:
                _sink.append(candidate)
            else:
                merge_record(state['assignments'], candidate)


_ACTIVITY_NOISE_RE = re.compile(r'签到|选人|摇一摇|抢答|点名|评分')


def _active_course_targets_for_extras(state, records_view, only=None):
    """Return current-semester (host, cid, clazz, course_name) targets without scanning old dormant courses."""
    targets = {}
    now = datetime.now()
    catalog_courses = (state.get('course_catalog') or {}).get('courses') if isinstance(state.get('course_catalog'), dict) else []
    term_start, current_label = courses.calibrate_term_start(catalog_courses, now=now) if catalog_courses else (None, '')
    for item in catalog_courses or []:
        host = item.get('host') or ''
        cid = item.get('course_id') or ''
        clazz = item.get('clazz_id') or ''
        if not host or not cid or not clazz:
            continue
        if only and (cid, clazz) != only:
            continue
        if not courses.is_current_semester_course(item, term_start=term_start, now=now, current_label=current_label, has_current_task=False):
            continue
        targets[(host, cid, clazz)] = item.get('course_name') or ''
    for r in (records_view or {}).values():
        if record_group(r) == 'history':
            continue
        for name in ('entry_url', 'work_url', 'list_url', 'answer_url'):
            raw = r.get(name) or ''
            u = urlsplit(raw)
            cid, clazz = dom.course_class_pair(raw)
            if u.hostname and cid and clazz:
                if only and (cid, clazz) != only:
                    continue
                targets.setdefault((u.hostname, cid, clazz), r.get('course') or '')
    return targets


def collect_exams(context, state, stats, *, only=None, _snapshot=None, _sink=None):
    """Read-only scan of current-semester /mooc-ans/exam/phone/task-list (never submits)."""
    records_view = _snapshot if _snapshot is not None else state['assignments']
    targets = _active_course_targets_for_extras(state, records_view, only=only)
    if not targets:
        return
    now = datetime.now()
    items = list(targets.items())

    def _fetch_one(item):
        (host, cid, clazz), course_name = item
        prefix = '/mooc-ans' if school.is_school_host(host) else '/exam-ans'
        exam_url = f'https://{host}{prefix}/exam/phone/task-list?courseId={cid}&classId={clazz}'
        try:
            markup, base = fetch_html(context, exam_url)
            return (host, cid, clazz), course_name, markup, base, None
        except Exception as exc:
            return (host, cid, clazz), course_name, '', exam_url, f'{course_name or cid} 考试列表读取失败：{safe_error(exc)}'

    if http_pool.supports_concurrency(context) and len(items) > 1:
        with ThreadPoolExecutor(max_workers=min(16, len(items))) as pool:
            results = list(pool.map(_fetch_one, items))
    else:
        results = [_fetch_one(it) for it in items]

    for (_host, cid, clazz), course_name, markup, base, warn in results:
        if warn:
            stats.setdefault('warnings', []).append(warn)
            continue
        root = dom.parse(markup)
        seen_urls = set()
        for li in root.all('li'):
            raw_link = li.attrs.get('data') or ''
            if not raw_link:
                anchor = li.first('a', attr='href')
                raw_link = anchor.attrs.get('href', '') if anchor else ''
            if not raw_link:
                continue
            url = html.unescape(urljoin(base, raw_link))
            if url in seen_urls:
                continue
            seen_urls.add(url)
            title = dom.clean_text(li.first('p') or li.first('h3') or li.first('a') or li)
            if not title:
                continue
            row_text = dom.clean_text(li)
            status = dom.explicit_status(row_text)
            start, deadline = time_fields(row_text)
            candidate = {
                'source_kind': 'exam',
                'course': course_name,
                'title': title,
                'status': status,
                'list_url': url,
                'entry_url': url,
                'identities': dom.url_identity(url) or [f'exam:{cid}:{clazz}:{hashlib.sha256(title.encode()).hexdigest()[:12]}'],
                'start': start,
                'deadline': deadline,
                'list_checked_at': now_iso(),
                'status_checked_at': now_iso(),
            }
            if only is None and is_stale_old_row(candidate, now=now):
                continue
            if _sink is not None:
                _sink.append(candidate)
            else:
                merge_record(state['assignments'], candidate)


_UNSUPPORTED_PBL_HOSTS: dict[str, float] = {}
_PBL_HOSTS_LOCK = threading.Lock()
_PBL_UNSUPPORTED_TTL_SEC = 3600.0


def collect_course_activities(context, state, stats, *, only=None, _snapshot=None, _sink=None):
    """Scan PBL tasks (/page/renwuNew/stuRenwuList) and active course activities (filtering noise)."""
    records_view = _snapshot if _snapshot is not None else state['assignments']
    targets = _active_course_targets_for_extras(state, records_view, only=only)
    if not targets:
        return
    now = datetime.now()
    items = list(targets.items())

    def _fetch_pair(task):
        key_tuple, course_name, kind, url = task
        try:
            res = fetch_html(context, url)
            return key_tuple, course_name, kind, url, res
        except Exception as exc:
            return key_tuple, course_name, kind, url, ('', url, str(exc))

    use_pbl_probe = (fetch_html is _DEFAULT_FETCH_HTML)
    pre_pbl_results = {}
    unsupported_hosts = set()
    if use_pbl_probe:
        now_mono = time.monotonic()
        with _PBL_HOSTS_LOCK:
            for h, exp in list(_UNSUPPORTED_PBL_HOSTS.items()):
                if exp <= now_mono:
                    _UNSUPPORTED_PBL_HOSTS.pop(h, None)
                else:
                    unsupported_hosts.add(h)
        probe_tasks = []
        seen_hosts = set()
        for (host, cid, clazz), course_name in items:
            if host in unsupported_hosts or host in seen_hosts:
                continue
            seen_hosts.add(host)
            pbl_url = f'https://{host}/page/renwuNew/stuRenwuList?courseId={cid}&clazzId={clazz}'
            probe_tasks.append(((host, cid, clazz), course_name, 'pbl', pbl_url))
        if probe_tasks:
            if http_pool.supports_concurrency(context) and len(probe_tasks) > 1:
                with ThreadPoolExecutor(max_workers=min(4, len(probe_tasks))) as ppool:
                    probe_out = list(ppool.map(_fetch_pair, probe_tasks))
            else:
                probe_out = [_fetch_pair(t) for t in probe_tasks]
            for key_tuple, course_name, kind, url, res in probe_out:
                host = key_tuple[0]
                if len(res) == 3 and 'HTTP 404' in str(res[2]):
                    unsupported_hosts.add(host)
                    with _PBL_HOSTS_LOCK:
                        _UNSUPPORTED_PBL_HOSTS[host] = time.monotonic() + _PBL_UNSUPPORTED_TTL_SEC
                elif len(res) >= 2:
                    pre_pbl_results[key_tuple] = (url, res[0], res[1])

    tasks = []
    for (host, cid, clazz), course_name in items:
        key_tuple = (host, cid, clazz)
        if not use_pbl_probe or (host not in unsupported_hosts and key_tuple not in pre_pbl_results):
            pbl_url = f'https://{host}/page/renwuNew/stuRenwuList?courseId={cid}&clazzId={clazz}'
            tasks.append((key_tuple, course_name, 'pbl', pbl_url))
        act_url = f'https://mobilelearn.chaoxing.com/widget/pcpick/stu/index?courseId={cid}&jclassId={clazz}'
        tasks.append((key_tuple, course_name, 'act', act_url))

    if http_pool.supports_concurrency(context) and len(tasks) > 1:
        with ThreadPoolExecutor(max_workers=min(16, len(tasks))) as pool:
            raw_results = list(pool.map(_fetch_pair, tasks))
    else:
        raw_results = [_fetch_pair(t) for t in tasks]

    grouped = {}
    for key_tuple, course_name in items:
        slot = grouped.setdefault(key_tuple, {'name': course_name, 'pbl': ('', '', ''), 'act': ('', '', '')})
        if key_tuple in pre_pbl_results:
            slot['pbl'] = pre_pbl_results[key_tuple]
    for key_tuple, course_name, kind, url, res in raw_results:
        slot = grouped.setdefault(key_tuple, {'name': course_name, 'pbl': ('', '', ''), 'act': ('', '', '')})
        slot[kind] = (url, res[0], res[1])

    results = [
        (key_tuple, slot['name'], slot['pbl'][0], (slot['pbl'][1], slot['pbl'][2]), slot['act'][0], (slot['act'][1], slot['act'][2]))
        for key_tuple, slot in grouped.items()
    ]

    for (_host, cid, clazz), course_name, pbl_url, (pbl_markup, pbl_base), act_url, (act_markup, _act_base) in results:
        if pbl_markup:
            root = dom.parse(pbl_markup)
            for node in root.all('li') + root.all(cls='renwuItem'):
                title = dom.clean_text(node.first('h3') or node.first('p') or node.first('a') or node)
                if not title or len(title) > 120:
                    continue
                row_text = dom.clean_text(node)
                status = dom.explicit_status(row_text)
                if status == 'submitted':
                    continue
                anchor = node.first('a', attr='href')
                raw_link = node.attrs.get('data') or (anchor.attrs.get('href') if anchor else '') or pbl_url
                url = html.unescape(urljoin(pbl_base, raw_link))
                start, deadline = time_fields(row_text)
                candidate = {
                    'source_kind': 'pbl_task',
                    'course': course_name,
                    'title': title,
                    'status': status if status != 'unknown' else 'pending',
                    'entry_url': url,
                    'list_url': pbl_url,
                    'identities': dom.url_identity(url) or [f'pbl:{cid}:{clazz}:{hashlib.sha256(title.encode()).hexdigest()[:12]}'],
                    'start': start,
                    'deadline': deadline,
                    'list_checked_at': now_iso(),
                    'status_checked_at': now_iso(),
                }
                if only is None and is_stale_old_row(candidate, now=now):
                    continue
                if _sink is not None:
                    _sink.append(candidate)
                else:
                    merge_record(state['assignments'], candidate)

        if act_markup:
            root = dom.parse(act_markup)
            for node in root.all(cls='Mct') + root.all('div', attr='onclick'):
                row_text = dom.clean_text(node)
                if not row_text or _ACTIVITY_NOISE_RE.search(row_text):
                    continue
                is_ongoing = ('进行中' in row_text or node.attrs.get('status') == '1')
                is_target_type = bool(re.search(r'问卷|随堂练习|主题讨论|测验|作业', row_text))
                if not (is_ongoing and is_target_type):
                    continue
                title_node = node.first('dd') or node.first('a') or node.first('p') or node
                title = dom.clean_text(title_node)
                if not title or _ACTIVITY_NOISE_RE.search(title):
                    continue
                active_id = node.attrs.get('activeid') or node.attrs.get('data-activeid') or ''
                if not active_id:
                    m = re.search(r'activeDetail\(\s*(\d+)', node.attrs.get('onclick') or '')
                    active_id = m.group(1) if m else ''
                url = f'https://mobilelearn.chaoxing.com/v2/apis/active/getPPTActiveInfo?activeId={active_id}' if active_id else act_url
                start, deadline = time_fields(row_text)
                candidate = {
                    'source_kind': 'course_activity',
                    'course': course_name,
                    'title': title,
                    'status': 'pending',
                    'entry_url': url,
                    'list_url': act_url,
                    'identities': [f'activity:{cid}:{clazz}:{active_id or hashlib.sha256(title.encode()).hexdigest()[:12]}'],
                    'start': start,
                    'deadline': deadline,
                    'list_checked_at': now_iso(),
                    'status_checked_at': now_iso(),
                }
                if _sink is not None:
                    _sink.append(candidate)
                else:
                    merge_record(state['assignments'], candidate)

IMAGE_MIME_SUFFIX = {'image/png': '.png', 'image/jpeg': '.jpg', 'image/gif': '.gif', 'image/webp': '.webp'}


def image_mime(data):
    """Identify an image from its magic bytes, ignoring a wrong Content-Type.

    The school image server sometimes labels JPEG bytes as image/png, so the
    bytes win over the header. Shared with homework_ai, which forwards the same
    bytes to a vision model, so both agree on what a file actually is.
    """
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if data.startswith((b'GIF87a', b'GIF89a')):
        return 'image/gif'
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        return 'image/webp'
    return None


def asset_downloader(context):
    def download(url):
        u = urlsplit(url)
        host = u.hostname or ''
        if u.scheme not in {'https', 'http'} or not (host.endswith(('.chaoxing.com', '.chaoxing.com.cn', '.chaoxing.net')) or school.is_asset_host(host)):
            return url
        name = hashlib.sha256(url.encode()).hexdigest()[:32]
        folder = CONTENT_DIR / 'assets'
        folder.mkdir(parents=True, exist_ok=True)
        existing = list(folder.glob(name + '.*'))
        if existing:
            return '/assets/' + existing[0].name
        response = None
        try:
            response = request(context, url)
            suffix = IMAGE_MIME_SUFFIX.get(response.headers.get('content-type', '').split(';')[0])
            data = response.body()
            # Sniffed bytes win over the header; an unknown format keeps the
            # header-derived suffix (or none) exactly as before.
            suffix = IMAGE_MIME_SUFFIX.get(image_mime(data)) or suffix
            if suffix and len(data) <= 12_000_000:
                dest = folder / (name + suffix)
                if not dest.exists():
                    tmp = folder / f'.{name}.{os.getpid()}.{threading.get_ident()}.tmp'
                    try:
                        tmp.write_bytes(data)
                        tmp.replace(dest)
                    finally:
                        tmp.unlink(missing_ok=True)
                return '/assets/' + name + suffix
        except Exception:
            pass
        finally:
            http_pool.dispose_response(response)
        return url
    return download

def update_metadata(record, markup, url):
    if re.search(r'/(?:getAllWork|task-list|courselistdata)(?:/|$)', urlsplit(url).path, re.I):
        raise RuntimeError('入口仍在课程作业列表，尚未定位到这份作业的详情')
    root = dom.parse(markup)
    text = dom.clean_text(root)
    start, deadline = time_fields(text, record.get('start'))
    if start:
        record['start'] = start
    if deadline:
        record.update(deadline=deadline, deadline_kind='known', deadline_source='detail')
        record.pop('metadata_needs_check', None)
    elif re.search(r'(?:截止|结束)(?:时间|日期)?\s*[：:]?\s*(?:不限|无限制|永久|无截止|未设置)|不限时|无截止时间', text):
        record.update(deadline=None, deadline_kind='none', deadline_source='detail')
    sup_match = re.search(r'补交截止(?:时间|日期)?\s*[：:]\s*([^\r\n]+)', text)
    if sup_match:
        sup_time = standard_time(sup_match.group(1), record.get('deadline') or record.get('start'))
        if sup_time:
            record['supplement_deadline'] = sup_time
    url_path = urlsplit(url).path.lower()
    now = datetime.now()
    dl_dt = parse_datetime(record.get('deadline'))
    is_not_started = dom.explicit_status(text) == 'not_started' and not dom.parse_questions(markup, url)
    has_submit_ctrl = bool(
        re.search(r'id=["\']submitForm["\']|saveWork|submitWork|btnSubmit|提交作业', markup, re.I)
        or dom.parse_questions(markup, url)
    )
    if is_not_started:
        record['status'] = 'not_started'
        record['lifecycle_status'] = 'not_started'
        record['availability'] = 'not_started'
        start_dt = parse_datetime(record.get('start'))
        record['status_label'] = f'未开始 · {start_dt.month:02d}月{start_dt.day:02d}日 {start_dt:%H:%M} 开放' if start_dt else '未开始'
    elif re.search(r'已过时效|此作业已到截止作答时间|已到截止|作业已截止|作业已结束|超过截止时间|不在作答时间|本课程已结课|作业不支持作答|已过补交时间', text):
        record['availability'] = 'closed'
        record['lifecycle_status'] = 'closed_unsubmitted'
        record['status_label'] = '已过期未交'
        record['overdue_probe_deadline'] = record.get('deadline')
        record['overdue_probed_at'] = now_iso()
    elif re.search(r'/(?:selectworkquestionyipiyue|preview|view|viewwork)(?:/|$)', url_path):
        record['availability'] = 'closed'
        if record.get('status') != 'submitted':
            record['lifecycle_status'] = 'closed_unsubmitted'
            record['status_label'] = '已过期未交'
            record['overdue_probe_deadline'] = record.get('deadline')
            record['overdue_probed_at'] = now_iso()
    elif re.search(r'/(?:dowork|dohomeworknew|dohomework)(?:/|$)', url_path):
        if dl_dt and dl_dt <= now and has_submit_ctrl:
            record['availability'] = 'overdue_open'
            record['lifecycle_status'] = 'overdue_open'
            record['status_label'] = '已过期，可补交'
            record['submission_note'] = '已过期，可补交'
            record['overdue_probe_deadline'] = record.get('deadline')
            record['overdue_probed_at'] = now_iso()
        elif dl_dt and dl_dt <= now and not has_submit_ctrl:
            record['availability'] = 'closed'
            if record.get('status') != 'submitted':
                record['lifecycle_status'] = 'closed_unsubmitted'
                record['status_label'] = '已过期未交'
                record['overdue_probe_deadline'] = record.get('deadline')
                record['overdue_probed_at'] = now_iso()
        elif (dl_dt and dl_dt > now) or record.get('deadline_kind') == 'none':
            record.pop('availability', None)
            if record.get('lifecycle_status') in {'overdue_open', 'closed_unsubmitted', 'not_started'}:
                record['lifecycle_status'] = 'ongoing'
    if record.get('availability') in {'closed', 'overdue_open'} and record.get('deadline') and record.get('overdue_probe_deadline') != record.get('deadline'):
        record['overdue_probe_deadline'] = record.get('deadline')
        record['overdue_probed_at'] = now_iso()
    if not deadline and record.get('deadline_kind') != 'none' and not record.get('deadline'):
        record['deadline_reason'] = '平台页面未显示截止时间，暂列待核实'
    if re.search(r'作业已提交|您已提交|提交成功', text):
        record['status'] = 'submitted'
        record['lifecycle_status'] = 'submitted'
    record['identities'] = sorted(set(record.get('identities') or []) | set(dom.page_identity(markup, url)))
    record['metadata_checked_at'] = now_iso()
    return text

def _playwright_render_fallback(context, url, record):
    """L4/L5 fallback: render page via Playwright if context supports new_page, and capture core screenshot."""
    if not url or not hasattr(context, 'new_page') or not callable(getattr(context, 'new_page', None)):
        return {'html': '', 'screenshot': b'', 'reason': '当前为纯 HTTP 快速上下文，未启用无头渲染'}
    page = None
    try:
        page = context.new_page()
        page.goto(url, wait_until='networkidle', timeout=18000)
        raw_html = page.content()
        rendered_html = raw_html if isinstance(raw_html, str) else ''
        shot_bytes = b''
        try:
            locator = page.locator('.mark_table, .questionLi, .singleQuesId, .main, body').first
            candidate = locator.screenshot(type='png')
            if isinstance(candidate, (bytes, bytearray)):
                shot_bytes = bytes(candidate)
        except Exception:
            try:
                candidate = page.screenshot(type='png', full_page=False)
                if isinstance(candidate, (bytes, bytearray)):
                    shot_bytes = bytes(candidate)
            except Exception:
                shot_bytes = b''
        return {'html': rendered_html, 'screenshot': shot_bytes, 'reason': '已执行 Playwright 无头渲染'}
    except Exception as exc:
        return {'html': '', 'screenshot': b'', 'reason': f'无头渲染失败: {safe_error(exc)}'}
    finally:
        if page is not None:
            try:
                page.close()
            except Exception:
                pass


def _save_l5_screenshot(record, shot_bytes):
    if not isinstance(shot_bytes, (bytes, bytearray)) or not shot_bytes:
        return ''
    assets_dir = CONTENT_DIR / 'assets'
    assets_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(str(record.get('key') or record.get('entry_url') or shot_bytes[:64]).encode()).hexdigest()[:16]
    name = f'snap_{digest}.png'
    (assets_dir / name).write_bytes(bytes(shot_bytes))
    return f'/assets/{name}'


def _build_degradation_card(record, tried_paths, screenshot_url=''):
    missing = []
    if not record.get('questions'):
        missing.append('题目正文与作答控件')
    if not record.get('deadline') and record.get('deadline_kind') != 'none':
        missing.append('截止时间')
    actions = []
    if screenshot_url:
        actions.append({'type': 'screenshot', 'label': '查看页面截图', 'url': screenshot_url})
    for doc in record.get('extracted_docs') or []:
        if doc.get('api_url'):
            actions.append({'type': 'doc', 'label': f'打开缓存文档: {doc.get("name", "文档")}', 'url': doc['api_url']})
    actions.append({'type': 'refresh', 'label': '重新读取题目'})
    if record.get('entry_url') or record.get('work_url'):
        actions.append({'type': 'open', 'label': '打开原网页核对'})
    sanitized_paths = []
    for item in tried_paths or []:
        if not isinstance(item, dict):
            continue
        entry = dict(item)
        if entry.get('url'):
            entry['url'] = redact_sensitive(entry['url'])
        if entry.get('reason'):
            entry['reason'] = redact_sensitive(entry['reason'])
        sanitized_paths.append(entry)
    return {
        'missing_fields': missing or ['题目正文'],
        'tried_paths': sanitized_paths,
        'available_actions': actions,
        'screenshot_url': screenshot_url,
    }


def _cache_record_docs(context, attachments):
    if not attachments or not hasattr(context, 'request'):
        return []
    docs_dir = CONTENT_DIR / 'docs'
    cached_list = []
    for att in attachments[:5]:
        if att.get('object_id'):
            continue  # its url is a viewer page; homework_material reads the file when opened
        url = att.get('url') or ''
        name = att.get('name') or urlsplit(url).path.rsplit('/', 1)[-1] or 'attachment'
        ext = Path(name).suffix.lower() or Path(urlsplit(url).path).suffix.lower()
        if ext not in docs.ALLOWED_DOC_EXTS:
            continue
        if not name.lower().endswith(ext):
            name = name + ext
        resp = None
        try:
            resp = context.request.get(url, timeout=12000, fail_on_status_code=False)
            if resp.status == 200:
                meta = docs.cache_document(resp.body(), name, docs_dir=docs_dir, source_url=url)
                cached_list.append(meta)
        except Exception:
            continue
        finally:
            http_pool.dispose_response(resp)
    return cached_list


def _clean_exam_answer_id(value) -> str:
    """Return a valid positive exam answer ID string, or '' for '0'/empty/invalid."""
    s = str(value or '').strip()
    if not s or s.lower() in {'0', 'null', 'none', 'undefined', 'nan'}:
        return ''
    if s.isdigit() and int(s) <= 0:
        return ''
    return s


def _extract_exam_answer_id_from_html(markup, root=None) -> str:
    """Extract the first valid positive examAnswerId/answerId/testUserRelationId from HTML."""
    if not markup:
        return ''
    if root is None:
        root = dom.parse(markup)
    lower_fields = {str(k).lower(): str(v or '').strip() for k, v in dom.fields(root).items() if k}
    for key in ('examanswerid', 'answerid', 'testuserrelationid', 'id'):
        cleaned = _clean_exam_answer_id(lower_fields.get(key))
        if cleaned:
            return cleaned
    for m in re.finditer(r'(?:examAnswerId|testUserRelationId|answerId)[\'"]?\s*[=:]\s*[\'"]?(\d+)', markup, re.I):
        cleaned = _clean_exam_answer_id(m.group(1))
        if cleaned:
            return cleaned
    return ''


def _extract_exam_question_link_ids(markup, root=None) -> list[str]:
    """Extract ordered, deduplicated questionLinkIds from .maskSheetUl (fallback: li[data])."""
    if not markup:
        return []
    if root is None:
        root = dom.parse(markup)
    out = []
    seen = set()
    for ul in root.all('ul', cls='maskSheetUl'):
        for li in ul.all('li'):
            raw = _clean_exam_answer_id(li.attrs.get('data'))
            if raw and raw.isdigit() and raw not in seen:
                seen.add(raw)
                out.append(raw)
    if out:
        return out
    for m in re.finditer(r'<li[^>]*\bdata=["\'](\d+)["\']', markup):
        raw = _clean_exam_answer_id(m.group(1))
        if raw and raw not in seen:
            seen.add(raw)
            out.append(raw)
    return out


def _extract_exam_params(record, catalog=None):
    """Extract (host, course_id, clazz_id, exam_id, exam_answer_id, cpi) for an exam record."""
    host = ''
    cid = clazz = exam_id = answer_id = cpi = ''
    for u in dom.record_urls(record):
        p = urlsplit(u)
        if not host and p.hostname:
            host = p.hostname
        q = dom.query_params(u)
        cid = cid or q.get('courseid') or ''
        clazz = clazz or q.get('classid') or q.get('clazzid') or ''
        exam_id = exam_id or q.get('examid') or q.get('taskrefid') or ''
        if not answer_id:
            answer_id = _clean_exam_answer_id(q.get('examanswerid'))
            if not answer_id and any(tok in (p.path or '').lower() for tok in ('/exam', 'examnotes', 'reversiontest')):
                answer_id = _clean_exam_answer_id(q.get('id'))
        cpi = cpi or q.get('cpi') or q.get('personid') or ''
    if isinstance(record.get('exam_meta'), dict):
        em = record['exam_meta']
        cid = cid or str(em.get('course_id') or '')
        clazz = clazz or str(em.get('clazz_id') or '')
        exam_id = exam_id or str(em.get('exam_id') or '')
        answer_id = answer_id or _clean_exam_answer_id(em.get('exam_answer_id'))
        cpi = cpi or str(em.get('cpi') or '')
    if catalog and (not cpi or not host or not cid or not clazz):
        cat_match = courses.match_catalog_course(record, catalog)
        if not cat_match and not (cid or clazz):
            cat_match = _catalog_course_by_name(record, catalog)
        if cat_match:
            cpi = cpi or str(cat_match.get('cpi') or '')
            host = host or str(cat_match.get('host') or '')
            cid = cid or str(cat_match.get('course_id') or '')
            clazz = clazz or str(cat_match.get('clazz_id') or '')
    return host or 'mooc1.chaoxing.com', cid, clazz, exam_id, answer_id, cpi


def _catalog_course_by_name(record, catalog):
    """The catalog course for a link-less record (notice without a link).

    Accepted only when exactly one class in the catalog has the record's
    course name; two same-named classes are ambiguous and give None.
    """
    name_key = shared.compact_title(record.get('course') or '')
    if not name_key or not catalog:
        return None
    same_name = {
        (str(c.get('course_id') or ''), str(c.get('clazz_id') or '')): c
        for c in catalog
        if isinstance(c, dict)
        and shared.compact_title(c.get('course_name') or '') == name_key
        and c.get('course_id') and c.get('clazz_id') and c.get('host')
    }
    return next(iter(same_name.values())) if len(same_name) == 1 else None


def _claim_linkless_work(context, record, catalog=None):
    """Find a link-less homework in its course's work list by exact title.

    Returns resolve_empty_work_fallback's result (html page or renwu task),
    or None when the course or a unique same-title card cannot be found.
    """
    if catalog is None:
        catalog = _stored_catalog()
    course = courses.match_catalog_course(record, catalog) or _catalog_course_by_name(record, catalog)
    if not course or not course.get('host'):
        return {'mode': 'no_course'}
    cid, clazz, cpi = course.get('course_id'), course.get('clazz_id'), course.get('cpi')
    claim_url = (f"https://{course['host']}/mooc-ans/mycourse/studentcourse?courseId={cid}&clazzid={clazz}"
                 + (f'&cpi={cpi}' if cpi else ''))
    from homework_navigation import resolve_empty_work_fallback
    return resolve_empty_work_fallback(context, record, claim_url, '', fetch_html,
                                       asset=asset_downloader(context))


def _stored_catalog():
    """Course catalog of the current account as last saved, or None."""
    try:
        with STATE_LOCK:
            saved = read_json(STATE_FILE, {})
        cat = saved.get('course_catalog') if isinstance(saved, dict) else None
        items = cat.get('courses') if isinstance(cat, dict) else None
        return items if isinstance(items, list) and items else None
    except Exception:
        return None


def _title_matches(a, b):
    ka, kb = shared.compact_title(a or ''), shared.compact_title(b or '')
    return bool(ka and kb) and (ka == kb or (min(len(ka), len(kb)) >= 6 and (ka in kb or kb in ka)))


def _find_exam_by_title(context, record, host, prefix, cid, clazz, cpi):
    """Locate (exam_id, exam_answer_id, list_url) for a record that only has a title.

    Used for exams known only from a notice without a link: look the title up
    in the course's PC exam list first, then in the phone task list.
    """
    title = record.get('title') or ''
    pc_url = f'https://{host}{prefix}/mooc2/exam/exam-list?clazzid={clazz}&courseid={cid}' + (f'&cpi={cpi}' if cpi else '') + '&ut=s'
    try:
        pc_html, _ = fetch_html(context, pc_url)
    except Exception:
        pc_html = ''
    if pc_html:
        hits = [v for v in _parse_pc_exam_list(pc_html).values() if _title_matches(v.get('title'), title)]
        if len(hits) == 1:
            return hits[0]['exam_id'], _clean_exam_answer_id(hits[0].get('exam_answer_id')), ''
    phone_url = f'https://{host}{prefix}/exam/phone/task-list?courseId={cid}&classId={clazz}'
    try:
        markup, base = fetch_html(context, phone_url)
    except Exception:
        return '', '', ''
    hits = {}
    for li in dom.parse(markup).all('li'):
        raw_link = li.attrs.get('data') or ''
        if not raw_link:
            anchor = li.first('a', attr='href')
            raw_link = anchor.attrs.get('href', '') if anchor else ''
        if not raw_link:
            continue
        li_title = dom.clean_text(li.first('p') or li.first('h3') or li.first('a') or li)
        if not _title_matches(li_title, title):
            continue
        url = html.unescape(urljoin(base, raw_link))
        q = dom.query_params(url)
        eid = q.get('examid') or q.get('taskrefid') or ''
        if eid:
            hits[eid] = (eid, _clean_exam_answer_id(q.get('examanswerid')), url)
    if len(hits) == 1:
        return next(iter(hits.values()))
    return '', '', ''


def _exam_prefix(record, host=''):
    """Return '/mooc-ans' for school-hosted exams or '/mooc-ans/' URLs, else '/exam-ans'."""
    for u in dom.record_urls(record):
        if '/mooc-ans/' in str(u).lower():
            return '/mooc-ans'
    if host and school.is_school_host(host):
        return '/mooc-ans'
    return '/exam-ans'


def _parse_pc_exam_list(markup):
    """Extract goTest and viewExamAnswer entries {exam_id: {exam_answer_id, deadline, status, title}} from PC exam-list."""
    out = {}
    root = dom.parse(markup)
    for node in [n for n in root.all(attr='onclick') if n.tag in {'div', 'li', 'a'}]:
        oc = node.attrs.get('onclick') or ''
        title_node = node.first('p', cls='overHidden2') or node.first('p')
        title = dom.clean_text(title_node) if title_node else ''
        txt = dom.clean_text(node)
        st = dom.explicit_status(txt)
        m = re.search(
            r"goTest\(\s*['\"]?(\d+)['\"]?\s*,\s*['\"]?(\d+)['\"]?\s*,\s*['\"]?(\d+)['\"]?\s*,\s*['\"]([^'\"]*)['\"]",
            oc,
        )
        if m:
            eid = m.group(2)
            aid = _clean_exam_answer_id(m.group(3))
            end_raw = m.group(4).strip()
            out[eid] = {
                'course_id': m.group(1),
                'exam_id': eid,
                'exam_answer_id': aid,
                'deadline': standard_time(end_raw) if end_raw else None,
                'status': st,
                'title': title,
            }
            continue
        m_view = re.search(
            r"viewExamAnswer\(\s*['\"]?(\d+)['\"]?\s*,\s*['\"]?(\d+)['\"]?",
            oc,
        )
        if m_view:
            eid = m_view.group(1)
            aid = _clean_exam_answer_id(m_view.group(2))
            out[eid] = {
                'exam_id': eid,
                'exam_answer_id': aid,
                'deadline': None,
                'status': st if st in {'pending', 'submitted'} else 'submitted',
                'title': title,
            }
    return out


def read_exam_content(context, record, stats, *, catalog=None):
    """Read exam metadata, essay/writing requirements, deadline, status, and questions without bypassing CAPTCHA."""
    record.pop('readonly', None)
    if catalog is None:
        catalog = _stored_catalog()
    host, cid, clazz, exam_id, answer_id, cpi = _extract_exam_params(record, catalog=catalog)
    answer_id = _clean_exam_answer_id(answer_id)
    prefix = _exam_prefix(record, host)
    if cid and clazz and not exam_id:
        # Notice-only exam (no link): find it in the course's exam lists by title.
        exam_id, found_aid, found_url = _find_exam_by_title(context, record, host, prefix, cid, clazz, cpi)
        answer_id = answer_id or _clean_exam_answer_id(found_aid)
        if found_url and not record.get('list_url'):
            record['list_url'] = found_url
        if exam_id:
            record['exam_meta'] = {
                'host': host, 'course_id': cid, 'clazz_id': clazz,
                'exam_id': exam_id, 'exam_answer_id': answer_id, 'cpi': cpi,
            }
    if not (cid and clazz and exam_id):
        if cid and clazz:
            raise ValueError('在课程考试列表里没找到同名考试，无法读取考试详情')
        raise ValueError('缺少考试标识参数，无法读取考试详情')
    stats['details'] = stats.get('details', 0) + 1
    task_exam_url = f'https://{host}{prefix}/exam/phone/task-exam?courseId={cid}&classId={clazz}&taskrefId={exam_id}' + (f'&cpi={cpi}' if cpi else '')
    pc_list_url = f'https://{host}{prefix}/mooc2/exam/exam-list?clazzid={clazz}&courseid={cid}' + (f'&cpi={cpi}' if cpi else '') + '&ut=s'
    notes_url = f'https://{host}{prefix}/exam/test/examcode/examnotes?courseId={cid}&classId={clazz}&examId={exam_id}' + (f'&cpi={cpi}' if cpi else '')
    preferred_task_url = next(
        (u for u in dom.record_urls(record) if '/task-exam' in u.lower()),
        record.get('list_url') or record.get('entry_url') or task_exam_url,
    )

    def _look_url(aid, qlid=None):
        base = (
            f'https://{host}{prefix}/exam/phone/look-detail?courseId={cid}&classId={clazz}'
            f'&examId={exam_id}&examAnswerId={aid}&isDetail=true'
        )
        if qlid:
            base += f'&questionLinkId={qlid}'
        return base + '&times=0&newVersion=1&selfAnswerId=0' + (f'&cpi={cpi}' if cpi else '')

    def _try_fetch(u):
        try:
            return fetch_html(context, u)
        except Exception:
            return '', u

    pre_aid = answer_id
    pre_look_url = _look_url(pre_aid) if pre_aid else ''
    f_pre_look = None

    if http_pool.supports_concurrency(context):
        with ThreadPoolExecutor(max_workers=3 if pre_look_url else 2) as pool:
            f_task = pool.submit(_try_fetch, preferred_task_url)
            f_pc = pool.submit(_try_fetch, pc_list_url)
            if pre_look_url:
                f_pre_look = pool.submit(_try_fetch, pre_look_url)
            task_html, task_final = f_task.result()
            pc_html, _ = f_pc.result()
    else:
        task_html, task_final = _try_fetch(preferred_task_url)
        pc_html, _ = _try_fetch(pc_list_url)

    pc_items = _parse_pc_exam_list(pc_html) if pc_html else {}
    pc_info = pc_items.get(exam_id) or {}
    pc_aid = _clean_exam_answer_id(pc_info.get('exam_answer_id'))
    if pc_info.get('title') and not record.get('title'):
        record['title'] = pc_info['title']

    task_root = dom.parse(task_html) if task_html else None
    task_aid = _extract_exam_answer_id_from_html(task_html, root=task_root) if task_html else ''
    fresh_aid = task_aid or pc_aid
    if fresh_aid:
        answer_id = fresh_aid

    # Check task-exam / look page for deadline, notes, and status
    if task_html and task_root is not None:
        clean_task = dom.clean_text(task_root)
        start, dl = time_fields(clean_task, record.get('start'))
        if start:
            record['start'] = start
        if dl and not pc_info.get('deadline'):
            record.update(deadline=dl, deadline_kind='known', deadline_source='exam-detail')
            record.pop('metadata_needs_check', None)
        st_task = dom.explicit_status(clean_task)
        if st_task in {'pending', 'submitted'}:
            record['status'] = st_task
        notes_m = re.search(r'class=["\'][^"\']*examNotesRich[^"\']*["\'][^>]*>([\s\S]*?)</div>', task_html, re.I)
        if notes_m:
            notes_raw = notes_m.group(1).strip()
            notes_plain = dom.clean_text(dom.parse(notes_raw)).strip()
            if notes_plain:
                record['instructions_html'] = dom.safe_html(dom.parse(notes_raw))
                record['instructions_text'] = notes_plain
                record['instructions_source'] = 'exam_notes'
                cc = dict(record.get('compliance_card') or {})
                if re.search(r'PDF', notes_plain, re.I):
                    cc['allowed_extensions'] = ['PDF']
                if re.search(r'仅限提交一次|不设补交|不可重交', notes_plain):
                    cc['resubmit_limit'] = 0
                    cc['allow_makeup'] = False
                if cc:
                    record['compliance_card'] = cc

    if pc_info.get('deadline'):
        record.update(deadline=pc_info['deadline'], deadline_kind='known', deadline_source='exam-list')
        record.pop('metadata_needs_check', None)
    if pc_info.get('status') in {'pending', 'submitted'}:
        record['status'] = pc_info['status']
    if record.get('status') not in {'pending', 'submitted'}:
        record['status'] = 'pending'
    record['status_checked_at'] = now_iso()
    record['metadata_checked_at'] = now_iso()

    if not answer_id:
        # Fallback: try examnotes to obtain the real testUserRelationId/answerId
        nh, _ = _try_fetch(notes_url)
        answer_id = _extract_exam_answer_id_from_html(nh)

    questions = []
    final_detail_url = task_final
    det_html = ''
    det_final = task_final
    extra_qids = []
    if answer_id:
        if f_pre_look is not None and answer_id == pre_aid:
            det_html, det_final = f_pre_look.result()
        else:
            det_html, det_final = _try_fetch(_look_url(answer_id))
        download = asset_downloader(context)
        if det_html and not dom.is_login(det_html, det_final):
            final_detail_url = det_final
            questions = dom.parse_questions(det_html, det_final, download)
        # If cached answer_id returned no questions (e.g. reset/retest), probe examnotes once for a newer ID.
        if not questions and not fresh_aid:
            nh, _ = _try_fetch(notes_url)
            alt_aid = _extract_exam_answer_id_from_html(nh)
            if alt_aid and alt_aid != answer_id:
                answer_id = alt_aid
                det_html, det_final = _try_fetch(_look_url(answer_id))
                if det_html and not dom.is_login(det_html, det_final):
                    final_detail_url = det_final
                    questions = dom.parse_questions(det_html, det_final, download)
        if det_html and not dom.is_login(det_html, det_final):
            det_root = dom.parse(det_html)
            extra_qids = _extract_exam_question_link_ids(det_html, root=det_root)
            seen_qids = {q['id'] for q in questions}
            missing_qids = [qlid for qlid in extra_qids[:200] if qlid not in seen_qids]
            if missing_qids:
                extra_urls = [_look_url(answer_id, qlid) for qlid in missing_qids]
                if http_pool.supports_concurrency(context) and len(extra_urls) > 1:
                    with ThreadPoolExecutor(max_workers=4) as qpool:
                        sub_pages = list(qpool.map(_try_fetch, extra_urls))
                else:
                    sub_pages = [_try_fetch(eu) for eu in extra_urls]
                failed = []
                for qlid, eu, (sm, sf) in zip(missing_qids, extra_urls, sub_pages):
                    if not sm or dom.is_login(sm, sf):
                        if not sm:
                            failed.append((qlid, eu))
                        continue
                    parsed_sq = dom.parse_questions(sm, sf, download)
                    if not parsed_sq:
                        failed.append((qlid, eu))
                        continue
                    for sq in parsed_sq:
                        if sq['id'] not in seen_qids:
                            seen_qids.add(sq['id'])
                            questions.append(sq)
                if 1 <= len(failed) <= 5:
                    for qlid, eu in failed:
                        sm, sf = _try_fetch(eu)
                        if not sm or dom.is_login(sm, sf):
                            continue
                        for sq in dom.parse_questions(sm, sf, download):
                            if sq['id'] not in seen_qids:
                                seen_qids.add(sq['id'])
                                questions.append(sq)
            if extra_qids and questions:
                order_map = {qlid: idx for idx, qlid in enumerate(extra_qids)}
                questions.sort(key=lambda q: order_map.get(str(q.get('id')), len(order_map)))

    pc_notes_url = (
        f'https://{host}{prefix}/exam/test/examcode/examnotes?courseId={cid}&classId={clazz}&examId={exam_id}'
        + (f'&cpi={cpi}' if cpi else '')
        + (f'&id={answer_id}' if answer_id else '')
    )
    record['exam_meta'] = {
        'host': host, 'course_id': cid, 'clazz_id': clazz,
        'exam_id': exam_id, 'exam_answer_id': answer_id, 'cpi': cpi,
    }
    record['answer_url'] = pc_notes_url
    record['work_url'] = pc_notes_url
    if questions:
        expected_total = len(extra_qids) if extra_qids else len(questions)
        complete = len(questions) >= expected_total
        record.pop('degradation_card', None)
        record['questions'] = questions
        record['question_count'] = len(questions)
        record['requirements'] = '\n\n'.join(q['text'] for q in questions)
        record['content_version'] = CONTENT_VERSION
        record['content_status'] = 'ready'
        record['content_complete'] = complete
        record['content_warnings'] = [] if complete else [f'试卷共 {expected_total} 题，当前仅读取到 {len(questions)} 题，建议重新读取']
        record['content_last_read'] = now_iso()
        record['content_entry_checked'] = final_detail_url
    else:
        det_text = dom.clean_text(dom.parse(det_html)) if det_html else ''
        if '不允许查看' in det_text:
            record['content_status'] = '老师设置了不允许提前查看试卷题目，请前往学习通进入考试'
        else:
            record['content_status'] = '考试题目暂未返回，已同步当前状态'
    update_field_sources(record)


def read_content(context, record, stats):
    if record.get('source_kind') == lab.SOURCE_KIND:
        from homework_lab_auth import ensure_session, invalidate_session
        target = record.get('lab_report') or {}
        origin = ensure_session(context, target.get('origin'), target.get('fid'))
        current = dict(record, lab_report=dict(target, origin=origin))
        stats['details'] += 1
        use_parallel_lab = (
            http_pool.supports_concurrency(context)
            and hasattr(lab, 'read_report_extras')
            and bool((current.get('lab_report') or {}).get('course_id'))
            and lab.read_report_extras is getattr(lab, '_DEFAULT_READ_REPORT_EXTRAS', lab.read_report_extras)
        )
        if use_parallel_lab:
            import homework_lab_courses as lab_courses
            def _run_report():
                try:
                    return lab.read_report(context, current)
                except RuntimeError as exc:
                    if 'LOGIN_REQUIRED' in str(exc):
                        invalidate_session(context, target.get('origin'), target.get('fid'))
                        refreshed_origin = ensure_session(context, target.get('origin'), target.get('fid'))
                        return lab.read_report(context, dict(record, lab_report=dict(target, origin=refreshed_origin)))
                    raise
            def _run_materials():
                try:
                    return lab_courses.match_course_materials(context, current, docs_dir=CONTENT_DIR / 'docs')
                except Exception:
                    return {}
            with ThreadPoolExecutor(max_workers=2) as lpool:
                f_rep = lpool.submit(_run_report)
                f_mat = lpool.submit(_run_materials)
                patch = f_rep.result()
                mat_info = f_mat.result()
            if patch.get('questions'):
                patch['content_version'] = CONTENT_VERSION
            record.update(patch)
            if isinstance(mat_info, dict):
                for mkey in ('primary_material', 'course_materials', 'checked_paths'):
                    if mat_info.get(mkey):
                        record[mkey] = mat_info[mkey]
            det_now = record.get('lab_report') or {}
            if str(det_now.get('type')) == '1' and not det_now.get('edit_form_url'):
                try:
                    record.update(lab.read_report_extras(context, record, docs_dir=CONTENT_DIR / 'docs'))
                except Exception:
                    pass
        else:
            patch = lab.read_report(context, current)
            if patch.get('questions'):
                patch['content_version'] = CONTENT_VERSION
            record.update(patch)
            if hasattr(lab, 'read_report_extras'):
                try:
                    record.update(lab.read_report_extras(context, record, docs_dir=CONTENT_DIR / 'docs'))
                except Exception:
                    pass
        record.pop('metadata_needs_check', None)
        update_field_sources(record)
        return
    if record.get('source_kind') == 'exam' or any(
        any(tok in u.lower() for tok in ('/exam-ans/', '/exam/phone/', '/mooc2/exam/'))
        for u in dom.record_urls(record)
    ):
        record['source_kind'] = 'exam'
        read_exam_content(context, record, stats)
        return
    url = record.get('entry_url') or record.get('list_url') or record.get('work_url')
    claimed = None
    if not url:
        # Homework known only from a notice without a link: claim it from
        # the course's work list by exact title.
        stats['details'] += 1
        claimed = _claim_linkless_work(context, record)
        if isinstance(claimed, dict) and claimed.get('mode') == 'renwu_task':
            _apply_renwu_fallback(record, claimed)
            update_field_sources(record)
            return
        if isinstance(claimed, dict) and claimed.get('mode') == 'no_course':
            record['content_status'] = '缺少作答入口，无法确定所属课程（课程名不唯一或不在课程列表中）'
            update_field_sources(record)
            return
        if not (isinstance(claimed, dict) and claimed.get('mode') == 'html' and claimed.get('markup')):
            record['content_status'] = '缺少作答入口，课程作业列表里也没找到同名作业'
            update_field_sources(record)
            return
        url = claimed.get('final') or ''
        record['entry_url'] = url
        if not record.get('identities'):
            record['identities'] = dom.url_identity(url)
        if claimed.get('card_status') in {'pending', 'submitted'} and record.get('status') in {None, '', 'unknown'}:
            record['status'] = claimed['card_status']
    else:
        stats['details'] += 1
    tried_paths = [{'level': 'L1', 'name': '直连作业入口', 'url': url, 'reason': '已请求'}]
    from homework_navigation import resolve_empty_work_fallback, resolve_work_page
    try:
        if claimed is not None:
            tried_paths[0] = {'level': 'L3', 'name': '课程作业列表认领', 'url': url, 'reason': '通知无链接，按标题唯一匹配'}
            markup, final = claimed['markup'], url
        else:
            markup, final = resolve_work_page(context, record, fetch_html)
    except ValueError as exc:
        if str(exc) != IDENTITY_MISMATCH:
            raise
        # The entry redirected to a page whose IDs cannot be proven to be this
        # task (typical for practice/group tasks). Claim it from the course's
        # mooc2 work list instead: unique ID match, else unique exact title.
        claim_url = next((u for u in dom.record_urls(record) if all(dom.course_class_pair(u))), url)
        fallback = resolve_empty_work_fallback(context, record, claim_url, '', fetch_html,
                                               asset=asset_downloader(context))
        if isinstance(fallback, dict) and fallback.get('mode') == 'renwu_task':
            tried_paths.append({'level': 'L3', 'name': '课程作业列表认领', 'reason': '实践/分组任务'})
            _apply_renwu_fallback(record, fallback)
            record['content_entry_checked'] = url
            update_field_sources(record)
            return
        if not (isinstance(fallback, dict) and fallback.get('mode') == 'html' and fallback.get('markup')):
            raise
        tried_paths.append({'level': 'L3', 'name': '课程作业列表认领', 'url': fallback.get('final'), 'reason': '标识不一致后按列表唯一匹配'})
        markup, final = fallback['markup'], fallback.get('final') or url
        if fallback.get('card_status') in {'pending', 'submitted'} and record.get('status') in {None, '', 'unknown'}:
            record['status'] = fallback['card_status']
    if final != url:
        tried_paths.append({'level': 'L2', 'name': '入口导航解析', 'url': final, 'reason': '已跳转至作答页'})
    if not (record.get('status') == 'submitted' and re.search(r'/getallwork', urlsplit(final).path, re.I)):
        update_metadata(record, markup, final)
    record['content_entry_checked'] = url
    record['work_url'] = final
    if record.get('lifecycle_status') == 'not_started' or record.get('status') == 'not_started':
        start_dt = parse_datetime(record.get('start'))
        label = f'未开始 · {start_dt.month:02d}月{start_dt.day:02d}日 {start_dt:%H:%M} 开放' if start_dt else '未开始'
        record['status_label'] = label
        record['content_status'] = label
        if record.get('question_summary'):
            record['requirements'] = record['question_summary']
        update_field_sources(record)
        return
    if record_group(record) == 'history':
        return
    download = asset_downloader(context)
    img_urls = []
    parsed_markup = dom.parse(markup)
    is_school = school.is_school_host(urlsplit(final).hostname)
    for img in parsed_markup.all('img'):
        img_src = urljoin(final, img.attrs.get('data-original') or img.attrs.get('data-src') or img.attrs.get('src') or '')
        if img_src.startswith(('https://', 'http://')):
            if is_school:
                school.note_asset_url(img_src)
            if img_src not in img_urls:
                img_urls.append(img_src)
    if http_pool.supports_concurrency(context) and len(img_urls) > 1:
        with ThreadPoolExecutor(max_workers=min(4, len(img_urls))) as pool:
            list(pool.map(download, img_urls))
    questions = dom.parse_questions(markup, final, download)
    # Mobile single-question paging: pull remaining questions via answer-sheet/next links.
    if questions:
        page_links = dom.extract_mobile_question_links(markup, final)
        if len(page_links) > len(questions):
            seen_qids = {q['id'] for q in questions}
            targets_links = page_links[:80]
            if http_pool.supports_concurrency(context) and len(targets_links) > 1:
                def _fetch_sub(lnk):
                    try:
                        return fetch_html(context, lnk)
                    except Exception:
                        return '', lnk
                with ThreadPoolExecutor(max_workers=min(6, len(targets_links))) as qpool:
                    sub_results = list(qpool.map(_fetch_sub, targets_links))
            else:
                sub_results = []
                for lnk in targets_links:
                    try:
                        sub_results.append(fetch_html(context, lnk))
                    except Exception:
                        continue
            for sub_markup, sub_final in sub_results:
                if not sub_markup:
                    continue
                for sq in dom.parse_questions(sub_markup, sub_final, download):
                    if sq['id'] not in seen_qids:
                        seen_qids.add(sq['id'])
                        questions.append(sq)
    if not questions:
        tried_paths.append({'level': 'L3', 'name': '空题回退探测', 'reason': '常规 DOM 未解析到题目'})
        fallback = resolve_empty_work_fallback(context, record, final, markup, fetch_html, asset=download)
        if isinstance(fallback, dict) and fallback.get('mode') == 'renwu_task':
            _apply_renwu_fallback(record, fallback)
            update_field_sources(record)
            return
        if isinstance(fallback, dict) and fallback.get('mode') == 'html':
            fb_markup = fallback.get('markup') or ''
            fb_final = fallback.get('final') or final
            update_metadata(record, fb_markup, fb_final)
            record['work_url'] = fb_final
            if fallback.get('card_status') in {'pending', 'submitted'} and record.get('status') in {None, '', 'unknown'}:
                record['status'] = fallback['card_status']
            if record_group(record) == 'history':
                return
            markup, final = fb_markup, fb_final
            questions = dom.parse_questions(markup, final, download)
    shot_url = ''
    if not questions:
        l4 = _playwright_render_fallback(context, final, record)
        tried_paths.append({'level': 'L4', 'name': 'Playwright 无头渲染', 'reason': l4.get('reason', '')})
        if l4.get('html'):
            rendered_questions = dom.parse_questions(l4['html'], final, download)
            if rendered_questions:
                questions = rendered_questions
                markup = l4['html']
                record['l4_rendered'] = True
        if not questions:
            shot_url = _save_l5_screenshot(record, l4.get('screenshot'))
            tried_paths.append({'level': 'L5', 'name': '核心区域截图兜底', 'reason': '已保存页面截图' if shot_url else '未获取到可截图页面'})
    if not questions:
        if not record.get('questions'):
            record['content_status'] = '页面没有可识别的原题，未把摘要或题号列表存为题目'
            card = _build_degradation_card(record, tried_paths, shot_url)
            record['degradation_card'] = card
            log('DEGRADATION ' + json.dumps({
                'course': record.get('course') or '',
                'title': record.get('title') or '',
                'missing_fields': card['missing_fields'],
                'tried_levels': [p.get('level') for p in card['tried_paths']],
                'actions': [a.get('type') for a in card['available_actions']],
            }, ensure_ascii=False))
        update_field_sources(record)
        return
    record.pop('degradation_card', None)
    # Image OCR (docs.enrich_questions_ocr) is intentionally not run here: its
    # text was not used anywhere, while downloading and recognising every image
    # on each refresh made refreshes minutes slower.
    record['questions'] = questions
    # Old versions collected links from the entire page, including plugin updates.
    # Keep that snapshot, but display only links inside verified question content.
    record.setdefault('legacy_attachments', record.get('attachments') or [])
    attachments = {}
    view_only = dom.attachment_view_only_path(markup)
    for question in questions:
        for fragment in [question.get('html', ''), *[option.get('html', '') for option in question.get('options', [])]]:
            for anchor in dom.parse(fragment).all('a'):
                href = anchor.attrs.get('href') or ''
                if href.startswith(('https://', 'http://')) and not dom.platform_page_url(href):
                    item = attachments.setdefault(href, {'name': dom.clean_text(anchor) or '题目附件', 'url': href})
                    if anchor.attrs.get('data-attach-id'):
                        item['object_id'] = anchor.attrs['data-attach-id']
                        if view_only:
                            item.update(no_download=True, url=href.replace('/ueditorupload/read', view_only))
    record['attachments'] = list(attachments.values())
    cached_docs = _cache_record_docs(context, record['attachments'])
    if cached_docs:
        record['extracted_docs'] = cached_docs
    record['content_version'] = CONTENT_VERSION
    record['content_status'] = 'ready'
    record['content_last_read'] = now_iso()
    record.setdefault('legacy_requirements', record.get('requirements', ''))
    record['requirements'] = '\n\n'.join(q['text'] for q in questions)
    record['question_count'] = len(questions)
    record['answer_url'] = final
    diagnostics = dom.question_diagnostics(markup, questions)
    record['content_complete'] = diagnostics['complete']
    record['content_warnings'] = diagnostics['warnings']
    if re.search(r'/do(?:home)?work', urlsplit(final).path, re.I) and record.get('status') == 'unknown':
        record['status'] = 'pending'
    if not record['content_complete']:
        record['content_status'] = '已读取部分题目，请在原页面核对剩余题目'
    update_field_sources(record)

def needs_identity_probe(record, records):
    """Read a historical candidate once to resolve an uncertain legacy sibling."""
    if record_group(record) != 'history' or record.get('identity_probe_done'):
        return False
    ids = record.get('identities') or []
    pair = normalize(record.get('course')), normalize(record.get('title'))
    for sibling in records.values():
        other = sibling.get('identities') or []
        if sibling is record or record_group(sibling) != 'review' or set(ids).intersection(other):
            continue
        if (normalize(sibling.get('course')), normalize(sibling.get('title'))) != pair:
            continue
        if any(a.split(':')[:3] == b.split(':')[:3] and a.split(':')[-2] != b.split(':')[-2]
               for a in ids for b in other):
            return True
    return False


def needs_entry_upgrade(record):
    entry = record.get('entry_url') or ''
    answer = record.get('answer_url') or record.get('work_url') or ''
    return bool(record.get('questions') and not record.get('content_complete')
                and '/phone/' in answer.lower() and 'intoexamorwork' in entry.lower()
                and record.get('content_entry_checked') != entry)


def _is_transient_network_error(err_text) -> bool:
    s = str(err_text or '')
    return bool(re.search(
        r'timed out|timeout|超时|Connection|RemoteDisconnected|IncompleteRead|BadStatusLine|SSLError|EOF|10054|10053|10060|网络连接被中断',
        s,
        re.I,
    ))


def _stamp_attempt(record):
    record['content_attempted_at'] = now_iso()
    record['content_attempted_by'] = CODE_STAMP


def skipped_by_cache(record, *, force_key, valid, due, attempted, identity_probe, entry_upgrade):
    """True when this pass may reuse the stored content instead of re-reading.

    Two independent rules share one bypass list (an explicit refresh, an identity
    probe or an entry upgrade):
      1. a recent non-network read error backs off, so a failing course is not
         retried on every pass (transient network drops retry immediately);
      2. an unchanged record inside its metadata window is reused as it is.
    """
    if force_key or record.get('metadata_needs_check') or identity_probe or entry_upgrade:
        return False
    now = datetime.now()
    err = record.get('content_error')
    if err:
        if _is_transient_network_error(err):
            return False
        if attempted and now - attempted < ERROR_BACKOFF:
            return True
    return (valid and not due) or (not valid and bool(attempted) and now - attempted < ERROR_BACKOFF)


def check_once(headless=True, force_key=None, on_auth=None):
    with browser_operation():
        return _check_once(headless, force_key, on_auth)


def check_submission(key, on_auth=None, wait=True):
    """Lightweight single-assignment check for submission status without locking UI actions."""
    canonical = canonical_key(key)
    with browser_operation(30000 if wait else 0):
        state = load_state()
        selected = state['assignments'].get(canonical)
        if not selected:
            raise ValueError('找不到这份作业，请刷新后重试')
        stats = {'notice_pages': 0, 'course_lists': 0, 'details': 0, 'cache_hits': 0, 'warnings': []}
        with ExitStack() as stack:
            context = _open_fast_or_browser_context(True)
            if context is None:
                playwright = stack.enter_context(sync_playwright())
                context = open_context(playwright, True)
            stack.callback(close_context, context)

            def _fetch_target_status():
                if selected.get('source_kind') == lab.SOURCE_KIND:
                    collect_lab_reports(context, state, stats, only=canonical)
                elif selected.get('source_kind') == 'exam':
                    cat_courses = (state.get('course_catalog') or {}).get('courses') if isinstance(state.get('course_catalog'), dict) else None
                    host, cid, clazz, exam_id, answer_id, cpi = _extract_exam_params(selected, catalog=cat_courses)
                    if cid and clazz:
                        collect_exams(context, state, stats, only=(cid, clazz))
                        prefix = _exam_prefix(selected, host)
                        pc_info = {}
                        pc_url = f'https://{host}{prefix}/mooc2/exam/exam-list?clazzid={clazz}&courseid={cid}' + (f'&cpi={cpi}' if cpi else '') + '&ut=s'
                        try:
                            pc_html, _ = fetch_html(context, pc_url)
                            pc_info = _parse_pc_exam_list(pc_html).get(exam_id) or {}
                            if pc_info.get('status') in {'pending', 'submitted'}:
                                selected['status'] = pc_info['status']
                            if pc_info.get('deadline'):
                                selected.update(deadline=pc_info['deadline'], deadline_kind='known', deadline_source='exam-list')
                            selected['status_checked_at'] = now_iso()
                        except Exception:
                            pass
                        answer_id = _clean_exam_answer_id(pc_info.get('exam_answer_id')) or _clean_exam_answer_id(answer_id)
                        if pc_info.get('status') not in {'pending', 'submitted'} and answer_id:
                            look_url = f'https://{host}{prefix}/exam/phone/look?courseId={cid}&classId={clazz}&examId={exam_id}&examAnswerId={answer_id}' + (f'&cpi={cpi}' if cpi else '')
                            try:
                                lk_html, _ = fetch_html(context, look_url)
                                lk_text = dom.clean_text(dom.parse(re.sub(r'<script[\s\S]*?</script>', ' ', lk_html, flags=re.I)))
                                if '交卷成功' in lk_text or '待批阅' in lk_text:
                                    selected['status'] = 'submitted'
                                    selected['status_checked_at'] = now_iso()
                            except Exception:
                                pass
                else:
                    ids = course_ids(selected)
                    if ids:
                        collect_course_rows(context, state, stats, only=ids)

            need_auth = not getattr(context, 'is_fast_http_context', False)
            if not need_auth:
                try:
                    _fetch_target_status()
                except Exception as exc:
                    if 'LOGIN_REQUIRED' in str(exc) or '登录' in str(exc):
                        need_auth = True
                    else:
                        raise
                else:
                    if any('LOGIN_REQUIRED' in w or '登录' in w for w in stats['warnings']):
                        stats['warnings'].clear()
                        need_auth = True
            if need_auth:
                import homework_auth
                auth = homework_auth.status(restore=True, context=context, progress=PROGRESS, on_state=on_auth)
                if not any(auth['sites'].values()):
                    raise RuntimeError('请先登录作业通')
                _fetch_target_status()

        reconcile_aliases(state)
        resolved_key = resolve_alias(state.get('record_aliases') or {}, canonical)
        record = state['assignments'].get(resolved_key) or state['assignments'].get(canonical) or {}
        state['last_check'] = now_iso()
        state['last_success'] = now_iso()
        _save_after_sync(state)
        group = record_group(record) if record else ''
        submitted = bool(record and (record.get('status') == 'submitted' or group == 'history'))
        return {
            'key': resolved_key or canonical,
            'status': record.get('status', ''),
            'group': group,
            'submitted': submitted,
            'warnings': stats['warnings'],
        }

_DEFAULT_COLLECT_NOTICES = collect_notices
_DEFAULT_COLLECT_COURSE_ROWS = collect_course_rows
_DEFAULT_COLLECT_LAB_REPORTS = collect_lab_reports
_DEFAULT_READ_CONTENT = read_content


def _replay_collectors(state, notice_items, course_items, lab_sink):
    for kind, payload in notice_items:
        if kind == 'lab':
            existing = match_record(state['assignments'], payload)
            if lab.should_import(payload, existing=bool(existing)):
                merge_record(state['assignments'], payload)
        else:
            merge_record(state['assignments'], payload)
    for candidate in course_items:
        merge_record(state['assignments'], candidate)
    for kind, payload in lab_sink:
        if kind == 'lab_row':
            existing = match_record(state['assignments'], payload)
            if lab.should_import(payload, existing=bool(existing)):
                merge_record(state['assignments'], payload)
        elif kind == 'lab_meta':
            meta_key, stamp = payload
            state.setdefault('lab_meta', {})[meta_key] = {'submitted_checked_at': stamp}
        elif kind == 'lab_err':
            target, reason = payload
            _mark_lab_error(state['assignments'], target, reason)


def _collect_top_level_parallel(context, state, stats):
    state_snapshot = copy.deepcopy(state['assignments'])
    before_school_origin = school.school_origin('')
    known_school_pairs = {(course, clazz) for _host, course, clazz, _name in _active_school_course_links(state_snapshot)}

    notice_state = {
        'notice_seen': list(state.get('notice_seen') or []),
        'notice_backfilled': state.get('notice_backfilled'),
        'lab_notices_scanned': state.get('lab_notices_scanned'),
        'notice_pending_cursors': list(state.get('notice_pending_cursors') or []),
        'notice_backfill_cursor': state.get('notice_backfill_cursor'),
        'assignments': state_snapshot,
    }
    notice_stats = {'notice_pages': 0, 'course_lists': 0, 'details': 0, 'cache_hits': 0, 'warnings': []}
    course_stats = {'notice_pages': 0, 'course_lists': 0, 'details': 0, 'cache_hits': 0, 'warnings': []}
    lab_stats = {'notice_pages': 0, 'course_lists': 0, 'details': 0, 'cache_hits': 0, 'warnings': []}
    notice_items, course_items, lab_sink = [], [], []
    course_meta_out = {}
    notice_err = course_err = lab_err = None

    def _run_notices():
        collect_notices(context, notice_state, notice_stats, _sink=notice_items)

    def _run_courses():
        collect_course_rows(context, state, course_stats, _snapshot=state_snapshot, _sink=course_items, _meta_out=course_meta_out)

    def _run_labs():
        collect_lab_reports(context, state, lab_stats, _snapshot=state_snapshot, _sink=lab_sink)

    extra_sink = []

    def _run_extra(extra_fn):
        if fetch_html is _DEFAULT_FETCH_HTML and COURSES_URL == _DEFAULT_COURSES_URL:
            try:
                extra_fn(context, state, {'warnings': []}, _snapshot=state_snapshot, _sink=extra_sink)
            except Exception:
                pass

    with ThreadPoolExecutor(max_workers=5) as pool:
        f_notice = pool.submit(_run_notices)
        f_course = pool.submit(_run_courses)
        f_lab = pool.submit(_run_labs)
        f_exams = pool.submit(_run_extra, collect_exams)
        f_acts = pool.submit(_run_extra, collect_course_activities)
        for name, fut in (('notice', f_notice), ('course', f_course), ('lab', f_lab)):
            try:
                fut.result()
            except Exception as exc:
                if name == 'notice':
                    notice_err = exc
                elif name == 'course':
                    course_err = exc
                else:
                    lab_err = exc
        for fut in (f_exams, f_acts):
            try:
                fut.result()
            except Exception:
                pass

    connected = False
    if notice_err is None:
        connected = True
        for key in ('notice_seen', 'notice_backfilled', 'lab_notices_scanned'):
            if key in notice_state:
                state[key] = notice_state[key]
        if 'notice_backfill_cursor' in notice_state:
            state['notice_backfill_cursor'] = notice_state['notice_backfill_cursor']
        else:
            state.pop('notice_backfill_cursor', None)
        if 'notice_pending_cursors' in notice_state:
            state['notice_pending_cursors'] = notice_state['notice_pending_cursors']
        else:
            state.pop('notice_pending_cursors', None)
    else:
        stats['warnings'].append(safe_error(notice_err))

    if course_err is None:
        connected = True
    else:
        stats['warnings'].append(safe_error(course_err))

    if lab_err is None:
        connected = True
    else:
        stats['warnings'].append(safe_error(lab_err))

    for sub in (notice_stats, course_stats, lab_stats):
        stats['notice_pages'] += sub['notice_pages']
        stats['course_lists'] += sub['course_lists']
        stats['details'] += sub['details']
        stats['cache_hits'] += sub['cache_hits']
        stats['warnings'].extend(sub['warnings'])

    _replay_collectors(state, notice_items, course_items, lab_sink)
    for extra_item in extra_sink:
        merge_record(state['assignments'], extra_item)
    if course_meta_out.get('course_meta'):
        state.setdefault('course_meta', {}).update(course_meta_out['course_meta'])
    skipped_dormant = set(course_meta_out.get('skipped_dormant') or ())
    woken_dormant_pairs = set()
    for _kind, payload in notice_items:
        c_id, cl_id = course_ids(payload) or ('', '')
        if c_id and cl_id:
            cm = state.setdefault('course_meta', {}).get(f'{c_id}:{cl_id}')
            if isinstance(cm, dict):
                cm['dormant'] = False
                cm['empty_streak'] = 0
            if (c_id, cl_id) in skipped_dormant:
                woken_dormant_pairs.add((c_id, cl_id))
    for pair in sorted(woken_dormant_pairs):
        try:
            collect_course_rows(context, state, stats, only=pair)
        except Exception as exc:
            stats['warnings'].append(safe_error(exc))

    if notice_err is None:
        extra_pairs = set()
        for kind, payload in notice_items:
            if kind != 'work':
                continue
            url = payload.get('entry_url') or ''
            u = urlsplit(url)
            course, clazz = dom.course_class_pair(url)
            if school.is_school_host(u.hostname) and course and clazz:
                if (course, clazz) not in known_school_pairs:
                    extra_pairs.add((course, clazz))
        for pair in sorted(extra_pairs):
            try:
                collect_course_rows(context, state, stats, only=pair)
            except Exception as exc:
                stats['warnings'].append(safe_error(exc))
        if school.school_origin('') != before_school_origin:
            try:
                collect_lab_reports(context, state, stats)
            except Exception as exc:
                stats['warnings'].append(safe_error(exc))

    return connected


def _open_fast_or_browser_context(headless):
    fast_mode = (
        headless
        and sync_playwright is _DEFAULT_SYNC_PLAYWRIGHT
        and open_context is _DEFAULT_OPEN_CONTEXT
        and close_context is _DEFAULT_CLOSE_CONTEXT
        and http_pool.has_session_cookies(DATA_DIR / 'browser_session.json')
    )
    if not fast_mode:
        return None
    def _run_in_browser(fn):
        with sync_playwright() as playwright:
            pw_ctx = open_context(playwright, headless)
            try:
                return fn(pw_ctx)
            finally:
                close_context(pw_ctx)
    return http_pool.FastCookieContext(DATA_DIR / 'browser_session.json', run_in_browser=_run_in_browser)


def _is_auth_warning_or_error(text):
    value = str(text or '')
    return 'LOGIN_REQUIRED' in value or '登录' in value or '请先登录' in value


def _is_risk_warning_or_error(text):
    value = str(text or '')
    return any(marker in value for marker in ('请求过于频繁', 'HTTP 429', 'HTTP 503', '滑块', '验证码', '安全校验'))


def _run_single_refresh_pass(context, state, stats, force_key, verified_sites):
    """Refresh a single assignment, running task-list status and detail read in parallel when safe."""
    selected = state['assignments'].get(force_key) or {}
    if selected.get('source_kind') == lab.SOURCE_KIND:
        collect_lab_reports(context, state, stats, only=force_key)
        reconcile_aliases(state)
    elif selected.get('source_kind') == 'exam':
        reconcile_aliases(state)
    else:
        ids = course_ids(selected)
        can_parallel = (
            http_pool.supports_concurrency(context)
            and bool(ids)
            and bool(selected)
            and selected.get('status') != 'submitted'
            and collect_course_rows is _DEFAULT_COLLECT_COURSE_ROWS
            and read_content is _DEFAULT_READ_CONTENT
            and bool(selected.get('entry_url') or selected.get('list_url') or selected.get('work_url'))
        )
        if can_parallel:
            snapshot = copy.deepcopy(state['assignments'])
            rows_sink, meta_out = [], {}
            course_stats = {'notice_pages': 0, 'course_lists': 0, 'details': 0, 'cache_hits': 0, 'warnings': []}
            read_stats = {'details': 0, 'warnings': []}
            rec_copy = copy.deepcopy(selected)
            _stamp_attempt(rec_copy)

            def _do_course():
                try:
                    collect_course_rows(context, state, course_stats, only=ids, _snapshot=snapshot, _sink=rows_sink, _meta_out=meta_out)
                    return None
                except Exception as exc:
                    return exc

            def _do_read():
                try:
                    read_content(context, rec_copy, read_stats)
                    return None
                except Exception as exc:
                    return exc

            with ThreadPoolExecutor(max_workers=2) as pool:
                fut_course = pool.submit(_do_course)
                fut_read = pool.submit(_do_read)
                course_err = fut_course.result()
                read_err = fut_read.result()

            stats['course_lists'] += course_stats['course_lists']
            stats['warnings'].extend(course_stats['warnings'])
            stats['details'] += read_stats['details']
            stats['warnings'].extend(read_stats['warnings'])
            if meta_out.get('course_meta'):
                state.setdefault('course_meta', {}).update(meta_out['course_meta'])
            for candidate in rows_sink:
                merge_record(state['assignments'], candidate)
            if course_err is not None:
                stats['warnings'].append(safe_error(course_err))
            reconcile_aliases(state)
            merged_key = resolve_alias(state.get('record_aliases') or {}, force_key)
            record = state['assignments'].get(merged_key)
            if record is not None:
                if record.get('status') == 'submitted':
                    stats['cache_hits'] += 1
                    return
                if read_err is None:
                    list_url = record.get('list_url')
                    row_checked_at = record.get('status_checked_at')
                    record.update(rec_copy)
                    if list_url and not record.get('list_url'):
                        record['list_url'] = list_url
                    if row_checked_at:
                        record['status_checked_at'] = row_checked_at
                    record.pop('content_error', None)
                    reconcile_aliases(state)
                    final_key = resolve_alias(state.get('record_aliases') or {}, merged_key)
                    final_rec = state['assignments'].get(final_key)
                    if final_rec and needs_entry_upgrade(final_rec):
                        read_content(context, final_rec, stats)
                        final_rec.pop('content_error', None)
                        reconcile_aliases(state)
                else:
                    _handle_read_error(state, record, merged_key, read_err, verified_sites, stats)
            return

        if ids:
            try:
                collect_course_rows(context, state, stats, only=ids)
            except Exception as exc:
                stats['warnings'].append(safe_error(exc))
        reconcile_aliases(state)

    eligible = _collect_eligible_records(state, stats, force_key=force_key)
    _read_eligible_records(context, state, stats, eligible, verified_sites)


def _collect_eligible_records(state, stats, force_key=None):
    eligible = []
    for key, record in list(state['assignments'].items()):
        if key not in state['assignments']:
            continue
        if force_key and key != force_key:
            continue
        if force_key and record.get('status') == 'submitted':
            # The course row just proved it is submitted; its detail
            # page is read-only now and would only add a warning.
            stats['cache_hits'] += 1
            continue
        if record.get('source_kind') == lab.SOURCE_KIND and record_group(record) == 'history':
            # List metadata can reopen an extended/redo assignment;
            # an expired or submitted one never needs its old body.
            stats['cache_hits'] += 1
            continue
        identity_probe = record.get('source_kind') != lab.SOURCE_KIND and needs_identity_probe(record, state['assignments'])
        entry_upgrade = record.get('source_kind') != lab.SOURCE_KIND and needs_entry_upgrade(record)
        dl_dt = parse_datetime(record.get('deadline'))
        needs_overdue_probe = (
            record.get('source_kind') != lab.SOURCE_KIND
            and record.get('status') == 'pending'
            and dl_dt is not None
            and dl_dt <= datetime.now()
            and not effective_record(record).get('local_settings', {}).get('completed')
            and (record.get('availability') not in {'closed', 'overdue_open'}
                 or (record.get('availability') == 'closed'
                     and record.get('overdue_probe_deadline') != record.get('deadline')))
        )
        if record_group(record) == 'history' and key != force_key and not record.get('metadata_needs_check') and not identity_probe and not needs_overdue_probe:
            continue
        attempted = parse_datetime(record.get('content_attempted_at'))
        valid = record.get('content_version') == CONTENT_VERSION and bool(record.get('questions'))
        checked = parse_datetime(record.get('content_last_read') or record.get('metadata_checked_at'))
        due = record.get('metadata_needs_check') or not checked or datetime.now() - checked > METADATA_MAX_AGE or needs_overdue_probe
        # Nothing to show, and the last try was made by another build of the
        # program: its failure says nothing about this one, so read it now.
        other_build = not valid and record.get('content_attempted_by') != CODE_STAMP
        if other_build:
            attempted = None
        if not force_key and not other_build and repeated_failure_backoff(record):
            # The same deterministic failure twice in a row: retry daily,
            # not on every pass (its error stays visible on the record).
            stats['cache_hits'] += 1
            continue
        if any('/attachment/insertCloud' in str(a.get('url') or '') for a in record.get('attachments') or []):
            due = True  # stored by an older build as a link to an empty shell page
        if (record.get('content_error') == IDENTITY_MISMATCH
                and not record.get('alias_retry_done')):
            record['alias_retry_done'] = True
            attempted = None
        if (record.get('content_complete') is False
                and '当前为手机分页题目，尚未核实作业全部题数' in (record.get('content_warnings') or [])
                and not record.get('phone_paging_verified')):
            record['phone_paging_verified'] = True
            due = True
        if not force_key and review_retry_pending(record):
            # Repeatedly unresolved review items are re-read at most once a day.
            stats['cache_hits'] += 1
            continue
        if skipped_by_cache(record, force_key=bool(force_key), valid=valid, due=due,
                            attempted=attempted, identity_probe=identity_probe,
                            entry_upgrade=entry_upgrade):
            stats['cache_hits'] += 1
            continue
        if (not record.get('entry_url') and not record.get('list_url') and not record.get('work_url')
                and (record.get('source_kind') == lab.SOURCE_KIND or not record.get('title'))):
            # Exams and homework known only from a notice have no link;
            # read_content finds them in the course's exam or work list by title.
            continue
        eligible.append((key, record, identity_probe))
    return eligible


SCHOOL_RECORDS_UNREACHABLE = '学校站点当前无法访问，学校站点上的作业暂不更新'

# A 待核实 record that is still unresolved after this many consecutive reads
# is re-read at most once per REVIEW_RETRY_INTERVAL. These fields are kept
# apart from content_attempted_at, which a successful login clears.
REVIEW_FAILURES_BEFORE_DAILY = 2
REVIEW_RETRY_INTERVAL = timedelta(days=1)


def review_retry_pending(record):
    retry_after = parse_datetime(record.get('review_retry_after'))
    return bool(retry_after and datetime.now() < retry_after and record_group(record) == 'review')


def _track_review_reads(state, keys):
    aliases = state.get('record_aliases') or {}
    seen = set()
    for key in keys:
        key = resolve_alias(aliases, key)
        record = state['assignments'].get(key)
        if key in seen or not record:
            continue
        seen.add(key)
        if record_group(record) != 'review':
            record.pop('review_read_failures', None)
            record.pop('review_retry_after', None)
            continue
        failures = int(record.get('review_read_failures') or 0) + 1
        record['review_read_failures'] = failures
        if failures >= REVIEW_FAILURES_BEFORE_DAILY:
            record['review_retry_after'] = (datetime.now() + REVIEW_RETRY_INTERVAL).isoformat(timespec='seconds')


def _read_eligible_records(context, state, stats, eligible, verified_sites):
    if eligible and _school_site_unreachable():
        # Reading them would only fail; keep their last known content instead.
        import homework_retention as retention
        kept = [item for item in eligible if retention.platform(item[1]) != 'school']
        if len(kept) != len(eligible):
            stats['warnings'].append(SCHOOL_RECORDS_UNREACHABLE)
            eligible = kept
            if not eligible:
                return
    try:
        _read_records_now(context, state, stats, eligible, verified_sites)
    finally:
        _track_review_reads(state, [item[0] for item in eligible])


def _read_records_now(context, state, stats, eligible, verified_sites):
    if http_pool.supports_concurrency(context) and len(eligible) > 1:
        PROGRESS(f'正在并发读取 {len(eligible)} 份作业详情…')
        work_copies = []
        for key, record, identity_probe in eligible:
            log(f'正在核对：{record.get("course")} / {record.get("title")}')
            # Stamp the copy only: a record that never gets a result (sync
            # interrupted) must not sit out ERROR_BACKOFF as if it had failed.
            rec_copy = copy.deepcopy(record)
            _stamp_attempt(rec_copy)
            work_copies.append((key, rec_copy, identity_probe))

        def _read_one(item):
            key, rec_copy, id_probe = item
            local_stats = {'details': 0, 'warnings': []}
            try:
                read_content(context, rec_copy, local_stats)
                return key, rec_copy, id_probe, local_stats, None
            except Exception as exc:
                return key, rec_copy, id_probe, local_stats, exc

        with ThreadPoolExecutor(max_workers=min(6, len(work_copies))) as pool:
            futures = {pool.submit(_read_one, item): item for item in work_copies}
            read_results = []
            completed_count = 0
            retry_items = []
            for fut in as_completed(futures):
                res = fut.result()
                read_results.append(res)
                key, updated, identity_probe, local_stats, err = res
                if err is not None and _is_transient_network_error(err):
                    retry_items.append((key, copy.deepcopy(state['assignments'].get(key) or updated), identity_probe))
                completed_count += 1
                if completed_count % 6 == 0:
                    # Incremental checkpoint so an interrupted sync resumes from breakpoint.
                    for r_key, r_upd, r_probe, r_stats, r_err in read_results:
                        rec_ref = state['assignments'].get(r_key)
                        if rec_ref and r_err is None:
                            rec_ref.clear()
                            rec_ref.update(r_upd)
                            if r_probe:
                                rec_ref['identity_probe_done'] = True
                            rec_ref.pop('content_error', None)
                    checkpoint_state(state)

        if retry_items:
            time.sleep(1.0)
            PROGRESS(f'正在断点重连补读 {len(retry_items)} 份网络中断作业…')
            retry_map = {}
            with ThreadPoolExecutor(max_workers=min(3, len(retry_items))) as retry_pool:
                for res in retry_pool.map(_read_one, retry_items):
                    retry_map[res[0]] = res
            read_results = [retry_map.get(res[0], res) for res in read_results]

        for key, updated, identity_probe, local_stats, err in read_results:
            stats['details'] += local_stats['details']
            stats['warnings'].extend(local_stats['warnings'])
            record = state['assignments'].get(key)
            if not record:
                continue
            if err is None:
                record.clear()
                record.update(updated)
                if identity_probe:
                    record['identity_probe_done'] = True
                record.pop('content_error', None)
            else:
                for field in ('content_attempted_at', 'content_attempted_by'):
                    record[field] = updated.get(field)
                _handle_read_error(state, record, key, err, verified_sites, stats)
        checkpoint_state(state)
        reconcile_aliases(state)
        upgraded = set()
        for key, _, _ in eligible:
            merged_key = resolve_alias(state.get('record_aliases') or {}, key)
            if merged_key in upgraded:
                continue
            upgraded.add(merged_key)
            merged = state['assignments'].get(merged_key)
            if merged and needs_entry_upgrade(merged):
                try:
                    read_content(context, merged, stats)
                    merged.pop('content_error', None)
                    reconcile_aliases(state)
                except Exception as exc:
                    _handle_read_error(state, merged, merged_key, exc, verified_sites, stats)
    else:
        for key, record, identity_probe in eligible:
            if key not in state['assignments']:
                continue
            log(f'正在核对：{record.get("course")} / {record.get("title")}')
            _stamp_attempt(record)
            try:
                read_content(context, record, stats)
                if identity_probe:
                    record['identity_probe_done'] = True
                record.pop('content_error', None)
                reconcile_aliases(state)
                # A proven alias may reveal a better PC entry only after
                # the legacy mobile content was read earlier in this pass.
                # Walk the full chain: a record can be merged more than once.
                merged_key = resolve_alias(state.get('record_aliases') or {}, key)
                merged = state['assignments'].get(merged_key)
                if merged and needs_entry_upgrade(merged):
                    read_content(context, merged, stats)
                    merged.pop('content_error', None)
                    reconcile_aliases(state)
            except Exception as exc:
                _handle_read_error(state, record, key, exc, verified_sites, stats)


def _check_once(headless=True, force_key=None, on_auth=None):
    state = load_state()
    stats = {'notice_pages': 0, 'course_lists': 0, 'details': 0, 'cache_hits': 0, 'warnings': []}
    connected = False
    def _verify_auth(context, stats):
        import homework_auth
        auth = homework_auth.status(restore=True, context=context, progress=PROGRESS, on_state=on_auth)
        if not any(auth['sites'].values()):
            raise RuntimeError('请先登录作业通')
        if not auth['logged_in']:
            stats['warnings'].append('部分站点尚未登录')
        return dict(auth.get('sites') or {})

    try:
        with ExitStack() as stack:
            context = _open_fast_or_browser_context(headless)
            if context is None:
                playwright = stack.enter_context(sync_playwright())
                context = open_context(playwright, headless)
            stack.callback(close_context, context)
            verified_sites = {'chaoxing': True, 'school': True}
            fast_optimistic = bool(headless and getattr(context, 'is_fast_http_context', False) is True)
            if headless and not fast_optimistic:
                verified_sites = _verify_auth(context, stats)
            if not force_key:
                log('正在同步通知与课程作业状态…')
                unpatched_collectors = (
                    collect_notices is _DEFAULT_COLLECT_NOTICES
                    and collect_course_rows is _DEFAULT_COLLECT_COURSE_ROWS
                    and collect_lab_reports is _DEFAULT_COLLECT_LAB_REPORTS
                )
                def _run_top_level():
                    if unpatched_collectors and http_pool.supports_concurrency(context):
                        return _collect_top_level_parallel(context, state, stats)
                    ok = False
                    for collector in (collect_notices, collect_course_rows, collect_lab_reports):
                        try:
                            collector(context, state, stats)
                            ok = True
                        except Exception as exc:
                            stats['warnings'].append(safe_error(exc))
                    return ok

                connected = _run_top_level()
                if fast_optimistic:
                    import homework_auth
                    has_auth_warn = any(_is_auth_warning_or_error(w) for w in stats['warnings'])
                    has_risk_warn = any(_is_risk_warning_or_error(w) for w in stats['warnings'])
                    need_auth_retry = has_auth_warn or ((not connected) and not has_risk_warn)
                    if need_auth_retry:
                        stats['warnings'] = [w for w in stats['warnings'] if not _is_auth_warning_or_error(w)]
                        if isinstance(state.get('course_catalog'), dict):
                            state['course_catalog'].pop('fetched_at', None)
                        verified_sites = _verify_auth(context, stats)
                        connected = _run_top_level() or connected
                    else:
                        homework_auth.status(restore=False, context=context, progress=PROGRESS, on_state=on_auth, skip_probe=True)
                reconcile_aliases(state)
                courses.heal_unnamed_courses(state, log_fn=log)
                cat_courses = (state.get('course_catalog') or {}).get('courses') if isinstance(state.get('course_catalog'), dict) else None
                # 没有课程目录时仍按发布时间判断旧学期（开学时间退回自然学期窗口）。
                courses.archive_past_semester_records(state, cat_courses if isinstance(cat_courses, list) else [])
                eligible = _collect_eligible_records(state, stats, force_key=None)
                _read_eligible_records(context, state, stats, eligible, verified_sites)
            else:
                connected = True
                _run_single_refresh_pass(context, state, stats, force_key, verified_sites)
                target_rec = state['assignments'].get(resolve_alias(state.get('record_aliases') or {}, force_key)) or {}
                need_auth_retry = fast_optimistic and (
                    any(_is_auth_warning_or_error(w) for w in stats['warnings'])
                    or _is_auth_warning_or_error(target_rec.get('content_error'))
                )
                if need_auth_retry:
                    stats['warnings'] = [w for w in stats['warnings'] if not _is_auth_warning_or_error(w)]
                    if isinstance(target_rec, dict) and _is_auth_warning_or_error(target_rec.get('content_error')):
                        target_rec.pop('content_error', None)
                    verified_sites = _verify_auth(context, stats)
                    _run_single_refresh_pass(context, state, stats, force_key, verified_sites)
    except Exception as exc:
        stats['warnings'].append(safe_error(exc))
    state['last_check'] = now_iso()
    if connected:
        state['last_success'] = now_iso()
    stats['field_completeness'] = summarize_field_completeness(state.get('assignments'))
    state['last_stats'] = stats
    _save_after_sync(state)
    log(f'同步完成：通知 {stats["notice_pages"]} 页，课程 {stats["course_lists"]} 门，详情 {stats["details"]} 次，复用 {stats["cache_hits"]} 项。')
    return 0 if connected else 2

def _save_after_sync(state):
    """Persist state, refresh the account list entry and the plain-text summary."""
    save_state(state)
    try:
        import homework_accounts as accounts
        if accounts.is_isolated():
            accounts.sync_active_metadata()
    except Exception:
        pass
    latest = LATEST_FILE.with_name(LATEST_FILE.name + f'.{os.getpid()}.{threading.get_ident()}.tmp')
    latest.write_text(render_summary(active_pending(state)) + '\n', encoding='utf-8')
    shared.replace_file(latest, LATEST_FILE)


def render_summary(items):
    return '\n'.join(f'{a.get("course")}｜{a.get("title")}｜{a.get("deadline") or "平台未设截止时间"}' for a in items) or '当前没有已确认仍可作答的待办作业。'

def _native_toast(title, message, persistent=False):
    """Show a Windows toast without opening a browser window or adding a dependency.

    `message` is one text block or a list of up to two (the toast layout has a
    title plus two body blocks). Persistent reminders use Windows' maximum
    three-day retention in Notification Center, with a system dismiss button.
    """
    if os.name != 'nt':
        return False
    blocks = [message] if isinstance(message, str) else list(message)
    heading = html.escape(str(title or '学习通作业助手')[:120], quote=True)
    texts = ''.join(f'<text>{html.escape(str(block)[:900], quote=True)}</text>' for block in blocks[:2] if block)
    if persistent and blocks:
        # Compact view: summary. Expanded view: one group per assignment,
        # with its name above quieter deadline and progress details.
        paragraphs = [paragraph for paragraph in str(blocks[0])[:900].split('\n\n') if paragraph]
        texts = f'<text hint-maxLines="2">{html.escape(paragraphs[0], quote=True)}</text>' if paragraphs else ''
        for paragraph in paragraphs[1:]:
            name, _, details = paragraph.partition('\n')
            texts += (
                '<group><subgroup>'
                f'<text hint-style="base" hint-wrap="true" hint-maxLines="2">{html.escape(name, quote=True)}</text>'
                f'<text hint-style="captionSubtle" hint-wrap="true" hint-maxLines="2">{html.escape(details, quote=True)}</text>'
                '</subgroup></group>'
            )
        if len(blocks) > 1 and blocks[1]:
            texts += f'<text placement="attribution">{html.escape(str(blocks[1])[:900], quote=True)}</text>'
    toast_xml = (
        '<toast duration="short">'
        + f'<visual><binding template="ToastGeneric"><text>{heading}</text>{texts}</binding></visual>'
        + ('<actions><action content="知道了" arguments="dismiss" activationType="system"/></actions>' if persistent else '')
        + '</toast>'
    )
    script = f"""
$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null
$xml = [Windows.Data.Xml.Dom.XmlDocument]::new()
$xml.LoadXml('{toast_xml.replace("'", "''")}')
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
{('$toast.ExpirationTime = [DateTimeOffset]::Now.AddDays(3)' if persistent else '')}
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{TOAST_APP_ID}').Show($toast)
"""
    encoded = base64.b64encode(script.encode('utf-16le')).decode('ascii')
    try:
        process = subprocess.Popen(
            ['powershell.exe', '-NoProfile', '-NonInteractive', '-WindowStyle', 'Hidden', '-EncodedCommand', encoded],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        try:
            return process.wait(timeout=12) == 0
        except subprocess.TimeoutExpired:
            process.kill()
            return False
    except OSError:
        return False


def notify(title, message, persistent=False):
    """Returns True when a native toast was shown, False when the fallback was used."""
    if _native_toast(title, message, persistent):
        return True
    text = message if isinstance(message, str) else '\n'.join(str(block) for block in message if block)
    # Keep a compatibility fallback for environments where PowerShell notifications are unavailable.
    try:
        subprocess.Popen(['msg.exe', os.environ.get('USERNAME', '*'), '/TIME:300', title + '\n' + text[:900]], creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except OSError:
        pass
    return False

def ensure_chrome(url=None, app=False):
    port = urlsplit(CHAOXING_CDP_URL).port or 9222
    if not app and runtime.cdp_endpoint_alive(CHAOXING_CDP_URL):
        if url is None:
            return
        with sync_playwright() as playwright:
            browser = runtime.connect_browser_direct(playwright, CHAOXING_CDP_URL, timeout=1000)
            if (login_page_platform(url) is None
                    and isinstance(getattr(browser, 'contexts', None), list)
                    and browser.contexts):
                runtime.verify_browser_profile(browser)
                state = read_json(DATA_DIR / 'browser_session.json', {})
                cookies = state.get('cookies') if isinstance(state, dict) else None
                if cookies:
                    context = browser.contexts[0]
                    try:
                        context.add_cookies(cookies)
                    except Exception:
                        for cookie in cookies:
                            if isinstance(cookie, dict):
                                try:
                                    context.add_cookies([cookie])
                                except Exception:
                                    pass
            runtime.open_visible_url(browser, url, app=False)
        return
    if hasattr(runtime, '_allow_foreground_window'):
        runtime._allow_foreground_window()
    launch_url = runtime.fill_loading_url() if (url is None and not app and hasattr(runtime, 'fill_loading_url')) else url
    args = runtime.browser_args(launch_url, app=app, port=port)
    subprocess.Popen(args, creationflags=getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0))

LOGIN_TARGET_ID = None
LOGIN_TARGET_PLATFORM = None
# Visible-login targets for the CLI (--login). homework_auth keeps the fuller
# pair for the in-app flow - its school entry carries fid/refer and lands on the
# form directly - so this table is the minimal equivalent, not a copy to sync.
LOGIN_URLS = {'chaoxing': 'https://passport2.chaoxing.com/login?refer=' + quote(NOTICE_URL, safe=''),
              'school': ''}


def login_page_platform(url):
    parsed = urlsplit(url)
    if school.is_school_auth_host(parsed.hostname):
        return 'school'
    if parsed.hostname in {'passport2.chaoxing.com', 'passport2.chaoxing.com.cn'} or (
            parsed.hostname == 'notice.chaoxing.com' and parsed.path.startswith('/pc/notice/')):
        return 'chaoxing'
    return None


def navigate_login_target(browser, target_id, url):
    for context in browser.contexts:
        for page in context.pages:
            session = context.new_cdp_session(page)
            try:
                if session.send('Target.getTargetInfo')['targetInfo']['targetId'] != target_id:
                    continue
                result = session.send('Page.navigate', {'url': url})
                if result.get('errorText'):
                    raise RuntimeError('登录页面打开失败，请检查网络后重试。')
                return
            finally:
                session.detach()
    raise RuntimeError('登录窗口已关闭，请重新点击登录。')


def _login_mode_url(platform):
    if platform == 'school' and not LOGIN_URLS.get('school'):
        url = school.school_login_url() or school.auth_origin()
        if not url:
            raise RuntimeError('尚未识别到学校网站，请先登录学习通。')
        return url
    return LOGIN_URLS[platform]


def login_mode(platform='chaoxing'):
    global LOGIN_TARGET_ID, LOGIN_TARGET_PLATFORM
    if platform not in LOGIN_URLS:
        raise ValueError('未知的登录平台')
    target_url = _login_mode_url(platform)
    # An already-running Chrome can acknowledge a command-line launch without
    # opening its URLs. Create visible windows through its verified connection.
    with browser_operation(), sync_playwright() as playwright:
        try:
            browser = runtime.connect_browser_direct(playwright, CHAOXING_CDP_URL, timeout=1000)
        except Exception:
            # Launch straight onto the login page, not the fill splash screen.
            ensure_chrome(target_url)
            browser = None
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                try:
                    browser = runtime.connect_browser_direct(playwright, CHAOXING_CDP_URL, timeout=500)
                    break
                except Exception:
                    time.sleep(.25)
            if browser is None:
                raise RuntimeError('未能打开助手专用浏览器，请关闭旧的助手浏览器后重试登录。')
        runtime.verify_browser_profile(browser)
        session = browser.new_browser_cdp_session()
        try:
            targets = session.send('Target.getTargets').get('targetInfos', [])
            candidates = [t for t in targets if t.get('type') == 'page' and (
                login_page_platform(t.get('url', '')) or (t['targetId'] == LOGIN_TARGET_ID and t.get('url', '') in ('', 'about:blank')))]
            target = next((t for t in candidates if t['targetId'] == LOGIN_TARGET_ID), None)
            target = target or next((t for t in candidates if login_page_platform(t['url']) == platform), None)
            target = target or next(iter(candidates), None)
            if target:
                target_id = target['targetId']
                current_platform = login_page_platform(target.get('url', '')) or LOGIN_TARGET_PLATFORM
                if current_platform != platform:
                    navigate_login_target(browser, target_id, target_url)
            else:
                target = session.send('Target.createTarget', {
                    'url': target_url, 'newWindow': True, 'background': False,
                })
                if not target.get('targetId'):
                    raise RuntimeError('登录窗口未能打开，请重试登录。')
                target_id = target['targetId']
            LOGIN_TARGET_ID = target_id
            LOGIN_TARGET_PLATFORM = platform
            runtime.activate_target(browser, target_id, session=session)
        finally:
            session.detach()
    return 0

def load_draft(key):
    key = canonical_key(key)
    with STATE_LOCK:
        value = read_json(DRAFTS_FILE, {}).get(key, {})
    if isinstance(value, str):
        return {'version': 2, 'answers': {}, 'legacy_text': value, 'updated_at': None}
    return value if isinstance(value, dict) else {'version': 2, 'answers': {}}

def store_draft(key, value):
    """Persist one complete draft record.

    The single place that rewrites answer_drafts.json, so every writer (UI
    autosave, alias migration, AI answers and templates) shares one
    read-modify-write shape. Callers already hold the draft transaction.
    """
    drafts = read_json(DRAFTS_FILE, {})
    drafts[key] = value
    write_json(DRAFTS_FILE, drafts)


def save_draft(key, payload):
    if not isinstance(payload.get('answers'), dict):
        raise ValueError('答案格式不正确')
    with STATE_LOCK, draft_transaction():
        key = canonical_key(key)
        # 只读一次状态：确保两次判定基于同一份快照，也少解析一次大 JSON。
        assignments = load_state()['assignments']
        if key not in assignments:
            raise ValueError('作业不存在')
        if record_group(assignments[key]) == 'history':
            raise ValueError('历史作业仅保留基本信息，不再保存答案')
        previous = load_draft(key)
        answers = payload['answers']
        changes = payload.get('_changed_questions')
        if changes is not None:
            if not isinstance(changes, list) or any(not isinstance(qid, str) for qid in changes):
                raise ValueError('答案变更格式不正确')
            # AI writes can finish between the UI's read and save. Apply only
            # questions actually edited by this client, preserving other answers.
            answers = dict(previous.get('answers', {}))
            for qid in changes:
                if qid in payload['answers']:
                    answers[qid] = payload['answers'][qid]
                else:
                    answers.pop(qid, None)
        value = {**previous, 'version': 2, 'answers': answers, 'legacy_text': str(payload.get('legacy_text', previous.get('legacy_text', ''))), 'updated_at': now_iso()}
        store_draft(key, value)
    return value

def canonical_key(key):
    """Resolve an alias chain against the alias map currently on disk."""
    return resolve_alias(load_state().get('record_aliases') or {}, key)
