"""Unified dual-site course catalog, zero-config semester engine, and course name resolver."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import html
import re
import threading
from urllib.parse import parse_qs, urljoin, urlsplit

import homework_dom as dom
import homework_http as http_pool
import homework_school as school
import homework_shared as shared

CHAOXING_ORIGIN = 'https://mooc1-2.chaoxing.com'
CHAOXING_TASK_HOST = 'mooc1.chaoxing.com'
CHAOXING_PHONE_COURSES_URL = 'https://mooc1-2.chaoxing.com/course/phone/courselistdata?courseFolderId=0&isFiled=0&query='
CATALOG_TTL_SECONDS = 30 * 60
UNNAMED_COURSE = '未命名课程'
_INVALID_COURSE_NAMES = frozenset({'', UNNAMED_COURSE, '未知课程'})

_MAX_FOLDERS = 20
_MAX_COURSES = 200
_FIELDS = ('baseEducation', 'courseFolderId', 'courseFolderSize', 'superstarClass')
_DIGIT_ID = re.compile(r'[0-9]{1,20}\Z')
_SAFE_ID = re.compile(r'[A-Za-z0-9_-]{1,64}\Z')

_INFLIGHT_LOCK = threading.Lock()
_INFLIGHT_CATALOG: dict[int, tuple[threading.Event, list, list]] = {}

_SEMESTER_TAG_RE = re.compile(
    r'(20\d{2})\s*(?:年\s*)?(?:-\s*(20\d{2})\s*(?:学年)?\s*)?'
    r'(?:(秋|春|上|下)季?(?:学期)?|第([一二12])学期|[-_/]([12])\b)'
)
_DATE_RE = re.compile(r'(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?')


def is_valid_course_name(name) -> bool:
    return shared.collapse_whitespace(name) not in _INVALID_COURSE_NAMES


def _norm_date_str(year: str, month: str, day: str) -> str:
    try:
        dt = datetime(int(year), int(month), int(day))
        return dt.strftime('%Y-%m-%d')
    except ValueError:
        return ''


def _parse_date(value) -> datetime | None:
    text = str(value or '').strip()
    if not text:
        return None
    m = _DATE_RE.search(text)
    if not m:
        return None
    try:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _extract_card_dates(card, card_text: str) -> tuple[str, str]:
    start_date = ''
    end_date = ''
    for attr in ('data-start', 'startdate', 'start_date'):
        dt = _parse_date(card.attrs.get(attr))
        if dt:
            start_date = dt.strftime('%Y-%m-%d')
            break
    for attr in ('data-end', 'enddate', 'end_date'):
        dt = _parse_date(card.attrs.get(attr))
        if dt:
            end_date = dt.strftime('%Y-%m-%d')
            break
    if not start_date:
        m = re.search(r'(?:开课|开始)(?:时间|日期)?\s*[：:]\s*(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2})', card_text)
        if m:
            dt = _parse_date(m.group(1))
            if dt:
                start_date = dt.strftime('%Y-%m-%d')
    if not end_date:
        m = re.search(r'(?:结课|结束)(?:时间|日期)?\s*[：:]\s*(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2})', card_text)
        if m:
            dt = _parse_date(m.group(1))
            if dt:
                end_date = dt.strftime('%Y-%m-%d')
    if not start_date or not end_date:
        m = re.search(
            r'(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2})日?\s*(?:至|~|～|—|-|到)\s*(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2})',
            card_text,
        )
        if m:
            dt1 = _parse_date(m.group(1))
            dt2 = _parse_date(m.group(2))
            if dt1 and not start_date:
                start_date = dt1.strftime('%Y-%m-%d')
            if dt2 and not end_date:
                end_date = dt2.strftime('%Y-%m-%d')
    return start_date, end_date


def _parse_is_ended(card, card_text: str) -> bool:
    if any(marker in card_text for marker in ('课程已结束', '已结课', '本课程已结束')):
        return True
    for node in [card] + card.all():
        cls = node.attrs.get('class', '')
        if any(tok in cls.split() for tok in ('over', 'ended', 'course-over')):
            txt = dom.clean_text(node)
            if any(marker in txt for marker in ('结束', '结课')):
                return True
    return False


def _read_text(context, url: str, form: dict | None = None, *, referer: str = '') -> tuple[str, str]:
    if form is None and hasattr(context, 'cached_response'):
        cached = context.cached_response(url, max_age=15.0)
        if isinstance(cached, bytes) and len(cached) <= 4_000_000:
            try:
                markup = cached.decode('utf-8')
                if not dom.is_login(markup, url):
                    return markup, url
            except Exception:
                pass
    response = None
    try:
        options = {'max_redirects': 3 if form is None else 0, 'timeout': 15000, 'fail_on_status_code': False}
        if form is None:
            response = context.request.get(url, **options)
        else:
            headers = {'X-Requested-With': 'XMLHttpRequest'}
            if referer:
                headers['Referer'] = referer
            response = context.request.post(url, form=form, headers=headers, **options)
        if response.status in (301, 302, 303, 307, 308, 401, 403):
            raise RuntimeError('LOGIN_REQUIRED:' + (urlsplit(url).hostname or ''))
        markup = response.text()
        final_url = response.url or url
        risk = http_pool.classify_risk_response(response.status, markup, final_url)
        if risk == 'rate_limited':
            raise http_pool.RateLimitedError(f'请求过于频繁（HTTP {response.status}）')
        if risk == 'challenge':
            raise http_pool.ChallengeRequiredError('触发安全滑块或验证码校验，请打开验证窗口完成验证')
        if response.status >= 400:
            raise RuntimeError(f'HTTP {response.status}')
    finally:
        if response is not None:
            try:
                response.dispose()
            except Exception:
                pass
    if dom.is_login(markup, final_url):
        raise RuntimeError('LOGIN_REQUIRED:' + (urlsplit(url).hostname or ''))
    if not markup.strip():
        raise ValueError('FORMAT_ERROR:empty')
    return markup, final_url


def _bootstrap_pc_form(markup: str) -> dict[str, str]:
    root = dom.parse(markup)
    tabs = [
        node for node in root.all(cls='tab-item')
        if node.attrs.get('coursetype') == '1' and '我学的课' in dom.clean_text(node)
    ]
    inputs = {node.attrs.get('id'): node.attrs.get('value', '') for node in root.all('input') if node.attrs.get('id')}
    if not tabs and not all(field in inputs for field in _FIELDS):
        raise ValueError('FORMAT_ERROR:bootstrap')
    form = {'courseType': '1', 'courseFolderId': '0'}
    for name in _FIELDS:
        val = inputs.get(name, '')
        if name == 'courseFolderId':
            form[name] = '0'
        elif val and _DIGIT_ID.fullmatch(val):
            form[name] = val
        elif name == 'superstarClass':
            form[name] = ''
        else:
            form[name] = '0'
    return form


def parse_pc_course_list(markup: str, *, origin: str, host: str, fid: str = '', folder_id: str = '0') -> tuple[list[dict], list[str]]:
    root = dom.parse(markup)
    containers = [node for node in root.all() if node.attrs.get('id') == 'courseList']
    cards = containers[0].all('li', attr='courseid') if len(containers) == 1 else root.all('li', attr='courseid')
    if len(containers) != 1 and not cards:
        raise ValueError('FORMAT_ERROR:missing_course_list')

    courses: list[dict] = []
    for card in cards:
        course_id = str(card.attrs.get('courseid') or '').strip()
        clazz_id = str(card.attrs.get('clazzid') or '').strip()
        if not _SAFE_ID.fullmatch(course_id) or not _SAFE_ID.fullmatch(clazz_id):
            continue
        cpi = str(card.attrs.get('cpi') or '').strip()
        course_name = ''
        for selector in ('h3', 'dt'):
            node = card.first(selector)
            if node is not None:
                course_name = shared.collapse_whitespace(dom.clean_text(node))
                if course_name:
                    break
        for anchor in card.all('a', attr='href'):
            href = html.unescape(anchor.attrs.get('href') or '')
            if not cpi:
                q = parse_qs(urlsplit(href).query)
                cpi = str((q.get('cpi') or q.get('personid') or [''])[0]).strip()
            if not course_name:
                course_name = shared.collapse_whitespace(anchor.attrs.get('title') or dom.clean_text(anchor))
        if not course_name:
            course_name = shared.collapse_whitespace(dom.clean_text(card))
        card_text = dom.clean_text(card)
        start_date, end_date = _extract_card_dates(card, card_text)
        is_ended = _parse_is_ended(card, card_text)
        teacher = ''
        class_name = ''
        for node in card.all('p'):
            txt = shared.collapse_whitespace(dom.clean_text(node))
            if not txt:
                continue
            cls = node.attrs.get('class', '')
            if 'teacher' in cls or txt.startswith(('教师', '主讲')):
                teacher = re.sub(r'^(?:教师|主讲教师?)\s*[：:]\s*', '', txt)
            elif 'class' in cls or txt.startswith('班级'):
                class_name = re.sub(r'^班级\s*[：:]\s*', '', txt)
        courses.append({
            'origin': origin,
            'host': host,
            'fid': fid,
            'course_id': course_id,
            'clazz_id': clazz_id,
            'cpi': cpi,
            'course_name': course_name,
            'teacher': teacher,
            'class_name': class_name,
            'start_date': start_date,
            'end_date': end_date,
            'is_ended': is_ended,
            'folder_id': str(folder_id or '0'),
        })

    folders: set[str] = set()
    for folder in root.all('li', attr='fileid'):
        value = str(folder.attrs.get('fileid') or '').strip()
        if not _DIGIT_ID.fullmatch(value) or value == '0':
            continue
        actions = [node.attrs.get('onclick', '') for node in [folder] + folder.all()]
        if any(re.fullmatch(r'\s*intoFolder\(\s*' + re.escape(value) + r'\s*\)\s*;?\s*', act) for act in actions):
            folders.add(value)
    return courses, sorted(folders, key=int)


def _fetch_site_pc_catalog(context, *, origin: str, host: str, fid: str = '') -> list[dict]:
    catalog_url = origin.rstrip('/') + '/visit/interaction'
    list_url = origin.rstrip('/') + '/mooc-ans/visit/courselistdata'
    markup, _ = _read_text(context, catalog_url)
    form = _bootstrap_pc_form(markup)

    courses_by_key: dict[tuple[str, str, str], dict] = {}
    seen_folders: set[str] = set()
    pending = ['0']
    concurrent = http_pool.supports_concurrency(context)

    def fetch_folder(fid_val: str):
        if fid_val != '0':
            http_pool.sleep_jitter(0.02, 0.08)
        page_markup, _ = _read_text(context, list_url, dict(form, courseFolderId=fid_val), referer=catalog_url)
        return parse_pc_course_list(page_markup, origin=origin, host=host, fid=fid, folder_id=fid_val)

    while pending and len(seen_folders) < _MAX_FOLDERS:
        slots = _MAX_FOLDERS - len(seen_folders)
        batch = []
        while pending and len(batch) < slots:
            f_val = pending.pop(0)
            if f_val not in seen_folders:
                seen_folders.add(f_val)
                batch.append(f_val)
            if not concurrent:
                break
        if not batch:
            break
        if concurrent and len(batch) > 1:
            with ThreadPoolExecutor(max_workers=min(4, len(batch))) as pool:
                results = list(pool.map(fetch_folder, batch))
        else:
            results = [fetch_folder(f_val) for f_val in batch]
        for items, folders in results:
            for item in items:
                key = (item['host'], item['course_id'], item['clazz_id'])
                if key not in courses_by_key and len(courses_by_key) < _MAX_COURSES:
                    courses_by_key[key] = item
            for sub in folders:
                if sub not in seen_folders and sub not in pending:
                    pending.append(sub)
    return list(courses_by_key.values())


def _fetch_chaoxing_phone_fallback(context) -> list[dict]:
    markup, _ = _read_text(context, CHAOXING_PHONE_COURSES_URL)
    root = dom.parse(markup)
    cards = root.all('li', attr='courseid')
    if not cards:
        raise ValueError('课程列表结构无法识别，请检查登录状态')
    courses: list[dict] = []
    for card in cards:
        course_id = str(card.attrs.get('courseid') or '').strip()
        clazz_id = str(card.attrs.get('clazzid') or '').strip()
        if not course_id or not clazz_id:
            continue
        cpi = str(card.attrs.get('cpi') or '').strip()
        name = shared.collapse_whitespace(dom.clean_text(card.first('dt') or card.first('h3') or card))
        card_text = dom.clean_text(card)
        start_date, end_date = _extract_card_dates(card, card_text)
        is_ended = _parse_is_ended(card, card_text)
        courses.append({
            'origin': CHAOXING_ORIGIN,
            'host': CHAOXING_TASK_HOST,
            'fid': '',
            'course_id': course_id,
            'clazz_id': clazz_id,
            'cpi': cpi,
            'course_name': name,
            'start_date': start_date,
            'end_date': end_date,
            'is_ended': is_ended,
            'folder_id': '0',
        })
    return courses


def fetch_unified_catalog(context, *, include_school: bool = True) -> tuple[list[dict], list[str]]:
    """Fetch course catalog from both Chaoxing PC and School PC endpoints."""
    def _fetch_cx():
        try:
            return _fetch_site_pc_catalog(context, origin=CHAOXING_ORIGIN, host=CHAOXING_TASK_HOST, fid=''), None
        except http_pool.RateLimitedError as exc:
            return None, exc
        except http_pool.ChallengeRequiredError as exc:
            return None, exc
        except Exception as exc:
            if 'LOGIN_REQUIRED' in str(exc):
                return None, exc
            try:
                return _fetch_chaoxing_phone_fallback(context), None
            except Exception as fallback_exc:
                if isinstance(fallback_exc, (http_pool.RateLimitedError, http_pool.ChallengeRequiredError)) or 'LOGIN_REQUIRED' in str(fallback_exc):
                    return None, fallback_exc
                return None, exc

    school_origin = ''
    school_fid = ''
    if include_school and not school.is_chaoxing_only() and school.has_school_site():
        school_origin = school.school_origin('')
        school_fid = school.school_fid('')

    def _fetch_school():
        if not school_origin:
            return [], None
        s_host = urlsplit(school_origin).hostname or ''
        if not s_host:
            return [], None
        try:
            return _fetch_site_pc_catalog(context, origin=school_origin, host=s_host, fid=school_fid), None
        except Exception as exc:
            return [], str(exc)

    if school_origin and http_pool.supports_concurrency(context):
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_cx = pool.submit(_fetch_cx)
            f_sc = pool.submit(_fetch_school)
            cx_items, cx_err = f_cx.result()
            sc_items, sc_err = f_sc.result()
    else:
        cx_items, cx_err = _fetch_cx()
        sc_items, sc_err = _fetch_school()

    if cx_err is not None:
        raise cx_err

    warnings: list[str] = []
    if sc_err:
        warnings.append(sc_err)

    merged: dict[tuple[str, str, str], dict] = {}
    for item in (cx_items or []) + (sc_items or []):
        key = (item.get('host') or '', item.get('course_id') or '', item.get('clazz_id') or '')
        if not key[0] or not key[1] or not key[2]:
            continue
        prev = merged.get(key)
        if prev is None:
            merged[key] = item
        else:
            for k, v in item.items():
                if v and not prev.get(k):
                    prev[k] = v
    return list(merged.values()), warnings


def get_course_catalog(
    context,
    state: dict,
    *,
    force_refresh: bool = False,
    ttl_seconds: int = CATALOG_TTL_SECONDS,
    include_school: bool = True,
) -> tuple[list[dict], list[str]]:
    """Return shared course catalog using 30-min state cache and per-sync deduplication."""
    if not force_refresh and isinstance(state.get('course_catalog'), dict):
        cached = state['course_catalog']
        fetched_raw = cached.get('fetched_at')
        courses = cached.get('courses')
        if isinstance(courses, list) and fetched_raw:
            try:
                fetched_dt = datetime.fromisoformat(str(fetched_raw))
                if fetched_dt.tzinfo:
                    fetched_dt = fetched_dt.astimezone().replace(tzinfo=None)
                if (datetime.now() - fetched_dt).total_seconds() < ttl_seconds:
                    return list(courses), []
            except ValueError:
                pass

    state_key = id(state)
    leader = False
    with _INFLIGHT_LOCK:
        entry = _INFLIGHT_CATALOG.get(state_key)
        if entry is None:
            evt = threading.Event()
            entry = (evt, [], [])
            _INFLIGHT_CATALOG[state_key] = entry
            leader = True
    if not leader:
        entry[0].wait(timeout=30.0)
        return list(entry[1]), list(entry[2])

    try:
        courses, warnings = fetch_unified_catalog(context, include_school=include_school)
        term_start, _ = calibrate_term_start(courses)
        catalog_entry = {
            'term_start': term_start.strftime('%Y-%m-%d'),
            'courses': courses,
        }
        if not warnings:
            catalog_entry['fetched_at'] = shared.iso_timestamp()
        state['course_catalog'] = catalog_entry
        entry[1].extend(courses)
        entry[2].extend(warnings)
        return list(courses), list(warnings)
    finally:
        with _INFLIGHT_LOCK:
            _INFLIGHT_CATALOG.pop(state_key, None)
        entry[0].set()


def catalog_has_course(state: dict, course_id: str, clazz_id: str = '') -> bool:
    cached = state.get('course_catalog') if isinstance(state, dict) else None
    if not isinstance(cached, dict):
        return False
    for item in cached.get('courses') or []:
        if not isinstance(item, dict):
            continue
        if str(item.get('course_id') or '') == str(course_id):
            if not clazz_id or str(item.get('clazz_id') or '') == str(clazz_id):
                return True
    return False


# ---------------------------------------------------------------------------
# Zero-confirmation semester engine
# ---------------------------------------------------------------------------

def natural_semester_window(now: datetime | None = None) -> tuple[datetime, datetime, str]:
    now = now or datetime.now()
    y, m, d = now.year, now.month, now.day
    if m >= 9 or (m == 8 and d >= 15):
        return datetime(y, 8, 15), datetime(y + 1, 2, 15), f'{y}秋'
    if m == 1 or (m == 2 and d < 20):
        return datetime(y - 1, 8, 15), datetime(y, 2, 20), f'{y - 1}秋'
    return datetime(y, 2, 15), datetime(y, 8, 15), f'{y}春'


def calibrate_term_start(courses: list[dict], *, now: datetime | None = None) -> tuple[datetime, str]:
    win_start, win_end, label = natural_semester_window(now)
    candidates: list[datetime] = []
    low = win_start - timedelta(days=45)
    for item in courses or ():
        if not isinstance(item, dict) or item.get('is_ended'):
            continue
        dt = _parse_date(item.get('start_date'))
        if dt and low <= dt <= win_end:
            candidates.append(dt)
    if not candidates:
        return win_start, label
    candidates.sort()
    best_cluster: list[datetime] = []
    for anchor in candidates:
        cluster = [dt for dt in candidates if abs((dt - anchor).days) <= 21]
        if len(cluster) > len(best_cluster):
            best_cluster = cluster
    chosen = best_cluster or candidates
    chosen.sort()
    median_dt = chosen[len(chosen) // 2]
    return median_dt, label


def extract_semester_tag(text: str) -> str | None:
    m = _SEMESTER_TAG_RE.search(str(text or ''))
    if not m:
        return None
    year1 = int(m.group(1))
    year2 = int(m.group(2)) if m.group(2) else None
    season = m.group(3)
    cn_num = m.group(4)
    num = m.group(5)
    if season in ('秋', '上') or cn_num == '一' or num == '1':
        return f'{year1}秋'
    if season in ('春', '下') or cn_num == '二' or num == '2':
        spring_year = year2 if (year2 and year2 > year1) else year1
        return f'{spring_year}春'
    return None


def is_current_semester_course(
    course: dict,
    *,
    term_start: datetime | None = None,
    now: datetime | None = None,
    current_label: str | None = None,
    has_current_task: bool = False,
) -> bool:
    now = now or datetime.now()
    if term_start is None or current_label is None:
        win_start, _, win_label = natural_semester_window(now)
        term_start = term_start or win_start
        current_label = current_label or win_label

    name_text = ' '.join(
        str(course.get(k) or '') for k in ('course_name', 'course', 'title', 'folder_name')
    )
    tag = extract_semester_tag(name_text)
    if tag and tag != current_label:
        return False

    start_dt = _parse_date(course.get('start_date'))
    end_dt = _parse_date(course.get('end_date'))

    if not course.get('is_ended'):
        if end_dt and end_dt < term_start - timedelta(days=21) and not has_current_task:
            return False
        return True

    # Protect Week 16-19 courses marked '课程已结束' during finals if they belong to this semester.
    if has_current_task:
        return True
    if start_dt and start_dt >= term_start - timedelta(days=21):
        return True
    if end_dt and end_dt >= term_start and end_dt >= now - timedelta(days=35):
        return True
    return False


def _record_latest_datetime(record: dict) -> datetime | None:
    latest = None
    for field in ('deadline', 'start', 'notice_sent', 'last_seen'):
        raw = record.get(field)
        if not raw:
            continue
        try:
            dt = datetime.fromisoformat(str(raw))
            if dt.tzinfo:
                dt = dt.astimezone().replace(tzinfo=None)
        except ValueError:
            dt = _parse_date(raw)
        if dt and (latest is None or dt > latest):
            latest = dt
    return latest


def _record_course_pair(record: dict) -> tuple[str, str]:
    for field in ('entry_url', 'work_url', 'list_url', 'answer_url'):
        c, cl = dom.course_class_pair(record.get(field))
        if c and cl:
            return c, cl
    if isinstance(record.get('lab_report'), dict):
        return str(record['lab_report'].get('course_id') or ''), ''
    return '', ''


def _record_course_id(record: dict) -> str:
    return _record_course_pair(record)[0]


def _started_before_term(course: dict, term_start: datetime) -> bool:
    start_dt = _parse_date(course.get('start_date'))
    return bool(start_dt and start_dt < term_start - timedelta(days=45))


def _record_published_datetime(record: dict) -> datetime | None:
    """Latest date the platform itself gave this assignment (not when we last synced it)."""
    latest = None
    for field in ('deadline', 'start', 'notice_sent', 'published_at'):
        raw = record.get(field)
        if not raw:
            continue
        try:
            dt = datetime.fromisoformat(str(raw))
            if dt.tzinfo:
                dt = dt.astimezone().replace(tzinfo=None)
        except ValueError:
            dt = _parse_date(raw)
        if dt and (latest is None or dt > latest):
            latest = dt
    return latest


def archive_past_semester_records(
    state: dict,
    catalog_courses: list[dict],
    *,
    now: datetime | None = None,
    draft_keys: set[str] | None = None,
) -> int:
    """Mark past-semester records so record_group() files them under history.

    A record counts as past-semester when its course is no longer in this term
    (catalog), or when everything the platform dated on it (publish, start,
    notice, deadline) is more than two weeks before this term started.
    Records with a future deadline stay current. Undated pending records and
    records with drafts are marked too; the history view keeps drafts the
    retention pass is not allowed to drop. Records from the old hidden
    archive are restored into the list as history. draft_keys is accepted for
    compatibility and no longer protects a record.
    """
    now = now or datetime.now()
    assignments = state.get('assignments')
    if not isinstance(assignments, dict):
        return 0

    # Older versions hid past-semester records in a separate bucket; bring them
    # back so they show up in history instead of disappearing.
    hidden = state.pop('archived_semesters', None)
    if isinstance(hidden, dict):
        for key, record in hidden.items():
            if isinstance(record, dict) and key not in assignments:
                restored = {k: v for k, v in record.items() if k not in ('archived_at', 'archived_reason')}
                restored['past_semester'] = record.get('archived_reason') or 'catalog_past_semester'
                restored['past_semester_at'] = record.get('archived_at') or shared.iso_timestamp()
                assignments[key] = restored
    if not assignments:
        return 0

    term_start, current_label = calibrate_term_start(catalog_courses or [], now=now)
    by_pair: dict[tuple[str, str], list[dict]] = {}
    by_cid: dict[str, list[dict]] = {}
    for item in catalog_courses or ():
        if not isinstance(item, dict):
            continue
        cid = str(item.get('course_id') or '')
        clazz = str(item.get('clazz_id') or '')
        if cid and clazz:
            by_pair.setdefault((cid, clazz), []).append(item)
        if cid:
            by_cid.setdefault(cid, []).append(item)

    # Courses with any dated homework in this semester are still in use.
    active_cids: set[str] = set()
    for record in assignments.values():
        latest_dt = _record_latest_datetime({k: record.get(k) for k in ('deadline', 'start')})
        if latest_dt and latest_dt >= term_start:
            active_cids.add(_record_course_id(record))
    active_cids.discard('')

    marked = 0
    for key in list(assignments.keys()):
        record = assignments[key]
        if not isinstance(record, dict):
            continue
        dl = None
        if record.get('deadline'):
            try:
                dl = datetime.fromisoformat(str(record['deadline']))
                if dl.tzinfo:
                    dl = dl.astimezone().replace(tzinfo=None)
            except ValueError:
                dl = None
        if dl and dl > now:
            # A future deadline means the platform still expects work: keep it current.
            if record.pop('past_semester', None):
                record.pop('past_semester_at', None)
            continue
        if record.get('past_semester'):
            continue

        cid, clazz = _record_course_pair(record)
        reason = ''
        matched = by_pair.get((cid, clazz)) if (cid and clazz) else by_cid.get(cid)
        if matched:
            if all(not is_current_semester_course(m, term_start=term_start, now=now, current_label=current_label) for m in matched):
                reason = 'catalog_past_semester'
            elif cid not in active_cids and all(_started_before_term(m, term_start) for m in matched):
                # The platform keeps a two-year end date on every class, so an
                # old course still looks open; it started in an earlier term and
                # has nothing dated in this one.
                reason = 'catalog_started_earlier'
        else:
            tag = extract_semester_tag(record.get('course') or '')
            if tag and tag != current_label:
                latest_dt = _record_latest_datetime(record)
                if latest_dt is None or latest_dt < term_start - timedelta(days=14):
                    reason = f'tag:{tag}'
        if not reason:
            published = _record_published_datetime(record)
            if published and published < term_start - timedelta(days=14):
                reason = 'published_before_term'

        if reason:
            record['past_semester'] = reason
            record['past_semester_at'] = shared.iso_timestamp()
            marked += 1

    state['semester_archive_label'] = current_label
    return marked


# ---------------------------------------------------------------------------
# Four-tier course name resolver
# ---------------------------------------------------------------------------

def _norm_course_text(value: str) -> str:
    return re.sub(r'[《》<>（）()\[\]【】\s:：—_-]+', '', str(value or '')).casefold()


def match_catalog_course(record: dict, catalog: list[dict] | None) -> dict | None:
    """Cross-verify and match a record to a catalog course using IDs, cpi, course/class/teacher."""
    if not isinstance(record, dict) or not catalog:
        return None
    rec_cid = str(record.get('course_id') or '').strip()
    rec_clazz = str(record.get('clazz_id') or '').strip()
    rec_cpi = str(record.get('cpi') or '').strip()
    for field in ('entry_url', 'work_url', 'list_url', 'answer_url'):
        raw = record.get(field) or ''
        c, cl = dom.course_class_pair(raw)
        if c and not rec_cid:
            rec_cid = c
        if cl and not rec_clazz:
            rec_clazz = cl
        if not rec_cpi and raw:
            q = parse_qs(urlsplit(raw).query)
            rec_cpi = str((q.get('cpi') or q.get('personid') or [''])[0]).strip()
    rec_name = _norm_course_text(record.get('course') or record.get('course_name') or '')
    rec_class = _norm_course_text(record.get('class_name') or '')
    rec_teacher = _norm_course_text(record.get('teacher') or '')

    best = None
    best_score = 0
    for item in catalog:
        if not isinstance(item, dict):
            continue
        cid = str(item.get('course_id') or '').strip()
        clazz = str(item.get('clazz_id') or '').strip()
        cpi = str(item.get('cpi') or '').strip()
        score = 0
        if rec_cid and cid == rec_cid:
            score += 40
            if rec_clazz and clazz == rec_clazz:
                score += 50
        elif rec_clazz and clazz == rec_clazz:
            score += 35
        if rec_cpi and cpi and cpi == rec_cpi:
            score += 20
        cname = _norm_course_text(item.get('course_name') or '')
        if rec_name and cname:
            if rec_name == cname:
                score += 25
            elif rec_name in cname or cname in rec_name:
                score += 12
        it_class = _norm_course_text(item.get('class_name') or '')
        if rec_class and it_class and (rec_class == it_class or rec_class in it_class):
            score += 10
        it_teacher = _norm_course_text(item.get('teacher') or '')
        if rec_teacher and it_teacher and (rec_teacher == it_teacher or rec_teacher in it_teacher):
            score += 10
        if score > best_score:
            best_score = score
            best = item
    return best if best_score >= 40 else None


def resolve_course_name(
    *,
    api_name: str = '',
    course_id: str = '',
    clazz_id: str = '',
    notice_mooc_class_ids=None,
    report_id: str = '',
    catalog: list[dict] | None = None,
    course_meta: dict | None = None,
    assignments: dict | None = None,
    log_fn=None,
) -> str:
    """Resolve course name via 4 tiers + desensitized fallback."""
    # Tier 1: current API course name
    if is_valid_course_name(api_name):
        return shared.collapse_whitespace(api_name)

    cid = str(course_id or '').strip()
    if cid == '0':
        cid = ''
    clazz = str(clazz_id or '').strip()
    class_ids: list[str] = []
    if clazz:
        class_ids.append(clazz)
    if isinstance(notice_mooc_class_ids, str):
        class_ids.extend(x.strip() for x in notice_mooc_class_ids.split(',') if x.strip())
    elif isinstance(notice_mooc_class_ids, (list, tuple, set)):
        class_ids.extend(str(x).strip() for x in notice_mooc_class_ids if str(x).strip())

    # Tier 2: unified course catalog
    if catalog:
        if cid and clazz:
            for item in catalog:
                if (str(item.get('course_id') or '') == cid
                        and str(item.get('clazz_id') or '') == clazz
                        and is_valid_course_name(item.get('course_name'))):
                    return shared.collapse_whitespace(item['course_name'])
        if cid:
            for item in catalog:
                if str(item.get('course_id') or '') == cid and is_valid_course_name(item.get('course_name')):
                    return shared.collapse_whitespace(item['course_name'])
        if class_ids:
            class_set = set(class_ids)
            for item in catalog:
                if str(item.get('clazz_id') or '') in class_set and is_valid_course_name(item.get('course_name')):
                    return shared.collapse_whitespace(item['course_name'])

    # Tier 3: course_meta cache
    if isinstance(course_meta, dict) and cid:
        if clazz:
            meta = course_meta.get(f'{cid}:{clazz}')
            if isinstance(meta, dict) and is_valid_course_name(meta.get('name')):
                return shared.collapse_whitespace(meta['name'])
        for mk, meta in course_meta.items():
            if str(mk).startswith(f'{cid}:') and isinstance(meta, dict) and is_valid_course_name(meta.get('name')):
                return shared.collapse_whitespace(meta['name'])

    # Tier 4: sibling record with same course_id
    if isinstance(assignments, dict) and cid:
        for rec in assignments.values():
            if not isinstance(rec, dict) or not is_valid_course_name(rec.get('course')):
                continue
            rec_cid = ''
            for field in ('entry_url', 'work_url', 'list_url', 'answer_url'):
                c, _ = dom.course_class_pair(rec.get(field))
                if c:
                    rec_cid = c
                    break
            if not rec_cid and isinstance(rec.get('lab_report'), dict):
                rec_cid = str(rec['lab_report'].get('course_id') or '')
            if rec_cid == cid:
                return shared.collapse_whitespace(rec['course'])

    # Fallback (desensitized)
    if cid:
        fallback = f'课程 ID: {cid}'
    elif report_id:
        fallback = f'实验教学平台 · 报告 {str(report_id).strip()}'
    else:
        fallback = '课程 ID: 未知'
    if callable(log_fn):
        log_fn(f'课程名缺失，已使用兜底名称（course_id={cid or "-"}, report_id={str(report_id or "-").strip()}）')
    return fallback


def heal_unnamed_courses(state: dict, catalog: list[dict] | None = None, *, log_fn=None) -> int:
    """Clean up legacy '未命名课程' or empty course names in state."""
    assignments = state.get('assignments') if isinstance(state, dict) else None
    if not isinstance(assignments, dict):
        return 0
    if catalog is None and isinstance(state.get('course_catalog'), dict):
        catalog = state['course_catalog'].get('courses')
    course_meta = state.get('course_meta') if isinstance(state.get('course_meta'), dict) else {}
    healed = 0
    for rec in assignments.values():
        if not isinstance(rec, dict) or is_valid_course_name(rec.get('course')):
            continue
        cid, clazz, report_id = '', '', ''
        for field in ('entry_url', 'work_url', 'list_url', 'answer_url'):
            c, cl = dom.course_class_pair(rec.get(field))
            if c:
                cid, clazz = c, cl
                break
        if isinstance(rec.get('lab_report'), dict):
            cid = cid or str(rec['lab_report'].get('course_id') or '')
            report_id = str(rec['lab_report'].get('report_id') or '')
        resolved = resolve_course_name(
            api_name='',
            course_id=cid,
            clazz_id=clazz,
            report_id=report_id,
            catalog=catalog,
            course_meta=course_meta,
            assignments=assignments,
            log_fn=log_fn,
        )
        if resolved and resolved != rec.get('course'):
            rec['course'] = resolved
            healed += 1
    return healed
