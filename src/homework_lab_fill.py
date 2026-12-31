"""Fill verified native upload fields, leaving platform save/submit to the user.

The platform's own file control performs the upload.  This module never posts
answers, calls report mutation endpoints, or clicks save/submit.  Merely opening
the user-requested editor may run the platform's normal viewed-state handlers.
"""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import html as html_lib
import json
import mimetypes
from pathlib import Path
import time
from urllib.parse import parse_qs, urlsplit

import homework_lab as lab
import homework_runtime as runtime
import homework_school as school


_FIELDS = {
    'currUploadFiles': ('上传报告', {'.pdf'}, 1),
    'uploadImages': ('上传多张图片', {'.png', '.bmp', '.jpg', '.jpeg'}, 0),
}
_MAX_BYTES = 50 * 1024 * 1024


def entry_url(record):
    target = lab._record_target(record)
    details = record.get('lab_report') or {}
    return lab._entry(target['origin'], target['fid'], target['report_id'], details.get('course_id', ''),
                      belong_type=details.get('belong_type'), is_virtual=details.get('is_virtual', False),
                      group_mode=details.get('group_mode'), report_type=details.get('type'))


def authenticated_record(context, record):
    """Use the official SSO result without changing the persisted identity."""
    from homework_lab_auth import ensure_session
    target = lab._record_target(record)
    origin = ensure_session(context, target['origin'], target['fid'])
    actual = dict(target, origin=origin)
    if lab.identity(**actual) != lab.identity(**target):
        raise RuntimeError('作业登录身份无法核实，请重新登录')
    return dict(record, lab_report=dict(record.get('lab_report') or {}, origin=origin))


def _page_matches(record, url):
    try:
        target = lab._record_target(record)
        parsed = urlsplit(url)
        route, _, query = parsed.fragment.partition('?')
        params = {k.lower(): values[0] for k, values in parse_qs(query).items() if len(values) == 1}
        if lab.trusted_origin(url) != target['origin'] or parsed.path.rstrip('/') != '/lab':
            return False
        if route == '/redirect':
            if params.get('key') != 'labTemplate/report/fill':
                return False
        elif route != '/admin/labTemplate/report/fill':
            return False
        course = str((record.get('lab_report') or {}).get('course_id') or '')
        return (params.get('reportid') == target['report_id'] and params.get('fid') == target['fid']
                and (not course or params.get('courseid') == course))
    except (ValueError, TypeError):
        return False


def _supported(record):
    details = record.get('lab_report') or {}
    return (record.get('source_kind') == lab.SOURCE_KIND
            and str(details.get('type')) in {'1', '2'}
            and str(details.get('belong_type', details.get('belongType', '0'))) != '1'
            and not details.get('is_virtual')
            and not details.get('child_reports'))


def _fresh_reason(patch):
    from homework_fill import _deadline_reason
    details = patch.get('lab_report') or {}
    is_redo = str(details.get('status_code') or '') == '5' or patch.get('lifecycle_status') == 'redo'
    if (patch.get('status') != 'pending' and not is_redo) or patch.get('content_complete') is not True or not patch.get('questions'):
        return '当前作业状态或填写要求无法核实，请在原网页检查。'
    if details.get('attachments_verified') is False:
        return '当前作业附件状态尚未完整核实，请在原网页检查。'
    # A missing live deadline must not silently inherit an old cached date.
    return _deadline_reason(patch)


def _field_root(page, field):
    label, accepted, _ = _FIELDS[field]
    candidates = page.locator('.el-form-item')
    matches = []
    for index in range(candidates.count()):
        root = candidates.nth(index)
        labels = root.locator('.el-form-item__label')
        picker = root.locator('input[type="file"][name="files"]')
        if labels.count() != 1 or labels.inner_text().strip().rstrip('：:') != label or not root.is_visible():
            continue
        if picker.count() != 1 or picker.is_disabled():
            continue
        accept = {value.strip().lower() for value in (picker.get_attribute('accept') or '').split(',') if value.strip()}
        if accept == accepted:
            matches.append((root, picker))
    return matches[0] if len(matches) == 1 else (None, None)


