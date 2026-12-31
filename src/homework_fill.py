"""Fill saved answers into verified questions, leaving final submission to the user.

This module never calls a submit/save HTTP endpoint, clicks a submit button, or
uses arbitrary page scripts to invent an editor protocol. Unsupported layouts
remain open for the user to handle. Playwright's CDP connection is disconnected,
not closed, so the review window remains available.
"""
from __future__ import annotations

import html
import mimetypes
import re
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

import homework_dom as dom
import homework_runtime as runtime
import homework_shared as shared


CONTROL_TIMEOUT_MS = 2000
PAGE_LOAD_TIMEOUT_MS = 25000
EDITOR_TIMEOUT_MS = 7000


def _normalized(value):
    """折叠连续空白并去掉首尾空白；委托 homework_shared.collapse_whitespace。

    既有写法里的 ``.replace('\xa0', ' ')`` 是冗余的：Python 的 ``\\s`` 在字符串
    模式下本身就匹配 ``\xa0``，因此结果逐例相同（homework_shared 的 docstring
    记录了这一点）。
    """
    return shared.collapse_whitespace(value)


# Shared UEditor enumeration for the evaluate() calls below. Expects `root` and
# `name` in scope (null name matches every instance) and produces `editors`:
# live instances owned by root, deduplicated across instants/instances/ueditor.
_UE_EDITORS = """
const candidates = [...Object.values(window.UE?.instants || {}), ...Object.values(window.UE?.instances || {})];
if (window.ueditor) candidates.push(window.ueditor);
const editors = [...new Set(candidates)].filter(e => e && e.body &&
    ((e.container && root.contains(e.container)) || (e.iframe && root.contains(e.iframe))) &&
    (!name || [e.key, e.textarea?.id, e.textarea?.name].includes(name)));
"""


def _plain(markup):
    return _normalized(dom.clean_text(dom.parse(markup or '')))


def _root_for(page, qid):
    if not re.fullmatch(r'\d+', str(qid)):
        return None
    candidates = page.locator(
        f'.singleQuesId[data="{qid}"], .singleQuesId[data-questionid="{qid}"], '
        f'.questionLi[data="{qid}"], .questionLi[data-questionid="{qid}"], '
        f'.singleQuesId:has(input[name="type{qid}"]), '
        f'.questionLi:has(input[name="type{qid}"]), .TiMu:has(input[name="type{qid}"])'
    )
    indices = candidates.evaluate_all("els => els.map((e,i)=>({i,leaf:!els.some(n=>n!==e&&e.contains(n))})).filter(x=>x.leaf).map(x=>x.i)")
    return candidates.nth(indices[0]) if len(indices) == 1 else None


def _visible_text_controls(root, name=None):
    controls = root.locator('textarea, input:not([type]), input[type="text"], input[type="number"]')
    result = []
    for i in range(controls.count()):
        control = controls.nth(i)
        if name and name not in {control.get_attribute('name'), control.get_attribute('id')}:
            continue
        if control.is_visible() and control.is_editable():
            result.append(control)
    return result


def _editor_info(root, name=None):
    # Reading only. UE instances are matched by DOM ownership, not array order.
    return root.evaluate("(root, name) => {" + _UE_EDITORS + """
        return editors.map(e => ({id:e.key || e.uid || '', names:[e.key,e.textarea?.id,e.textarea?.name].filter(Boolean), html:e.getContent(), text:e.getContentTxt(),
            ready:!!(e.body.isContentEditable && typeof e.setContent==='function')}));
    }""", name)


def _rich_media(markup):
    root = dom.parse(markup or '')
    return any(root.all(tag) for tag in ('img', 'iframe', 'audio', 'video', 'object', 'a'))


def _fill_essay(root, value, editor_name=None):
    editors = _editor_info(root, editor_name)
    if len(editors) == 1 and editors[0]['ready']:
        current = editors[0]
        if _rich_media(current['html']):
            return '网页已有图片或附件答案，请自行核对，未覆盖'
        if _normalized(current['text']) and _normalized(current['text']) != _normalized(value):
            return '网页已有不同答案，未覆盖'
        if _normalized(current['text']) == _normalized(value):
            return None
        markup = '<p>' + html.escape(value).replace('\n', '</p><p>') + '</p>'
        result = root.evaluate("(root, args) => { const name = args.name;" + _UE_EDITORS + """
            const found = editors;
            if(found.length!==1 || !found[0].body.isContentEditable) return false;
            const e=found[0];
            // Recheck in the same operation so a just-entered online answer is never overwritten.
            if(e.getContentTxt().trim()) return false;
            e.setContent(args.markup);
            e.fireEvent('contentchange');
            e.fireEvent('blur');
            if(typeof e.sync==='function') e.sync();
            return true;
        }""", {'markup': markup, 'name': editor_name})
        if not result:
            return '网页答案刚发生变化，未覆盖'
        verified = _editor_info(root, editor_name)
        if len(verified) != 1 or _normalized(verified[0]['text']) != _normalized(value):
            return '编辑器回读未通过，请在网页检查'
        # Mobile editors mirror into a hidden form field through contentchange.
        # Inspect the mirror if present; never assign hidden fields ourselves.
        mirrors = root.locator('input#answerEditor')
        if mirrors.count() == 1 and _plain(mirrors.input_value()) != _normalized(value):
            return '可视编辑器已填入，但平台表单未同步，请在网页检查'
        return None
    if editor_name:
        return '未识别到对应空位的可验证编辑器'

    # Some Chaoxing skins expose the answer editor as a contenteditable body
    # inside an iframe without registering a UEditor instance.  Treat one
    # visible editable frame as an essay editor, but never guess when there are
    # multiple frames or when the frame already contains rich media.
    frames = root.locator('iframe')
    frame_editors = []
    for i in range(frames.count()):
        try:
            body = frames.nth(i).content_frame.locator('body[contenteditable="true"]')
            if body.count() == 1 and body.is_visible() and body.is_editable():
                frame_editors.append(body)
        except Exception:
            continue
    if len(frame_editors) == 1:
        editor = frame_editors[0]
        if _rich_media(editor.inner_html()):
            return '网页已有图片或附件答案，请自行核对，未覆盖'
        current = _normalized(editor.inner_text())
        expected = _normalized(value)
        if current and current != expected:
            return '网页已有不同答案，未覆盖'
        if current == expected:
            return None
        editor.fill(value, timeout=CONTROL_TIMEOUT_MS)
        editor.dispatch_event('input', timeout=CONTROL_TIMEOUT_MS)
        editor.dispatch_event('change', timeout=CONTROL_TIMEOUT_MS)
        editor.dispatch_event('blur', timeout=CONTROL_TIMEOUT_MS)
        return None if _normalized(editor.inner_text()) == expected else '答案回读未通过'

    controls = _visible_text_controls(root)
    if len(controls) == 1:
        control = controls[0]
        current = _normalized(control.input_value())
        if current and current != _normalized(value):
            return '网页已有不同答案，未覆盖'
        if not current:
            control.fill(value, timeout=CONTROL_TIMEOUT_MS)
            control.dispatch_event('change', timeout=CONTROL_TIMEOUT_MS)
        return None if _normalized(control.input_value()) == _normalized(value) else '答案回读未通过'
    # Standard contenteditable with explicit answer mapping is supported too.
    editable = root.locator('[contenteditable="true"]')
    visible_editable = [editable.nth(i) for i in range(editable.count()) if editable.nth(i).is_visible() and editable.nth(i).is_editable()]
    if len(visible_editable) == 1:
        editable = visible_editable[0]
        if _rich_media(editable.inner_html()):
            return '网页已有图片或附件答案，请自行核对，未覆盖'
        current = _normalized(editable.inner_text())
        if current and current != _normalized(value):
            return '网页已有不同答案，未覆盖'
        if not current:
            editable.fill(value, timeout=CONTROL_TIMEOUT_MS)
            editable.dispatch_event('change', timeout=CONTROL_TIMEOUT_MS)
        return None if _normalized(editable.inner_text()) == _normalized(value) else '答案回读未通过'
    return '未识别到可验证的文本编辑器，请在原网页填写'


