"""Exercise the actual UI in a disposable, headed Patchright profile."""
import json,os,re,tempfile
from pathlib import Path
from urllib import request
from patchright.sync_api import sync_playwright,expect

url=os.environ['RELAY_TEST_URL']; key=Path(os.environ['RELAY_TEST_ADMIN']).read_text().strip()
chrome=os.environ.get('RELAY_CHROME')

def main():
    errors=[]
    with tempfile.TemporaryDirectory() as d, sync_playwright() as p:
        b=p.chromium.launch_persistent_context(d,headless=False,executable_path=chrome,viewport={'width':1280,'height':900})
        try:
            page=b.pages[0]; page.on('pageerror',lambda exc:errors.append(str(exc)))
            page.goto(url); expect(page.get_by_text('让每次交班，都有迹可循。')).to_be_visible()
            page.get_by_label('管理员密钥').fill(key); page.get_by_role('button',name='进入工作台').click()
            page.get_by_text('＋ 新建项目').click(); f=page.locator('#project-form')
            f.locator('[name="slug"]').fill('browser-check'); f.locator('[name="name"]').fill('项目工作台验收');f.locator('[name="description"]').fill('证据与决策归档'); f.get_by_role('button').click()
            expect(page.get_by_role('heading',name='项目工作台验收')).to_be_visible()
            page.get_by_text('＋ 添加角色').click(); page.get_by_label('角色名称').fill('情报员');page.get_by_label('角色标识').fill('scout');page.get_by_role('button',name='添加角色').click()
            expect(page.get_by_text('从未交班',exact=True).first).to_be_visible()
            page.get_by_role('button',name='签发接入密钥').click()
            expect(page.locator('dialog')).to_be_visible(); doc=page.locator('dialog pre').first.inner_text()
            match=re.search(r'Bearer (pr_[a-zA-Z0-9_-]{43})',doc)
            assert match
            token=match.group(1)
            page.get_by_role('button',name='关闭',exact=True).click(); expect(page.locator('dialog')).not_to_be_visible()
            data={'job':'scout','run_id':'ui','status':'needs_review','title':'需要确认的证据','content':'<em>do not render as HTML</em>','source_url':'https://example.com/'}
            req=request.Request(url+'/api/v1/entries',data=json.dumps(data).encode(),headers={'Content-Type':'application/json','Authorization':'Bearer '+token})
            with request.urlopen(req,timeout=8) as r: assert r.status==201
            page.get_by_role('button',name='刷新').click(); expect(page.get_by_role('button',name=data['title'])).to_be_visible()
            page.get_by_role('button',name=data['title']).click(); expect(page.locator('dialog pre')).to_have_text(data['content']); expect(page.get_by_role('link',name='打开原始来源')).to_be_visible()
            page.get_by_role('button',name='关闭',exact=True).click(); page.get_by_label('筛选状态').select_option('failed'); expect(page.get_by_text('暂无交班记录。')).to_be_visible()
            page.get_by_label('筛选状态').select_option('needs_review'); expect(page.get_by_role('button',name=data['title'])).to_be_visible()
            page.once('dialog',lambda d:d.dismiss()); page.get_by_role('button',name='删除角色',exact=True).click()
            expect(page.get_by_role('button',name='删除角色',exact=True)).to_be_visible()
            page.once('dialog',lambda d:d.accept()); page.get_by_role('button',name='删除角色',exact=True).click()
            expect(page.get_by_role('button',name='删除角色',exact=True)).to_have_count(0)
            expect(page.get_by_role('button',name=data['title'])).to_be_visible()
            page.get_by_text('角色回收站（1）',exact=True).click(); page.get_by_role('button',name='恢复 情报员',exact=True).click()
            expect(page.get_by_role('button',name='删除角色',exact=True)).to_be_visible()
            page.once('dialog',lambda d:d.accept()); page.get_by_role('button',name='删除项目',exact=True).click()
            expect(page.get_by_role('navigation',name='项目').get_by_role('button',name='项目工作台验收',exact=True)).to_have_count(0)
            page.locator('#project-trash summary').click(); page.get_by_role('button',name='恢复 项目工作台验收',exact=True).click()
            expect(page.get_by_role('button',name=data['title'])).to_be_visible()
            page.set_viewport_size({'width':390,'height':840})
            widths=page.evaluate('''() => ({v:innerWidth, actual:document.documentElement.scrollWidth, spill:[...document.querySelectorAll('body *')].filter(x=>x.getBoundingClientRect().right>innerWidth).slice(0,12).map(x=>[x.tagName,x.className,x.getBoundingClientRect().right])})''')
            assert widths['v']==390 and widths['actual']<=390 and not widths['spill'], widths
            page.get_by_role('button',name='退出工作台').click(); expect(page.get_by_text('让每次交班，都有迹可循。')).to_be_visible()
            assert not errors, errors
        finally: b.close()
    print('PASS: headed UI login, create project/role, issue key, real intake, details, filters, trash cancel/delete/restore, mobile layout and logout')

if __name__=='__main__': main()
