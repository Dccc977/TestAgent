import json
from types import SimpleNamespace

import httpx
import pytest

from config import Settings
from tools.common import ToolFailure
from tools.feishu_rich import attachment_text, download, list_blocks, render_document


def test_html_static_form_options_and_script_suppression():
    source=b'<script>fetch("https://evil.test")</script><label>Status</label><select><option>All</option><option>Expired</option></select><input placeholder="Name" readonly><table><tr><td>A</td><td>B</td></tr></table><img src="https://evil.test/a">'
    result=attachment_text('prototype.html',source)
    assert all(s in result for s in ['Status','All','Expired','placeholder=Name','readonly=','A','B'])
    assert 'fetch' not in result and 'evil.test' not in result
    assert '未做视觉或交互解析' in result


def test_blocks_paginate_and_reject_repeated_cursor():
    pages=iter([{'items':[{'block_id':'a'}],'has_more':True,'page_token':'next'},
                {'items':[{'block_id':'b'}],'has_more':False}])
    api=SimpleNamespace(settings=Settings(_env_file=None),request=lambda *a,**kw:{'data':next(pages)})
    assert [b['block_id'] for b in list_blocks(api,None,'doc')]==['a','b']
    api.request=lambda *a,**kw:{'data':{'items':[],'has_more':True,'page_token':'same'}}
    with pytest.raises(ToolFailure): list_blocks(api,None,'doc')


def test_table_cells_remain_in_order_and_assets_keep_section(monkeypatch,tmp_path):
    import tools.feishu_rich as mod
    monkeypatch.setattr(mod,'CACHE',tmp_path)
    def text(i,t,parent='doc'):
        return {'block_id':i,'parent_id':parent,'text':{'elements':[{'text_run':{'content':t}}]}}
    blocks=[{'block_id':'doc','children':['h','t','f','h2']},text('h','需求A'),
      {'block_id':'t','parent_id':'doc','table':{'cells':['c1','c2'],'property':{'column_size':2}},'children':['c1','c2']},
      text('c1','字段'),text('c2','规则'),
      {'block_id':'f','parent_id':'doc','file':{'token':'file','name':'a.html'}},text('h2','需求B')]
    monkeypatch.setattr(mod,'list_blocks',lambda *a:blocks)
    monkeypatch.setattr(mod,'download',lambda *a:b'<label>Employee</label><input placeholder="Name">')
    api=SimpleNamespace(settings=Settings(_env_file=None))
    result=render_document(api,None,'doc','raw')
    assert result.index('需求A')<result.index('字段 | 规则')<result.index('Employee')<result.index('需求B')
    assert result.count('字段')==1
    manifest=json.loads(next(tmp_path.glob('*.manifest.json')).read_text(encoding='utf-8'))
    assert manifest[0]['status']=='parsed' and manifest[0]['sha256']


def test_permission_failure_explicit_and_no_auth_redirect(monkeypatch,tmp_path):
    import tools.feishu_rich as mod
    settings=Settings(_env_file=None)
    api=SimpleNamespace(settings=settings,token=lambda c:'secret')
    requests=[]
    def handler(r):
        requests.append(r)
        return httpx.Response(400,json={'code':99991679})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ToolFailure,match='重新授权'):
            download(api,client,'token')
    assert len(requests)==1
    monkeypatch.setattr(mod,'CACHE',tmp_path)
    monkeypatch.setattr(mod,'list_blocks',lambda *a:[{'block_id':'x','image':{'token':'token'}}])
    def forbidden(*a): raise ToolFailure('FEISHU_MEDIA_PERMISSION','secret')
    monkeypatch.setattr(mod,'download',forbidden)
    result=render_document(api,None,'doc','raw')
    assert '解析缺口' in result and 'FEISHU_MEDIA_PERMISSION' in result and 'secret' not in result


def test_download_size_limit():
    api=SimpleNamespace(settings=Settings(FEISHU_ASSET_MAX_BYTES=4,_env_file=None),token=lambda c:'token')
    with httpx.Client(transport=httpx.MockTransport(lambda r:httpx.Response(200,content=b'12345'))) as c:
        with pytest.raises(ValueError,match='下载上限'): download(api,c,'id')


def test_image_only_document_and_asset_changes_are_sources(context,monkeypatch,tmp_path):
    from tools.feishu import read_feishu_doc_value
    import tools.feishu_rich as mod
    context.enable_mock=False
    context.config=context.config.model_copy(update={'FEISHU_APP_ID':'app','FEISHU_APP_SECRET':'secret'})
    monkeypatch.setattr(mod,'CACHE',tmp_path)
    monkeypatch.setattr('tools.feishu.FeishuClient.request',lambda *a,**kw:{'data':{'content':''}})
    monkeypatch.setattr(mod,'list_blocks',lambda *a:[{'block_id':'i','image':{'token':'image'}}])
    content=[b'first']
    monkeypatch.setattr(mod,'download',lambda *a:content[0])
    monkeypatch.setattr(mod,'attachment_text',lambda *a:'OCR candidate')
    assert 'OCR candidate' in read_feishu_doc_value('doc',context=context)
    content[0]=b'changed'
    with pytest.raises(ToolFailure,match='变化'): read_feishu_doc_value('doc',context=context)


def test_unknown_elements_preserve_raw_and_mark_gap(monkeypatch,tmp_path):
    import tools.feishu_rich as mod
    monkeypatch.setattr(mod,'CACHE',tmp_path)
    monkeypatch.setattr(mod,'list_blocks',lambda *a:[{'block_id':'x','text':{'elements':[{'mention_user':{'user_id':'id'}}]}}])
    result=render_document(SimpleNamespace(settings=Settings(_env_file=None)),None,'doc','原始规则不可丢失')
    assert '原始规则不可丢失' in result and '解析缺口' in result


def test_pdf_checks_pixels_before_rendering(monkeypatch):
    import sys
    page=SimpleNamespace(rect=SimpleNamespace(width=100000,height=100000),get_text=lambda:'',get_images=lambda **kw:[])
    page.get_pixmap=lambda **kw:pytest.fail('超大PDF不能分配位图')
    class PDF:
        page_count=1
        def __enter__(self): return self
        def __exit__(self,*a): pass
        def __iter__(self): return iter([page])
    monkeypatch.setitem(sys.modules,'pymupdf',SimpleNamespace(open=lambda **kw:PDF()))
    with pytest.raises(ValueError,match='像素'): attachment_text('oversize.pdf',b'pdf')