def _attachment_tokens(markup):
    """Count real attachment references, including duplicate uploads of one file."""
    result = Counter()
    for node in dom.parse(markup or '').all():
        if node.tag not in {'iframe', 'a', 'img', 'audio', 'video'}:
            continue
        identity = node.attrs.get('objectid') or node.attrs.get('href' if node.tag == 'a' else 'src')
        if not identity or identity.startswith(('blob:', 'data:', 'javascript:')):
            continue
        name = node.attrs.get('filename') or node.attrs.get('title') or (dom.clean_text(node) if node.tag == 'a' else '')
        result[(node.tag, identity, name)] += 1
    return result


def _attachment_inserted(root, before, name):
    editors = _editor_info(root, None)
    if len(editors) != 1 or not editors[0]['ready']:
        return '附件编辑器尚未就绪，请在原网页检查'
    added = _attachment_tokens(editors[0]['html']) - before
    image = (mimetypes.guess_type(name)[0] or '').startswith('image/')
    matching = [token for token in added if token[2] == name or (image and token[0] == 'img' and not token[2])]
    if not matching:
        return '本次附件尚未写入答案，请在原网页检查'
    # Use only the platform editor's own events/sync API; never assign a hidden
    # answer field or call a save/submit endpoint ourselves.
    mirrored = root.evaluate("(root) => { const name = null;" + _UE_EDITORS + """
        const found = editors;
        if(found.length!==1 || !found[0].body.isContentEditable) return null;
        const e=found[0];
        if(typeof e.fireEvent==='function') { e.fireEvent('contentchange'); e.fireEvent('blur'); }
        if(typeof e.sync==='function') e.sync();
        const names=[e.key,e.textarea?.id,e.textarea?.name].filter(Boolean);
        const fields=[...root.querySelectorAll('textarea,input')].filter(n=>names.includes(n.id)||names.includes(n.name));
        const field=e.textarea || (fields.length===1 ? fields[0] : null);
        return field && root.contains(field) ? field.value : null;
    }""")
    saved = _attachment_tokens(mirrored)
    if not any(saved[token] >= before[token] + 1 for token in matching):
        return '附件已上传但平台表单未同步，请在原网页检查'
    return None


def _wait_for_attachment(root, before, name, timeout=30):
    deadline = time.monotonic() + timeout
    while True:
        reason = _attachment_inserted(root, before, name)
        if reason is None or time.monotonic() >= deadline:
            return reason
        root.page.wait_for_timeout(200)


def _fill_attachments(root, files, local_files=None):
    """Select saved local files in the question's native upload control.

    The platform owns the upload request and validation.  We only use the
    question's native file input or its UEditor attachment dialog, so no
    upload endpoint or page script is invented by the assistant.
    """
    if not files:
        return None
    local_files = local_files or []
    paths = [str(item.get('path', '')) for item in local_files if isinstance(item, dict) and item.get('path')]
    if len(paths) != len(files):
        return '本机附件不可用，请重新添加附件'
    # Prefer the attachment toolbar to unrelated file inputs in an editor.
    toolbar = root.locator('.edui-for-attachment_new')
    visible_toolbar = [toolbar.nth(i) for i in range(toolbar.count()) if toolbar.nth(i).is_visible()]
    if len(visible_toolbar) == 1 and len(files) > 1:
        # Each callback closes the dialog; later files need a fresh picker.
        for info, local in zip(files, local_files):
            reason = _fill_attachments(root, [info], [local])
            if reason:
                return reason
        return None
    payloads = [{'name': str(info.get('name') or Path(path).name),
                 'mimeType': mimetypes.guess_type(str(info.get('name') or path))[0] or 'application/octet-stream',
                 'buffer': Path(path).read_bytes()} for info, path in zip(files, paths)]
    inputs = root.locator('input[type="file"]')
    if inputs.count() and not visible_toolbar:
        try:
            if inputs.count() == 1:
                inputs.first.set_input_files(payloads)
            elif inputs.count() == len(paths):
                for i, payload in enumerate(payloads):
                    inputs.nth(i).set_input_files(payload)
            else:
                return '附件上传控件数量不匹配，请在原网页上传'
        except Exception:
            return '附件上传控件操作失败，请在原网页上传'
        selected = inputs.evaluate_all("els => els.flatMap(e=>[...e.files].map(f=>f.name))")
        return None if Counter(selected) == Counter(p['name'] for p in payloads) else '附件未被上传控件接受，请在原网页检查'

    # Chaoxing's essay/upload questions use UEditor.  Its attachment picker is
    # created only after clicking the toolbar button and lives in a dialog
    # iframe outside the question's file-input subtree.
    if len(visible_toolbar) != 1:
        return '未找到附件上传控件，请在原网页上传'
    editors = _editor_info(root, None)
    if len(editors) != 1 or not editors[0]['ready']:
        return '未找到可编辑的附件答案区域，请在原网页检查'
    before = _attachment_tokens(editors[0]['html'])
    try:
        page = root.page
        visible_toolbar[0].click()
        dialog = page.locator('.edui-dialog.edui-for-attachment_new:visible').last
        iframe = dialog.locator('iframe')
        if iframe.count() != 1:
            return '未打开附件上传窗口，请在原网页上传'
        frame = iframe.content_frame

        # Some Chaoxing skins use the newer WebUploader dialog.  It starts
        # uploading as soon as files are selected, writes the returned file
        # into the editor from its uploadSuccess callback, and has no separate
        # upload/confirm button.  Detect this picker before falling back to
        # the legacy queue dialog so the file is selected only once.
        # Wait for whichever picker this dialog actually creates. Waiting for
        # the modern-only selector costs a full timeout in a legacy dialog.
        frame.locator('input[type=file]').first.wait_for(state='attached', timeout=5000)
        modern_picker = frame.locator('#pickfiles input[type=file]')
        if modern_picker.count() != 1:
            modern_picker = frame.locator('#pickfiles2 input[type=file]')
        if modern_picker.count() == 1:
            try:
                modern_picker.set_input_files(payloads, timeout=5000)
            except Exception:
                # A successful callback can detach this frame during selection.
                # Never repeat the upload; verify the owning editor/form instead.
                pass
            reason = _wait_for_attachment(root, before, payloads[0]['name'])
            if reason:
                return reason

            # addFileToEditor() in this skin closes its own dialog after
            # inserting the attachment.  Older variants leave it open, so
            # close it only when it is still visible.
            try:
                dialog_visible = dialog.is_visible()
            except Exception:
                dialog_visible = False
            if dialog_visible:
                close_button = dialog.locator('.edui-dialog-closebutton')
                if close_button.count() != 1:
                    return '未找到附件窗口关闭按钮，请在原网页检查'
                close_button.click()
                page.wait_for_timeout(300)
            return _attachment_inserted(root, before, payloads[0]['name'])

        picker = frame.locator('#filePickerBtn input[type="file"]')
        if picker.count() != 1:
            picker = frame.locator('input[type="file"]').first
        if picker.count() != 1:
            return '未找到附件选择控件，请在原网页上传'
        picker.set_input_files(payloads)

        upload = frame.locator('#queueList .btns .uploadBtn')
        if upload.count() != 1:
            return '未找到附件上传按钮，请在原网页上传'
        deadline = time.monotonic() + 2
        while 'disabled' in (upload.get_attribute('class') or '').split() and time.monotonic() < deadline:
            page.wait_for_timeout(100)
        if 'disabled' in (upload.get_attribute('class') or '').split():
            return '附件格式不受支持或未进入上传队列'
        upload.click()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            state = upload.get_attribute('class') or ''
            if 'state-finish' in state.split():
                break
            page.wait_for_timeout(200)
        else:
            return '附件上传超时，请在原网页检查'
        ok = dialog.locator('.edui-okbutton .edui-button-body')
        if ok.count() != 1:
            return '未找到附件确认按钮，请在原网页检查'
        ok.click()
        return _wait_for_attachment(root, before, payloads[0]['name'])
    except Exception:
        return '附件上传控件操作失败，请在原网页上传'


