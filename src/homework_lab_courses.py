"""Read the school's observed student catalog to discover report-only courses.

The one POST in this module is the catalog query implemented by the school's
public course.js getCourseList(); no course or report write route is used.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
from urllib.parse import parse_qs, urljoin, urlsplit

import homework_docs as docs
import homework_dom as dom
import homework_http as http_pool
from homework_lab import dispose_response
import homework_school as school


ORIGIN = 'https://mooc.istudy.szpu.edu.cn'
FID = '1860'
CATALOG_URL = ORIGIN + '/visit/interaction'
LIST_URL = ORIGIN + '/mooc-ans/visit/courselistdata'
_DEFAULT_ORIGIN = ORIGIN
_DEFAULT_FID = FID
_DEFAULT_CATALOG_URL = CATALOG_URL
_DEFAULT_LIST_URL = LIST_URL
COURSE_SCRIPT = '/mooc-ans/mooc2/js/course/course.js'
LOGIN_REQUIRED = 'LOGIN_REQUIRED:学校课程目录需要重新登录'
NETWORK_ERROR = '学校课程目录读取失败，请检查网络后重试'
FORMAT_ERROR = '学校课程目录结构已变化，已有作业已保留'
INCOMPLETE = '学校课程目录包含尚未支持的分页，部分课程可能未检查'
LIMIT_WARNING = '学校课程目录较多，本次未能检查全部课程'
_FIELDS = ('baseEducation', 'courseFolderId', 'courseFolderSize', 'superstarClass')
_ID = re.compile(r'[0-9]{1,20}\Z')
_MAX_FOLDERS = 20
_MAX_COURSES = 200


def _active_endpoints():
    if (ORIGIN != _DEFAULT_ORIGIN or FID != _DEFAULT_FID
            or CATALOG_URL != _DEFAULT_CATALOG_URL or LIST_URL != _DEFAULT_LIST_URL):
        return ORIGIN, FID, CATALOG_URL, LIST_URL
    if school.is_chaoxing_only():
        return '', '', '', ''
    origin = school.school_origin(ORIGIN)
    fid = school.school_fid(FID)
    if origin == ORIGIN:
        return ORIGIN, fid, CATALOG_URL, LIST_URL
    return origin, fid, origin + '/visit/interaction', origin + '/mooc-ans/visit/courselistdata'


def _read(context, url, form=None):
    _, _, catalog_url, _ = _active_endpoints()
    if form is None and hasattr(context, 'cached_response'):
        cached = context.cached_response(url, max_age=15.0)
        if isinstance(cached, bytes) and len(cached) <= 4_000_000:
            try:
                markup = cached.decode('utf-8')
                if not dom.is_login(markup, url):
                    return markup
            except Exception:
                pass
    response = None
    try:
        try:
            options = {'max_redirects': 0, 'timeout': 15000, 'fail_on_status_code': False}
            if form is None:
                response = context.request.get(url, **options)
            else:
                response = context.request.post(url, form=form, headers={
                    'Referer': catalog_url or CATALOG_URL, 'X-Requested-With': 'XMLHttpRequest',
                }, **options)
        except Exception:
            raise RuntimeError(NETWORK_ERROR) from None
        if response.status in (301, 302, 303, 307, 308, 401, 403):
            raise RuntimeError(LOGIN_REQUIRED)
        if response.url != url:
            raise RuntimeError(FORMAT_ERROR)
        if response.status != 200:
            raise RuntimeError(NETWORK_ERROR)
        try:
            body = response.body()
            if len(body) > 4_000_000:
                raise ValueError()
            markup = body.decode('utf-8')
        except Exception:
            raise RuntimeError(FORMAT_ERROR) from None
        if dom.is_login(markup, url):
            raise RuntimeError(LOGIN_REQUIRED)
        return markup
    finally:
        dispose_response(response)


def _bootstrap(markup):
    origin, _, catalog_url, _ = _active_endpoints()
    origin = origin or ORIGIN
    catalog_url = catalog_url or CATALOG_URL
    root = dom.parse(markup)
    scripts = [urlsplit(urljoin(catalog_url, node.attrs.get('src', '')))
               for node in root.all('script') if node.attrs.get('src')]
    if not any(item.scheme == 'https' and item.hostname == urlsplit(origin).hostname
               and item.path == COURSE_SCRIPT and not item.username and not item.password
               for item in scripts):
        raise ValueError(FORMAT_ERROR)
    inline = '\n'.join(''.join(child for child in node.children if isinstance(child, str))
                       for node in root.all('script') if not node.attrs.get('src'))
    if (not re.search(r'''\b_CP_\s*=\s*(["'])/mooc-ans\1\s*;''', inline)
            or not re.search(r'\b_HOST_CP2_\s*=\s*_CP_\s*;', inline)):
        raise ValueError(FORMAT_ERROR)
    tabs = [node for node in root.all(cls='tab-item')
            if node.attrs.get('coursetype') == '1' and '我学的课' in dom.clean_text(node)]
    if len(tabs) != 1:
        raise ValueError(FORMAT_ERROR)
    form = {'courseType': '1'}
    for name in _FIELDS:
        controls = [node for node in root.all('input') if node.attrs.get('id') == name]
        if len(controls) != 1:
            raise ValueError(FORMAT_ERROR)
        value = controls[0].attrs.get('value', '')
        if not (name == 'superstarClass' and value == '') and not _ID.fullmatch(value):
            raise ValueError(FORMAT_ERROR)
        form[name] = value
    # The observed student-tab action resets the folder to the catalog root.
    form['courseFolderId'] = '0'
    return form


def _has_paging(root):
    for node in root.all():
        if node.tag in {'script', 'style'}:
            continue
        if 'disabled' in node.attrs or node.attrs.get('aria-disabled') == 'true':
            continue
        markers = ' '.join(node.attrs.get(key, '') for key in ('id', 'name', 'class'))
        if re.search(r'pagination|\bpager\b|pagenum|totalpage|nextpage|loadmore', markers, re.I):
            return True
        if node.tag in {'a', 'button'} and dom.clean_text(node) in {'下一页', '下页', '加载更多', '更多课程'}:
            return True
    return False


def _parse_list(markup):
    origin, fid, _, list_url = _active_endpoints()
    origin = origin or ORIGIN
    fid = fid or FID
    list_url = list_url or LIST_URL
    root = dom.parse(markup)
    containers = [node for node in root.all() if node.attrs.get('id') == 'courseList']
    if len(containers) != 1:
        raise ValueError(FORMAT_ERROR)
    courses = []
    invalid = False
    for card in containers[0].all('li', attr='courseid'):
        course_id, clazz_id = card.attrs.get('courseid', ''), card.attrs.get('clazzid', '')
        if not _ID.fullmatch(course_id) or not _ID.fullmatch(clazz_id):
            invalid = True
            continue
        matches = []
        conflict = False
        for anchor in card.all('a', attr='href'):
            try:
                target = urlsplit(urljoin(list_url, anchor.attrs['href']))
                if (target.scheme != 'https' or target.hostname != urlsplit(origin).hostname
                        or target.username or target.password or target.port not in (None, 443)
                        or target.path != '/mooc-ans/visit/stucoursemiddle'):
                    continue
                fields = parse_qs(target.query, keep_blank_values=True)
                if fields.get('courseid') == [course_id] and fields.get('clazzid') == [clazz_id]:
                    matches.append(anchor)
                else:
                    conflict = True
            except ValueError:
                conflict = True
        title_node = card.first('h3') or card.first('dt')
        title = dom.clean_text(title_node) if title_node else ''
        if not title:
            title = next((anchor.attrs.get('title') or dom.clean_text(anchor)
                          for anchor in matches if anchor.attrs.get('title') or dom.clean_text(anchor)), '')
        if conflict or not matches or not title:
            invalid = True
            continue
        courses.append({'origin': origin, 'fid': fid, 'course_id': course_id,
                        'course': title, 'title': title})
    folders = set()
    for folder in root.all('li', attr='fileid'):
        value = folder.attrs.get('fileid', '')
        if not _ID.fullmatch(value) or value == '0':
            invalid = True
            continue
        # Only follow ids exposed by the actual intoFolder control.
        actions = [node.attrs.get('onclick', '') for node in [folder] + folder.all()]
        if any(re.fullmatch(r'\s*intoFolder\(\s*' + re.escape(value) + r'\s*\)\s*;?\s*',
                            action) for action in actions):
            folders.add(value)
        else:
            invalid = True
    warnings = [FORMAT_ERROR] if invalid else []
    if _has_paging(root):
        warnings.append(INCOMPLETE)
    return courses, sorted(folders, key=int), warnings


def discover_courses(context):
    """Return (course targets, fixed warnings), without altering stored data."""
    origin, _, catalog_url, list_url = _active_endpoints()
    if not origin or not catalog_url or not list_url:
        return [], []
    targets, warnings, seen = {}, [], set()
    try:
        form = _bootstrap(_read(context, catalog_url))
    except (RuntimeError, ValueError) as exc:
        return [], [str(exc)]
    pending = ['0']
    concurrent = http_pool.supports_concurrency(context)

    def fetch_folder(folder_id):
        try:
            markup = _read(context, list_url, dict(form, courseFolderId=folder_id))
            return _parse_list(markup), ''
        except (RuntimeError, ValueError) as exc:
            return None, str(exc)

    while pending and len(seen) < _MAX_FOLDERS:
        remaining_slots = _MAX_FOLDERS - len(seen)
        batch = []
        while pending and len(batch) < remaining_slots:
            folder = pending.pop(0)
            if folder not in seen:
                seen.add(folder)
                batch.append(folder)
            if not concurrent:
                break
        if not batch:
            break
        if concurrent and len(batch) > 1:
            with ThreadPoolExecutor(max_workers=min(4, len(batch))) as pool:
                results = list(pool.map(fetch_folder, batch))
        else:
            results = [fetch_folder(folder) for folder in batch]
        stop_login = False
        for parsed, err in results:
            if err:
                warnings.append(err)
                if err == LOGIN_REQUIRED:
                    stop_login = True
                continue
            courses, folders, messages = parsed
            warnings.extend(messages)
            for target in courses:
                if target['course_id'] in targets:
                    continue
                if len(targets) >= _MAX_COURSES:
                    warnings.append(LIMIT_WARNING)
                    break
                targets[target['course_id']] = target
            for value in folders:
                if value not in seen and value not in pending:
                    pending.append(value)
        if stop_login:
            break
    if pending:
        warnings.append(LIMIT_WARNING)
    return list(targets.values()), list(dict.fromkeys(warnings))


_DEFAULT_DISCOVER_COURSES = discover_courses


_GENERIC_MATERIAL_WORDS = frozenset({
    '实验', '报告', '物理', '大学', '基础', '综合', '设计', '预习', '指导', '指导书',
    '讲义', '课件', '教材', '课程', '作业', '任务', '项目', '模板', '附件', '资料',
    '测定', '测量', '研究', '分析', '验证', '探究', '原理', '方法', '操作', '步骤',
})


def _extract_core_keywords(title: str) -> set[str]:
    """Extract domain-specific keywords after stripping generic academic words."""
    text = re.sub(r'\.[a-z0-9]{2,5}$', '', str(title or '').strip(), flags=re.I)
    text = re.sub(r'[（(【\[][^）)】\]]*[）)】\]]', ' ', text)
    text = re.sub(r'^(?:实验|项目|第)[一二三四五六七八九十百0-9]+[章节次课]?\s*[:：.\-、]?\s*', '', text)
    tokens = re.findall(r'[A-Za-z0-9]{2,}|[\u4e00-\u9fff]{2,}', text)
    core: set[str] = set()
    for tok in tokens:
        cleaned = tok
        for gw in sorted(_GENERIC_MATERIAL_WORDS, key=len, reverse=True):
            cleaned = cleaned.replace(gw, ' ')
        for part in cleaned.split():
            part = part.strip()
            if len(part) >= 2 and part not in _GENERIC_MATERIAL_WORDS:
                core.add(part.lower())
    return core


def _score_material_match(report_title: str, report_section_id: str, candidate: dict) -> tuple[bool, int, str]:
    """Return (matched, score, reason). Reject generic-word-only matches."""
    cand_section = str(candidate.get('section_id') or '').strip()
    if report_section_id and cand_section and report_section_id == cand_section:
        return True, 100, 'section_id_exact'
    report_kw = _extract_core_keywords(report_title)
    cand_kw = _extract_core_keywords(candidate.get('title') or '')
    if not report_kw or not cand_kw:
        return False, 0, ''
    # Direct full-keyword containment or strong multi-char overlap.
    exact_overlap = report_kw & cand_kw
    if exact_overlap:
        return True, 60 + 10 * len(exact_overlap), 'core_keyword_exact'
    # Check if one specific keyword (>= 3 chars) is a substring of the other's specific keyword.
    sub_hits = 0
    for rk in report_kw:
        if len(rk) < 3:
            continue
        for ck in cand_kw:
            if len(ck) >= 3 and (rk in ck or ck in rk):
                sub_hits += 1
    if sub_hits > 0:
        return True, 45 + 5 * sub_hits, 'core_keyword_substring'
    return False, 0, ''


def _fetch_text_quiet(context, url: str) -> str:
    if not hasattr(context, 'request') or not url:
        return ''
    resp = None
    try:
        resp = context.request.get(url, timeout=10000, max_redirects=2, fail_on_status_code=False)
        if resp.status == 200:
            body = resp.body()
            if len(body) <= 2_000_000:
                return body.decode('utf-8', errors='replace')
    except Exception:
        return ''
    finally:
        dispose_response(resp)
    return ''


def _resolve_ananas_object(context, origin: str, object_id: str) -> dict:
    if not object_id or not re.fullmatch(r'[A-Za-z0-9]{8,64}', object_id):
        return {}
    raw = _fetch_text_quiet(context, f'{origin}/ananas/status/{object_id}')
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        'pdf_url': str(data.get('pdf') or data.get('download') or ''),
        'download_url': str(data.get('download') or data.get('http') or data.get('pdf') or ''),
        'filename': str(data.get('filename') or ''),
    }


def match_course_materials(context, record: dict, *, docs_dir: Path | None = None) -> dict:
    """Non-blocking cross-module lookup of course chapters & materials for a lab report."""
    lab_info = record.get('lab_report') or {}
    origin = str(lab_info.get('origin') or ORIGIN).rstrip('/')
    course_id = str(lab_info.get('course_id') or '').strip()
    section_id = str(lab_info.get('section_id') or lab_info.get('mooc_course_section_id') or '').strip()
    report_title = str(record.get('title') or '')
    checked_paths: list[str] = []
    candidates: list[dict] = []

    if not course_id or not origin or not hasattr(context, 'request'):
        return {
            'primary_material': None,
            'course_materials': [],
            'checked_paths': ['实验报告详情接口', '表单预填接口'],
        }

    # 1 & 2. Check course chapters / knowledge cards and course data / materials (concurrently when supported)
    cards_url = f'{origin}/mooc-ans/knowledge/cards?courseid={course_id}'
    data_url = f'{origin}/mooc-ans/coursedata?courseId={course_id}&type=1'
    checked_paths.extend(['课程章节 knowledge/cards', '课程资料 coursedata'])
    if http_pool.supports_concurrency(context):
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_cards = pool.submit(_fetch_text_quiet, context, cards_url)
            f_data = pool.submit(_fetch_text_quiet, context, data_url)
            cards_html = f_cards.result()
            data_html = f_data.result()
    else:
        cards_html = _fetch_text_quiet(context, cards_url)
        data_html = _fetch_text_quiet(context, data_url)
    if cards_html:
        root = dom.parse(cards_html)
        for node in root.all('a', attr='href') + root.all(attr='data-objectid'):
            href = node.attrs.get('href') or ''
            obj_id = node.attrs.get('data-objectid') or ''
            sec = node.attrs.get('data-sectionid') or node.attrs.get('sectionid') or ''
            title = node.attrs.get('title') or dom.clean_text(node)
            if not title:
                continue
            if obj_id or re.search(r'\.(?:pdf|docx?|pptx?)(?:\?|$)', href, re.I):
                candidates.append({
                    'title': title,
                    'section_id': sec,
                    'object_id': obj_id,
                    'url': urljoin(origin, href) if href else '',
                    'source': 'knowledge/cards',
                })

    if data_html:
        root = dom.parse(data_html)
        for node in root.all('li') + root.all('tr'):
            anchor = node.first('a', attr='href')
            obj_id = node.attrs.get('data-objectid') or (anchor.attrs.get('data-objectid') if anchor else '') or ''
            href = anchor.attrs.get('href') if anchor else ''
            title = (anchor.attrs.get('title') if anchor else '') or dom.clean_text(anchor or node)
            if not title or len(title) > 120:
                continue
            if obj_id or (href and re.search(r'\.(?:pdf|docx?|pptx?)(?:\?|$)|download', href, re.I)):
                candidates.append({
                    'title': title,
                    'section_id': node.attrs.get('data-sectionid') or '',
                    'object_id': obj_id,
                    'url': urljoin(origin, href) if href else '',
                    'source': 'coursedata',
                })

    # Deduplicate candidates and score against report_title / section_id
    best_match = None
    best_score = 0
    other_materials: list[dict] = []
    seen_keys: set[str] = set()

    for cand in candidates:
        key = (cand.get('object_id') or cand.get('url') or cand.get('title') or '').strip()
        if not key or key in seen_keys:
            continue
        seen_keys.add(key)
        matched, score, reason = _score_material_match(report_title, section_id, cand)
        if matched and score > best_score:
            if best_match is not None:
                other_materials.append(best_match)
            best_score = score
            best_match = dict(cand, match_reason=reason, match_score=score)
        else:
            other_materials.append(cand)

    if best_match and best_match.get('object_id'):
        checked_paths.append(f'ananas 预转直链 ({best_match["object_id"]})')
        resolved = _resolve_ananas_object(context, origin, best_match['object_id'])
        if resolved.get('pdf_url'):
            best_match['url'] = resolved['pdf_url']
        elif resolved.get('download_url'):
            best_match['url'] = resolved['download_url']
        if docs_dir is not None and best_match.get('url'):
            resp = None
            try:
                resp = context.request.get(best_match['url'], timeout=12000, fail_on_status_code=False)
                if resp.status == 200:
                    raw = resp.body()
                    fname = resolved.get('filename') or best_match['title'] or 'material.pdf'
                    if Path(fname).suffix.lower() in docs.ALLOWED_DOC_EXTS:
                        cached = docs.cache_document(raw, fname, docs_dir=docs_dir, source_url=best_match['url'])
                        best_match['cached_doc'] = {
                            'doc_id': cached['doc_id'],
                            'api_url': cached['api_url'],
                            'name': cached['name'],
                        }
                        if cached.get('extracted', {}).get('text'):
                            best_match['outline'] = cached['extracted']['text'][:600]
            except Exception:
                pass
            finally:
                dispose_response(resp)

    return {
        'primary_material': best_match,
        'course_materials': other_materials[:15],
        'checked_paths': checked_paths,
    }