def _uploaded(root, names, paths, image):
    """Require successful native UI rows, never just a populated file input."""
    items = root.locator('.el-upload-list__item')
    if items.count() != len(names):
        return False
    actual_names, actual_paths = [], []
    for index in range(items.count()):
        item = items.nth(index)
        if 'is-success' not in (item.get_attribute('class') or '').split():
            return False
        if image:
            thumbnails = item.locator('img.el-upload-list__item-thumbnail')
            if thumbnails.count() != 1:
                return False
            actual_paths.append(thumbnails.get_attribute('src') or '')
        else:
            label = item.locator('.el-upload-list__item-name')
            if label.count() != 1:
                return False
            actual_names.append(label.inner_text().strip())
    if not image:
        return Counter(actual_names) == Counter(names)
    # Picture cards do not render a filename. Match their final remote image
    # URLs against this operation's successful native upload responses instead.
    return (len(paths) == len(names) and len(set(paths)) == len(paths)
            and Counter(actual_paths) == Counter(paths))


def fill_page(page, record, questions, answers, localfiles=None, timeout=30):
    """Fill a freshly verified record; usable with synthetic browser fixtures."""
    from homework_fill import _deadline_reason
    result = {'filled': [], 'skipped': []}
    reason = _deadline_reason(record)
    if not _page_matches(record, page.url):
        reason = '作业网页身份无法核实，未填入'
    elif not _supported(record):
        reason = '当前网页填写方式尚未验证，请在原网页完成'
    elif (record.get('lab_report') or {}).get('attachments_verified') is False:
        reason = '当前网页附件状态无法核实，请在原网页检查'
    elif (record.get('lab_report') or {}).get('student_attachments'):
        # The native page can render its empty picker before its asynchronous
        # saved-answer request finishes. The fresh server read also guards this
        # interval, so an existing attachment is never replaced during loading.
        reason = '网页已有附件，未覆盖，请在原网页核对'
    if reason:
        result['skipped'].append({'id': '', 'reason': reason})
        return result
    ids = [str(question.get('id', '')) for question in questions]
    if len(ids) != len(set(ids)):
        result['skipped'].append({'id': '', 'reason': '题目编号重复，已停止填入'})
        return result
    by_id = dict(zip(ids, questions))
    localfiles = localfiles or {}
    for qid, saved in answers.items():
        qid = str(qid)
        question = by_id.get(qid)
        mapping = question.get('lab_field', {}) if question else {}
        field = mapping.get('field')
        reason = None
        if (not isinstance(saved, dict) or not question or not question.get('signature')
                or saved.get('signature') != question.get('signature')):
            reason = '题目或上传要求发生变化，请重新核对答案'
        elif (question.get('type') != 'upload' or mapping.get('kind') != 'file' or field not in _FIELDS
              or str(mapping.get('report_id')) != str(record['lab_report']['report_id'])):
            reason = '未识别到可核对的附件位置，请在原网页上传'
        elif not saved.get('files'):
            reason = '尚未添加答案附件，请在原网页完成'
        if reason:
            result['skipped'].append({'id': qid, 'reason': reason})
            continue
        try:
            files = saved['files']
            local = localfiles.get(qid, saved.get('_local_files', []))
            _, extensions, limit = _FIELDS[field]
            names = [str(item.get('name') or '') for item in files]
            paths = [Path(item['path']) for item in local]
            if len(paths) != len(files) or not all(path.is_file() for path in paths):
                reason = '本机附件不可用，请重新添加附件'
            elif limit and len(files) > limit:
                reason = '网页只接受一个答案附件，请先核对'
            elif any(Path(name).suffix.lower() not in extensions for name in names):
                reason = '附件格式与网页要求不一致，请先核对'
            elif any(path.stat().st_size >= _MAX_BYTES for path in paths):
                reason = '附件必须小于 50 MB，请先核对'
            root, picker = _field_root(page, field)
            if not reason and root is None:
                reason = '未找到唯一可用的附件控件，请在原网页上传'
            if not reason and (root.locator('.el-upload-list__item').count() or picker.evaluate('e => e.files.length')):
                reason = '网页已有附件，未覆盖，请在原网页核对'
            if not reason:
                uploaded_paths = []
                origin = record['lab_report']['origin']
                endpoint = '/lab/api/base/upload/' + ('multiFile' if field == 'uploadImages' else 'multiFileToYunPan')

                def response_received(response):
                    try:
                        parsed = urlsplit(response.url)
                        if (lab.trusted_origin(response.url) != origin or parsed.path != endpoint
                                or response.request.method != 'POST' or not response.ok):
                            return
                        data = response.json()
                        for item in data.get('data', []) if isinstance(data, dict) else []:
                            value = item.get('path') if isinstance(item, dict) else None
                            if isinstance(value, str) and value:
                                uploaded_paths.append(value if value.startswith(('https://', 'http://'))
                                                      else origin + '/lab/fileUpload/' + value)
                    except Exception:
                        pass

                page.on('response', response_received)
                try:
                    payloads = [{'name': name, 'mimeType': mimetypes.guess_type(name)[0] or 'application/octet-stream',
                                 'buffer': path.read_bytes()} for name, path in zip(names, paths)]
                    picker.set_input_files(payloads)
                    deadline = time.monotonic() + timeout
                    while not _uploaded(root, names, uploaded_paths, field == 'uploadImages'):
                        if time.monotonic() >= deadline:
                            reason = '附件上传尚未确认成功，请在原网页检查；未重复上传'
                            break
                        page.wait_for_timeout(100)
                finally:
                    page.remove_listener('response', response_received)
        except Exception as exc:
            reason = '附件控件操作失败（' + type(exc).__name__ + '），请在原网页检查'
        if reason:
            result['skipped'].append({'id': qid, 'reason': reason})
        else:
            result['filled'].append(qid)
    return result