def _fill_blanks(root, question, value):
    names = question.get('blank_names') or []
    if not isinstance(value, list) or not names or len(names) != len(value):
        return '填空数量或空位标识不一致，未填入'
    controls = []
    for name, answer in zip(names, value):
        found = _visible_text_controls(root, name)
        if not isinstance(answer, str):
            return '填空答案格式不正确，未填入此题'
        if len(found) == 1:
            current = _normalized(found[0].input_value())
            control = found[0]
        else:
            editors = _editor_info(root, name)
            if len(editors) != 1 or not editors[0]['ready'] or _rich_media(editors[0]['html']):
                return '部分空位没有唯一可编辑控件，未填入此题'
            current = _normalized(editors[0]['text'])
            control = name
        if current and current != _normalized(answer):
            return '网页某一空已有不同答案，此题未覆盖'
        controls.append((control, answer, current))
    for control, answer, current in controls:
        if not current and answer:
            if isinstance(control, str):
                reason = _fill_essay(root, answer, control)
                if reason:
                    return reason
            else:
                control.fill(answer, timeout=CONTROL_TIMEOUT_MS)
                control.dispatch_event('change', timeout=CONTROL_TIMEOUT_MS)
    for control, answer, _ in controls:
        actual = _editor_info(root, control)[0]['text'] if isinstance(control, str) else control.input_value()
        if _normalized(actual) != _normalized(answer):
            return '部分空位回读未通过'
    return None


def _fill_choice(root, question, value):
    multiple = question['type'] == 'multiple'
    selected = value if isinstance(value, list) else [value]
    if not multiple and len(selected) != 1:
        return '单选或判断题需要唯一答案'
    expected = set(str(v) for v in selected)
    allowed = {str(o['value']) for o in question.get('options', [])}
    if not expected or not expected <= allowed:
        return '草稿选项不属于当前题目'
    control_type = 'checkbox' if multiple else 'radio'
    controls = root.locator(f'input[type="{control_type}"]')
    if controls.count() == 0:
        return _fill_platform_choice(root, question, expected, allowed)
    pairs = []
    for i in range(controls.count()):
        control = controls.nth(i)
        label = control.get_attribute('value') or ''
        if label in allowed:
            pairs.append((label, control))
    if len(pairs) != len(allowed) or len({v for v, _ in pairs}) != len(pairs):
        return '选项控件未能唯一对应，请在原网页选择'
    current = {v for v, control in pairs if control.is_checked()}
    if current and current != expected:
        return '网页已选择不同答案，未覆盖'
    if current == expected:
        return None
    # Prepare every target before changing any control.
    targets = []
    for value, control in pairs:
        if value not in expected:
            continue
        if control.is_disabled():
            return '选项不可编辑，请确认作业状态'
        if control.is_visible():
            targets.append((control, True))
            continue
        identifier = control.get_attribute('id') or ''
        label = root.locator('label').filter(has=control)
        if not (label.count() == 1 and label.is_visible()) and identifier:
            labels = root.locator('label')
            matches = [labels.nth(i) for i in range(labels.count()) if labels.nth(i).get_attribute('for') == identifier]
            label = matches[0] if len(matches) == 1 else None
        if label is None or label.count() != 1 or not label.is_visible():
            return '选项只暴露隐藏字段，未模拟填入'
        targets.append((label, False))
    for target, native in targets:
        target.check(timeout=CONTROL_TIMEOUT_MS) if native else target.click(timeout=CONTROL_TIMEOUT_MS)
    actual = {v for v, control in pairs if control.is_checked()}
    return None if actual == expected else '选项回读未通过，请在网页检查'


def _fill_platform_choice(root, question, expected, allowed):
    """PC's real addChoice/addMultipleChoice widgets, not hidden input writes.

    The fixture's own handler sets the visible selection class AND the form
    field. Both must agree after a normal click; unknown handlers are skipped.
    """
    qid = question['id']
    multiple = question['type'] == 'multiple'
    marker_class = 'num_option_dx' if multiple else 'num_option'
    checked_class = 'check_answer_dx' if multiple else 'check_answer'
    handler = 'addMultipleChoice' if multiple else 'addChoice'
    candidates = root.locator(f'.answerBg[qid="{qid}"]')
    pairs = []
    for i in range(candidates.count()):
        option = candidates.nth(i)
        onclick = option.get_attribute('onclick') or ''
        if not re.fullmatch(r'\s*' + handler + r'\s*\(\s*this\s*\)\s*;?\s*', onclick):
            return '选项行为尚未验证，请在原网页选择'
        marker = option.locator('.' + marker_class)
        if marker.count() != 1:
            return '选项标识无法唯一对应'
        value = marker.get_attribute('data') or ''
        if value not in allowed or not option.is_visible():
            return '选项值或可见状态无法核实'
        pairs.append((value, option, marker))
    if {v for v, _, _ in pairs} != allowed or len(pairs) != len(allowed):
        return '未识别到完整的可点击选项'
    mirrors = root.locator(f'input[name="answer{qid}"], input[id="answer{qid}"]')
    if mirrors.count() != 1:
        return '未识别到唯一的选项表单字段'
    def visible_selected():
        return {v for v, _, m in pairs if checked_class in (m.get_attribute('class') or '').split()}
    def form_selected():
        value = mirrors.input_value().strip()
        return set(value) if multiple else ({value} if value else set())
    current = visible_selected()
    if current != form_selected():
        return '网页选项与表单不同步，请先在原网页核对'
    if current and current != expected:
        return '网页已选择不同答案，未覆盖'
    if current == expected:
        return None
    for value, option, _ in pairs:
        if value in expected:
            option.click(timeout=CONTROL_TIMEOUT_MS)
    return None if visible_selected() == expected and form_selected() == expected else '选项填入后未同步，请在网页检查'


def _read_only_url(url):
    path = url.split('?', 1)[0].lower().rstrip('/')
    return bool(re.search(r'/work/(?:view(?:report)?|preview)(?:/|$)', path) or any(part in path for part in ('viewwork', 'workreport', 'viewanswer', 'selectworkquestion')))


def fill_page(page, questions, answers, progress=None):
    """Fill only matching saved answers in this already-verified document.

    Kept independent of disk/network for fixture-based browser regression tests.
    The caller must verify assignment identity, status and deadline first.
    """
    filled, skipped = [], []
    ids = [str(q.get('id', '')) for q in questions]
    if len(ids) != len(set(ids)):
        return {'filled': [], 'skipped': [{'id': '', 'reason': '题目编号重复，已停止填入'}]}
    by_id = {str(q['id']): q for q in questions}
    for index, (qid, saved) in enumerate(answers.items(), 1):
        if progress:
            progress(f'正在填入第 {index} / {len(answers)} 题…')
        qid = str(qid)
        reason = None
        question = by_id.get(qid)
        if not isinstance(saved, dict):
            reason = '旧草稿没有题目校验信息，请在助手中重新保存'
        elif not question:
            reason = '当前网页未找到此题'
        elif saved.get('signature') != question.get('signature'):
            reason = '题目或选项发生变化，请重新核对并保存答案'
        elif question['type'] == 'unsupported':
            if not saved.get('files'):
                reason = '此题型暂不支持自动填入，请在原网页完成'
        elif saved.get('value') in (None, '', []) and not saved.get('files'):
            reason = '没有保存答案'
        if reason:
            skipped.append({'id': qid, 'reason': reason})
            continue
        root = _root_for(page, qid)
        if root is None:
            skipped.append({'id': qid, 'reason': '未找到唯一题目容器'})
            continue
        value = saved.get('value')
        try:
            if question['type'] in {'single', 'multiple', 'judgment'}:
                reason = _fill_choice(root, question, value)
            elif question['type'] == 'blank':
                reason = _fill_attachments(root, saved['files'], saved.get('_local_files')) if not value and saved.get('files') else _fill_blanks(root, question, value)
            elif question['type'] == 'essay':
                if value not in (None, '', []) and not isinstance(value, str):
                    reason = '答案格式与题型不一致'
                else:
                    reason = _fill_essay(root, value) if value else None
                    if not reason and saved.get('files'):
                        reason = _fill_attachments(root, saved['files'], saved.get('_local_files'))
            elif question['type'] == 'upload':
                reason = _fill_attachments(root, saved.get('files'), saved.get('_local_files'))
            elif question['type'] == 'unsupported' and saved.get('files'):
                reason = _fill_attachments(root, saved.get('files'), saved.get('_local_files'))
            else:
                reason = '答案格式与题型不一致'
            if not reason and saved.get('files') and question['type'] not in {'blank', 'essay', 'upload', 'unsupported'}:
                reason = _fill_attachments(root, saved['files'], saved.get('_local_files'))
        except Exception as exc:
            # Playwright exceptions include URLs and request logs. Never expose
            # those, browser credentials, or content of an online answer.
            reason = '页面控件操作失败（' + type(exc).__name__ + '），请在网页检查'
        if reason:
            skipped.append({'id': qid, 'reason': reason})
        else:
            filled.append(qid)
    return {'filled': filled, 'skipped': skipped}


