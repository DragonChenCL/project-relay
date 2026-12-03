"""Acceptance for reversible project/role deletion. Touches only its own generated fixture."""
import os
import secrets
from check import ADMIN, handshake, make_project, mcp, req, role


def main():
    slug='trash-test-'+secrets.token_hex(6)
    req('/admin/login','POST',{'key':ADMIN})
    p=make_project(slug,'回收站验收（测试数据）')
    first=role(p,'scout'); reader=role(p,'reader',False)
    endpoint='/api/v1/entries'
    data={'job':'scan','run_id':'first','status':'result','title':'保留证据','content':'test only','file_name':'evidence.txt','file_base64':'dGVzdA=='}
    item=req(endpoint,'POST',data,201,first['token'])['id']
    r=p+'/roles/scout'
    req(r+'/archive',code=405,raw=True)
    assert any(x['slug']=='scout' for x in req(p)['roles'])
    req(r+'/archive','POST',{},403,origin='https://outside.invalid')
    assert req(r+'/archive','POST',{})['archived'] is True
    assert req(r+'/archive','POST',{})['archived'] is True
    assert not any(x['slug']=='scout' for x in req(p)['roles'])
    assert any(x['slug']=='scout' for x in req(p)['archived_roles'])
    req('/api/v1/me',code=401,token=first['token'])
    req('/connect/'+first['token']+'/mcp','POST',{'jsonrpc':'2.0','method':'tools/list','id':1},404)
    req(p+'/keys','POST',{'role':'scout'},409)
    assert req(endpoint+'/'+str(item)+'/file',token=reader['token'],raw=True)==b'test'
    assert req(r+'/restore','POST',{})['archived'] is False
    req('/api/v1/me',code=401,token=first['token'])
    new=req(p+'/keys','POST',{'role':'scout'},201)
    assert req('/api/v1/me',token=new['token'])['role']=='scout'
    req(p+'/archive',code=405,raw=True)
    assert slug in {x['slug'] for x in req('/admin/projects')['projects']}
    req(r+'/archive','POST',{})
    assert req(p+'/archive','POST',{})['archived'] is True
    summary=req('/admin/projects')
    assert slug not in {x['slug'] for x in summary['projects']}
    assert slug in {x['slug'] for x in summary['archived_projects']}
    req(p,code=404)
    req(p+'/entries/'+str(item),code=404)
    req('/api/v1/me',code=401,token=reader['token'])
    req(r+'/restore','POST',{},409)
    req(p+'/restore','POST',{})
    view=req(p)
    assert [v['slug'] for v in view['roles']]==['reader']
    assert [v['slug'] for v in view['archived_roles']]==['scout']
    assert view['items'][0]['id']==item
    req('/api/v1/me',code=401,token=reader['token'])
    after=req(p+'/keys','POST',{'role':'reader'},201)
    handshake(after['token'], True)
    assert req(endpoint+'/'+str(item)+'/file',token=after['token'],raw=True)==b'test'
    req(p+'/archive','POST',{})
    assert not any(x['slug']==slug for x in req('/admin/projects')['projects'])
    req('/api/v1/me',code=401,token=after['token'])
    req('/admin/logout','POST',{})
    print('PASS: trash actions, data restoration, project/role separation, permanent old-key revocation; fixture='+slug)


if __name__=='__main__': main()
