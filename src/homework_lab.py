"""Read laboratory reports into the ordinary assignment contract.

Only the explicitly listed GET endpoints are used here.  In particular, opening
a report must never create a student's report, refresh a Word copy, or mark it
viewed.  Callers apply returned patches only after a successful read, so cached
questions survive an expired session or an unsupported response format.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import html
import json
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlencode, urlsplit

import homework_dom as dom
import homework_http as http_pool
import homework_school as school


SOURCE_KIND = 'lab_report'
DEFAULT_ORIGIN = 'https://mooc.istudy.szpu.edu.cn'
DEFAULT_FID = '1860'
ALLOWED_HOSTS = {'mooc.istudy.szpu.edu.cn', 'jcxygl.chaoxing.com'}
READ_PATHS = {
    'list': '/labTemplate/report/my/index',
    'report': '/labTemplate/report/edit',
    'fill': '/labTemplate/report/fill/stuEdit',
    'children': '/labTemplate/report/my/getWordSubReportFillList',
    'instructions': '/labTemplate/report/fill/getDefaultFormData',
    'edit_form': '/labTemplate/report/fill/getStuEditFormUrl',
    'form_fields': '/labTemplate/report/correction/getFormFieldsByReportId',
    'fill_form_data': '/labTemplate/report/correction/getFillFormDataById',
}
LOCAL_ZONE = timezone(timedelta(hours=8))
PENDING_STATUSES = {'0', '1', '2', '5'}
SUBMITTED_STATUSES = {'3', '4'}
STATUS_LABELS = {'0': '待查看', '1': '已查看', '2': '已保存', '3': '待批阅',
                 '4': '已批阅', '5': '待重做', '99': '待建组'}
NO_DEADLINE = {'无截止时间', '无截止', '不限', '不限制', '不限时', '永久', '无限制'}
_ID = re.compile(r'[A-Za-z0-9_-]{1,160}\Z')
_PRIVACY_KEYS = frozenset(('stuList', 'stuStatusList', 'studentList', 'stuInfoList', 'memberList', 'groupStuList'))


def _strip_privacy(obj):
    """Immediately drop other-students privacy lists at parsing entry points."""
    if isinstance(obj, dict):
        return {k: _strip_privacy(v) for k, v in obj.items() if k not in _PRIVACY_KEYS}
    if isinstance(obj, list):
        return [_strip_privacy(item) for item in obj]
    return obj


def _bool_flag(value):
    return value in (True, 1, '1', 'true', 'True')


def _identifier(value):
    text = str(value if value is not None else '').strip()
    return text if _ID.fullmatch(text) else ''


def trusted_origin(value):
    """Pin network requests to known lab hosts, never a notice-supplied origin."""
    try:
        parsed = urlsplit(str(value or ''))
        if parsed.scheme != 'https' or parsed.hostname not in (ALLOWED_HOSTS | school.lab_hosts()):
            return ''
        if parsed.username or parsed.password or parsed.port not in (None, 443):
            return ''
        return 'https://' + parsed.hostname
    except ValueError:
        return ''


def identity(origin, fid, report_id):
    """The school and central lab hosts are aliases of the same platform."""
    fid, report_id = _identifier(fid), _identifier(report_id)
    if not trusted_origin(origin) or not fid or not report_id:
        return ''
    return f'chaoxing-lab:{fid}:report:reportid:{report_id}'


def _datetime(value):
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            stamp = value / 1000 if abs(value) >= 100_000_000_000 else value
            parsed = datetime.fromtimestamp(stamp, LOCAL_ZONE)
        except (ValueError, OSError, OverflowError):
            return None
    else:
        text = str(value or '').strip()
        if not text:
            return None
        if re.fullmatch(r'\d{10}|\d{13}', text):
            return _datetime(int(text))
        text = text.replace('年', '-').replace('月', '-').replace('日', '').replace('/', '-')
        try:
            parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
        except ValueError:
            return None
    if not 2000 <= parsed.year <= 2200:
        return None
    return parsed.astimezone(LOCAL_ZONE).replace(tzinfo=None) if parsed.tzinfo else parsed


def _stamp(value):
    parsed = _datetime(value)
    return parsed.isoformat(timespec='seconds') if parsed else None


def _now(value=None):
    return _datetime(value) or datetime.now(LOCAL_ZONE).replace(tzinfo=None)


def _first(mapping, *names):
    return next((mapping[name] for name in names if mapping.get(name) not in (None, '')), None)


def _deadline(value, explicit_none=False):
    stamp = _stamp(value)
    if stamp:
        return stamp, 'known'
    if explicit_none or str(value or '').strip() in NO_DEADLINE:
        return None, 'none'
    return None, 'unknown'


def _status(value):
    code = str(value if value is not None else '')
    if code in SUBMITTED_STATUSES:
        return 'submitted'
    if code in PENDING_STATUSES:
        return 'pending'
    return 'unknown'


def _entry(origin, fid, report_id, course_id='', *, belong_type=None, is_virtual=False, group_mode=None, report_type=None):
    route = 'labTemplate/report/group/groupFill' if str(belong_type) == '1' else 'labTemplate/report/fill'
    if str(report_type) == '3':
        # The native parent opens a child-report dialog on the list page.
        route = 'labTemplate/report/my'
    if is_virtual:
        route = {'2': 'labTemplate/report/group/leader', '3': 'labTemplate/report/group/faceToFace',
                 '4': 'labTemplate/report/group/faceToFace'}.get(str(group_mode), 'labTemplate/report/my')
    params = {'key': route, 'reportId': report_id, 'fid': fid}
    if course_id:
        params['courseId'] = course_id
    if is_virtual and group_mode is not None:
        params['groupMode'] = group_mode
    return origin + '/lab/#/redirect?' + urlencode(params)


def target_from_url(value):
    """Extract stable identity fields; redirect keys are not identity inputs."""
    try:
        parsed = urlsplit(html.unescape(str(value or '')))
        origin = trusted_origin(value)
        if not origin or not parsed.path.startswith('/lab/'):
            return None
        fields = parse_qs(parsed.query)
        fields.update(parse_qs(parsed.fragment.partition('?')[2]))
        lowered = {k.casefold(): v[0] for k, v in fields.items() if v}
        fid = _identifier(lowered.get('fid') or lowered.get('deptid'))
        report_id = _identifier(lowered.get('reportid') or lowered.get('id'))
        if not fid or not report_id:
            return None
        return {'origin': origin, 'fid': fid, 'report_id': report_id}
    except ValueError:
        return None


def parse_notice(notice):
    """Parse lab-specific rich text without trusting its historical task status."""
    if not isinstance(notice, dict):
        return None
    root = dom.parse(str(notice.get('rtf_content') or notice.get('content') or ''))
    text = dom.clean_text(root)
    labels = r'课程名称|实验报告名称|报告名称|作答截止时间|截止时间|发布时间|发布于|作答开始时间|开始时间'

    def field(names):
        pattern = r'(?:' + names + r')\s*[：:]\s*(.*?)(?=\r?\n|(?:' + labels + r')\s*[：:]|$)'
        match = re.search(pattern, text)
        return match.group(1).strip() if match else ''

    title, course = field('实验报告名称|报告名称'), field('课程名称')
    if not title or not course:
        return None
    links = [html.unescape(node.attrs.get('href', '')) for node in root.all('a')]
    for link in links:
        target = target_from_url(link)
        if target:
            break
    else:
        return None
    deadline, deadline_kind = _deadline(field('作答截止时间|截止时间'))
    published = _stamp(field('发布时间|发布于'))
    return {
        'source_kind': SOURCE_KIND, 'course': course, 'title': title,
        'identities': [identity(**target)], 'entry_url': link,
        'lab_report': target, 'status': 'unknown',
        'start': _stamp(field('作答开始时间|开始时间')),
        'published_at': published, 'deadline': deadline, 'deadline_kind': deadline_kind,
        'deadline_source': 'notice' if deadline_kind != 'unknown' else None,
        'notice_sent': _stamp(notice.get('sendTime')),
        'source_notice_ids': [str(notice['idCode'])] if notice.get('idCode') else [],
    }


def _extract_compliance(fill, data=None):
    """Extract submission compliance constraints from fill/detail payloads."""
    raw = fill.get('compliance') if isinstance(fill.get('compliance'), dict) else {}
    sources = [raw, fill] + ([data] if isinstance(data, dict) else [])

    def pick(*names):
        for src in sources:
            for name in names:
                if src.get(name) not in (None, ''):
                    return src[name]
        return None

    compliance = {}
    exts = pick('allowedExtensions', 'allowExts', 'extensions', 'fileTypes', 'accept', 'allowed_extensions')
    if exts is not None:
        compliance['allowed_extensions'] = exts
    max_files = pick('maxFiles', 'maxCount', 'fileCount', 'limit', 'max_files')
    if max_files is not None:
        compliance['max_files'] = max_files
    max_size = pick('maxSize', 'maxBytes', 'fileSize', 'max_size')
    if max_size is not None:
        compliance['max_size'] = max_size
    naming_rule = pick('namingRule', 'naming_rule')
    if naming_rule is not None:
        compliance['namingRule'] = naming_rule
    rename_name = pick('renameName', 'rename_name')
    if rename_name is not None:
        compliance['renameName'] = rename_name
    required_kw = pick('requiredKeyword', 'required_keyword')
    if required_kw is not None:
        compliance['requiredKeyword'] = required_kw
    remark = pick('remark')
    if remark is not None:
        compliance['remark'] = str(remark)
    return compliance


def candidate_from_row(row, origin=DEFAULT_ORIGIN, fid=DEFAULT_FID, now=None):
    if not isinstance(row, dict):
        return None
    row = {k: v for k, v in row.items() if k not in _PRIVACY_KEYS}
    origin = trusted_origin(origin)
    report_id = _identifier(row.get('reportId'))
    fid = _identifier(_first(row, 'fid', 'deptId') or fid)
    canonical = identity(origin, fid, report_id)
    if not canonical or not row.get('reportName'):
        return None
    status_code = str(row.get('status') if row.get('status') is not None else '')
    # The native list renders a configured start + an explicitly empty end as
    # “无期限”. An absent end field (or an unconfigured schedule) is unknown.
    open_ended = ('reportEndTime' in row and row['reportEndTime'] in (None, '')
                  and _stamp(row.get('reportStartTime')) is not None)
    deadline, deadline_kind = _deadline(row.get('reportEndTime'),
                                        row.get('deadlineKind') == 'none' or open_ended)
    allow_makeup = _bool_flag(_first(row, 'isReportSupplementarySubmit', 'isSupplementarySubmit'))
    now_dt = _now(now)
    start_stamp = _stamp(row.get('reportStartTime'))
    start_dt = _datetime(start_stamp)
    end_dt = _datetime(deadline)
    target = {'origin': origin, 'fid': fid, 'report_id': report_id,
              'type': row.get('type'), 'status_code': status_code,
              'status_label': STATUS_LABELS.get(status_code, ''),
              'belong_type': row.get('belongType'),
              'is_virtual': row.get('isVirtual') in (True, 1, '1'),
              'group_mode': row.get('groupMode'),
              'course_id': _identifier(row.get('moocCourseId')),
              'allow_makeup': allow_makeup}
    if row.get('totalScore') not in (None, ''):
        target['total_score'] = row.get('totalScore')
    if row.get('resubmitLimit') not in (None, ''):
        target['resubmit_limit'] = row.get('resubmitLimit')
    rollback_reason = str(row.get('rollbackReason') or '').strip()
    if rollback_reason:
        target['rollback_reason'] = rollback_reason
    if row.get('noticeMoocClassIds') not in (None, ''):
        target['notice_mooc_class_ids'] = row.get('noticeMoocClassIds')
    section_id = _identifier(_first(row, 'moocCourseSectionId', 'sectionId'))
    if section_id:
        target['section_id'] = section_id

    stamp = now_dt.isoformat(timespec='seconds')
    result = {
        'source_kind': SOURCE_KIND, 'course': str(_first(row, 'moocCourseName', 'courseName') or ''),
        'title': str(row['reportName']), 'identities': [canonical],
        'entry_url': _entry(origin, fid, report_id, target['course_id'], belong_type=target['belong_type'],
                            is_virtual=target['is_virtual'], group_mode=target['group_mode'],
                            report_type=target['type']), 'lab_report': target,
        'status': _status(status_code), 'status_checked_at': stamp,
        'metadata_checked_at': stamp, 'start': start_stamp,
        # A template creation date, course start, or reminder is not publication.
        'published_at': _stamp(_first(row, 'reportPublishTime', 'publishTime', 'publishedAt')),
        'deadline': deadline, 'deadline_kind': deadline_kind,
        'deadline_source': 'detail' if deadline_kind != 'unknown' else None,
    }
    if status_code in SUBMITTED_STATUSES:
        result['lifecycle_status'] = 'submitted'
    elif status_code == '5':
        result['lifecycle_status'] = 'redo'
        result['availability'] = 'open'
        result['status_label'] = '退回待重做'
        result['submission_note'] = '待重做'
    elif status_code in {'0', '1', '2', '99'}:
        if start_dt is not None and now_dt < start_dt:
            result['lifecycle_status'] = 'not_started'
            result['availability'] = 'not_started'
            result['status_label'] = f'未开始 · {start_dt.month:02d}月{start_dt.day:02d}日 {start_dt:%H:%M} 开放'
        elif end_dt is None or now_dt <= end_dt:
            result['lifecycle_status'] = 'ongoing'
            result['availability'] = 'open'
        elif allow_makeup:
            result['lifecycle_status'] = 'overdue_open'
            result['availability'] = 'overdue_open'
            result['status_label'] = '已过期，可补交'
            result['submission_note'] = '已过期，可补交'
        else:
            result['lifecycle_status'] = 'closed_unsubmitted'
            result['availability'] = 'closed'
            result['status_label'] = '已过期未交'
    return result


def should_import(candidate, now=None, existing=False):
    if not isinstance(candidate, dict) or candidate.get('source_kind') != SOURCE_KIND:
        return False
    if not candidate.get('identities'):
        return False
    if existing:
        return True
    if candidate.get('lifecycle_status') in {'redo', 'overdue_open', 'not_started'}:
        return True
    now = _now(now)
    published = _datetime(candidate.get('published_at'))
    deadline = _datetime(candidate.get('deadline'))
    if published and now - timedelta(days=30) <= published <= now:
        return True
    if deadline and deadline > now:
        return True
    return candidate.get('deadline_kind') == 'none' and candidate.get('status') == 'pending'


def dispose_response(response):
    """Safely release a Playwright APIResponse handle without raising."""
    if response is not None:
        try:
            response.dispose()
        except Exception:
            pass


ENDPOINT_LABELS = {
    'list': '列表',
    'report': '详情',
    'fill': '作答信息',
    'children': '组合报告列表',
    'instructions': '作业说明',
    'edit_form': '表单入口',
    'form_fields': '表单结构',
    'fill_form_data': '已填表单',
}


def _is_timeout(exc):
    if isinstance(exc, TimeoutError):
        return True
    name = type(exc).__name__.lower()
    return 'timeout' in name or 'timed out' in str(exc).lower()


def _looks_like_login_page(response):
    try:
        text = response.text()
    except Exception:
        return False
    head = str(text or '')[:4000]
    return bool(re.search(r'passport2|用户登录|请先登录|统一身份认证', head, re.I))


def _get(context, origin, endpoint, params):
    origin = trusted_origin(origin)
    if not origin or endpoint not in READ_PATHS:
        raise ValueError('不支持的作业读取地址')
    params = dict(params)
    fid = _identifier(params.get('deptId') or params.get('fid'))
    if fid:
        # The platform's request wrapper injects both names for every GET.
        params.update(deptId=fid, fid=fid)
    url = origin + '/lab/api' + READ_PATHS[endpoint]
    label = ENDPOINT_LABELS.get(endpoint, '作业')
    response = None
    try:
        for attempt in range(2):
            try:
                response = context.request.get(url, params=params, timeout=18000, max_redirects=0,
                    headers={'Referer': origin + '/lab/', 'X-Requested-With': 'XMLHttpRequest', 'server': 'true'})
                break
            except Exception as exc:
                # Request exceptions can contain cookies and signed URLs. Never
                # expose them: classify by type and a fixed marker only.
                if _is_timeout(exc):
                    if attempt == 0:
                        continue  # read-only GET: one retry for a slow server
                    raise RuntimeError(f'实验报告{label}读取超时，学习通响应较慢，请稍后再刷新') from None
                raise RuntimeError(f'实验报告{label}连接失败，请检查网络后再刷新') from None
        if response.status in (401, 403) or 300 <= response.status < 400:
            raise RuntimeError('LOGIN_REQUIRED:' + urlsplit(origin).hostname)
        if response.status >= 400:
            raise RuntimeError(f'实验报告{label}读取失败（HTTP {response.status}）')
        try:
            payload = response.json()
        except Exception:
            if _looks_like_login_page(response):
                raise RuntimeError('LOGIN_REQUIRED:' + urlsplit(origin).hostname) from None
            raise RuntimeError(f'实验报告{label}接口返回了网页而不是数据，平台可能暂时异常，请稍后再刷新') from None
        if not isinstance(payload, dict):
            raise RuntimeError('作业接口返回格式无法识别')
        if str(payload.get('code')) == '1005':
            raise RuntimeError('LOGIN_REQUIRED:' + urlsplit(origin).hostname)
        if str(payload.get('code')) != '1000':
            raise RuntimeError('作业读取未成功，请在原网页检查登录和访问权限')
        return _strip_privacy(payload.get('data'))
    finally:
        dispose_response(response)


def _collect_status_pages(context, origin, fid, course_id, status_filter, now):
    rows_out, warnings = [], []
    signatures = set()
    try:
        for page in range(1, 21):
            # Public table filters are an array of objects. Axios's
            # serializer uses bracketed nested keys, not dotted keys.
            params = {'cpage': page, 'pageSize': 50, 'deptId': fid,
                      'search[0][field]': 'type', 'search[0][val]': status_filter,
                      'search[0][operator]': 'eq'}
            # Native global lists explicitly filter by course 0; their
            # filter helper deliberately retains zero-valued filters.
            params.update({'search[1][field]': 'moocCourseId',
                           'search[1][val]': course_id or '0', 'search[1][operator]': 'eq'})
            data = _get(context, origin, 'list', params)
            if not isinstance(data, dict) or not isinstance(data.get('list'), list):
                raise RuntimeError('作业列表结构无法识别，已有内容已保留')
            rows = data['list']
            signature = tuple(str(row.get('reportId')) for row in rows if isinstance(row, dict))
            if rows and signature in signatures:
                warnings.append('作业列表分页重复，本次已停止，已有内容已保留')
                break
            signatures.add(signature)
            for row in rows:
                candidate = candidate_from_row(row, origin, fid, now)
                if candidate:
                    rows_out.append(candidate)
            total = data.get('total')
            try:
                exhausted = int(total) <= page * 50 if total is not None else False
            except (TypeError, ValueError):
                exhausted = False
            if len(rows) < 50 or exhausted:
                break
            if page == 20:
                warnings.append('作业列表达到分页上限，本次未读取全部记录，下次可继续刷新')
    except Exception as exc:
        message = str(exc) if isinstance(exc, RuntimeError) else '作业列表暂时无法读取'
        warnings.append(message)
    return rows_out, warnings


def collect_reports(context, targets, *, now=None):
    """Read both pending/submitted lists without fetching any report details."""
    candidates, warnings, known_targets = {}, [], set()
    jobs = []
    for target in targets:
        origin, fid = trusted_origin(target.get('origin')), _identifier(target.get('fid'))
        course_id = _identifier(target.get('course_id'))
        if not origin or not fid or (origin, fid, course_id) in known_targets:
            continue
        known_targets.add((origin, fid, course_id))
        for status_filter in ('2', '1'):
            jobs.append((origin, fid, course_id, status_filter))
    if not jobs:
        return [], []
    if http_pool.supports_concurrency(context) and len(jobs) > 1:
        with ThreadPoolExecutor(max_workers=min(6, len(jobs))) as pool:
            results = list(pool.map(lambda job: _collect_status_pages(context, *job, now), jobs))
    else:
        results = [_collect_status_pages(context, *job, now) for job in jobs]
    for rows_out, job_warnings in results:
        warnings.extend(job_warnings)
        for candidate in rows_out:
            canonical = candidate['identities'][0]
            # A just-submitted report can be in both filters during sync.
            previous = candidates.get(canonical)
            if not previous or candidate['status'] == 'submitted' or previous['status'] != 'submitted':
                candidates[canonical] = candidate
    return list(candidates.values()), list(dict.fromkeys(warnings))


_DEFAULT_COLLECT_REPORTS = collect_reports


def _record_target(record):
    details = record.get('lab_report') or {}
    origin = trusted_origin(details.get('origin'))
    fid, report_id = _identifier(details.get('fid')), _identifier(details.get('report_id'))
    if not identity(origin, fid, report_id):
        raise ValueError('缺少可核对的作业身份，请重新同步')
    return {'origin': origin, 'fid': fid, 'report_id': report_id}


def _file_url(value, origin):
    value = str(value or '').strip()
    if not value or '\\' in value or any(ord(char) < 32 for char in value):
        return ''
    if value.startswith(('https://', 'http://')):
        try:
            parsed = urlsplit(value)
            return value if parsed.hostname and not parsed.username and not parsed.password else ''
        except ValueError:
            return ''
    if ':' in value or value.startswith('//') or '..' in value.split('/'):
        return ''
    return origin + '/lab/fileUpload/' + value.lstrip('/')


def _files(raw, origin, role):
    """Normalize only the verified current-file shape, not submission history."""
    if raw in (None, ''):
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raise ValueError('附件信息格式无法识别') from None
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError('附件信息格式无法识别')
    result = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError('附件信息格式无法识别')
        url = _file_url(item.get('filePath'), origin)
        if not url:
            raise ValueError('附件缺少可打开的地址')
        entry = {'name': str(item.get('fileName') or '附件'), 'url': url, 'role': role}
        preview = _file_url(item.get('filePreview'), origin)
        if preview:
            entry['preview_url'] = preview
        if isinstance(item.get('fileSize'), (int, float)):
            entry['size'] = item['fileSize']
        result.append(entry)
    return result


def _office_form_schema(context, edit_url, *, origin=''):
    """Fetch live office.chaoxing.com form schema and layoutInfo for type=1 reports."""
    if not edit_url or not edit_url.startswith(('http://', 'https://')):
        return None
    parsed = urlsplit(edit_url)
    if 'office.chaoxing.com' not in (parsed.hostname or '').lower():
        return None
    q_pairs = parse_qs(parsed.query, keep_blank_values=True)
    flat_qs = {k: v[0] for k, v in q_pairs.items() if v}
    headers = {'Accept': 'application/json', 'Referer': edit_url}
    if '/fore/preview' in parsed.path.lower():
        api_url = 'https://office.chaoxing.com/data/apps/forms/fore/form/info/preview?' + urlencode(flat_qs)
        resp = context.request.get(api_url, headers=headers, timeout=10000, fail_on_status_code=False)
        try:
            payload = resp.json() if resp.status == 200 else {}
        finally:
            dispose_response(resp)
        data = (payload or {}).get('data') or {}
        form_data = (data.get('formsUser') or {}).get('formData')
        layout_info = (data.get('forms') or {}).get('layoutInfo')
        if isinstance(form_data, list):
            return {'items': form_data, 'layout_info': layout_info if isinstance(layout_info, dict) else None}
        return None
    if '/fore/apply' in parsed.path.lower():
        if 'id' in flat_qs and 'formId' not in flat_qs:
            flat_qs['formId'] = flat_qs['id']
        api_url = 'https://office.chaoxing.com/data/web/apps/forms/fore/user/info?' + urlencode(flat_qs)
        resp = context.request.get(api_url, headers=headers, timeout=10000, fail_on_status_code=False)
        try:
            payload = resp.json() if resp.status == 200 else {}
        finally:
            dispose_response(resp)
        forms = ((payload or {}).get('data') or {}).get('forms') or {}
        form_cfg = forms.get('formConfig')
        layout_info = forms.get('layoutInfo')
        if isinstance(form_cfg, list):
            return {'items': form_cfg, 'layout_info': layout_info if isinstance(layout_info, dict) else None}
        return None
    return None


def _office_form_config(context, edit_url, *, origin=''):
    """Backward-compatible wrapper returning formConfig / formData list."""
    schema = _office_form_schema(context, edit_url, origin=origin)
    return schema.get('items') if isinstance(schema, dict) else None


def _parse_field_config_fallback(raw_fields):
    """Parse getFormFieldsByReportId.fieldConfig JSON string as fallback."""
    if not isinstance(raw_fields, dict):
        return []
    fc = raw_fields.get('fieldConfig')
    if isinstance(fc, str):
        try:
            fc = json.loads(fc)
            if isinstance(fc, str):
                fc = json.loads(fc)
        except ValueError:
            return []
    return fc if isinstance(fc, list) else []


def _office_field_text_value(values):
    if isinstance(values, list):
        parts = []
        for v in values:
            if isinstance(v, dict):
                txt = v.get('content') or v.get('val') or v.get('uname') or v.get('name') or ''
                if txt and str(txt).strip():
                    parts.append(str(txt).strip())
            elif v is not None and str(v).strip():
                parts.append(str(v).strip())
        return '\n'.join(parts).strip()
    if isinstance(values, dict):
        return str(values.get('content') or values.get('val') or values.get('uname') or values.get('name') or '').strip()
    return str(values or '').strip()


def _office_field_files(values, origin, role):
    if not isinstance(values, list):
        return []
    out = []
    for v in values:
        if not isinstance(v, dict):
            continue
        name = str(v.get('name') or v.get('fileName') or '附件').strip()
        f_url = str(v.get('fileUrl') or v.get('url') or '').strip()
        if not f_url and v.get('objectId'):
            f_url = f'https://pan-yz.chaoxing.com/download/downloadfile?objectid={v["objectId"]}'
        if not f_url:
            f_url = _file_url(v.get('filePath') or v.get('path'), origin) or ''
        if not f_url:
            continue
        entry = {'name': name, 'url': f_url, 'role': role}
        if v.get('byteSize') not in (None, ''):
            try:
                entry['size'] = int(v['byteSize'])
            except (TypeError, ValueError):
                pass
        if v.get('objectId'):
            entry['object_id'] = str(v['objectId'])
        out.append(entry)
    return out


def _build_type1_form_bundle(report_id, details, form_items, defaults, fill_form_data, origin, *, layout_info=None):
    """Convert office.chaoxing.com / fieldConfig schema into instructions, attachments, questions & form_layout."""
    default_by_alias = {}
    default_by_id = {}
    if isinstance(defaults, list):
        for d in defaults:
            if isinstance(d, dict):
                if d.get('alias'):
                    default_by_alias[str(d['alias'])] = d
                if d.get('id') is not None:
                    default_by_id[str(d['id'])] = d
    saved_by_id = {}
    if isinstance(fill_form_data, dict):
        stu_ans = fill_form_data.get('studentAnswer') or fill_form_data
        fd = stu_ans.get('formData') if isinstance(stu_ans, dict) else None
        if isinstance(fd, list):
            for s in fd:
                if isinstance(s, dict) and s.get('id') is not None:
                    saved_by_id[str(s['id'])] = s

    instr_text_parts = []
    instr_html_parts = []
    rollback = str(details.get('rollback_reason') or '').strip()
    if str(details.get('status_code')) == '5' and rollback:
        instr_text_parts.append(f'退回重做原因：{rollback}')
        instr_html_parts.append(f'<p><strong>退回重做原因：</strong>{html.escape(rollback)}</p>')

    teacher_attachments = []
    student_attachments = []
    questions = []
    form_fields_summary = []
    node_by_id = {}
    ordered_visible_ids = []
    field_styles = (layout_info.get('formConfigFieldStyle') or {}) if isinstance(layout_info, dict) else {}

    for item in form_items or []:
        if not isinstance(item, dict):
            continue
        fid_num = item.get('id')
        compt = str(item.get('compt') or '').strip().lower()
        alias = str(item.get('alias') or '').strip()
        f0 = (item.get('fields') or [{}])[0] if isinstance(item.get('fields'), list) and item.get('fields') else {}
        label = str(f0.get('label') or item.get('label') or item.get('title') or alias or f'字段 {fid_num}').strip()
        editable = bool(f0.get('editable'))
        visible = f0.get('visible', True) is not False and item.get('isShow', True) is not False

        if not visible and not editable:
            continue

        # Merge saved values or precast defaults
        values = f0.get('values')
        if not values and str(fid_num) in saved_by_id:
            sf0 = (saved_by_id[str(fid_num)].get('fields') or [{}])[0]
            values = sf0.get('values')
        if not values and alias in default_by_alias:
            values = default_by_alias[alias].get('val')
        elif not values and str(fid_num) in default_by_id:
            values = default_by_id[str(fid_num)].get('val')

        form_fields_summary.append({'id': fid_num, 'alias': alias, 'label': label, 'compt': compt, 'editable': editable})
        fid_str = str(fid_num) if fid_num is not None else ''
        style_entry = field_styles.get(fid_str) if isinstance(field_styles.get(fid_str), dict) else (item.get('style') if isinstance(item.get('style'), dict) else {})
        layout_pair = style_entry.get('layout') if isinstance(style_entry.get('layout'), list) else []
        col_div = layout_pair[1] if len(layout_pair) >= 2 else 1
        cols = int(col_div) if isinstance(col_div, int) and 1 <= col_div <= 4 else 1

        if not editable:
            if compt == 'captiontext':
                tip_html = str(((f0.get('tip') or {}).get('text') or '')).strip()
                tip_plain = dom.clean_text(dom.parse(tip_html)).strip() if tip_html else ''
                if tip_plain:
                    instr_text_parts.append(tip_plain)
                    safe_tip_html = dom.safe_html(dom.parse(tip_html))
                    instr_html_parts.append(f'<div>{safe_tip_html}</div>')
                    if fid_str:
                        node_by_id[fid_str] = {'kind': 'caption', 'id': fid_str, 'html': safe_tip_html, 'text': tip_plain, 'cols': cols}
                        ordered_visible_ids.append(fid_str)
            elif compt == 'fileupload':
                files = _office_field_files(values, origin, 'teacher')
                teacher_attachments.extend(files)
                if fid_str:
                    node_by_id[fid_str] = {'kind': 'readonly_files', 'id': fid_str, 'label': label, 'files': files, 'cols': cols}
                    ordered_visible_ids.append(fid_str)
            elif compt in ('edittextarea', 'richtext', 'editinput', 'contact', 'number', 'autonumber', 'date', 'datetime'):
                txt = _office_field_text_value(values)
                if alias in ('reportName', 'ContentandRequirements', 'Assessmentcriteria') and txt:
                    instr_text_parts.append(f'{label}：{txt}')
                    instr_html_parts.append(f'<p><strong>{html.escape(label)}：</strong>{html.escape(txt)}</p>')
                if fid_str:
                    if compt in ('edittextarea', 'richtext'):
                        rich_html = dom.safe_html(dom.parse(txt)) if ('<' in txt and compt == 'richtext') else ''
                        node_by_id[fid_str] = {'kind': 'readonly_textarea', 'id': fid_str, 'label': label, 'value': txt, 'html': rich_html, 'cols': cols}
                    else:
                        node_by_id[fid_str] = {'kind': 'readonly_input', 'id': fid_str, 'compt': compt, 'label': label, 'value': txt, 'cols': cols}
                    ordered_visible_ids.append(fid_str)
            continue

        # Editable control -> convert to native assistant question
        tip_obj = f0.get('tip') if isinstance(f0.get('tip'), dict) else {}
        tip_text = dom.clean_text(dom.parse(str(tip_obj.get('text') or ''))).strip() if tip_obj.get('text') else ''
        placeholder = str(((f0.get('inputTip') or {}).get('placeholder') or '')).strip()
        existing_text = _office_field_text_value(values)
        plain_existing = dom.clean_text(dom.parse(existing_text)).strip() if (existing_text and compt in ('richtext', 'edittextarea', 'editinput')) else ''
        existing_files = _office_field_files(values, origin, 'student')
        if existing_files:
            student_attachments.extend(existing_files)

        qid = f'lab-{report_id}-f{fid_num}'
        q_desc_lines = [label]
        if tip_text:
            q_desc_lines.append(tip_text)
        elif placeholder:
            q_desc_lines.append(placeholder)
        if plain_existing:
            q_desc_lines.append(f'平台当前已保存内容：{plain_existing[:300]}')
        q_text = '\n'.join(q_desc_lines)
        q_html = '<p><strong>' + html.escape(label) + '</strong></p>'
        if tip_text:
            q_html += '<p>' + html.escape(tip_text) + '</p>'
        if plain_existing:
            q_html += '<p style="color:#666">平台当前已保存：' + html.escape(plain_existing[:300]) + '</p>'

        lab_meta = {
            'kind': 'office_form',
            'report_type': '1',
            'report_id': str(report_id),
            'field_id': str(fid_num),
            'compt': compt,
            'alias': alias,
            'label': label,
            'allow_images': compt == 'richtext',
            'max_bytes': 50 * 1024 * 1024,
        }

        if compt in ('fileupload', 'imageupload', 'imgupload'):
            is_img = 'image' in compt or 'img' in compt
            if is_img:
                lab_meta['accept'] = ['.png', '.jpg', '.jpeg', '.bmp', '.gif', '.webp']
            q_type = 'upload'
            q_item = {
                'id': qid, 'source_kind': SOURCE_KIND, 'type': q_type, 'type_code': '',
                'label': '图片上传' if is_img else dom.TYPE_LABELS['upload'],
                'text': q_text, 'html': q_html, 'options': [], 'blank_names': [], 'blank_count': 0,
            }
        elif compt in ('radiobutton', 'selectbox', 'imageradiobutton', 'checkbox', 'multiselect'):
            raw_opts = f0.get('options') or f0.get('optionList') or []
            opts = []
            for idx, opt in enumerate(raw_opts):
                if isinstance(opt, dict):
                    oval = str(opt.get('val') or opt.get('value') or opt.get('label') or idx)
                    otxt = str(opt.get('label') or opt.get('text') or oval)
                else:
                    oval = otxt = str(opt)
                opts.append({'value': oval, 'text': otxt, 'html': html.escape(otxt)})
            q_type = 'multiple' if compt in ('checkbox', 'multiselect') else 'single'
            q_item = {
                'id': qid, 'source_kind': SOURCE_KIND, 'type': q_type, 'type_code': '',
                'label': dom.TYPE_LABELS[q_type], 'text': q_text, 'html': q_html,
                'options': opts, 'blank_names': [], 'blank_count': 0,
            }
        elif compt in ('detailcombox', 'table'):
            cols = []
            for sub in (item.get('children') or f0.get('children') or []):
                if isinstance(sub, dict):
                    sf0 = (sub.get('fields') or [{}])[0] if sub.get('fields') else {}
                    clabel = str(sf0.get('label') or sub.get('label') or sub.get('alias') or f'列{len(cols)+1}').strip()
                    cols.append({'id': str(sub.get('id') or len(cols) + 1), 'label': clabel})
            if not cols:
                cols = [{'id': '1', 'label': '内容'}]
            lab_meta['columns'] = cols
            q_item = {
                'id': qid, 'source_kind': SOURCE_KIND, 'type': 'table', 'type_code': '',
                'label': '表格填写', 'text': q_text, 'html': q_html, 'columns': cols,
                'options': [], 'blank_names': [], 'blank_count': 0,
            }
        elif compt in ('editinput', 'number', 'autonumber', 'date', 'datetime'):
            q_item = {
                'id': qid, 'source_kind': SOURCE_KIND, 'type': 'blank', 'type_code': '',
                'label': dom.TYPE_LABELS['blank'], 'text': q_text, 'html': q_html,
                'options': [], 'blank_names': [f'field_{fid_num}'], 'blank_count': 1,
            }
        else:
            # richtext / edittextarea -> essay
            q_item = {
                'id': qid, 'source_kind': SOURCE_KIND, 'type': 'essay', 'type_code': '',
                'label': '报告内容' if compt == 'richtext' else dom.TYPE_LABELS['essay'],
                'text': q_text, 'html': q_html, 'options': [], 'blank_names': [], 'blank_count': 0,
            }

        sig_src = {'id': qid, 'compt': compt, 'label': label, 'alias': alias, 'type': q_item['type']}
        q_item['signature'] = hashlib.sha256(json.dumps(sig_src, sort_keys=True, separators=(',', ':')).encode()).hexdigest()[:24]
        q_item['lab_field'] = lab_meta
        questions.append(q_item)
        if fid_str:
            node_by_id[fid_str] = {
                'kind': 'question', 'id': fid_str, 'question_id': qid, 'compt': compt,
                'label': label, 'tip': tip_text or placeholder, 'cols': cols,
                'online_text': plain_existing[:300] if plain_existing else '',
                'online_files': existing_files,
            }
            ordered_visible_ids.append(fid_str)

    # Assemble original form_layout following layoutInfo.mainFieldsOrder & layoutConfig tables
    placed = set()
    tables_by_id = {}
    if isinstance(layout_info, dict):
        for tbl in layout_info.get('layoutConfig') or []:
            if not isinstance(tbl, dict) or tbl.get('compt') != 'table' or not tbl.get('id'):
                continue
            rows_out = []
            for row_cells in tbl.get('children') or []:
                if not isinstance(row_cells, list):
                    continue
                cells_out = []
                for cell in row_cells:
                    if not isinstance(cell, dict) or cell.get('isShow', True) is False:
                        continue
                    colspan = int(cell.get('colspan') or 0)
                    rowspan = int(cell.get('rowspan') or 1)
                    if colspan <= 0:
                        continue
                    cell_children = []
                    for ch in cell.get('children') or []:
                        if isinstance(ch, dict) and ch.get('id') is not None:
                            cid = str(ch['id'])
                            if cid in node_by_id:
                                cell_children.append(node_by_id[cid])
                                placed.add(cid)
                    if cell_children:
                        cells_out.append({'colspan': colspan, 'rowspan': max(1, rowspan), 'children': cell_children})
                if cells_out:
                    rows_out.append(cells_out)
            if rows_out:
                tbl_style = tbl.get('style') if isinstance(tbl.get('style'), dict) else {}
                col_widths = tbl_style.get('colWidths') if isinstance(tbl_style.get('colWidths'), list) else []
                grid_line = tbl_style.get('gridLine') if isinstance(tbl_style.get('gridLine'), dict) else {}
                tables_by_id[str(tbl['id'])] = {
                    'kind': 'table', 'id': str(tbl['id']),
                    'col_count': max(1, len(col_widths) or sum(c['colspan'] for c in rows_out[0])),
                    'bordered': bool(grid_line.get('show', 1)),
                    'rows': rows_out,
                }

    form_layout = []
    for tok in ((layout_info.get('mainFieldsOrder') or []) if isinstance(layout_info, dict) else []):
        tkey = str(tok)
        if tkey in tables_by_id:
            form_layout.append(tables_by_id[tkey])
        elif tkey in node_by_id and tkey not in placed:
            placed.add(tkey)
            form_layout.append(node_by_id[tkey])
    for fid_str in ordered_visible_ids:
        if fid_str not in placed and fid_str in node_by_id:
            placed.add(fid_str)
            form_layout.append(node_by_id[fid_str])

    return {
        'instructions_text': '\n\n'.join(instr_text_parts),
        'instructions_html': ''.join(instr_html_parts),
        'teacher_attachments': teacher_attachments,
        'student_attachments': student_attachments,
        'questions': questions,
        'form_fields': form_fields_summary,
        'form_layout': form_layout,
    }


def _upload_question(report_id, upload_type):
    if str(upload_type) == '2':
        field, accept, maximum = 'currUploadFiles', ['.pdf'], 1
        text = '请上传 PDF 格式的作业文件，仅限 1 个，文件需小于 50 MB。'
    elif str(upload_type) == '1':
        field, accept, maximum = 'uploadImages', ['.png', '.bmp', '.jpg', '.jpeg'], 0
        text = '请上传作业图片，支持 PNG、BMP、JPG、JPEG，每个文件需小于 50 MB。'
    else:
        return None
    target = {'kind': 'file', 'field': field, 'report_id': report_id,
              'accept': accept, 'max_files': maximum, 'max_bytes': 50 * 1024 * 1024}
    signature = hashlib.sha256(json.dumps(target, sort_keys=True, separators=(',', ':')).encode()).hexdigest()[:24]
    return {'id': f'lab-{report_id}-{field}', 'source_kind': SOURCE_KIND,
            'type': 'upload', 'type_code': '', 'label': dom.TYPE_LABELS['upload'],
            'text': text, 'html': '<p>' + html.escape(text) + '</p>', 'options': [],
            'blank_names': [], 'blank_count': 0, 'signature': signature, 'lab_field': target}


def _children(data, target, course_id=''):
    if not isinstance(data, dict) or not isinstance(data.get('subReports'), list):
        raise RuntimeError('组合报告列表结构无法识别，已有内容已保留')
    result = []
    for item in data['subReports']:
        if not isinstance(item, dict) or not _identifier(item.get('id')):
            raise RuntimeError('组合报告身份无法核对，已有内容已保留')
        code = str(item.get('status') if item.get('status') is not None else '')
        child_id = _identifier(item['id'])
        # Native WordSubReportDialog displays description as text, not v-html.
        # Preserve that meaning even if the teacher types HTML-looking content.
        description = str(item.get('description') or '')
        description_html = dom.safe_html(dom.parse('<p>' + html.escape(description).replace('\n', '<br>') + '</p>'))
        child = {'report_id': child_id, 'title': str(item.get('name') or ''),
                 'status': _status(code), 'status_code': code,
                 'status_label': STATUS_LABELS.get(code, ''),
                 'description_text': description, 'description_html': description_html}
        if item.get('isVirtual') in (True, 1, '1') or str(item.get('belongType')) == '1':
            child['entry_url'] = _entry(target['origin'], target['fid'], child_id, course_id,
                belong_type=item.get('belongType'), is_virtual=item.get('isVirtual') in (True, 1, '1'),
                group_mode=item.get('groupMode'))
        else:
            params = {'key': 'labTemplate/report/stuWordFill', 'reportId': child_id, 'fid': target['fid']}
            if course_id:
                params['courseId'] = course_id
            child['entry_url'] = target['origin'] + '/lab/#/redirect?' + urlencode(params)
        result.append(child)
    return result


def _form_prefill_instructions(data):
    """Read the two description fields in the native form's precast data.

    These are edittextarea values, so HTML-looking characters remain text.
    Their authorship is not exposed by this endpoint; a nonempty default does
    not verify that the teacher's full instructions have been retrieved.
    Identity defaults, answer fields and unknown components are never included.
    Both aliases must be present to distinguish an empty value from a partial
    response; an absent field cannot erase a previously read requirement.
    """
    if not isinstance(data, list):
        raise ValueError('作业要求格式无法识别')
    expected = {'ContentandRequirements': '内容与要求', 'Assessmentcriteria': '考核标准'}
    values = {}
    for item in data:
        if not isinstance(item, dict):
            raise ValueError('作业要求格式无法识别')
        alias = item.get('alias')
        if not isinstance(alias, str) or alias not in expected:
            continue
        value = item.get('val')
        if (alias in values or item.get('compt') != 'edittextarea'
                or not isinstance(value, list) or len(value) != 1
                or not isinstance(value[0], str)):
            raise ValueError('作业要求格式无法识别')
        values[alias] = value[0]
    if not values:
        return None
    if set(values) != set(expected):
        raise ValueError('作业要求字段不完整')
    text_parts, html_parts = [], []
    for alias, label in expected.items():
        value = values[alias].strip()
        if not value:
            continue
        text_parts.append(label + '\n' + value)
        markup = '<h4>' + label + '</h4><p>' + html.escape(value).replace('\n', '<br>') + '</p>'
        html_parts.append(dom.safe_html(dom.parse(markup)))
    return {'instructions_text': '\n\n'.join(text_parts), 'instructions_html': ''.join(html_parts)}


_DETAIL_TEXT_FIELDS = (
    ('experimentPurpose', '实验目的'),
    ('experimentContent', '实验内容'),
    ('requirements', '实验要求'),
    ('requirement', '实验要求'),
    ('reportDesc', '实验说明'),
    ('description', '实验说明'),
    ('content', '实验内容'),
    ('remark', '备注说明'),
)
_TEMPLATE_LIST_FIELDS = (
    'templateFiles', 'templateFile', 'templateList', 'guideFiles',
    'attachFiles', 'attachmentFiles', 'reportFiles', 'teacherFiles',
    'wordTemplate', 'stuTemplate', 'template',
)
_TEMPLATE_PATH_PAIRS = (
    ('templatePath', 'templateName'),
    ('templateUrl', 'templateName'),
    ('wordTemplatePath', 'wordTemplateName'),
)


def _extract_form_fields(data):
    """Extract full field schema from getDefaultFormData for type=1 online forms."""
    if not isinstance(data, list):
        return []
    result = []
    for item in data:
        if not isinstance(item, dict):
            continue
        alias = str(item.get('alias') or item.get('field') or item.get('name') or '').strip()
        label = str(item.get('title') or item.get('label') or item.get('fieldName') or alias).strip()
        compt = str(item.get('compt') or item.get('type') or '').strip()
        if not (alias or label):
            continue
        val = item.get('val')
        has_value = bool(val and (not isinstance(val, list) or any(str(v).strip() for v in val)))
        result.append({
            'alias': alias,
            'label': label,
            'compt': compt,
            'required': _bool_flag(item.get('required') or item.get('isRequired')),
            'has_value': has_value,
        })
    return result


def _extract_group_info(data, fill, details):
    """Extract team/group status hint for group reports (belongType=1 or isVirtual=true)."""
    is_group = str(details.get('belong_type')) == '1' or bool(details.get('is_virtual'))
    if not is_group:
        return None
    src = fill if isinstance(fill, dict) else {}
    d_src = data if isinstance(data, dict) else {}
    group_name = str(_first(src, 'groupName', 'teamName') or _first(d_src, 'groupName', 'teamName') or '').strip()
    is_leader = _bool_flag(_first(src, 'isLeader', 'leader'))
    has_group = _bool_flag(_first(src, 'hasGroup', 'joinedGroup')) or bool(group_name)
    status_code = str(details.get('status_code') or '')
    if status_code == '99' or (details.get('is_virtual') and not has_group):
        status_label = '待建组 / 需先加入或创建小组'
    elif has_group and is_leader:
        status_label = f'已成组（组长）{(" · " + group_name) if group_name else ""}'
    elif has_group:
        status_label = f'已成组{(" · " + group_name) if group_name else ""}'
    else:
        status_label = '小组报告（请确认组队状态）'
    return {
        'is_group': True,
        'is_virtual': bool(details.get('is_virtual')),
        'group_mode': details.get('group_mode'),
        'group_name': group_name,
        'is_leader': is_leader,
        'has_group': has_group,
        'status_label': status_label,
    }


def _build_compliance_card(details, compliance):
    """Build structured submission specification / scoring / makeup card."""
    card = {}
    if details.get('total_score') not in (None, ''):
        card['total_score'] = details['total_score']
    card['allow_makeup'] = bool(details.get('allow_makeup'))
    if details.get('resubmit_limit') not in (None, ''):
        card['resubmit_limit'] = details['resubmit_limit']
    if details.get('upload_type') is not None:
        card['upload_type'] = str(details['upload_type'])
    if isinstance(compliance, dict):
        for key in ('allowed_extensions', 'max_files', 'max_size', 'namingRule', 'renameName', 'requiredKeyword', 'remark'):
            if compliance.get(key) not in (None, ''):
                card[key] = compliance[key]
    return card


def _extract_detail_instructions(data, fill):
    """Extract non-empty experiment description/requirements from detail payloads."""
    text_parts, html_parts, seen = [], [], set()
    for source in (data, fill):
        if not isinstance(source, dict):
            continue
        for key, label in _DETAIL_TEXT_FIELDS:
            raw = source.get(key)
            if not isinstance(raw, str) or not raw.strip():
                continue
            parsed = dom.parse(raw)
            text = dom.clean_text(parsed).strip()
            if not text or text in seen:
                continue
            seen.add(text)
            text_parts.append(label + '\n' + text)
            body_html = dom.safe_html(parsed) if '<' in raw else '<p>' + html.escape(text).replace('\n', '<br>') + '</p>'
            html_parts.append('<h4>' + label + '</h4>' + body_html)
    if not text_parts:
        return None
    return {'instructions_text': '\n\n'.join(text_parts), 'instructions_html': ''.join(html_parts)}


def _extract_template_attachments(data, fill, origin):
    """Extract teacher/template attachments from detail payloads without failing on unknown shapes."""
    result, seen_urls = [], set()

    def add_item(raw_path, raw_name, raw_preview=None, raw_size=None):
        url = _file_url(raw_path, origin)
        if not url or url in seen_urls:
            return
        seen_urls.add(url)
        entry = {'name': str(raw_name or '实验模板').strip() or '实验模板', 'url': url, 'role': 'teacher'}
        preview = _file_url(raw_preview, origin) if raw_preview else ''
        if preview:
            entry['preview_url'] = preview
        if isinstance(raw_size, (int, float)):
            entry['size'] = raw_size
        result.append(entry)

    for source in (data, fill):
        if not isinstance(source, dict):
            continue
        for key in _TEMPLATE_LIST_FIELDS:
            raw = source.get(key)
            if not raw:
                continue
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw)
                except ValueError:
                    continue
            items = [raw] if isinstance(raw, dict) else raw if isinstance(raw, list) else []
            for item in items:
                if isinstance(item, dict):
                    add_item(_first(item, 'filePath', 'path', 'url', 'fileUrl'),
                             _first(item, 'fileName', 'name', 'title'),
                             item.get('filePreview'), item.get('fileSize'))
        for path_key, name_key in _TEMPLATE_PATH_PAIRS:
            raw_path = source.get(path_key)
            if isinstance(raw_path, str) and raw_path.strip():
                add_item(raw_path, source.get(name_key))
    return result


def read_report(context, record):
    """Return current metadata and genuine fields, without mutating cached content.

    Form and WPS fields need their own verified identity mapping. They are not
    converted to fictional essays; type 2's native upload control is known.
    """
    target = _record_target(record)
    concurrent = http_pool.supports_concurrency(context)
    hint_details = record.get('lab_report') or {}
    hint_type = str(hint_details.get('type') or '')
    hint_bind = _identifier(hint_details.get('bind_form_id')) if hint_type == '1' else ''
    hint_fill = _identifier(hint_details.get('fill_id')) if hint_type == '1' else ''
    hint_edit_url = str(hint_details.get('edit_form_url') or '').strip() if hint_type == '1' else ''
    f_pre_ff = f_pre_ffd = f_pre_eu = f_pre_office = None
    if concurrent:
        with ThreadPoolExecutor(max_workers=6) as pool:
            f_report = pool.submit(_get, context, target['origin'], 'report', {'id': target['report_id'], 'deptId': target['fid']})
            f_fill = pool.submit(_get, context, target['origin'], 'fill', {'reportId': target['report_id'], 'deptId': target['fid']})
            f_instr = (
                pool.submit(_get, context, target['origin'], 'instructions', {
                    'reportId': target['report_id'], 'deptId': target['fid'], 'isTemplateAnswer': 'false'})
                if hint_type in {'1', '2'} else None
            )
            f_child = (
                pool.submit(_get, context, target['origin'], 'children', {'reportId': target['report_id'], 'deptId': target['fid']})
                if hint_type == '3' else None
            )
            if hint_type == '1' and hint_bind:
                def _pre_ff():
                    try:
                        return _get(context, target['origin'], 'form_fields', {'reportId': target['report_id'], 'deptId': target['fid']})
                    except Exception:
                        return None
                def _pre_ffd():
                    try:
                        return _get(context, target['origin'], 'fill_form_data', {'fillId': hint_fill, 'deptId': target['fid']})
                    except Exception:
                        return None
                def _pre_eu():
                    try:
                        res = _get(context, target['origin'], 'edit_form', {
                            'formId': hint_bind, 'fillId': hint_fill or 0, 'deptId': target['fid'],
                        })
                        if isinstance(res, str):
                            return res.strip()
                        if isinstance(res, dict) and res.get('url'):
                            return str(res['url']).strip()
                    except Exception:
                        return ''
                    return ''
                def _pre_office():
                    try:
                        return _office_form_schema(context, hint_edit_url, origin=target['origin'])
                    except Exception:
                        return None
                f_pre_ff = pool.submit(_pre_ff)
                f_pre_ffd = pool.submit(_pre_ffd) if hint_fill else None
                f_pre_eu = pool.submit(_pre_eu) if not hint_edit_url else None
                f_pre_office = pool.submit(_pre_office) if hint_edit_url else None
            data = f_report.result()
            if not isinstance(data, dict):
                raise RuntimeError('作业详情结构无法识别，已有内容已保留')
            reported_id = _first(data, 'reportId', 'id')
            if reported_id is not None and str(reported_id) != target['report_id']:
                raise RuntimeError('作业详情身份不一致，已有内容已保留')
            reported_fid = _first(data, 'fid', 'deptId')
            if reported_fid is not None and str(reported_fid) != target['fid']:
                raise RuntimeError('作业所属学校不一致，已有内容已保留')
            fill = f_fill.result()
    else:
        f_instr = f_child = None
        data = _get(context, target['origin'], 'report', {'id': target['report_id'], 'deptId': target['fid']})
        if not isinstance(data, dict):
            raise RuntimeError('作业详情结构无法识别，已有内容已保留')
        reported_id = _first(data, 'reportId', 'id')
        if reported_id is not None and str(reported_id) != target['report_id']:
            raise RuntimeError('作业详情身份不一致，已有内容已保留')
        reported_fid = _first(data, 'fid', 'deptId')
        if reported_fid is not None and str(reported_fid) != target['fid']:
            raise RuntimeError('作业所属学校不一致，已有内容已保留')
        fill = _get(context, target['origin'], 'fill', {'reportId': target['report_id'], 'deptId': target['fid']})
    if not isinstance(fill, dict):
        raise RuntimeError('当前作答信息无法识别，已有内容已保留')
    data = _strip_privacy(data)
    fill = _strip_privacy(fill)
    if fill.get('reportId') is not None and str(fill['reportId']) != target['report_id']:
        raise RuntimeError('当前作答身份不一致，已有内容已保留')
    row = dict(data, reportId=target['report_id'])
    row.setdefault('reportName', data.get('name') or record.get('title'))
    # Detail and list endpoints use different names for the same boundaries.
    has_end = 'endTime' in data or 'reportEndTime' in data
    has_start = 'startTime' in data or 'reportStartTime' in data
    if 'endTime' in data and 'reportEndTime' not in row:
        row['reportEndTime'] = data['endTime']
    elif not has_end and record.get('deadline_kind') == 'known' and record.get('deadline'):
        row['reportEndTime'] = record['deadline']
    if 'startTime' in data and 'reportStartTime' not in row:
        row['reportStartTime'] = data['startTime']
    elif not has_start and record.get('start'):
        row['reportStartTime'] = record['start']
    if fill.get('status') is not None:
        row['status'] = fill['status']
    if fill.get('rollbackReason') and not row.get('rollbackReason'):
        row['rollbackReason'] = fill['rollbackReason']
    candidate = candidate_from_row(row, target['origin'], target['fid'])
    if not candidate:
        raise RuntimeError('作业详情缺少必要字段，已有内容已保留')
    # A detail endpoint may omit fields available on the list. Absence is not an
    # instruction to clear a previously verified deadline or current state.
    if not has_end or candidate['deadline_kind'] == 'unknown':
        for field in ('deadline', 'deadline_kind', 'deadline_source'):
            candidate.pop(field, None)
    if row.get('status') is None:
        candidate.pop('status', None)
        candidate.pop('status_checked_at', None)
    for field in ('course', 'start', 'published_at'):
        if not candidate.get(field):
            candidate.pop(field, None)
    details = dict(record.get('lab_report') or {})
    has_policy_flag = ('isReportSupplementarySubmit' in data or 'isSupplementarySubmit' in data)
    prev_allow_makeup = details.get('allow_makeup')
    details.update({key: value for key, value in candidate['lab_report'].items() if value not in (None, '')})
    if not has_policy_flag and prev_allow_makeup is not None:
        details['allow_makeup'] = prev_allow_makeup
        if prev_allow_makeup and candidate.get('lifecycle_status') == 'closed_unsubmitted':
            candidate['lifecycle_status'] = 'overdue_open'
            candidate['availability'] = 'overdue_open'
            candidate['status_label'] = '已过期，可补交'
            candidate['submission_note'] = '已过期，可补交'
    if 'isSupplementarySubmit' in fill:
        # Student's own submission marker; never overwrite the policy field allow_makeup.
        details['student_supplementary_submit'] = _bool_flag(fill.get('isSupplementarySubmit'))
    compliance = _extract_compliance(fill, data)
    if compliance:
        details['compliance'] = compliance
    if data.get('uploadType') is not None:
        details['upload_type'] = data['uploadType']
    details['read_at'] = candidate['metadata_checked_at']
    # Reading an upload widget or child summaries is not a claim that a teacher's
    # experiment instructions, Word template, or external form have been read.
    details['requirements_verified'] = False
    candidate['lab_report'] = details
    candidate['entry_url'] = _entry(target['origin'], target['fid'], target['report_id'], details.get('course_id', ''),
                                    belong_type=details.get('belong_type'), is_virtual=details.get('is_virtual'),
                                    group_mode=details.get('group_mode'), report_type=details.get('type'))
    candidate['answer_url'] = candidate['entry_url']
    warnings = []
    type1_bundle = None
    if str(details.get('type')) == '1':
        bind_form_id = _identifier(data.get('bindFormId') or fill.get('bindFormId') or details.get('bind_form_id'))
        fill_id = _identifier(fill.get('id') or fill.get('fillId') or details.get('fill_id'))
        if bind_form_id:
            details['bind_form_id'] = bind_form_id
        if fill_id:
            details['fill_id'] = fill_id
        raw_fields_cfg = []
        fill_form_data = None
        edit_url = ''
        office_items = None
        office_layout_info = None
        defaults = None
        try:
            if f_instr is not None:
                defaults = f_instr.result()
        except Exception:
            defaults = None

        def _safe_form_fields():
            try:
                return _get(context, target['origin'], 'form_fields', {'reportId': target['report_id'], 'deptId': target['fid']})
            except Exception:
                return None

        def _safe_fill_form_data():
            if not fill_id:
                return None
            try:
                return _get(context, target['origin'], 'fill_form_data', {'fillId': fill_id, 'deptId': target['fid']})
            except Exception:
                return None

        def _safe_edit_url():
            if not bind_form_id:
                return ''
            try:
                res = _get(context, target['origin'], 'edit_form', {
                    'formId': bind_form_id, 'fillId': fill_id or 0, 'deptId': target['fid'],
                })
                if isinstance(res, str):
                    return res.strip()
                if isinstance(res, dict) and res.get('url'):
                    return str(res['url']).strip()
            except Exception:
                return ''
            return ''

        if bind_form_id and concurrent:
            reuse_bind = (bind_form_id == hint_bind)
            reuse_fill = (fill_id == hint_fill)
            need_ff = not (reuse_bind and f_pre_ff is not None)
            need_ffd = bool(fill_id) and not (reuse_fill and f_pre_ffd is not None)
            need_eu = not (reuse_bind and reuse_fill and (hint_edit_url or f_pre_eu is not None))
            if defaults is None or need_ff or need_ffd or need_eu:
                with ThreadPoolExecutor(max_workers=4) as pool:
                    f_defaults = pool.submit(_get, context, target['origin'], 'instructions', {
                        'reportId': target['report_id'], 'deptId': target['fid'], 'isTemplateAnswer': 'false'}) if defaults is None else None
                    f_ff = pool.submit(_safe_form_fields) if need_ff else f_pre_ff
                    f_ffd = pool.submit(_safe_fill_form_data) if need_ffd else f_pre_ffd
                    f_eu = pool.submit(_safe_edit_url) if need_eu else f_pre_eu
                    if f_defaults is not None:
                        try:
                            defaults = f_defaults.result()
                        except Exception:
                            pass
                    raw_fields_resp = f_ff.result() if f_ff is not None else None
                    fill_form_data = f_ffd.result() if f_ffd is not None else None
                    edit_url = f_eu.result() if f_eu is not None else hint_edit_url
            else:
                raw_fields_resp = f_pre_ff.result() if f_pre_ff is not None else None
                fill_form_data = f_pre_ffd.result() if f_pre_ffd is not None else None
                edit_url = hint_edit_url or (f_pre_eu.result() if f_pre_eu is not None else '')
        else:
            if defaults is None:
                try:
                    defaults = _get(context, target['origin'], 'instructions', {
                        'reportId': target['report_id'], 'deptId': target['fid'], 'isTemplateAnswer': 'false'})
                except Exception:
                    pass
            if bind_form_id:
                raw_fields_resp = _safe_form_fields()
                fill_form_data = _safe_fill_form_data()
                edit_url = _safe_edit_url()
            else:
                raw_fields_resp = None
                fill_form_data = None
                edit_url = ''

        if edit_url:
            details['edit_form_url'] = edit_url
            office_schema = None
            if f_pre_office is not None and edit_url == hint_edit_url:
                try:
                    office_schema = f_pre_office.result()
                except Exception:
                    office_schema = None
            if office_schema is None:
                try:
                    office_schema = _office_form_schema(context, edit_url, origin=target['origin'])
                except Exception:
                    office_schema = None
            if isinstance(office_schema, dict):
                office_items = office_schema.get('items')
                office_layout_info = office_schema.get('layout_info')
            elif isinstance(office_schema, list):
                office_items = office_schema
        if not office_items:
            raw_fields_cfg = _parse_field_config_fallback(raw_fields_resp)
        schema_items = office_items if office_items else raw_fields_cfg
        if defaults is not None:
            try:
                form_fields = _extract_form_fields(defaults)
                if form_fields:
                    details['form_fields'] = form_fields
                    candidate['form_fields'] = form_fields
                instructions = _form_prefill_instructions(defaults)
                if instructions is not None:
                    details['instructions_source'] = 'form_prefill'
                    details['instructions_read_at'] = details['read_at']
                    candidate.update(instructions)
                    if not instructions['instructions_text'] and not schema_items:
                        warnings.append('表单预填说明为空，具体作业要求请在原网页或课程资料中核对')
                elif record.get('instructions_text') or record.get('instructions_html'):
                    warnings.append('表单预填说明尚未返回，已保留上次读取的说明，请在原网页核对')
            except (RuntimeError, ValueError):
                warnings.append('表单预填说明尚未更新，已保留上次读取的说明，请在原网页核对')
        if schema_items:
            type1_bundle = _build_type1_form_bundle(
                target['report_id'], details, schema_items, defaults, fill_form_data,
                target['origin'], layout_info=office_layout_info,
            )
            if type1_bundle['form_fields']:
                details['form_fields'] = type1_bundle['form_fields']
                candidate['form_fields'] = type1_bundle['form_fields']
            if type1_bundle.get('form_layout'):
                details['form_layout'] = type1_bundle['form_layout']
                candidate['form_layout'] = type1_bundle['form_layout']
            if type1_bundle['instructions_text']:
                details['instructions_source'] = 'office_form'
                details['instructions_read_at'] = details['read_at']
                details['requirements_verified'] = True
                candidate['instructions_text'] = type1_bundle['instructions_text']
                candidate['instructions_html'] = type1_bundle['instructions_html']
            if type1_bundle['teacher_attachments']:
                candidate['attachments'] = list(candidate.get('attachments') or []) + type1_bundle['teacher_attachments']
    elif str(details.get('type')) == '2':
        try:
            defaults = f_instr.result() if f_instr is not None else _get(context, target['origin'], 'instructions', {
                'reportId': target['report_id'], 'deptId': target['fid'], 'isTemplateAnswer': 'false'})
            form_fields = _extract_form_fields(defaults)
            if form_fields:
                details['form_fields'] = form_fields
                candidate['form_fields'] = form_fields
            instructions = _form_prefill_instructions(defaults)
            if instructions is not None:
                details['instructions_source'] = 'form_prefill'
                details['instructions_read_at'] = details['read_at']
                candidate.update(instructions)
                if not instructions['instructions_text']:
                    warnings.append('表单预填说明为空，具体作业要求请在原网页或课程资料中核对')
            elif record.get('instructions_text') or record.get('instructions_html'):
                warnings.append('表单预填说明尚未返回，已保留上次读取的说明，请在原网页核对')
        except (RuntimeError, ValueError):
            warnings.append('表单预填说明尚未更新，已保留上次读取的说明，请在原网页核对')
    if not candidate.get('instructions_text'):
        detail_instructions = _extract_detail_instructions(data, fill)
        if detail_instructions is not None:
            details['instructions_source'] = 'report_detail'
            details['instructions_read_at'] = details['read_at']
            candidate.update(detail_instructions)
            details['requirements_verified'] = True
    template_files = _extract_template_attachments(data, fill, target['origin'])
    if template_files:
        candidate['attachments'] = template_files
    details['attachments_verified'] = True
    if str(details.get('type')) == '1' and type1_bundle is not None:
        details['student_attachments'] = list(type1_bundle.get('student_attachments') or [])
        if 'correctionFiles' in fill:
            try:
                details['review_attachments'] = _files(fill['correctionFiles'], target['origin'], 'review')
            except ValueError as exc:
                warnings.append(str(exc) + '，已保留上次读取的附件')
    else:
        required_file_field = {'1': 'uploadImages', '2': 'currUploadFiles'}.get(str(details.get('upload_type'))) \
            if str(details.get('type')) == '2' else None
        for name, keys, role in [('student_attachments', ('currUploadFiles', 'uploadImages'), 'student'),
                                 ('review_attachments', ('correctionFiles',), 'review')]:
            present = [key for key in keys if key in fill]
            if name == 'student_attachments' and (not present or (required_file_field and required_file_field not in fill)):
                # A partial status response is not proof that the upload control is
                # empty. Preserve its snapshot and refuse a potentially destructive
                # fill until the current control's field is explicitly returned.
                details['attachments_verified'] = False
                warnings.append('当前已上传文件尚未核实，已保留上次读取的附件，请刷新后再填入')
                continue
            if name == 'review_attachments' and not present:
                if details.get(name):
                    warnings.append('批阅附件尚未更新，已保留上次读取的附件')
                continue
            try:
                details[name] = [file for key in present for file in _files(fill[key], target['origin'], role)]
            except ValueError as exc:
                # Keep the previous attachment list when one part cannot be decoded.
                warnings.append(str(exc) + '，已保留上次读取的附件')
                if name == 'student_attachments':
                    details['attachments_verified'] = False
    if str(details.get('type')) == '3':
        sub = f_child.result() if f_child is not None else _get(context, target['origin'], 'children', {'reportId': target['report_id'], 'deptId': target['fid']})
        details['child_reports'] = _children(sub, target, details.get('course_id', ''))
        if template_files:
            details['word_template'] = template_files
    group_info = _extract_group_info(data, fill, details)
    if group_info:
        details['group_info'] = group_info
        candidate['group_info'] = group_info
    compliance_card = _build_compliance_card(details, compliance)
    if compliance_card:
        candidate['compliance_card'] = compliance_card
    question = _upload_question(target['report_id'], details.get('upload_type')) if str(details.get('type')) == '2' else None
    if question:
        candidate.update(questions=[question], question_count=1, requirements=question['text'],
                         content_complete=True, content_status='ready',
                         content_last_read=details['read_at'], content_entry_checked=candidate['entry_url'])
        if not details['requirements_verified']:
            warnings.append('已识别上传字段；具体实验要求和模板请在原网页核对')
    elif str(details.get('type')) == '1' and type1_bundle and type1_bundle.get('questions'):
        qs = type1_bundle['questions']
        req_text = type1_bundle.get('instructions_text') or '\n\n'.join(q['text'] for q in qs)
        candidate.update(questions=qs, question_count=len(qs), requirements=req_text,
                         content_complete=True, content_status='ready',
                         content_last_read=details['read_at'], content_entry_checked=candidate['entry_url'])
    elif str(details.get('type')) == '1' and details.get('form_fields'):
        candidate['content_status'] = '已读取在线表单字段列表，请前往学习通填写并提交'
        candidate['content_last_read'] = details['read_at']
    else:
        warnings.append('已读取子项说明和状态；Word 正文与模板请在原网页核对和填写' if str(details.get('type')) == '3'
                        else '原网页的作答字段尚未识别，请打开原网页完成，已有内容已保留')
        candidate['content_status'] = warnings[-1]
    candidate['content_warnings'] = warnings
    return candidate


def read_report_extras(context, record, *, docs_dir=None):
    """Non-blocking extended reads: type=1 edit_form URL and cross-module course materials."""
    patch = {}
    details = dict(record.get('lab_report') or {})
    target_ok = identity(details.get('origin'), details.get('fid'), details.get('report_id'))
    if target_ok and str(details.get('type')) == '1' and not details.get('edit_form_url'):
        bind_form_id = _identifier(details.get('bind_form_id'))
        fill_id = _identifier(details.get('fill_id'))
        params = {'formId': bind_form_id, 'fillId': fill_id or 0, 'deptId': details['fid']} if bind_form_id else {
            'reportId': details['report_id'], 'deptId': details['fid']}
        try:
            edit_form = _get(context, details['origin'], 'edit_form', params)
            if isinstance(edit_form, str) and edit_form.strip():
                details['edit_form_url'] = edit_form.strip()
                patch['lab_report'] = details
            elif isinstance(edit_form, dict) and edit_form.get('url'):
                details['edit_form_url'] = str(edit_form['url']).strip()
                patch['lab_report'] = details
        except Exception:
            pass
    try:
        import homework_lab_courses as lab_courses
        mat_info = lab_courses.match_course_materials(context, record, docs_dir=docs_dir)
        if isinstance(mat_info, dict):
            for key in ('primary_material', 'course_materials', 'checked_paths'):
                if mat_info.get(key):
                    patch[key] = mat_info[key]
    except Exception:
        pass
    return patch


_DEFAULT_READ_REPORT_EXTRAS = read_report_extras