def _backend():
    """homework_engine, imported lazily.

    Kept as a call so this module never imports the engine at load time:
    homework_app imports both, and the lazy hop keeps the import order free
    (the engine itself imports homework_dom only).
    """
    import homework_engine as b
    return b


def _record(key):
    """Look up one assignment for filling.

    The list/'items' shapes below are deliberate legacy tolerance: an older or
    hand-edited state file must not crash the fill path.
    """
    b = _backend()
    state = b.load_state()
    records = state.get('assignments', state.get('items', [])) if isinstance(state, dict) else state
    if isinstance(records, dict):
        record = records.get(key)
        if record is None:
            record = next((r for r in records.values() if isinstance(r, dict) and r.get('key') == key), None)
    else:
        record = next((r for r in records if isinstance(r, dict) and r.get('key') == key), None)
    if not record:
        raise ValueError('没有找到这份作业，请刷新列表')
    return record


def _entry(record):
    for url in dom.record_urls(record):
        if url and dom.platform_url(url):
            return url
    raise ValueError('尚未取得可验证的作答入口，请刷新此作业')


def _identity_matches(record, markup, url):
    expected = dom.record_identities(record)
    actual = set(dom.page_identity(markup, url))
    return bool(expected and actual and expected & actual)


def _deadline_reason(record, defer_missing=False):
    if record.get('lifecycle_status') == 'not_started' or record.get('status') == 'not_started':
        return '此作业尚未开放，未填入'
    if record.get('availability') == 'closed' or record.get('lifecycle_status') == 'closed_unsubmitted':
        return '平台已关闭此作业，未填入'
    status = record.get('status', '')
    if status in {'submitted', '已交', '已提交', '已完成'}:
        return '此作业已提交，未填入'
    lab_info = record.get('lab_report') or {}
    allow_overdue = (
        record.get('availability') == 'overdue_open'
        or record.get('lifecycle_status') in {'overdue_open', 'redo'}
        or bool(lab_info.get('allow_makeup'))
        or str(lab_info.get('status_code') or '') == '5'
    )
    if status not in {'pending', '未交', '未提交', '未完成'} and not allow_overdue:
        return '作业提交状态尚未核实，请先刷新'
    deadline = record.get('deadline')
    if not deadline:
        if any(record.get(key) in {'none', 'no_deadline', 'unlimited'} for key in ('deadline_kind', 'deadline_state', 'deadline_status')):
            return None
        if defer_missing:
            return None
        return '截止时间尚未核实，请先刷新'
    try:
        dt = datetime.fromisoformat(str(deadline).replace('Z', '+00:00'))
        current = datetime.now(dt.tzinfo) if dt.tzinfo else datetime.now()
        if dt <= current and not allow_overdue:
            return '此作业已截止，未填入'
    except (ValueError, TypeError):
        return '截止时间格式无法核实，请先刷新'
    return None


def _attachment_page_editable(page, questions, answers):
    """Missing dates require live proof for every answer being filled."""
    found = False
    by_id = {str(q['id']): q for q in questions}
    for qid, saved in answers.items():
        if not isinstance(saved, dict) or not (saved.get('files') or saved.get('value') not in (None, '', [])):
            continue
        question = by_id.get(str(qid))
        if not question or question.get('type') != 'essay' or not saved.get('files') or saved.get('signature') != question.get('signature'):
            return False
        root = _root_for(page, qid)
        if root is None:
            return False
        editors = _editor_info(root)
        toolbar = root.locator('.edui-for-attachment_new')
        if len(editors) != 1 or not editors[0]['ready'] or sum(toolbar.nth(i).is_visible() for i in range(toolbar.count())) != 1:
            return False
        found = True
    return found


def _cookie_uid(cookies) -> str:
    if not isinstance(cookies, list):
        return ''
    for item in cookies:
        if not isinstance(item, dict) or item.get('name') not in ('_uid', 'UID'):
            continue
        if 'chaoxing' not in str(item.get('domain') or '').lower():
            continue
        value = str(item.get('value') or '').strip()
        if value.isdigit():
            return value
    return ''


def _sync_session_cookies(context, backend) -> bool:
    """Sync the active account's browser_session.json cookies into `context`."""
    state = backend.read_json(backend.DATA_DIR / 'browser_session.json', {})
    cookies = state.get('cookies') if isinstance(state, dict) else None
    if not cookies:
        return False
    session_uid = _cookie_uid(cookies)
    if session_uid and hasattr(context, 'cookies'):
        try:
            existing = context.cookies()
        except Exception:
            existing = None
        if isinstance(existing, list):
            existing_uid = _cookie_uid(existing)
            if existing_uid and existing_uid != session_uid and hasattr(context, 'clear_cookies'):
                try:
                    import homework_school as school
                except Exception:
                    school = None
                domains = set()
                for item in existing:
                    if not isinstance(item, dict):
                        continue
                    d = str(item.get('domain') or '').strip()
                    if not d:
                        continue
                    host = d.lstrip('.').lower()
                    if ('chaoxing.com' in host
                            or (school is not None and (school.is_school_host(host) or school.is_school_auth_host(host)))):
                        domains.add(d)
                if domains:
                    for d in domains:
                        try:
                            context.clear_cookies(domain=d)
                        except TypeError:
                            try:
                                context.clear_cookies()
                            except Exception:
                                pass
                            break
                        except Exception:
                            pass
                else:
                    try:
                        context.clear_cookies()
                    except Exception:
                        pass
    try:
        context.add_cookies(cookies)
        return True
    except Exception:
        added = False
        for cookie in cookies:
            if not isinstance(cookie, dict):
                continue
            try:
                context.add_cookies([cookie])
                added = True
            except Exception:
                pass
        return added


def _has_session_cookies(backend) -> bool:
    try:
        state = backend.read_json(backend.DATA_DIR / 'browser_session.json', {})
        return bool(isinstance(state, dict) and state.get('cookies'))
    except Exception:
        return False


def _restore_session_headless(b, *, playwright=None, force=False) -> bool:
    """Silently refresh the active account's browser_session.json via saved credentials."""
    if not (callable(getattr(b, 'open_context', None)) and callable(getattr(b, 'close_context', None))):
        return False
    try:
        import homework_auth as auth
        if not auth.credential_info().get('saved'):
            return False
        if not any(auth.can_attempt_restore(name) for name in auth.SITES):
            return False
        use_force = bool(force and all(auth.can_attempt_restore(name) for name in auth.SITES))
        app_mod = sys.modules.get('homework_app')
        on_state = getattr(app_mod, 'set_auth', None) if app_mod is not None else None
        progress = getattr(b, 'PROGRESS', lambda message: None)

        def _run(pw):
            headless_ctx = b.open_context(pw, headless=True)
            try:
                return auth.status(
                    restore=True,
                    force_restore=use_force,
                    context=headless_ctx,
                    progress=progress,
                    on_state=on_state,
                )
            finally:
                b.close_context(headless_ctx)

        if playwright is not None:
            res = _run(playwright)
        else:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as pw:
                res = _run(pw)
        return bool(isinstance(res, dict) and any((res.get('sites') or {}).values()))
    except Exception:
        return False