def open_assignment(key):
    """Open the original page after SSO; caller owns browser_operation's lock.

    Import the saved session through the same verified dedicated CDP context
    as filling. No report detail, draft, or form field is read or written here.
    close_context only disconnects this externally owned browser connection.
    """
    import homework_fill as standard
    from playwright.sync_api import sync_playwright
    backend = standard._backend()
    record = standard._record(key)
    lab._record_target(record)
    backend.ensure_chrome(app=False)
    with sync_playwright() as playwright:
        context = None
        try:
            context = standard._open_fill_context(playwright, backend)
            try:
                authenticated = authenticated_record(context, record)
            except Exception as exc:
                if 'LOGIN_REQUIRED' in str(exc) and standard._restore_session_headless(backend, playwright=playwright):
                    standard._sync_session_cookies(context, backend)
                    authenticated = authenticated_record(context, record)
                else:
                    raise
            _open_original(context, authenticated, backend=backend)
            return {'message': '已打开作业'}
        except Exception as exc:
            # A failed SSO must not silently open the unauthenticated stored URL
            # and claim success, or disclose redirect tokens in browser errors.
            raise RuntimeError(backend.safe_error(exc)) from None
        finally:
            if context is not None:
                backend.close_context(context)


def _has_any_draft_content(answers):
    if not isinstance(answers, dict):
        return False
    for val in answers.values():
        if not isinstance(val, dict):
            continue
        if val.get('files'):
            return True
        v = val.get('value')
        if isinstance(v, list) and any(str(x).strip() if not isinstance(x, list) else any(str(c).strip() for c in x) for x in v):
            return True
        if v is not None and str(v).strip():
            return True
    return False


def _file_payloads(files):
    """Turn resolved {'path','name'} records into Playwright file payloads.

    Playwright treats any dict passed to set_input_files as a FilePayload and
    requires name/mimeType/buffer, so the raw records raised KeyError
    'mimeType'.  Payloads also keep the user's original filename instead of
    the internal storage id.
    """
    payloads = []
    for item in files or []:
        if not isinstance(item, dict) or not item.get('path'):
            continue
        path = Path(item['path'])
        name = str(item.get('name') or path.name)
        payloads.append({'name': name,
                         'mimeType': mimetypes.guess_type(name)[0] or 'application/octet-stream',
                         'buffer': path.read_bytes()})
    return payloads


