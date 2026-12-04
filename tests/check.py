"""Read/write integration test; isolated app or explicitly provisioned production smoke project."""
import base64
import asyncio
import json
import os
import secrets
from pathlib import Path
from urllib import request,error
from http.cookiejar import CookieJar

BASE=os.environ['RELAY_TEST_URL']; HOST=os.environ.get('RELAY_TEST_HOST',BASE.split('//')[1]); ADMIN=Path(os.environ['RELAY_TEST_ADMIN']).read_text().strip(); PROD=os.environ.get('RELAY_PRODUCTION_SMOKE')=='1'
H={'Host':HOST,'User-Agent':'ProjectRelay-SelfTest/1.0','Content-Type':'application/json','Accept':'application/json'}
OP=request.build_opener(request.ProxyHandler({}),request.HTTPCookieProcessor(CookieJar()))
SITE=os.environ.get('RELAY_TEST_ORIGIN',BASE)
LOOP_COOKIE=None

def req(path, method='GET', data=None, code=200, token=None, origin=None, raw=False):
    global LOOP_COOKIE
    headers={**H}; headers['Origin']=SITE if origin is None else origin
    if SITE!=BASE and LOOP_COOKIE: headers['Cookie']=LOOP_COOKIE
    if token: headers['Authorization']='Bearer '+token
    if path.endswith('/mcp'): headers['Accept']='application/json, text/event-stream'
    r=request.Request(BASE+path, method=method, headers=headers, data=None if data is None else json.dumps(data).encode())
    try:
        with OP.open(r,timeout=15) as res: actual, payload, reply=res.status,res.read(),res.headers
    except error.HTTPError as e: actual,payload,reply=e.code,e.read(),e.headers
    assert actual==code, (method,path.split('/connect/')[0],actual,code,reply.get('CF-Ray'))
    if SITE!=BASE and path=='/admin/login' and actual==200:
        LOOP_COOKIE=reply['Set-Cookie'].split(';',1)[0]
    if SITE!=BASE and path=='/admin/logout' and actual==200: LOOP_COOKIE=None
    assert 'no-store' in reply.get('Cache-Control',''), 'missing no-store'
    if actual==202: return None
    return payload if raw else json.loads(payload)

def make_project(slug, name):
    req('/admin/projects','POST',{'name':name,'slug':slug},201)
    return '/admin/projects/'+slug

def role(path,slug,write=True):
    req(path+'/roles','POST',{'slug':slug,'name':slug,'write_access':write},201)
    return req(path+'/keys','POST',{'role':slug},201)

def opts(key, use_url):
    return ('/connect/'+key+'/mcp',None) if use_url else ('/mcp',key)

def mcp(key, use_url, method, params=None, notify=False):
    path,token=opts(key,use_url); d={'jsonrpc':'2.0','method':method}
    if params is not None: d['params']=params
    if not notify: d['id']=1
    out=req(path,'POST',d,202 if notify else 200,token)
    return out['result'] if out else None

def handshake(key, use_url):
    x=mcp(key,use_url,'initialize',{'protocolVersion':'2025-06-18','capabilities':{},'clientInfo':{'name':'Project-Relay-Check','version':'1'}})
    assert x['serverInfo']['name']=='project-relay'
    mcp(key,use_url,'notifications/initialized',notify=True)
    expected={'list_workspaces','list_members','project_info','publish_result','claim_task','read_changes','get_entry','read_attachment',
              'confirm_entry','list_roles','define_role','set_member_role','update_member','update_workspace','release_task','complete_task','mark_read'}
    assert {i['name'] for i in mcp(key,use_url,'tools/list')['tools']}==expected
    if key.startswith('pr_'):
        assert tool(key,use_url,'project_info',{})['server_version']==x['serverInfo']['version']
    assert isinstance(x['serverInfo']['version'],str) and x['serverInfo']['version'].strip()

def tool(key, use_url, name, args, err=False):
    x=mcp(key,use_url,'tools/call',{'name':name,'arguments':args})
    assert bool(x.get('isError'))==err, (name,err)
    return x.get('structuredContent') or (json.loads(x['content'][0]['text']) if not err else None)


def main():
    req('/healthz'); req('/admin/projects',code=401); req('/api/v1/entries',code=401)
    req('/admin/login','POST',{'key':ADMIN},403,origin='https://other.invalid')
    req('/admin/login','POST',{'key':ADMIN}); req('/',raw=True)
    suffix=secrets.token_hex(4); one='smoke-'+suffix if PROD else 'test-'+suffix; p=make_project(one,'接入验收（测试数据）')
    a,b,ro=[role(p,n,w) for n,w in [('scout',True),('reviewer',True),('read-only',False)]]
    other=make_project('isolation-'+suffix,'权限隔离验收（测试数据）'); outside=role(other,'isolated')
    scout,reviewer,readonly,alien=(x['token'] for x in (a,b,ro,outside))
    path='/api/v1/entries'; blob=b'Project Relay attachment\n\x00'
    d={'job':'scan','run_id':'first','status':'result','title':'情报证据','content':'<b>纯文本</b>\n'+('检'*400),'source_url':'https://example.com/article','file_name':'资料.txt','file_base64':base64.b64encode(blob).decode()}
    handshake(scout,False); handshake(reviewer,True)
    i=tool(scout,False,'publish_result',d)['id']
    assert req(path,'POST',d,200,scout)=={'id':i,'duplicate':True}
    req(path,'POST',{**d,'title':'Changed'},409,scout)
    req(path,'POST',d,403,readonly)
    req(path+'/'+str(i),code=404,token=alien)
    req(path+'/'+str(i)+'/file',code=404,token=alien)
    req(path,'POST',{**d,'input_ids':[i]},400,alien)
    read=tool(reviewer,True,'read_changes',{'after':0,'limit':1,'exclude_own':True})
    assert read['items'][0]['id']==read['next_after']==i and read['items'][0]['truncated']
    assert tool(reviewer,True,'get_entry',{'id':i})['content']==d['content']
    assert base64.b64decode(tool(reviewer,True,'read_attachment',{'id':i})['base64'])==blob
    assert req(path+'/'+str(i)+'/file',token=reviewer,raw=True)==blob
    consumed=tool(reviewer,True,'get_entry',{'id':i})
    j=tool(reviewer,True,'publish_result',{'job':'review','run_id':'check-'+str(i),'status':'needs_review','title':'跟进：'+consumed['title'],'content':'已核对来源，等待确认。','input_ids':[i]})['id']
    overview=req(p); assert overview['review_count']==1 and [x['id'] for x in overview['items']]==[j,i] and overview['items'][0]['input_ids']==[i]
    assert req(path+'?after=0&limit=1',token=reviewer)['has_more']
    assert req(path+'?after='+str(i),token=reviewer)['items'][0]['id']==j
    assert req(path+'?after='+str(i)+'&exclude_own=1',token=reviewer)['items']==[]
    if PROD:
        for row,area in [(a,p),(b,p),(ro,p),(outside,other)]: req(area+'/keys/'+row['id']+'/revoke','POST',{})
        req(path,code=401,token=scout)
        req(opts(reviewer,True)[0],'POST',{'jsonrpc':'2.0','id':1,'method':'tools/list'},404)
    else:
        req(p+'/keys/'+ro['id']+'/revoke','POST',{}); req(path,code=401,token=readonly)
    req('/admin/logout','POST',{}); req('/admin/projects',code=401)
    print('PASS: HTTP+MCP handoff, URL-only, files, idempotency, cursor, project/role isolation, revocation; project='+one)

if __name__=='__main__': main()