def _open_fill_context(playwright, backend, timeout=12):
    """Wait for the dedicated browser instead of opening a disposable fallback."""
    deadline = time.monotonic() + timeout
    recovered_stale = False
    while True:
        try:
            browser = backend.runtime.connect_browser_direct(playwright, backend.CHAOXING_CDP_URL, timeout=1000)
        except Exception:
            if time.monotonic() >= deadline:
                raise RuntimeError('尚未连接到专用学习通窗口，请重新打开后再填入。')
            time.sleep(0.05)
            continue
        try:
            backend.runtime.verify_browser_profile(browser)
        except RuntimeError:
            if not recovered_stale:
                recovered_stale = True
                try:
                    import homework_accounts
                    closed = homework_accounts.close_other_account_cdp_browser(backend.runtime.PROFILE_DIR)
                except Exception:
                    closed = False
                if closed:
                    if callable(getattr(backend, 'ensure_chrome', None)):
                        backend.ensure_chrome(app=False)
                    deadline = max(deadline, time.monotonic() + timeout)
                    continue
            raise
        if not browser.contexts:
            if time.monotonic() >= deadline:
                raise RuntimeError('专用学习通窗口尚未就绪，请重新打开后再填入。')
            time.sleep(0.05)
            continue
        context = browser.contexts[0]
        _sync_session_cookies(context, backend)
        backend.CONNECTED_BROWSER = browser
        return context


def _open_page_in_context(b, context, url, *, title=None, playwright=None, allow_restore=True):
    """Open or reuse `url` inside `context`, restoring an expired session once if redirected to login."""
    matches = [pg for pg in context.pages if getattr(pg, 'url', '') == url]
    blanks = [pg for pg in context.pages if runtime.is_blank_or_loading_url(getattr(pg, 'url', ''))]
    page = matches[-1] if matches else (blanks[-1] if blanks else context.new_page())
    if not matches:
        runtime.show_loading_splash(page, title)
    _activate_page(b, context, page)
    if not matches:
        page.goto(url, wait_until='domcontentloaded', timeout=PAGE_LOAD_TIMEOUT_MS)
    else:
        page.wait_for_load_state('domcontentloaded', timeout=PAGE_LOAD_TIMEOUT_MS)
    current_url = getattr(page, 'url', '') or ''
    try:
        markup = page.content()
    except Exception:
        markup = ''
    if allow_restore and isinstance(markup, str) and dom.is_login(markup, current_url):
        progress = getattr(b, 'PROGRESS', None)
        if callable(progress):
            progress('登录状态已过期，正在自动恢复登录…')
        if _restore_session_headless(b, playwright=playwright, force=True):
            _sync_session_cookies(context, b)
            page.goto(url, wait_until='domcontentloaded', timeout=PAGE_LOAD_TIMEOUT_MS)
    return page


def _open_in_browser(b, url, *, title=None, allow_restore=True):
    """Ensure the active account's browser is running with synced cookies and open `url`."""
    from playwright.sync_api import sync_playwright
    if allow_restore and not _has_session_cookies(b):
        _restore_session_headless(b)
    b.ensure_chrome(app=False)
    with sync_playwright() as p:
        context = None
        try:
            context = _open_fill_context(p, b)
            _open_page_in_context(b, context, url, title=title, playwright=p, allow_restore=allow_restore)
        finally:
            if context is not None:
                b.close_context(context)


def _wait_for_answer_editors(page, questions, answers):
    """Share one readiness budget only among the editors this draft will use."""
    targets = []
    for question in questions:
        qid = str(question.get('id', ''))
        saved = answers.get(qid)
        if (not re.fullmatch(r'\d+', qid) or not isinstance(saved, dict)
                or saved.get('signature') != question.get('signature')
                or (saved.get('value') in (None, '', []) and not saved.get('files'))):
            continue
        if question.get('type') not in {'essay', 'blank', 'upload'} and not saved.get('files'):
            continue
        targets.append({'id': qid, 'type': question.get('type'),
                        'names': question.get('blank_names') or [],
                        'text': saved.get('value') not in (None, '', []),
                        'files': bool(saved.get('files'))})
    if not targets:
        return True
    try:
        page.wait_for_function("""targets => targets.every(target => {
            const id = target.id;
            const candidateRoots = [...document.querySelectorAll(
                `.singleQuesId[data="${id}"], .singleQuesId[data-questionid="${id}"], ` +
                `.questionLi[data="${id}"], .questionLi[data-questionid="${id}"], ` +
                `.singleQuesId:has(input[name="type${id}"]), ` +
                `.questionLi:has(input[name="type${id}"]), .TiMu:has(input[name="type${id}"])`)];
            const leaves = candidateRoots.filter(e => !candidateRoots.some(n => n !== e && e.contains(n)));
            // Missing or ambiguous roots will be skipped by fill_page, not awaited.
            if (leaves.length !== 1) return true;
            const root = leaves[0], name = null;
        """ + _UE_EDITORS + """
            const visible = e => !!e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
            const readyEditors = editors.filter(e => e.body.isContentEditable && typeof e.setContent === 'function');
            const controls = [...root.querySelectorAll('textarea, input:not([type]), input[type=text], input[type=number]')]
                .filter(e => visible(e) && !e.disabled && !e.readOnly);
            const hasText = () => controls.length === 1 || readyEditors.length === 1 ||
                [...root.querySelectorAll('[contenteditable=true]')].some(e => visible(e) && e.isContentEditable) ||
                [...root.querySelectorAll('iframe')].some(e => {
                    try { return visible(e) && e.contentDocument?.body?.isContentEditable; }
                    catch (_) { return false; }
                });
            const textReady = !target.text || (target.type === 'blank' ? target.names.every(n =>
                controls.some(e => e.name === n || e.id === n) ||
                readyEditors.some(e => [e.key,e.textarea?.id,e.textarea?.name].includes(n))) :
                target.type !== 'essay' || hasText());
            const toolbars = [...root.querySelectorAll('.edui-for-attachment_new')].filter(visible);
            const filesReady = !target.files || (toolbars.length ?
                toolbars.length === 1 && readyEditors.length === 1 : !!root.querySelector('input[type=file]'));
            return textReady && filesReady;
        })""", arg=targets, timeout=EDITOR_TIMEOUT_MS)
        return True
    except Exception:
        # Filling still checks each control and skips anything that is not ready.
        return False


def _activate_page(backend, context, page):
    """Bring `page` cleanly to the front across Chrome, Edge, and unit mocks."""
    runtime = getattr(backend, 'runtime', None)
    activate = getattr(runtime, 'activate_page', None)
    if callable(activate):
        activate(context, page)
    elif hasattr(page, 'bring_to_front'):
        page.bring_to_front()