_UE_FOR_ROOT_JS = """(root) => {
    if (typeof UE === 'undefined' || !UE.instants) return null;
    const hits = Object.values(UE.instants).filter(e => e && e.container && root.contains(e.container));
    return hits.length === 1 ? hits[0] : null;
}"""


def _office_ueditor_set(page, elem, html_val, timeout=45):
    """Fill an office-form richtext field backed by a lazily created UEditor.

    The form only shows a ``<script type="text/plain">`` placeholder until the
    field is clicked; UEditor is then loaded and built inside an iframe several
    seconds later.  Returns None when the field is not UEditor-based, so the
    caller can try plain contenteditable/textarea fallbacks.
    """
    if not elem.query_selector('.multieditor, .fsw_editor, .edui-editor'):
        return None
    ready_js = '(root) => { const e = (' + _UE_FOR_ROOT_JS + ')(root); return !!(e && e.isReady && e.body); }'
    deadline = time.monotonic() + timeout
    next_click = 0.0
    while not elem.evaluate(ready_js):
        now = time.monotonic()
        if now >= deadline:
            return False
        # A click on the still-collapsed placeholder is ignored, so keep
        # nudging until UEditor starts building (the toolbar appears).
        if now >= next_click and not elem.query_selector('.edui-editor'):
            target = elem.query_selector('.fsw_editor') or elem.query_selector('.multieditor')
            if target is not None:
                try:
                    target.scroll_into_view_if_needed(timeout=3000)
                    target.click(timeout=3000)
                except Exception:
                    pass
            next_click = now + 4
        page.wait_for_timeout(100)
    return bool(elem.evaluate(
        """(root, html) => {
            const e = (""" + _UE_FOR_ROOT_JS + """)(root);
            if (!e) return false;
            e.setContent(html);
            // Same notifications the platform's MultiEditor fires after it
            // edits content, so the form wrapper syncs its saved value.
            try { e.fireEvent('contentchange'); } catch (err) {}
            try { e.fireEvent('saveScene'); } catch (err) {}
            const want = new DOMParser().parseFromString(html, 'text/html').body.innerText.replace(/\\s+/g, '');
            return want.length > 0 && e.getContentTxt().replace(/\\s+/g, '').includes(want);
        }""",
        html_val,
    ))


# The office form's rich-text field loads ~30 UEditor scripts/styles one after
# another (each waits for the previous script's onload).  They are served with
# ETag + must-revalidate, so every fill pays one round trip per file in series.
# Remember the fixed URLs seen last time and preload them in parallel as soon
# as the form document starts; the page's own <script>/<link> tags then reuse
# the preloaded responses.  URLs are learned at runtime, never hard-coded.
_PRELOAD_HOSTS = ('noteyd.chaoxing.com', 'sharewh.chaoxing.com')
_PRELOAD_LIMIT = 80
_preload_memory = []

_PRELOAD_INIT_JS = """(urls) => {
    if (location.hostname !== 'office.chaoxing.com' || !location.pathname.startsWith('/apps/forms/')) return;
    const add = () => {
        const parent = document.head || document.documentElement;
        if (!parent) return false;
        for (const url of urls) {
            const link = document.createElement('link');
            link.rel = 'preload';
            link.as = /\\.css(\\?|$)/.test(url) ? 'style' : 'script';
            link.href = url;
            parent.appendChild(link);
        }
        return true;
    };
    if (!add()) document.addEventListener('readystatechange', add, {once: true});
}"""


def _valid_preload_url(url):
    try:
        parsed = urlsplit(str(url))
    except ValueError:
        return False
    # Skip cache-busting timestamps (?_t=<ms>): they never repeat.
    return (parsed.scheme == 'https' and parsed.hostname in _PRELOAD_HOSTS
            and parsed.path.endswith(('.js', '.css'))
            and not any(len(v) >= 12 and v.isdigit() for vals in parse_qs(parsed.query).values() for v in vals))


