"""Headed Patchright acceptance for the current modal/drawer-based workbench.

Use tests/run-local.sh with RELAY_BROWSER_TEST=1 so all writes use its temporary DB.
The dependency-free browser-cdp.mjs additionally covers full path-HTTP discovery,
all viewport widths and both identity types. Never print one-time credentials.
"""
import os
import re
import secrets
import traceback
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from patchright.sync_api import expect, sync_playwright

URL = os.environ['RELAY_TEST_URL'].rstrip('/')
ADMIN = Path(os.environ['RELAY_TEST_ADMIN']).read_text().strip()
CHROME = os.environ.get('RELAY_CHROME')
TOKEN_PATTERN = re.compile(r'(?:pa|pr)_[A-Za-z0-9_-]{43}')


def redact(value):
    return TOKEN_PATTERN.sub('[credential]', str(value)).replace(ADMIN, '[credential]')


def main():
    errors, external, http_errors, expected_http_errors = [], [], [], {}
    logged_in = False
    initial_401 = 0
    suffix = secrets.token_hex(5)
    slug, name = 'patchright-' + suffix, '晨雾 · 协作验收空间'
    project = '/admin/projects/' + slug
    with TemporaryDirectory(prefix='relay-patchright-') as profile, sync_playwright() as p:
        browser = p.chromium.launch_persistent_context(
            profile, headless=os.environ.get('RELAY_BROWSER_HEADLESS') == '1',
            executable_path=CHROME, viewport={'width':1280, 'height':960},
            reduced_motion='reduce',
        )
        try:
            page = browser.pages[0]
            page.on('pageerror', lambda exc: errors.append(redact(exc)))
            page.on('console', lambda msg: errors.append(redact(msg.text)) if msg.type == 'error' and not msg.text.startswith('Failed to load resource:') else None)

            def request_seen(req):
                parsed = urlsplit(req.url)
                if parsed.scheme in ('http', 'https') and parsed.netloc != urlsplit(URL).netloc:
                    external.append(redact(req.url))

            def response_seen(response):
                nonlocal initial_401
                if response.status < 400:
                    return
                path = urlsplit(response.url).path
                expected = (response.status, redact(path))
                if expected_http_errors.get(expected, 0) > 0:
                    expected_http_errors[expected] -= 1
                elif not logged_in and path == '/admin/projects' and response.status == 401 and initial_401 == 0:
                    initial_401 += 1
                else:
                    http_errors.append({'status':response.status, 'path':redact(path)})

            def native_dialog(dialog):
                errors.append('Unexpected native JavaScript dialog: ' + dialog.type)
                dialog.dismiss()

            page.on('request', request_seen)
            page.on('response', response_seen)
            page.on('dialog', native_dialog)

            def api(path, method='GET', data=None, path_credential=False, expected_status=200):
                # Credential URLs intentionally receive no admin cookie or auth header.
                if expected_status >= 400:
                    key = (expected_status, redact(urlsplit(path).path))
                    expected_http_errors[key] = expected_http_errors.get(key, 0) + 1
                result = page.evaluate('''async ({path,method,data,pathCredential}) => {
                    const response = await fetch(path, {method,
                        credentials:pathCredential?'omit':'same-origin',
                        headers:{'Content-Type':'application/json'},
                        ...(data===null?{}:{body:JSON.stringify(data)})});
                    return {status:response.status, body:await response.json()};
                }''', {'path':path, 'method':method, 'data':data, 'pathCredential':path_credential})
                if expected_status < 400:
                    assert 200 <= result['status'] < 300, 'Unexpected API HTTP ' + str(result['status'])
                else:
                    assert result['status'] == expected_status, 'Expected claim rejection HTTP ' + str(expected_status)
                return result['body']

            def refresh():
                page.locator('#refresh[aria-label="刷新工作台"]').click()
                expect(page.locator('#refresh')).to_be_enabled()
                expect(page.locator('#workspace')).not_to_have_attribute('aria-busy', 'true')

            def entry_title(title):
                return page.locator('.entry-title').filter(has_text=re.compile('^' + re.escape(title) + '$'))

            def feed_row(title):
                return page.locator('.feed-row').filter(has=entry_title(title))

            def claim_detail(entry, claimant):
                assert entry['claimed_at'], 'Claim has a persisted timestamp'
                details = page.locator('#details .task-claim-details')
                expect(details).to_contain_text('已领取')
                expect(details).to_contain_text(claimant)
                stamp = page.evaluate('(value)=>date(value)', entry['claimed_at'])
                expect(details).to_contain_text(stamp)
                expect(details).to_contain_text('管理员登记' if entry['claim_source'] == 'admin' else '成员自行领取')
                expect(page.locator('#details').get_by_role('button', name='登记领取', exact=True)).to_have_count(0)

            def ready(title=name):
                expect(page.locator('#workspace h1')).to_have_text(title)
                expect(page.locator('#workspace')).not_to_have_attribute('aria-busy', 'true')

            def submit(form):
                assert form.evaluate('(f)=>f.checkValidity()'), 'Form must be valid'
                form.locator('button[type="submit"]').click()

            def open_entry(title):
                entry_title(title).click()
                expect(page.locator('#detail.entry-drawer')).to_be_visible()
                expect(page.locator('#details h2')).to_have_text(title)

            def escape_detail():
                page.keyboard.press('Escape')
                expect(page.locator('#detail')).not_to_be_visible()

            def no_overflow():
                size = page.evaluate('''() => ({width:innerWidth,
                    actual:document.documentElement.scrollWidth, body:document.body.scrollWidth})''')
                assert size['actual'] <= size['width'] and size['body'] <= size['width'], size

            page.goto(URL)
            page.wait_for_load_state('networkidle')
            expect(page.locator('#gate')).to_be_visible()
            page.get_by_label('管理员密钥').fill(ADMIN)
            page.get_by_role('button', name='进入工作台').click()
            expect(page.locator('#desk')).to_be_visible()
            logged_in = True
            page.locator('#create-project-trigger').click()
            form = page.locator('#modal #project-form')
            expect(form).to_be_visible()
            for field, value in {'slug':slug, 'name':name, 'description':'记录清晰的产出，为每一项任务找到下一位接班人。'}.items():
                form.locator('[name="'+field+'"]').fill(value)
            submit(form)
            ready()
            page.locator('#workspace .card-head').get_by_role('button', name='添加角色', exact=True).click()
            form = page.locator('#modal form')
            role_description = '<em>协调角色简介</em>：整理发布材料。'
            revised_role_description = '<em>协调角色简介</em>：整理发布材料，复核证据并交接。'
            form.locator('[name="name"]').fill('发布协调员')
            form.locator('[name="slug"]').fill('coordinator')
            form.locator('[name="description"]').fill(role_description)
            submit(form)
            expect(page.locator('#workspace .role')).to_have_count(1)
            assert api(project)['roles'][0]['description'] == role_description
            page.locator('#workspace .role').get_by_role('button', name='编辑描述', exact=True).click()
            expect(page.locator('#modal [name="description"]')).to_have_value(role_description)
            page.locator('#modal [name="description"]').fill(revised_role_description)
            page.locator('#modal').get_by_role('button', name='保存描述', exact=True).click()
            expect(page.locator('#modal')).not_to_be_visible()
            ready()
            expect(page.locator('#workspace .role')).to_contain_text(revised_role_description)
            expect(page.locator('#workspace .role em')).to_have_count(0)
            assert api(project)['roles'][0]['description'] == revised_role_description
            page.locator('#workspace .role').get_by_role('button', name='签发接入密钥').click()
            expect(page.locator('#modal')).to_be_visible()
            http_url = page.locator('#modal pre').first.inner_text().strip()
            assert TOKEN_PATTERN.search(http_url), 'One-time pure HTTP credential is present'
            assert http_url.startswith(URL + '/connect/') and http_url.endswith('/api/v1')
            assert 'Authorization: Bearer ' in page.locator('#modal').inner_text()
            page.locator('#modal [data-close-modal]').click()
            expect(page.locator('#modal')).not_to_be_visible()
            ready()

            agent_name = 'Iris · 发布复核员'
            agent_description = '<em>智能体简介</em>：汇总研究证据并核验交付结论。'
            agent_duties = '<strong>当前职责</strong>：整理验收清单，复核发布证据。'
            page.locator('#agents-link').click()
            ready('智能体目录')
            page.locator('#workspace .top').get_by_role('button', name='登记智能体', exact=True).click()
            form = page.locator('#modal form')
            for field, value in {'slug':'iris-' + suffix, 'name':agent_name, 'description':agent_description}.items():
                form.locator('[name="'+field+'"]').fill(value)
            submit(form)
            ready(agent_name)
            agent = next(row for row in api('/admin/agents')['agents'] if row['slug'] == 'iris-' + suffix)
            page.locator('#workspace').get_by_role('button', name='签发全局密钥', exact=True).click()
            expect(page.locator('#modal')).to_be_visible()
            agent_http = page.locator('#modal pre').first.inner_text().strip()
            assert agent_http.startswith(URL + '/connect/') and agent_http.endswith('/api/v1')
            assert TOKEN_PATTERN.search(agent_http), 'Global path credential is present only in one-time UI'
            page.locator('#modal [data-close-modal]').click()
            page.locator('#workspace').get_by_role('button', name='返回工作空间', exact=True).click()
            ready()
            page.locator('#workspace .card-head').get_by_role('button', name='添加绑定', exact=True).click()
            form = page.locator('#modal form.new-binding')
            form.locator('[name="agent_id"]').select_option(agent['id'])
            form.locator('[name="duties"]').fill(agent_duties)
            submit(form)
            expect(page.locator('#modal')).not_to_be_visible()
            ready()
            expect(page.locator('#workspace .binding-row')).to_contain_text(agent_description)
            expect(page.locator('#workspace .binding-row')).to_contain_text(agent_duties)
            expect(page.locator('#workspace .binding-row em, #workspace .binding-row p strong')).to_have_count(0)

            # Prove that the path URLs work without the admin session and retain real member context.
            member_rows = api(http_url + '/members', path_credential=True)['members']
            role_member = next(row for row in member_rows if row['type'] == 'role' and row['id'] == 'coordinator')
            agent_member = next(row for row in member_rows if row['type'] == 'agent' and row['id'] == agent['id'])
            assert role_member['description'] == revised_role_description and role_member['write_access']
            assert agent_member['description'] == agent_description and agent_member['duties'] == agent_duties
            assert agent_member['write_access']
            assert api(agent_http + '/workspaces/' + slug + '/members', path_credential=True)['members'] == member_rows
            title = '证据就绪：发布检查清单已归档'
            content = '<em>交班内容必须按纯文本显示</em>\n请检查任务分配和发布前的全部验收项。'
            created = api(http_url + '/entries', 'POST', {
                'job':'patchright-release', 'run_id':'evidence', 'kind':'output',
                'status':'needs_review', 'title':title, 'content':content,
                'source_url':'https://example.com/evidence',
            }, path_credential=True)
            page.locator('#refresh[aria-label="刷新工作台"]').click()
            expect(page.locator('.feed-row')).to_have_count(1)
            open_entry(title)
            for line in content.splitlines():
                expect(page.locator('#details .markdown-body')).to_contain_text(line)
            expect(page.locator('#details .markdown-body em')).to_have_count(0)
            expect(page.get_by_role('link', name='打开原始来源')).to_have_attribute('rel', 'noopener noreferrer')
            page.locator('#details').get_by_role('button', name='确认签收此交班').click()
            expect(page.locator('#details').get_by_role('button', name='撤销签收')).to_be_visible()
            assert api(project)['review_count'] == 0
            assert api(project + '/entries/' + str(created['id']))['status'] == 'needs_review'
            page.locator('#details').get_by_role('button', name='撤销签收').click()
            expect(page.locator('#details').get_by_role('button', name='确认签收此交班')).to_be_visible()
            assert api(project)['review_count'] == 1
            escape_detail()

            page.locator('#workspace .top').get_by_role('button', name='新增动态').click()
            form = page.locator('#modal form')
            form.locator('[name="title"]').fill('人工产出：发布说明已整理')
            form.locator('[name="content"]').fill('完成发布说明与变更摘要；接班人可以开始复核。')
            submit(form)
            expect(page.locator('.feed-row')).to_have_count(2)
            task_title = '待办任务：复核发布说明与证据'
            page.locator('#workspace .top').get_by_role('button', name='新增动态').click()
            form = page.locator('#modal form')
            form.locator('[name="kind"]').select_option('task')
            expect(form.locator('[name="status"]')).to_have_value('needs_review')
            assert not form.locator('[name="assignee"]').evaluate('(n)=>n.required')
            assert form.locator('[name="assignee"]').evaluate('(n)=>n.checkValidity()')
            expect(form.locator('[name="assignee"]').locator('..')).to_contain_text('指定接任务的人（可选）')
            expect(form.locator('[name="assignee"] option').first).to_have_text('不指定，允许成员自行领取')
            assert set(form.locator('[name="assignee"] option').evaluate_all('(rows)=>rows.map(n=>n.value).filter(Boolean)')) == {
                row['type'] + ':' + row['id'] for row in member_rows if row['write_access']
            }
            form.locator('[name="title"]').fill(task_title)
            form.locator('[name="assignee"]').select_option('role:coordinator')
            form.locator('[name="content"]').fill('请复核发布说明、记录遗漏事项，并将结论交给下一位协作成员。')
            submit(form)
            expect(page.locator('.feed-row')).to_have_count(3)
            stored = next(row for row in api(project)['items'] if row['title'] == task_title)
            assert stored['kind'] == 'task' and stored['assignee_type'] == 'role' and stored['assignee_id'] == 'coordinator'
            assert stored['claimed_by_id'] is None and stored['claimed_at'] is None, 'Publishing never claims a task'
            expect(feed_row(task_title)).to_contain_text('待领取')
            api(agent_http + '/workspaces/' + slug + '/entries/' + str(stored['id']) + '/claim', 'POST', {}, True, 403)
            assert api(project + '/entries/' + str(stored['id']))['claimed_by_id'] is None
            role_claim = api(http_url + '/entries/' + str(stored['id']) + '/claim', 'POST', {}, True)
            assert role_claim['claimed_by_type'] == 'role' and role_claim['claimed_by_id'] == 'coordinator'
            assert role_claim['claimed_by_name'] == '发布协调员' and role_claim['claim_source'] == 'self'
            refresh()
            expect(feed_row(task_title)).to_contain_text('已领取 · 发布协调员')
            open_entry(task_title)
            claim_detail(role_claim, '发布协调员')
            escape_detail()

            open_task_title = '开放任务：整理归档线索并交接'
            page.locator('#workspace .top').get_by_role('button', name='新增动态').click()
            form = page.locator('#modal form')
            form.locator('[name="kind"]').select_option('task')
            form.locator('[name="title"]').fill(open_task_title)
            form.locator('[name="content"]').fill('不指定接任务的人，允许可写成员自行领取并整理资料。')
            expect(form.locator('[name="assignee"]')).to_have_value('')
            submit(form)
            expect(page.locator('.feed-row')).to_have_count(4)
            open_task = next(row for row in api(project)['items'] if row['title'] == open_task_title)
            assert open_task['assignee_type'] is None and open_task['assignee_id'] is None
            assert open_task['claimed_by_id'] is None
            expect(feed_row(open_task_title)).to_contain_text('待领取')
            self_claim = api(agent_http + '/workspaces/' + slug + '/entries/' + str(open_task['id']) + '/claim', 'POST', {}, True)
            assert self_claim['claimed_by_type'] == 'agent' and self_claim['claimed_by_id'] == agent['id']
            assert self_claim['claimed_by_name'] == agent_name and self_claim['claim_source'] == 'self'
            repeated = api(agent_http + '/entries/' + str(open_task['id']) + '/claim?workspace=' + slug, 'POST', {}, True)
            assert repeated['claimed_at'] == self_claim['claimed_at'] and repeated['claim_source'] == 'self'
            api(http_url + '/entries/' + str(open_task['id']) + '/claim', 'POST', {}, True, 409)
            refresh()
            expect(feed_row(open_task_title)).to_contain_text('已领取 · ' + agent_name)
            open_entry(open_task_title)
            claim_detail(self_claim, agent_name)
            escape_detail()

            admin_task_title = '登记任务：复核本轮交付记录'
            page.locator('#workspace .top').get_by_role('button', name='新增动态').click()
            form = page.locator('#modal form')
            form.locator('[name="kind"]').select_option('task')
            form.locator('[name="title"]').fill(admin_task_title)
            form.locator('[name="assignee"]').select_option('agent:' + agent['id'])
            form.locator('[name="content"]').fill('已指定复核智能体，管理员应明确登记实际领取。')
            submit(form)
            expect(page.locator('.feed-row')).to_have_count(5)
            admin_task = next(row for row in api(project)['items'] if row['title'] == admin_task_title)
            assert admin_task['claimed_by_id'] is None
            claim_path = project + '/entries/' + str(admin_task['id']) + '/claim'
            api(claim_path, 'POST', {'claimant_type':'role', 'claimant_id':'coordinator'}, expected_status=403)
            open_entry(admin_task_title)
            page.locator('#details').get_by_role('button', name='登记领取', exact=True).click()
            form = page.locator('#modal form')
            expect(form.locator('[name="claimant"]')).to_be_visible()
            assert form.locator('[name="claimant"] option').evaluate_all('(rows)=>rows.map(n=>n.value).filter(Boolean)') == ['agent:' + agent['id']]
            form.locator('[name="claimant"]').select_option('agent:' + agent['id'])
            expect(page.locator('#modal .member-preview')).to_contain_text(agent_description)
            expect(page.locator('#modal .member-preview')).to_contain_text(agent_duties)
            expect(page.locator('#modal .member-preview em,#modal .member-preview p strong')).to_have_count(0)
            page.locator('#modal').get_by_role('button', name='确认登记领取', exact=True).click()
            expect(page.locator('#modal')).not_to_be_visible()
            expect(page.locator('#detail')).to_be_visible()
            expect(page.locator('#details h2')).to_have_text(admin_task_title)
            admin_claim = api(project + '/entries/' + str(admin_task['id']))
            assert admin_claim['claimed_by_type'] == 'agent' and admin_claim['claimed_by_id'] == agent['id']
            assert admin_claim['claim_source'] == 'admin'
            claim_detail(admin_claim, agent_name)
            api(claim_path, 'POST', {'claimant_type':'role', 'claimant_id':'coordinator'}, expected_status=409)
            assert api(project + '/entries/' + str(admin_task['id']))['claimed_by_id'] == agent['id']
            escape_detail()
            for query in [agent_name, agent['id']]:
                page.get_by_label('搜索交班记录').fill(query)
                expect(page.locator('.feed-row')).to_have_count(2)
                expect(feed_row(open_task_title)).to_be_visible()
                expect(feed_row(admin_task_title)).to_be_visible()
            page.get_by_label('搜索交班记录').fill('')
            page.locator('#workspace [data-kind="task"]').click()
            expect(page.locator('.feed-row')).to_have_count(3)
            page.get_by_label('搜索交班记录').fill('发布协调员')
            expect(page.locator('.feed-row .entry-title')).to_have_text(task_title)
            page.locator('#workspace [role="tab"][data-status="failed"]').click()
            expect(page.locator('.feed-row')).to_have_count(0)
            page.locator('#workspace [role="tab"][data-status=""]').click()
            page.locator('#workspace [data-kind=""]').click()
            page.get_by_label('搜索交班记录').fill('')

            for theme in ['cyan', 'amber', 'light', 'violet']:
                page.locator('#theme-switcher [data-theme="'+theme+'"]').click()
                assert page.evaluate('localStorage.getItem("relay-theme")') == theme
                page.reload()
                ready()
                expect(page.locator('html')).to_have_attribute('data-theme', theme)
            page.keyboard.press('Control+k')
            expect(page.locator('#command')).to_be_visible()
            first = page.locator('#command-input').get_attribute('aria-activedescendant')
            page.keyboard.press('ArrowDown')
            assert page.locator('#command-input').get_attribute('aria-activedescendant') != first
            page.keyboard.press('ArrowUp')
            assert page.locator('#command-input').get_attribute('aria-activedescendant') == first
            page.locator('#command-input').fill('新增项目动态')
            page.keyboard.press('Enter')
            expect(page.locator('#command')).not_to_be_visible()
            expect(page.locator('#modal [name="kind"]')).to_be_visible()
            page.keyboard.press('Escape')
            expect(page.locator('#modal')).not_to_be_visible()
            page.keyboard.press('Control+k')
            page.keyboard.press('Escape')
            expect(page.locator('#command')).not_to_be_visible()

            for width in [320, 390, 768, 1280, 1600]:
                page.set_viewport_size({'width':width, 'height':960})
                no_overflow()
                if width < 1024:
                    page.locator('#mobile-menu').click()
                    expect(page.locator('#mobile-menu')).to_have_attribute('aria-expanded', 'true')
                    page.keyboard.press('Escape')
                    expect(page.locator('#mobile-menu')).to_have_attribute('aria-expanded', 'false')
                    page.locator('#mobile-menu').click()
                    page.locator('#mobile-close').click()
                    expect(page.locator('#mobile-menu')).to_have_attribute('aria-expanded', 'false')
                    page.locator('#mobile-menu').click()
                    page.locator('#projects [data-project="'+slug+'"]').click()
                    ready()
                    expect(page.locator('#mobile-menu')).to_have_attribute('aria-expanded', 'false')
                open_entry(task_title)
                no_overflow()
                escape_detail()
            page.set_viewport_size({'width':1280, 'height':960})
            open_entry(task_title)
            box = page.locator('#detail').bounding_box()
            assert box and box['x'] > 5
            page.mouse.click(2, 12)
            expect(page.locator('#detail')).not_to_be_visible()

            # Destructive actions must use #modal, never window.confirm.
            page.locator('#workspace .role').get_by_role('button', name='删除角色', exact=True).click()
            expect(page.locator('#modal')).to_be_visible()
            page.locator('#modal').get_by_role('button', name='取消', exact=True).click()
            expect(page.locator('#workspace .role')).to_have_count(1)
            page.locator('#workspace .role').get_by_role('button', name='删除角色', exact=True).click()
            page.locator('#modal').get_by_role('button', name='移入回收站', exact=True).click()
            expect(page.locator('#workspace .role')).to_have_count(0)
            page.locator('#workspace .trash summary').click()
            page.locator('#workspace .trash').get_by_role('button', name='恢复 发布协调员', exact=True).click()
            expect(page.locator('#workspace .role')).to_have_count(1)
            page.locator('#workspace .top').get_by_role('button', name='删除项目', exact=True).click()
            page.locator('#modal').get_by_role('button', name='取消', exact=True).click()
            ready()
            page.locator('#workspace .top').get_by_role('button', name='删除项目', exact=True).click()
            page.locator('#modal').get_by_role('button', name='移入回收站', exact=True).click()
            expect(page.locator('#projects [data-project="'+slug+'"]').first).to_have_count(0)
            page.locator('#project-trash summary').click()
            page.locator('#project-trash').get_by_role('button', name='恢复 '+name, exact=True).click()
            ready()
            expect(page.locator('.feed-row')).to_have_count(5)
            page.locator('#logout').click()
            expect(page.locator('#gate')).to_be_visible()
            assert errors == [], errors
            assert external == [], external
            assert http_errors == [], http_errors
            assert not any(expected_http_errors.values()), 'Expected claim rejections were observed'
        finally:
            browser.close()
    print('PASS: Patchright current UI login/project/role-description/agent/key/binding; path-HTTP intake and real self-claim; safe member descriptions/duties; optional task assignee and no auto-claim; designated member 403/existing claimant 409/idempotence; explicit admin claim registration and claimant/source/time details; safe drawer/review undo; kind/status/assignee/claimant filters; four persistent themes; keyboard command panel; custom cancel/archive/restore; 320–1600px mobile navigation/layout; errors=[]; external requests=[]; unexpected HTTP errors=[]')


if __name__ == '__main__':
    try:
        main()
    except Exception:
        # Tracebacks may otherwise include a one-time URL from a failing assertion.
        print(redact(traceback.format_exc()))
        raise SystemExit(1) from None