def open_assignment(key):
    b = _backend()
    with b.browser_operation():
        record = _record(key)
        if record.get('source_kind') == 'lab_report':
            from homework_lab_fill import open_assignment as open_lab
            return open_lab(key)
        if record.get('source_kind') == 'exam':
            exam_url = record.get('answer_url') or record.get('work_url') or _entry(record)
            if exam_url and dom.platform_url(exam_url):
                _open_in_browser(b, exam_url, title=record.get('title'))
                return {'message': '已打开学习通考试页面'}
        if record.get('source_kind') == 'renwu_task' and record.get('answer_url') and dom.platform_url(record['answer_url']):
            _open_in_browser(b, record['answer_url'], title=record.get('title'))
            return {'message': '已打开学习通分组/实践任务页面'}
        entry = _entry(record)
        from homework_navigation import resolve_work_page
        from playwright.sync_api import sync_playwright
        final, error = None, None
        restored = False
        b.ensure_chrome(app=False)
        open_fast = getattr(b, '_open_fast_or_browser_context', None)
        if callable(open_fast):
            fast_ctx = open_fast(True)
            if fast_ctx is None:
                restored = _restore_session_headless(b)
                if restored:
                    fast_ctx = open_fast(True)
            if fast_ctx is not None:
                try:
                    _, final = resolve_work_page(fast_ctx, record, b.fetch_html)
                except Exception as exc:
                    final = None
                    if not restored and 'LOGIN_REQUIRED' in str(exc):
                        fast_ctx.close()
                        fast_ctx = None
                        restored = _restore_session_headless(b)
                        if restored:
                            fast_ctx = open_fast(True)
                            if fast_ctx is not None:
                                try:
                                    _, final = resolve_work_page(fast_ctx, record, b.fetch_html)
                                except Exception:
                                    final = None
                finally:
                    if fast_ctx is not None:
                        fast_ctx.close()
        with sync_playwright() as p:
            context = None
            try:
                context = _open_fill_context(p, b)
                if final is None:
                    try:
                        _, final = resolve_work_page(context, record, b.fetch_html)
                    except Exception as exc:
                        if not restored and 'LOGIN_REQUIRED' in str(exc):
                            restored = _restore_session_headless(b, playwright=p)
                            if restored:
                                _sync_session_cookies(context, b)
                                try:
                                    _, final = resolve_work_page(context, record, b.fetch_html)
                                except Exception as retry_exc:
                                    error = retry_exc
                            else:
                                error = exc
                        else:
                            error = exc
                # Exactly one window: the verified do-homework page. The stored entry
                # usually lands on a notice, list or redirect page, so opening it first
                # left a second, wrong window behind on every click.
                _open_page_in_context(
                    b,
                    context,
                    final or entry,
                    title=record.get('title'),
                    playwright=p,
                    allow_restore=not restored,
                )
            finally:
                if context is not None:
                    b.close_context(context)
        if error:
            raise error
    return {'message': '已打开作业'}


def fill_assignment(key):
    b = _backend()
    if _record(key).get('source_kind') == 'lab_report':
        from homework_lab_fill import fill_assignment as fill_lab
        return fill_lab(key)
    with b.browser_operation():
        return _fill_assignment(key)


def _with_local_files(b, answers):
    """Copy of the drafts with local attachment paths added for this fill only."""
    fill_answers = {}
    for qid, saved in answers.items():
        if isinstance(saved, dict) and saved.get('files'):
            saved = dict(saved)
            saved['_local_files'] = _local_attachment_files(b, saved.get('files'))
        fill_answers[qid] = saved
    return fill_answers


def _local_attachment_files(b, files):
    """Resolve saved attachment records to files inside this project's data dir."""
    roots = [(Path(b.DATA_DIR) / 'answer_attachments').resolve()]
    runtime_data = getattr(getattr(b, 'runtime', None), 'DATA_DIR', None)
    if runtime_data is not None:
        fallback = (Path(runtime_data) / 'answer_attachments').resolve()
        if fallback not in roots:
            roots.append(fallback)
    resolved = []
    for info in files or []:
        if not isinstance(info, dict):
            continue
        file_id = str(info.get('id') or '')
        name = Path(str(info.get('path') or '')).name
        if not file_id or Path(name).stem != file_id:
            continue
        for root in roots:
            path = (root / name).resolve()
            if path.is_relative_to(root) and path.is_file():
                resolved.append({'path': str(path), 'name': info.get('name') or name})
                break
    return resolved


# How long one click of 「前往交作业」 waits for the student to pass the exam
# notice (agree + security check) before giving up.
EXAM_ENTRY_WAIT_S = 180
# How long the exam may have no open tab (between the notice closing and the
# answer sheet opening) before the wait counts as abandoned.
EXAM_TAB_LOST_GRACE_S = 5

# Ticks the notice page's "我已阅读并同意" box with a real click so the page's
# own handlers run. Only an unticked control whose label says 同意/已阅读 is
# touched; the CAPTCHA and the "进入考试" button are always left to the student.
_TICK_EXAM_AGREE = r"""() => {
    const visible = e => !!e && !!e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
    const agreeText = /(已阅读|同意|知晓|承诺)/;
    const labelText = e => ((e.labels && [...e.labels].map(l => l.innerText).join(' ')) ||
        e.closest('label')?.innerText || e.parentElement?.innerText || '').slice(0, 200);
    for (const box of document.querySelectorAll('input[type=checkbox]')) {
        if (box.disabled || box.checked || !agreeText.test(labelText(box))) continue;
        const target = visible(box) ? box : (box.labels?.[0] || box.closest('label') || box.nextElementSibling);
        if (!visible(target)) continue;
        target.click();
        return box.checked ? 'ticked' : 'clicked';
    }
    // Chaoxing also draws the box as a styled span/i next to the agreement text.
    for (const el of document.querySelectorAll('[class*=check], [class*=agree], [id*=agree]')) {
        if (el.matches('input, button, a') || !visible(el)) continue;
        const text = (el.innerText || el.parentElement?.innerText || '').slice(0, 200);
        if (!agreeText.test(text) || text.length > 120) continue;
        if (/(^|\s|-)(checked|active|on|cur|selected)(\s|$)/.test(el.className || '')) return 'already';
        el.click();
        return 'clicked';
    }
    return '';
}"""


def _find_exam_pages(context, exam_id):
    """(answer page, notice page) of this exam among the open tabs, either may be None."""
    ans_page = notes_page = None
    for pg in list(context.pages):
        pu = (getattr(pg, 'url', '') or '').lower()
        if not pu or not any(tok in pu for tok in ('/exam-ans/', '/exam/phone/', '/mooc2/exam/', '/exam/test/')):
            continue
        if exam_id and exam_id not in pu:
            # Check hidden input if examId is omitted from URL
            try:
                has_eid = pg.evaluate('(eid) => !!document.querySelector(`input[value="${eid}"]`)', exam_id)
            except Exception:
                has_eid = False
            if not has_eid:
                continue
        if 'reversionteststartnew' in pu or '/exam/phone/start' in pu or '/test/dotest' in pu:
            return pg, notes_page
        if 'examnotes' in pu or 'task-exam' in pu:
            notes_page = pg
            continue
        # The answer sheet's URL changes between Chaoxing versions (e.g. the
        # start page redirects to /mooc2/exam/preview), so its questions decide.
        try:
            has_questions = pg.evaluate(
                '() => !!document.querySelector(".questionLi, .singleQuesId, .TiMu")')
        except Exception:
            has_questions = False
        if has_questions and ans_page is None:
            ans_page = pg
    return ans_page, notes_page


def _wait_for_exam_answer_page(context, exam_id, notes_page, progress):
    """Tick 同意 on the notice page, then wait for the student to enter the answer sheet.

    Returns (answer page, None), or (None, reason) where reason is 'timeout',
    'closed' (every tab of this exam was closed) or 'browser_closed'.
    """
    ticked = set()
    deadline = time.monotonic() + EXAM_ENTRY_WAIT_S
    last_shown = None
    lost_since = None
    browser = getattr(context, 'browser', None)
    while True:
        # Closing the whole window ends the CDP connection: stop at once instead
        # of holding the job (and the browser lock) until the timeout.
        try:
            if browser is not None and not browser.is_connected():
                return None, 'browser_closed'
        except Exception:
            return None, 'browser_closed'
        ans_page, current_notes = _find_exam_pages(context, exam_id)
        if ans_page is not None:
            return ans_page, None
        notes_page = current_notes or notes_page
        if notes_page is not None and notes_page.is_closed():
            notes_page = None
        # Entering the exam may close the notice tab a moment before the answer
        # tab appears, so only give up once no tab has turned up for a few seconds.
        if notes_page is None:
            lost_since = lost_since or time.monotonic()
            if time.monotonic() - lost_since > EXAM_TAB_LOST_GRACE_S:
                return None, 'closed'
        else:
            lost_since = None
        # Tick once per loaded notice page; a reload (e.g. failed CAPTCHA) gets a new URL/state.
        mark = (id(notes_page), getattr(notes_page, 'url', ''))
        if notes_page is not None and mark not in ticked:
            try:
                if notes_page.evaluate('() => document.readyState') != 'loading':
                    notes_page.evaluate(_TICK_EXAM_AGREE)
                    ticked.add(mark)
            except Exception:
                pass
        remaining = int(deadline - time.monotonic())
        if remaining <= 0:
            return None, 'timeout'
        if remaining // 10 != last_shown:
            last_shown = remaining // 10
            # Wording avoids the UI's step keywords (核/完/存/写/填/传/第) so the
            # progress sheet stays on its first step while waiting.
            progress(f'请在学习通窗口勾选同意、通过安全验证并进入答卷（剩余 {remaining} 秒）')
        # Sync Playwright only takes in browser events (new tabs, navigations,
        # closed pages, a lost connection) while one of its calls runs;
        # time.sleep would freeze context.pages, page.url and is_connected().
        # Waiting for a new tab keeps events flowing even when no tab is open,
        # and returns early when the answer tab opens.
        started = time.monotonic()
        try:
            context.wait_for_event('page', timeout=1000)
        except Exception:
            # Timed out (normal) or the browser went away (checked next loop).
            rest = 1 - (time.monotonic() - started)
            if rest > 0.05 and browser is not None and browser.is_connected():
                time.sleep(rest)