def _load_preload_urls(store):
    urls = list(_preload_memory)
    if not urls and store is not None:
        try:
            urls = json.loads(Path(store).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            urls = []
    return [u for u in urls if isinstance(u, str) and _valid_preload_url(u)][:_PRELOAD_LIMIT] if isinstance(urls, list) else []


def _remember_preload_urls(page, store):
    try:
        seen = page.evaluate("""() => performance.getEntriesByType('resource')
            .filter(e => e.initiatorType === 'script' || e.initiatorType === 'link')
            .map(e => e.name)""")
    except Exception:
        return
    urls = list(dict.fromkeys(u for u in seen if _valid_preload_url(u)))[:_PRELOAD_LIMIT]
    if not urls:
        return
    _preload_memory[:] = urls
    if store is not None:
        try:
            Path(store).write_text(json.dumps(urls, ensure_ascii=False), encoding='utf-8')
        except OSError:
            pass


def _fill_type1_office_form(page, context, fresh, questions, answers, local_files, *, submit=False,
                            preload_store=None):
    """Open office.chaoxing.com edit/apply page via precast POST and fill all editable fields."""
    details = fresh.get('lab_report') or {}
    origin = details.get('origin') or school.school_origin('')
    fid = details.get('fid') or school.school_fid('')
    if not origin or not fid:
        raise RuntimeError('缺少实验报告所属学校信息，请在原网页完成。')
    report_id = details.get('report_id')
    bind_form_id = details.get('bind_form_id')
    fill_id = details.get('fill_id') or 0
    if not bind_form_id:
        raise RuntimeError('缺少在线表单标识（bindFormId），请在原网页完成。')
    edit_res = lab._get(context, origin, 'edit_form', {
        'formId': bind_form_id, 'fillId': fill_id, 'deptId': fid,
    })
    edit_url = edit_res if isinstance(edit_res, str) else (edit_res.get('url') if isinstance(edit_res, dict) else '')
    edit_url = str(edit_url or '').strip()
    if not edit_url.startswith(('http://', 'https://')):
        raise RuntimeError('未能获取在线表单地址，请在原网页完成。')
    try:
        defaults = lab._get(context, origin, 'instructions', {
            'reportId': report_id, 'deptId': fid, 'isTemplateAnswer': 'false',
        })
    except Exception:
        defaults = []

    preload = _load_preload_urls(preload_store)
    if preload:
        try:
            page.add_init_script(script=f'({_PRELOAD_INIT_JS})({json.dumps(preload)})')
        except Exception:
            pass
    # Submit the precast POST from a lab-origin document.  Only the committed
    # document is needed for that, not the whole lab single-page app.
    page.goto(origin + '/lab/', wait_until='commit', timeout=20000)
    precast_json = json.dumps({'data': defaults if isinstance(defaults, list) else []}, ensure_ascii=False)
    page.evaluate(
        """([actionUrl, precastValue]) => {
            const form = document.createElement('form');
            form.method = 'POST';
            form.action = actionUrl;
            const ta = document.createElement('textarea');
            ta.name = 'precast';
            ta.value = precastValue;
            form.appendChild(ta);
            (document.body || document.documentElement).appendChild(form);
            form.submit();
        }""",
        [edit_url, precast_json],
    )
    page.wait_for_url(lambda url: urlsplit(url).hostname != urlsplit(origin).hostname, timeout=25000)
    page.wait_for_load_state('domcontentloaded', timeout=25000)
    # Wait for office.chaoxing.com Vue form container
    page.locator('li.fsw-ul-item, .form-item, .el-form-item, .preview-content, [data-compt], .submit-btn, button').first.wait_for(
        state='attached', timeout=15000
    )
    time.sleep(0.2)

    # If landed on preview page with an edit button ("编辑" / "修改"), switch to editable state.
    if '/fore/preview' in (page.url or '').lower():
        for btn_text in ('修改', '编辑', '重新填写'):
            edit_btn = page.locator(f'button:has-text("{btn_text}"), a:has-text("{btn_text}")').first
            try:
                if edit_btn.count() and edit_btn.is_visible():
                    edit_btn.click()
                    time.sleep(0.8)
                    break
            except Exception:
                pass

    filled, skipped = [], []
    # Rich-text editors keep loading in the background; handle the other
    # fields (attachment uploads etc.) first so that time overlaps.
    ordered = sorted(questions, key=lambda item: str((item.get('lab_field') or {}).get('compt') or '').lower() == 'richtext')
    for q in ordered:
        qid = str(q.get('id') or '')
        saved = answers.get(qid)
        if not isinstance(saved, dict):
            skipped.append(qid)
            continue
        meta = q.get('lab_field') or {}
        label = str(meta.get('label') or '').strip()
        compt = str(meta.get('compt') or '').strip().lower()
        val = saved.get('value') if saved.get('signature') == q.get('signature') else None
        files = _file_payloads(local_files.get(qid))
        has_text = bool(val is not None and (
            (isinstance(val, list) and any(str(x).strip() if not isinstance(x, list) else any(str(c).strip() for c in x) for x in val))
            or (not isinstance(val, list) and str(val).strip())
        ))
        if not has_text and not files:
            skipped.append(qid)
            continue

        did = False
        field_id = str(meta.get('field_id') or '')
        if field_id:
            # The Vue form renders its fields after toolbar buttons already
            # satisfy the generic page wait above; wait for this field itself.
            try:
                page.locator(f'li.fsw-ul-item[id="{field_id}"]').first.wait_for(state='attached', timeout=15000)
            except Exception:
                pass
        # office.chaoxing.com renders each field as li.fsw-ul-item whose id is
        # the schema field id; fall back to the field's own title label.
        container = page.evaluate_handle(
            """([fieldId, labelText]) => {
                if (fieldId) {
                    const byId = document.querySelector(`li.fsw-ul-item[id="${CSS.escape(fieldId)}"]`);
                    if (byId) return byId;
                }
                if (!labelText) return null;
                const items = [...document.querySelectorAll('li.fsw-ul-item, .form-item, .el-form-item, .field-item, [class*="formItem"]')];
                for (const el of items) {
                    const lbl = el.querySelector('.fsw-ul-title label, .label, .field-title, .el-form-item__label');
                    const txt = (lbl ? lbl.innerText : '').trim();
                    if (txt && txt === labelText) return el;
                }
                return null;
            }""",
            [field_id, label],
        )
        elem = container.as_element() if hasattr(container, 'as_element') else None
        try:
            if compt in ('fileupload', 'imageupload', 'imgupload') and files:
                # Never guess another field's picker on the page.
                file_inp = elem.query_selector('input[type="file"]') if elem is not None else None
                if file_inp is not None:
                    file_inp.set_input_files(files)
                    time.sleep(1.2)
                    did = True
            elif compt == 'richtext':
                text_str = str(val or '')
                if text_str and elem is not None:
                    html_val = ''.join(f'<p>{html_lib.escape(line)}</p>' for line in text_str.splitlines() or [''])
                    ueditor = _office_ueditor_set(page, elem, html_val)
                    if ueditor is not None:
                        did = ueditor
                        if ueditor:
                            _remember_preload_urls(page, preload_store)
                    else:
                        did = bool(elem.evaluate(
                        """(root, [plainText, htmlStr]) => {
                            const ce = root.querySelector('[contenteditable="true"], .w-e-text, .ql-editor');
                            if (ce) {
                                ce.focus();
                                ce.innerHTML = htmlStr;
                                ce.dispatchEvent(new Event('input', {bubbles: true}));
                                ce.dispatchEvent(new Event('change', {bubbles: true}));
                                return true;
                            }
                            const ta = root.querySelector('textarea');
                            if (ta) {
                                ta.value = plainText;
                                ta.dispatchEvent(new Event('input', {bubbles: true}));
                                ta.dispatchEvent(new Event('change', {bubbles: true}));
                                return true;
                            }
                            return false;
                        }""",
                        [text_str, html_val],
                    ))
                if files and elem is not None:
                    img_inp = elem.query_selector('input[type="file"]')
                    if img_inp is not None:
                        img_inp.set_input_files(files)
                        time.sleep(1.0)
                        did = True
            elif compt in ('edittextarea', 'editinput', 'number', 'autonumber', 'date', 'datetime'):
                text_str = val[0] if isinstance(val, list) and val else str(val or '')
                if elem is not None:
                    did = bool(elem.evaluate(
                        """(root, valueStr) => {
                            const inp = root.querySelector('textarea, input:not([type="file"]):not([type="hidden"])');
                            if (!inp) return false;
                            inp.focus();
                            inp.value = valueStr;
                            inp.dispatchEvent(new Event('input', {bubbles: true}));
                            inp.dispatchEvent(new Event('change', {bubbles: true}));
                            return true;
                        }""",
                        str(text_str),
                    ))
            elif compt in ('radiobutton', 'selectbox', 'imageradiobutton', 'checkbox', 'multiselect'):
                choices = val if isinstance(val, list) else [val]
                choices_set = [str(c) for c in choices if str(c).strip()]
                if elem is not None and choices_set:
                    did = bool(elem.evaluate(
                        """(root, targets) => {
                            let hit = 0;
                            const labels = root.querySelectorAll('label, .el-radio, .el-checkbox, li');
                            for (const lb of labels) {
                                const t = (lb.innerText || '').trim();
                                const inp = lb.querySelector('input');
                                const v = inp ? String(inp.value || '') : '';
                                if (targets.includes(t) || (v && targets.includes(v))) {
                                    lb.click();
                                    hit++;
                                }
                            }
                            return hit > 0;
                        }""",
                        choices_set,
                    ))
            elif compt in ('detailcombox', 'table') and isinstance(val, list):
                if elem is not None:
                    did = bool(elem.evaluate(
                        """(root, rows) => {
                            let filledCells = 0;
                            const trs = [...root.querySelectorAll('tbody tr, .table-row')];
                            rows.forEach((rowVals, rIdx) => {
                                if (!Array.isArray(rowVals) || rIdx >= trs.length) return;
                                const inputs = [...trs[rIdx].querySelectorAll('input:not([type="hidden"]), textarea')];
                                rowVals.forEach((cellVal, cIdx) => {
                                    if (cIdx < inputs.length && cellVal != null) {
                                        inputs[cIdx].value = String(cellVal);
                                        inputs[cIdx].dispatchEvent(new Event('input', {bubbles: true}));
                                        inputs[cIdx].dispatchEvent(new Event('change', {bubbles: true}));
                                        filledCells++;
                                    }
                                });
                            });
                            return filledCells > 0;
                        }""",
                        val,
                    ))
        finally:
            try:
                container.dispose()
            except Exception:
                pass
        if did:
            filled.append(qid)
        else:
            skipped.append(qid)

    if submit and filled:
        for btn_label in ('提交', '保存'):
            sbtn = page.locator(f'button:has-text("{btn_label}")').last
            try:
                if sbtn.count() and sbtn.is_visible():
                    sbtn.click()
                    time.sleep(1.2)
                    break
            except Exception:
                pass

    return {'filled': filled, 'skipped': skipped, 'submitted': bool(submit and filled)}


def fill_assignment(key):
    """Connect to the dedicated review window and leave it open afterwards."""
    import homework_fill as standard
    backend = standard._backend()
    with backend.browser_operation():
        record = standard._record(key)
        if backend.effective_record(record).get('local_settings', {}).get('completed'):
            return {'filled': [], 'skipped': [], 'message': '此作业已在本机标记完成，请先撤销该标记再填入。'}
        answers = backend.load_draft(key).get('answers') or {}
        details = record.get('lab_report') or {}
        report_type = str(details.get('type') or '')
        if _supported(record):
            if report_type == '2' and (not isinstance(answers, dict) or not any(
                    isinstance(value, dict) and value.get('files') for value in answers.values())):
                return {'filled': [], 'skipped': [], 'message': '请先添加答案附件，再前往交作业。'}
            if report_type == '1' and not _has_any_draft_content(answers):
                return {'filled': [], 'skipped': [], 'message': '请先填写报告内容或添加附件，再前往交作业。'}
        from playwright.sync_api import sync_playwright
        # Parallelize browser startup/CDP prep with fast HTTP report pre-check!
        fast_patch = None
        http_mod = getattr(backend, 'http_pool', None)
        fast_ctx = http_mod.shared_fast_context(backend.DATA_DIR / 'browser_session.json') if http_mod is not None else None

        def _precheck_report():
            if fast_ctx is not None and _supported(record):
                try:
                    return lab.read_report(fast_ctx, record)
                except Exception:
                    return None
            return None

        with ThreadPoolExecutor(max_workers=2) as prep_pool:
            f_chrome = prep_pool.submit(backend.ensure_chrome, app=False)
            f_patch = prep_pool.submit(_precheck_report)
            f_chrome.result()
            fast_patch = f_patch.result()

        with sync_playwright() as playwright:
            context = None
            try:
                context = standard._open_fill_context(playwright, backend)
                record = authenticated_record(context, record)
                if not _supported(record):
                    _open_original(context, record, backend=backend)
                    return {'filled': [], 'skipped': [], 'message': '当前填写方式尚未验证，已打开原网页供你完成。'}
                patch = fast_patch if (isinstance(fast_patch, dict) and fast_patch.get('questions')) else lab.read_report(context, record)
                fresh = dict(record, **patch)
                if not _supported(fresh):
                    _open_original(context, fresh, backend=backend)
                    return {'filled': [], 'skipped': [], 'message': '网页填写方式已变化，请在打开的原网页完成。'}
                reason = _fresh_reason(patch)
                if reason:
                    return {'filled': [], 'skipped': [], 'message': reason}
                local = {str(qid): standard._local_attachment_files(backend, saved.get('files'))
                         for qid, saved in answers.items() if isinstance(saved, dict)}
                if str((fresh.get('lab_report') or {}).get('type')) == '1':
                    blanks = [p for p in context.pages if runtime.is_blank_or_loading_url(getattr(p, 'url', ''))]
                    matches = [p for p in context.pages if 'office.chaoxing.com' in (getattr(p, 'url', '') or '').lower()]
                    page = matches[-1] if matches else (blanks[-1] if blanks else context.new_page())
                    if not matches:
                        runtime.show_loading_splash(page, fresh.get('title') or record.get('title'))
                    standard._activate_page(backend, context, page)
                    result = _fill_type1_office_form(page, context, fresh, patch['questions'], answers, local, submit=False,
                                                     preload_store=backend.DATA_DIR / 'office_editor_preload.json')
                    result['message'] = f"已填入 {len(result['filled'])} 项，跳过 {len(result['skipped'])} 项。请在网页检查后自行提交。"
                    return result
                matches = [page for page in context.pages if _page_matches(fresh, page.url)]
                if len(matches) > 1:
                    return {'filled': [], 'skipped': [], 'message': '打开了多个相同作业页面，请保留一个后重试。'}
                blanks = [page for page in context.pages if runtime.is_blank_or_loading_url(getattr(page, 'url', ''))]
                page = matches[0] if matches else (blanks[-1] if blanks else context.new_page())
                if not matches:
                    runtime.show_loading_splash(page, fresh.get('title') or record.get('title'))
                standard._activate_page(backend, context, page)
                if not matches:
                    page.goto(entry_url(fresh), wait_until='domcontentloaded', timeout=25000)
                page.locator('.el-form-item input[type="file"][name="files"]').first.wait_for(state='attached', timeout=10000)
                patch = lab.read_report(context, fresh)
                fresh.update(patch)
                reason = _fresh_reason(patch)
                if reason:
                    return {'filled': [], 'skipped': [], 'message': reason}
                result = fill_page(page, fresh, patch['questions'], answers, local)
                result['message'] = f"已填入 {len(result['filled'])} 题，跳过 {len(result['skipped'])} 题。请在网页检查后自行提交。"
                return result
            except Exception as exc:
                return {'filled': [], 'skipped': [], 'message': '打开或填入失败：' + backend.safe_error(exc)}
            finally:
                if context is not None:
                    backend.close_context(context)


def _open_original(context, record, backend=None):
    """Open the canonical individual/group route without touching form controls."""
    entry = entry_url(record)
    matches = [page for page in context.pages if page.url == entry]
    blanks = [page for page in context.pages if runtime.is_blank_or_loading_url(getattr(page, 'url', ''))]
    page = matches[-1] if matches else (blanks[-1] if blanks else context.new_page())
    if not matches:
        runtime.show_loading_splash(page, record.get('title'))
    import homework_fill as standard
    standard._activate_page(backend or standard._backend(), context, page)
    if not matches:
        page.goto(entry, wait_until='domcontentloaded', timeout=25000)