def _exam_stem_key(text):
    """Question text with whitespace and punctuation removed, for cross-page comparison."""
    return re.sub(r'[\W_]+', '', str(text or ''))


def _same_exam_stem(a, b):
    import difflib
    ka, kb = _exam_stem_key(a), _exam_stem_key(b)
    if not ka or not kb:
        return False
    if ka == kb:
        return True
    short, long_ = sorted((ka, kb), key=len)
    if len(short) < 20:
        return False
    # The PC sheet may wrap the stem with a number/type/score heading ("1.（论述题，100分）").
    if short in long_ and len(short) >= 0.8 * len(long_):
        return True
    return difflib.SequenceMatcher(None, ka, kb, autojunk=False).ratio() >= 0.95


def _rebind_exam_answers(live_questions, stored_questions, answers):
    """Carry saved exam answers over to the PC answer sheet's own question signatures.

    Exam questions are read from the phone look-detail page, but filled on the PC
    answer sheet; the two pages mark the same question up differently, so the
    markup-based signatures never agree. A saved answer is moved over only when
    it still matches the stored question it was written for, and that question's
    text matches a live question with the same id (or, failing that, exactly one
    live question). Anything else keeps its old signature and is skipped as changed.
    """
    stored = {str(q.get('id')): q for q in stored_questions or [] if q.get('id')}
    live = {str(q.get('id')): q for q in live_questions or [] if q.get('id')}
    rebound = {}
    for qid, saved in answers.items():
        qid = str(qid)
        old = stored.get(qid)
        if (not isinstance(saved, dict) or qid in live and live[qid].get('signature') == saved.get('signature')
                or not old or saved.get('signature') != old.get('signature')):
            rebound[qid] = saved
            continue
        target = live.get(qid) if qid in live and _same_exam_stem(live[qid].get('text'), old.get('text')) else None
        if target is None and qid not in live:
            hits = [q for q in live.values() if _same_exam_stem(q.get('text'), old.get('text'))]
            target = hits[0] if len(hits) == 1 else None
        if target is None or str(target['id']) in rebound:
            rebound[qid] = saved
            continue
        rebound[str(target['id'])] = dict(saved, signature=target.get('signature'))
    return rebound


def _fill_exam_assignment(b, record, answers):
    """Fill essay/PDF into the Chaoxing exam answer tab.

    One click: opens the notice page, ticks 同意, waits for the student to pass
    the security check (never bypassed) and enter the answer sheet, then fills.
    """
    from playwright.sync_api import sync_playwright
    progress = getattr(b, 'PROGRESS', lambda message: None)
    exam_meta = record.get('exam_meta') or {}
    exam_id = str(exam_meta.get('exam_id') or '')
    exam_url = record.get('answer_url') or record.get('work_url') or _entry(record)
    b.ensure_chrome(app=False)
    with sync_playwright() as p:
        context = None
        try:
            context = _open_fill_context(p, b)
            if b.CONNECTED_BROWSER is None:
                return {'filled': [], 'skipped': [], 'message': '尚未连接到专用学习通窗口，请重新打开后再填入。'}
            ans_page, notes_page = _find_exam_pages(context, exam_id)

            if ans_page is None:
                if notes_page is None:
                    progress('正在打开考试须知页…')
                    blanks = [pg for pg in context.pages if runtime.is_blank_or_loading_url(getattr(pg, 'url', ''))]
                    notes_page = blanks[-1] if blanks else context.new_page()
                    runtime.show_loading_splash(notes_page, record.get('title'))
                    _activate_page(b, context, notes_page)
                    if exam_url and dom.platform_url(exam_url):
                        notes_page.goto(exam_url, wait_until='domcontentloaded', timeout=PAGE_LOAD_TIMEOUT_MS)
                        try:
                            notes_markup = notes_page.content()
                        except Exception:
                            notes_markup = ''
                        if isinstance(notes_markup, str) and dom.is_login(notes_markup, getattr(notes_page, 'url', '') or ''):
                            if _restore_session_headless(b, playwright=p, force=True):
                                _sync_session_cookies(context, b)
                                notes_page.goto(exam_url, wait_until='domcontentloaded', timeout=PAGE_LOAD_TIMEOUT_MS)
                else:
                    _activate_page(b, context, notes_page)
                    notes_page.wait_for_load_state('domcontentloaded', timeout=PAGE_LOAD_TIMEOUT_MS)
                ans_page, why = _wait_for_exam_answer_page(context, exam_id, notes_page, progress)
                if ans_page is None:
                    message = {
                        'browser_closed': '学习通窗口已关闭，已停止等待。需要填入时再点一次「前往交作业」。',
                        'closed': '考试页面已关闭，已停止等待。需要填入时再点一次「前往交作业」。',
                    }.get(why, f'等待 {EXAM_ENTRY_WAIT_S // 60} 分钟仍未进入答卷页。'
                               '请在窗口中完成安全验证进入答卷后，再点一次「前往交作业」。')
                    return {'filled': [], 'skipped': [], 'message': message}
                progress('已进入答卷页，正在填入…')

            _activate_page(b, context, ans_page)
            ans_page.wait_for_load_state('domcontentloaded', timeout=PAGE_LOAD_TIMEOUT_MS)
            markup = ans_page.content()
            questions = dom.parse_questions(markup, ans_page.url) or record.get('questions') or []
            if not questions:
                return {'filled': [], 'skipped': [], 'message': '已定位考试答卷页，但暂未识别到题目输入框。'}
            answers = _rebind_exam_answers(questions, record.get('questions'), answers)
            _wait_for_answer_editors(ans_page, questions, answers)
            fill_answers = _with_local_files(b, answers)
            result = fill_page(ans_page, questions, fill_answers)
            result['message'] = f"已填入 {len(result['filled'])} 题，跳过 {len(result['skipped'])} 题。请在网页核对后自行提交。"
            return result
        except Exception as exc:
            return {'filled': [], 'skipped': [], 'message': '打开或填入失败：' + b.safe_error(exc)}
        finally:
            if context is not None:
                b.close_context(context)


def _fill_assignment(key):
    b = _backend()
    record = _record(key)
    if b.effective_record(record).get('local_settings', {}).get('completed'):
        return {'filled': [], 'skipped': [], 'message': '此作业已在本机标记完成，请先撤销该标记再填入。'}
    if record.get('source_kind') == 'renwu_task' and record.get('answer_url') and dom.platform_url(record['answer_url']):
        _open_in_browser(b, record['answer_url'], title=record.get('title'))
        skipped = [str(q.get('id')) for q in record.get('questions', []) if q.get('id')]
        return {'filled': [], 'skipped': skipped, 'message': '已打开学习通分组/实践任务页面，请在网页中填写或上传附件后提交。'}
    draft = b.load_draft(key)
    answers = draft.get('answers') or {}
    if not isinstance(answers, dict) or not any(isinstance(v, dict) and (v.get('value') not in (None, '', []) or v.get('files')) for v in answers.values()):
        return {'filled': [], 'skipped': [], 'message': '请先在助手里保存每道题的答案。'}
    if record.get('source_kind') == 'exam':
        return _fill_exam_assignment(b, record, answers)
    url = _entry(record)
    if not dom.record_identities(record):
        return {'filled': [], 'skipped': [], 'message': '作业身份尚未核实，请先刷新。'}
    has_attachments = any(isinstance(v, dict) and v.get('files') for v in answers.values())
    from homework_navigation import resolve_work_page
    from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError
    progress = getattr(b, 'PROGRESS', lambda message: None)
    progress('正在连接学习通窗口…')
    # Resolve and validate first; opening the notice/list here would load the
    # same assignment twice and race the later page lookup during redirects.
    b.ensure_chrome(app=False)
    prefetch_executor = None
    prefetch_future = None
    open_fast = getattr(b, '_open_fast_or_browser_context', None)
    if callable(open_fast):
        from concurrent.futures import ThreadPoolExecutor

        def _prefetch_resolve():
            fast_ctx = open_fast(True)
            if fast_ctx is None:
                return None
            rec_copy = dict(record)
            try:
                resolved_detail, resolved_final = resolve_work_page(fast_ctx, rec_copy, b.fetch_html)
                return resolved_detail, resolved_final, rec_copy
            finally:
                fast_ctx.close()

        prefetch_executor = ThreadPoolExecutor(max_workers=1)
        prefetch_future = prefetch_executor.submit(_prefetch_resolve)
    try:
        with sync_playwright() as p:
            context = None
            phase = 'connect'
            try:
                context = _open_fill_context(p, b)
                # Never create a disposable browser whose closure would discard the
                # filled answers. The dedicated Chrome must remain connected via CDP.
                if b.CONNECTED_BROWSER is None:
                    return {'filled': [], 'skipped': [], 'message': '尚未连接到专用学习通窗口，请重新打开后再填入。'}
                # Fresh detail metadata is checked before any answer operation. A
                # cached pending status/deadline is insufficient if the teacher closed
                # the assignment since the assistant's last refresh.
                progress('正在核实作业状态…')
                phase = 'verify'
                if prefetch_future is not None and not prefetch_future.done():
                    for existing in context.pages:
                        if runtime.is_blank_or_loading_url(getattr(existing, 'url', '')):
                            runtime.show_loading_splash(existing, record.get('title'))
                resolved = None
                if prefetch_future is not None:
                    try:
                        resolved = prefetch_future.result()
                    except Exception:
                        resolved = None
                if resolved is not None:
                    detail, detail_final, resolved_rec = resolved
                    for field in ('identities', 'title'):
                        if resolved_rec.get(field):
                            record[field] = resolved_rec[field]
                else:
                    detail, detail_final = resolve_work_page(context, record, b.fetch_html)
                url = detail_final
                if not _identity_matches(record, detail, detail_final):
                    return {'filled': [], 'skipped': [], 'message': '作业详情身份不一致，已停止填入。'}
                if _read_only_url(detail_final):
                    return {'filled': [], 'skipped': [], 'message': '作业详情为只读查看页面，未填入。'}
                b.update_metadata(record, detail, detail_final)
                reason = _deadline_reason(record, defer_missing=has_attachments)
                if reason:
                    return {'filled': [], 'skipped': [], 'message': reason}
                matches = [existing for existing in context.pages if existing.url == url]
                blanks = [existing for existing in context.pages if runtime.is_blank_or_loading_url(getattr(existing, 'url', ''))]
                page = matches[-1] if matches else (blanks[-1] if blanks else context.new_page())
                if not matches:
                    runtime.show_loading_splash(page, record.get('title'))
                _activate_page(b, context, page)
                progress('正在加载学习通作答页…')
                phase = 'page'
                if not matches:
                    page.goto(url, wait_until='domcontentloaded', timeout=PAGE_LOAD_TIMEOUT_MS)
                else:
                    # Do not reload a page that may already contain the user's work.
                    page.wait_for_load_state('domcontentloaded', timeout=PAGE_LOAD_TIMEOUT_MS)
                phase = 'verify'
                markup = page.content()
                if dom.is_login(markup, page.url):
                    if _restore_session_headless(b, playwright=p, force=True):
                        _sync_session_cookies(context, b)
                        page.goto(url, wait_until='domcontentloaded', timeout=PAGE_LOAD_TIMEOUT_MS)
                        markup = page.content()
                    if dom.is_login(markup, page.url):
                        return {'filled': [], 'skipped': [], 'message': '学习通登录已失效，请在打开的窗口登录，再重试填入。'}
                if not _identity_matches(record, markup, page.url):
                    return {'filled': [], 'skipped': [], 'message': '作业身份与已保存答案不一致，已停止填入。'}
                b.update_metadata(record, markup, page.url)
                reason = _deadline_reason(record, defer_missing=has_attachments)
                if reason:
                    return {'filled': [], 'skipped': [], 'message': reason}
                # A report/review page must never receive answer writes.
                root = dom.parse(markup)
                displayed_status = ' '.join(dom.clean_text(n) for n in root.all() if set(n.attrs.get('class', '').split()) & {'workStatus', 'status', 'statusText'})
                if _read_only_url(page.url) or dom.explicit_status(displayed_status) == 'submitted':
                    return {'filled': [], 'skipped': [], 'message': '网页显示此作业已提交或处于查看模式，未填入。'}
                questions = dom.parse_questions(markup, page.url)
                if not questions:
                    entry = dom.phone_entry(markup, page.url)
                    if entry and dom.platform_url(entry):
                        phase = 'page'
                        page.goto(entry, wait_until='domcontentloaded', timeout=PAGE_LOAD_TIMEOUT_MS)
                        phase = 'verify'
                        markup = page.content()
                        if dom.is_login(markup, page.url) or _read_only_url(page.url) or not _identity_matches(record, markup, page.url):
                            return {'filled': [], 'skipped': [], 'message': '作答页面的登录或作业身份校验未通过，未填入。'}
                        b.update_metadata(record, markup, page.url)
                        reason = _deadline_reason(record, defer_missing=has_attachments)
                        if reason:
                            return {'filled': [], 'skipped': [], 'message': reason}
                        questions = dom.parse_questions(markup, page.url)
                if not questions:
                    return {'filled': [], 'skipped': [], 'message': '未识别到可填写的题目，已保留原网页供你处理。'}
                diagnostics = dom.question_diagnostics(markup, questions)
                if len({q['id'] for q in questions}) != len(questions):
                    return {'filled': [], 'skipped': [], 'message': '页面题目编号重复，已停止填入。'}
                progress('正在准备答案控件…')
                _wait_for_answer_editors(page, questions, answers)
                # Page scripts can randomize option order during editor startup.
                # Reparse the actual displayed question immediately before matching.
                markup = page.content()
                questions = dom.parse_questions(markup, page.url)
                # Deferring the missing date only opens the page. It does not grant
                # permission to write until this exact attachment editor is ready.
                reason = _deadline_reason(record)
                if reason and not (has_attachments and _deadline_reason(record, defer_missing=True) is None and
                                   _attachment_page_editable(page, questions, answers)):
                    return {'filled': [], 'skipped': [], 'message': reason}
                # Keep the persisted draft format unchanged.  The extra local file
                # paths only live for this fill operation and are never returned to
                # the UI or written back to disk.
                fill_answers = _with_local_files(b, answers)
                progress('正在填入答案…')
                result = fill_page(page, questions, fill_answers, progress=progress)
                result['message'] = f"已填入 {len(result['filled'])} 题，跳过 {len(result['skipped'])} 题。"
                if not diagnostics['complete']:
                    result['message'] += ' 当前页面未确认包含全部题目，其他页未自动填入。'
                return result
            except PlaywrightTimeoutError as exc:
                if phase == 'page':
                    return {'filled': [], 'skipped': [], 'message': '学习通作答页加载超时，尚未填入答案。已保留网页，请待页面加载完成后重试。'}
                return {'filled': [], 'skipped': [], 'message': '打开或填入失败：' + b.safe_error(exc)}
            except Exception as exc:
                return {'filled': [], 'skipped': [], 'message': '打开或填入失败：' + b.safe_error(exc)}
            finally:
                if context is not None:
                    b.close_context(context)
    finally:
        if prefetch_future is not None:
            prefetch_future.cancel()
        if prefetch_executor is not None:
            prefetch_executor.shutdown(wait=False)
