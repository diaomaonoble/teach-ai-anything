"""Deep passive capture upgrade. One websocket reader; bounded command/body work.

The factory retains tested hover/window semantics from the legacy capture class
without a circular import. No HTTP replay/interception or server-side writes.
"""
from __future__ import annotations
import asyncio
import base64
from collections import OrderedDict
import contextlib
import json
import re
import threading
import time
from urllib.parse import urlparse


def redact_headers(headers):
    secret={'authorization','proxy-authorization','cookie','set-cookie','x-api-key',
            'x-auth-token','requestverificationtoken','x-csrf-token','x-xsrf-token'}
    return {k:('[REDACTED]' if k.lower() in secret else _url_header(k,v))
            for k,v in (headers or {}).items()}


def safe_url(url):
    # Preserve every non-secret literal/escape, including structured query syntax.
    url=re.sub(r'([?#&](?:access_token|refresh_token|id_token|client_secret|password)=)[^&#]*',
               r'\1[REDACTED]',str(url),flags=re.I)
    # Encode userinfo brackets: bare [REDACTED] triggers urlparse host validation.
    return re.sub(r'//[^/?#@]+@','//%5BREDACTED%5D@',url)


def _url_header(name,value):
    """Only HTTP fields declared to carry URLs; arbitrary business headers stay exact."""
    if not isinstance(value,str):return value
    name=name.lower()
    if name in ('referer','referrer','location','content-location','content-base','origin','destination'):
        return safe_url(value)
    if name=='link':
        return re.sub(r'<([^>]*)>',lambda m:'<'+safe_url(m[1])+'>',value)
    if name=='refresh':
        return re.sub(r'(\burl\s*=\s*)([\"\']?)(.*?)(\2)$',
            lambda m:m[1]+m[2]+safe_url(m[3])+m[4],value,flags=re.I)
    return value


def _initiator_urls(node):
    """Copy CDP Initiator/StackTrace metadata, never recursively filter a body."""
    if isinstance(node,dict):
        return {k:(safe_url(v) if k=='url' and isinstance(v,str) else _initiator_urls(v))
                for k,v in node.items()}
    if isinstance(node,list):return [_initiator_urls(v) for v in node]
    return node


def sanitize_ax(nodes):
    """AX cannot reliably identify authentication DOM fields. Omit ALL editable
    values/subtrees and associated name sources; controlled DOM carries business
    values instead. Keep public roles and non-input semantic text as fallback.
    """
    by_id={str(n.get('nodeId')):n for n in nodes}
    protected=set()
    for n in nodes:
        role=(n.get('role') or {}).get('value','')
        props=n.get('properties') or []
        editable=any(p.get('name') in ('editable','settable','protected') and
            (p.get('value') or {}).get('value') not in (None,False,'false') for p in props)
        if editable or role in ('textbox','searchbox','combobox','spinbutton','slider','listbox'):
            protected.add(str(n.get('nodeId')))
    children={key:list(n.get('childIds') or []) for key,n in by_id.items()}
    for n in nodes:
        parent=n.get('parentId')
        if parent is not None:children.setdefault(str(parent),[]).append(n.get('nodeId'))
    omitted=set();stack=[str(c) for key in protected for c in children.get(key,[])]
    while stack:
        key=stack.pop()
        if key in omitted or key in protected:continue
        omitted.add(key);stack.extend(str(x) for x in children.get(key,[]))
    result=[]
    for n in nodes:
        key=str(n.get('nodeId'))
        if key in omitted:continue
        clean={k:v for k,v in n.items() if k!='value'}
        if key in protected:
            clean={k:v for k,v in clean.items() if k in ('nodeId','parentId','backendDOMNodeId','role','ignored','frameId')}
            clean.update(childIds=[],value_omitted=True,subtree_omitted='form_value_privacy')
        result.append(clean)
    return result


def _body_policy(meta):
    if meta.get('method')=='HEAD' or meta.get('status') in (204,205,304):
        return 'expected_empty'
    mime=(meta.get('mime') or '').lower()
    if meta.get('type')=='EventSource' or 'text/event-stream' in mime:
        return 'stream_observed'
    if mime.startswith(('image/','audio/','video/','font/')) or any(x in mime for x in
            ('application/pdf','application/octet-stream','application/zip','font-woff')):
        return 'policy_excluded_binary'
    if any(x in mime for x in ('json','text','xml','javascript','multipart/','urlencoded')) or meta.get('type') in ('XHR','Fetch','Document'):
        return 'pending'
    return 'policy_excluded_binary'


def create_capture_class(Base):
    class DeepBrowserWideCapture(Base):
        def __init__(self,*args,archive_dir=None,max_body_jobs=32,**kwargs):
            super().__init__(*args,**kwargs)
            self.archive=None
            if archive_dir is not None:
                from capture_archive import CaptureArchive
                self.archive=CaptureArchive(archive_dir)
            self._tasks=set()
            self._futures={}
            self._reply_order=[]
            self._requests={}
            self._request_hops=OrderedDict()
            self._body_jobs=0
            self._max_body_jobs=max_body_jobs
            self._body_semaphore=None
            self._closing=False
            self._reader_error=None
            self._deep_js=None
            self._event_sid=None
            self._event_seq=0
            self._clock_anchors={}
            self._capture_cutoff=None
            self.test_loop=None
            self.ready_event=threading.Event()
            self._installed_documents=set()

        def wait_ready(self,timeout=20):
            """Bindings/observers installed, not an atomic complete-page claim."""
            end=time.monotonic()+timeout
            while time.monotonic()<end:
                if self.error or (self.thread is not None and not self.thread.is_alive()):
                    return False
                if self.ready_event.wait(min(.05,max(0,end-time.monotonic()))):
                    return not self.stop_event.is_set()
            return False

        def _check_ready(self):
            if any(self.tabs.get(sid,{}).get('setup_ready') for sid in self._installed_documents):
                self.ready_event.set()

        def _spawn(self,coroutine):
            task=asyncio.create_task(coroutine)
            self._tasks.add(task)
            def done(t):
                self._tasks.discard(t)
                if not t.cancelled():
                    exc=t.exception()
                    if exc:
                        self._emit({'kind':'capture_gap','code':'background_capture_failed',
                                    'reason':f'{type(exc).__name__}: {exc}'})
            task.add_done_callback(done)
            return task

        def _store_text(self,kind,text,**meta):
            ref=self.archive.put_text(kind,text,**meta)
            if not ref.get('path') or ref.get('status','saved')!='saved':
                raise RuntimeError('原文归档失败: '+str(ref.get('reason') or ref.get('error') or ref))
            return ref

        def _emit(self,ev):
            ev=dict(ev)
            # Shared boundary covers inherited navigation/tab/error producers too.
            # These are declared metadata fields, not arbitrary nested business data.
            for field in ('url','tab_url'):
                if isinstance(ev.get(field),str):ev[field]=safe_url(ev[field])
            now=int(time.time()*1000)
            ev.setdefault('t_wall_ms',now)
            ev.setdefault('t_received_ms',now-self.session_start_ms)
            self._event_seq+=1
            ev.setdefault('event_id',f'e{self._event_seq:09d}')
            kind=ev.get('kind','unknown')
            sid=self._event_sid
            if sid and ev.get('session')==sid[:8]:
                ev['session']=sid
            if kind=='ui_action':
                if isinstance(ev.get('doc'),dict):
                    ev['doc']=dict(ev['doc'])
                    if 'url' in ev['doc']:ev['doc']['url']=safe_url(ev['doc']['url'])
                if isinstance(ev.get('descriptor'),dict) and 'href' in ev['descriptor']:
                    ev['descriptor']=dict(ev['descriptor']);ev['descriptor']['href']=safe_url(ev['descriptor']['href'])
                ev['descriptor_preview']=True
                ev['full_state_source']='document/node identity in deep payloads; target preview is not full page'
                if sid:
                    ev['tab_url']=safe_url((self.tabs.get(sid) or {}).get('url',''))
                if self.archive is not None:
                    raw=json.dumps(ev,ensure_ascii=False)
                    if len(raw)>12000:
                        try:
                            ev['payload_ref']=self._store_text('ui_action',raw)
                            ev['payload_preview']=True
                            if isinstance(ev.get('value'),str) and len(ev['value'])>2000:
                                ev['value']=ev['value'][:2000]
                                ev['value_preview']=True
                            if isinstance(ev.get('descriptor'),dict):
                                ev['descriptor']=dict(ev['descriptor'])
                                if isinstance(ev['descriptor'].get('value'),str) and len(ev['descriptor']['value'])>2000:
                                    ev['descriptor']['value']=ev['descriptor']['value'][:2000]
                                    ev['descriptor']['value_preview']=True
                        except Exception as exc:
                            Base._emit(self,{'kind':'capture_gap','code':'ui_archive_failed',
                                'reason':f'{type(exc).__name__}: {exc}','t_wall_ms':ev['t_wall_ms']})
                            ev={k:v for k,v in ev.items() if k not in ('value','descriptor')}
                            ev['partial']=True
            deep=kind.startswith('dom_') or kind in ('control_state','scroll','app_state','ax_snapshot')
            # Tiny deltas already have a complete ordered home in events.jsonl.
            # A durable gzip+fsync object per removed text node blocked the sole
            # CDP reader under ordinary table updates. Externalize long payloads,
            # not every few-hundred-byte mutation; never replace them with previews.
            deep_raw=json.dumps(ev,ensure_ascii=False) if deep and self.archive is not None and 'payload_ref' not in ev else None
            if deep_raw is not None and len(deep_raw.encode('utf-8'))>8192:
                try:
                    ref=self._store_text(kind,deep_raw,document_id=ev.get('document_id'))
                    keys=('kind','event_id','t_wall_ms','t_received_ms','session','target_id','frame_id',
                          'execution_context_id','document_id','seq','snapshot_id','phase','reason',
                          'partial','code','node_id','scrollTop','scrollLeft','scrollHeight','scrollWidth',
                          'clientHeight','clientWidth','type','status','complete','chunk_index')
                    small={k:ev[k] for k in keys if k in ev}
                    small['payload_ref']=ref
                    small['payload_preview']=True
                    small['summary']={k:len(v) for k,v in ev.items() if isinstance(v,list)}
                    ev=small
                except Exception as exc:
                    Base._emit(self,{'kind':'capture_gap','code':'payload_archive_failed',
                        'reason':f'{type(exc).__name__}: {exc}','session':ev.get('session'),
                        'frame_id':ev.get('frame_id'),'document_id':ev.get('document_id'),
                        't_wall_ms':ev['t_wall_ms']})
                    ev={k:ev[k] for k in ('kind','document_id','seq','session','frame_id','t_wall_ms') if k in ev}
                    ev.update(partial=True,payload_missing=True)
            Base._emit(self,ev)

        async def _reader(self):
            try:
                async for raw in self.ws:
                    m=json.loads(raw)
                    try:
                        self._handle(m)
                    except Exception as exc:
                        self._emit({'kind':'capture_gap','code':'cdp_event_processing_failed',
                            'reason':f'{m.get("method")}: {type(exc).__name__}: {exc}',
                            'session':m.get('sessionId')})
            except Exception as exc:
                self._reader_error=exc
            finally:
                for fut in list(self._futures.values()):
                    if not fut.done():
                        fut.set_exception(ConnectionError('CDP reader disconnected'))

        async def _send(self,method,params=None,sid=None,wait=True,timeout=10):
            self.next_id+=1
            mid=self.next_id
            m={'id':mid,'method':method,'params':params or {}}
            if sid:
                m['sessionId']=sid
            fut=None
            if wait:
                fut=asyncio.get_running_loop().create_future()
                self._futures[mid]=fut
            try:
                await self.ws.send(json.dumps(m))
                if not wait:
                    return mid
                result=await asyncio.wait_for(fut,timeout)
                if 'error' in result:
                    raise RuntimeError(f'{method}: {result["error"].get("message","CDP error")}')
                return result
            finally:
                self._futures.pop(mid,None)

        async def _main(self):
            import urllib.request
            import websockets
            ver=json.load(urllib.request.urlopen(self.endpoint+'/json/version',timeout=5))
            ws_url=ver['webSocketDebuggerUrl']
            if urlparse(ws_url).hostname not in ('127.0.0.1','localhost','::1'):
                raise RuntimeError('拒绝非本机调试端点')
            self.next_id=0
            self.replies={}
            self.test_loop=asyncio.get_running_loop()
            self._body_semaphore=asyncio.Semaphore(2)
            async with websockets.connect(ws_url,max_size=96*1024*1024,ping_interval=20,ping_timeout=30) as ws:
                self.ws=ws
                reader=asyncio.create_task(self._reader())
                try:
                    await self._send('Target.setDiscoverTargets',{'discover':True})
                    await self._send('Target.setAutoAttach',{'autoAttach':True,'waitForDebuggerOnStart':True,
                        'flatten':True,'filter':[{'type':t} for t in ('page','iframe','worker','shared_worker','service_worker')]})
                    self._emit({'kind':'browser_attached','browser':ver.get('Browser'),'endpoint':self.endpoint,
                                'capture_schema':'deep-v1'})
                    self._emit({'kind':'capture_scope','channel':'raw_bodies','status':'bounded',
                        'reason':'普通文本/JSON/JS/XML/HTTP batch完整归档；附件/图片/音视频/字体不下载正文；正文取回并发2、排队上限32，超限显式缺口。'})
                    self._emit({'kind':'capture_scope','channel':'visual','status':'selected_window_region',
                        'reason':'画面仍按所选录屏范围；新窗口的结构可记录，但不能据此假称新窗口也在画面内。'})
                    while not self.stop_event.is_set() and not reader.done():
                        await asyncio.sleep(.05)
                    if reader.done() and not self.stop_event.is_set():
                        raise ConnectionError(f'CDP读取提前结束: {self._reader_error or "connection closed"}')
                    self._closing=True
                    self._capture_cutoff=int(time.time()*1000)
                    contexts=list(self.contexts)
                    async def flush(sid,cid):
                        with contextlib.suppress(Exception):
                            await self._send('Runtime.evaluate',{'expression':
                                "(()=>{window.__hermesRecStop?.('recorder_stop');return window.__hermesDeepStop?.('recorder_stop')})()",
                                'contextId':cid,'returnByValue':True},sid,timeout=2)
                    await asyncio.gather(*(flush(s,c) for s,c in contexts))
                    self._finish_hovers(reason='recorder_stop',estimated=True)
                    tasks=list(self._tasks)
                    if tasks:
                        _,remaining=await asyncio.wait(tasks,timeout=12)
                        for task in remaining:
                            task.cancel()
                        if remaining:
                            await asyncio.gather(*remaining,return_exceptions=True)
                            self._emit({'kind':'capture_gap','code':'capture_jobs_not_drained',
                                'reason':f'{len(remaining)}个任务未在收尾截止前完成，已取消并保留缺口。'})
                    self._finish_network()
                finally:
                    with contextlib.suppress(Exception):
                        await self._send('Target.setAutoAttach',{'autoAttach':False,
                            'waitForDebuggerOnStart':False,'flatten':True},timeout=2)
                    reader.cancel()
                    await asyncio.gather(reader,return_exceptions=True)
                    self._futures.clear()
                    self._tasks.clear()

        def stop(self,timeout=30):
            self.stop_event.set()
            if self.thread:
                self.thread.join(timeout=timeout)
                if self.thread.is_alive():
                    self.error='采集线程未在截止前退出；禁止把仍在写的材料当完成归档。'
            if self.archive is not None and not (self.thread and self.thread.is_alive()):
                self.archive.close()
            return {'error':self.error,'counts':dict(self.counts),'tabs':dict(self.tabs),
                'body_fetched':self.body_ok,'body_failed':self.body_fail,
                'thread_alive':bool(self.thread and self.thread.is_alive()),'capture_schema':'deep-v1'}

        async def _setup_tab(self,sid,target_id,url,target_type='page',waiting=False):
            self.tabs[sid]={'target_id':target_id,'url':safe_url(url),'target_type':target_type,'attached':True,'waiting':waiting}
            self._emit({'kind':'tab_attached','session':sid,'target_id':target_id,'target_type':target_type,'url':safe_url(url)})
            methods=[('Network.enable',{'maxTotalBufferSize':64*1024*1024,
                'maxResourceBufferSize':32*1024*1024,'maxPostDataSize':1024*1024})]
            if target_type in ('page','iframe'):
                if self._deep_js is None:
                    from dom_capture import build_dom_script
                    self._deep_js=build_dom_script(include_values=self.include_values)
                methods += [('Page.enable',{}),('Runtime.addBinding',{'name':'__hermesRec'}),
                    ('Runtime.addBinding',{'name':'__hermesDeep'}),
                    ('Page.addScriptToEvaluateOnNewDocument',{'source':self.inject_js}),
                    ('Page.addScriptToEvaluateOnNewDocument',{'source':self._deep_js}),
                    ('Runtime.enable',{}),
                    ('Target.setAutoAttach',{'autoAttach':True,'waitForDebuggerOnStart':True,'flatten':True,
                        'filter':[{'type':t} for t in ('iframe','worker','shared_worker')]}),
                    ('Runtime.runIfWaitingForDebugger',{}),
                    ('Runtime.evaluate',{'expression':self.inject_js,'returnByValue':True}),
                    ('Runtime.evaluate',{'expression':self._deep_js,'returnByValue':True})]
            else:
                methods += [('Runtime.enable',{}),('Runtime.runIfWaitingForDebugger',{})]
            for method,params in methods:
                try:
                    r=await self._send(method,params,sid,timeout=5)
                    if method=='Runtime.runIfWaitingForDebugger':
                        self.tabs[sid]['waiting']=False
                    if (r.get('result') or {}).get('exceptionDetails'):
                        raise RuntimeError('页面采集脚本执行异常')
                except Exception as exc:
                    self._emit({'kind':'capture_gap','code':'target_setup_failed','session':sid,
                        'target_id':target_id,'reason':f'{method}: {type(exc).__name__}: {exc}'})
            if self.tabs[sid]['waiting']:
                # Instrumentation failure must never strand a user's new target.
                try:
                    await self._send('Runtime.runIfWaitingForDebugger',{},sid,timeout=2)
                    self.tabs[sid]['waiting']=False
                except Exception as exc:
                    self._emit({'kind':'capture_gap','code':'paused_target_resume_failed','session':sid,
                        'reason':f'{type(exc).__name__}: {exc}'})
            self.tabs[sid]['setup_ready']=True
            self._check_ready()
            if target_type in ('page','iframe') and self.include_values:
                # Low-frequency semantic fallback, not a per-frame full DOM dump.
                try:
                    r=await self._send('Accessibility.getFullAXTree',{},sid,timeout=3)
                    self._emit({'kind':'ax_snapshot','session':sid,'target_id':target_id,
                        'nodes':sanitize_ax((r.get('result') or {}).get('nodes',[])),
                        'privacy_policy':'AX form/editable values and subtrees omitted; use privacy-controlled DOM for business values',
                        'source':'CDP accessibility tree'})
                except Exception as exc:
                    self._emit({'kind':'capture_scope','channel':'accessibility','status':'unavailable',
                        'session':sid,'reason':f'{type(exc).__name__}: {exc}'})

        def _handle(self,m):
            if m.get('id') is not None:
                mid=m['id']
                fut=self._futures.get(mid)
                if fut is not None:
                    if not fut.done(): fut.set_result(m)
                else:
                    # Public wait=False is retained for same-session test drivers.
                    self.replies[mid]=m
                    self._reply_order.append(mid)
                    while len(self._reply_order)>512:
                        self.replies.pop(self._reply_order.pop(0),None)
                return
            meth=m.get('method')
            p=m.get('params') or {}
            sid=m.get('sessionId')
            self._event_sid=sid
            try:
                if meth=='Target.attachedToTarget':
                    info=p.get('targetInfo') or {}
                    if self._closing:
                        self._spawn(self._skip_target(p['sessionId']))
                        return
                    if info.get('type') in ('page','iframe','worker','shared_worker','service_worker') and not self._closing:
                        url=info.get('url','')
                        if info['type'] in ('worker','shared_worker','service_worker') and url and urlparse(url).scheme not in ('http','https','blob'):
                            self._spawn(self._skip_target(p['sessionId']))
                        else:
                            self._spawn(self._setup_tab(p['sessionId'],info['targetId'],url,info['type'],p.get('waitingForDebugger',False)))
                    return
                if meth=='Runtime.bindingCalled' and p.get('name')=='__hermesDeep':
                    try: payload=json.loads(p['payload'])
                    except (ValueError,TypeError):
                        self._emit({'kind':'capture_gap','code':'invalid_deep_payload','reason':'绑定数据不是有效JSON','session':sid})
                        return
                    if not isinstance(payload,dict) or not isinstance(payload.get('kind'),str):
                        return
                    cid=p.get('executionContextId')
                    payload.update(session=sid,frame_id=self.contexts.get((sid,cid)),execution_context_id=cid,
                                   target_id=(self.tabs.get(sid) or {}).get('target_id'))
                    if payload.get('kind')=='dom_snapshot' and payload.get('phase') in ('capture_start','complete'):
                        self._installed_documents.add(sid)
                        self._check_ready()
                    self._emit(payload)
                    return
                if self._handle_network(meth,p,sid):
                    return
                if meth=='Runtime.executionContextCreated':
                    c=p.get('context') or {}
                    aux=c.get('auxData') or {}
                    if aux.get('isDefault') and c.get('id') is not None:
                        self.contexts[(sid,c['id'])]=aux.get('frameId')
                        self._emit({'kind':'frame_seen','session':sid,'frame_id':aux.get('frameId'),
                                    'execution_context_id':c['id']})
                        if self._deep_js and not self.tabs.get(sid,{}).get('waiting'):
                            self._spawn(self._send('Runtime.evaluate',{'expression':self.inject_js+';'+self._deep_js,
                                'contextId':c['id'],'returnByValue':True},sid))
                    return
                if meth=='Page.frameNavigated':
                    fr=p.get('frame') or {}
                    if not fr.get('parentId') and sid in self.tabs:
                        self.tabs[sid]['url']=safe_url(fr.get('url',''))
                    self._emit({'kind':'frame_navigation','session':sid,'frame_id':fr.get('id'),
                                'parent_frame_id':fr.get('parentId'),'url':safe_url(fr.get('url',''))})
                if meth=='Target.detachedFromTarget' and p.get('sessionId') in self.tabs:
                    self.tabs[p['sessionId']]['attached']=False
                    self._emit({'kind':'target_detached','session':p['sessionId'],
                                'target_id':self.tabs[p['sessionId']]['target_id']})
                Base._handle(self,m)
            finally:
                self._event_sid=None

        async def _skip_target(self,sid):
            with contextlib.suppress(Exception):
                await self._send('Runtime.runIfWaitingForDebugger',{},sid,timeout=2)
            with contextlib.suppress(Exception):
                await self._send('Target.detachFromTarget',{'sessionId':sid},timeout=2)

        def _resolve_request(self,sid,rid,frame_id=None):
            state=self._requests.get((sid,rid))
            if state is not None:return state
            info=self.tabs.get(sid) or {}
            frames={frame_id} if frame_id else set()
            if info.get('target_type')=='iframe':frames.add(info.get('target_id'))
            frames.update(f for (s,c),f in self.contexts.items() if s==sid and f)
            candidates=[v for (s,r),v in self._requests.items() if r==rid and v.get('frame_id') in frames]
            return candidates[0] if len(candidates)==1 else None

        def _key(self,sid,rid):
            state=self._resolve_request(sid,rid)
            if state:
                return state['request_key']
            hop=self._request_hops.get((sid,rid),0)
            return f'{sid or ""}:{rid}:{hop}'

        def _stamp(self,sid,p):
            now=int(time.time()*1000)
            stamp=p.get('timestamp')
            if p.get('wallTime') is not None and stamp is not None:
                self._clock_anchors[sid]=(p['wallTime']*1000-stamp*1000)
            if p.get('wallTime') is not None:
                wall=int(p['wallTime']*1000); source='cdp_wall_time'
            elif stamp is not None and sid in self._clock_anchors:
                wall=int(stamp*1000+self._clock_anchors[sid]); source='mapped_cdp_monotonic'
            else:
                wall=now; source='received_at_only'
            return {'t_wall_ms':wall,'t_received_ms':now-self.session_start_ms,
                    'cdp_timestamp':stamp,'time_source':source}

        def _save_content(self,ev,field,text,kind):
            if self.archive is None:
                ev[field]=text
                return
            ev[field+'_ref']=self._store_text(kind,text,request_key=ev.get('request_key'))
            ev[field]=text[:2000]
            ev[field+'_preview']=True
            if field=='body': ev['body_preview']=True

        def _emit_batch(self,text,mime,state,direction):
            if 'multipart/' not in mime.lower() and '$batch' not in state.get('url',''):
                return
            from capture_archive import split_http_batch
            parsed=split_http_batch(text,mime)
            items=parsed if isinstance(parsed,list) else parsed.get('items',[])
            if isinstance(parsed,dict) and not parsed.get('ok',True):
                self._emit({'kind':'capture_gap','code':'batch_parse_failed','request_key':state['request_key'],
                    'session':state['session'],'reason':parsed.get('error') or 'batch解析失败'})
                return
            for i,item in enumerate(items):
                ev=dict(item)
                ev.update(kind='api_batch_item',direction=direction,parent_request_key=state['request_key'],
                    batch_index=i,request_key=state['request_key']+f':batch:{i}',session=state['session'])
                if isinstance(ev.get('headers'),dict): ev['headers']=redact_headers(ev['headers'])
                if isinstance(ev.get('mime_headers'),dict):ev['mime_headers']=redact_headers(ev['mime_headers'])
                if isinstance(ev.get('target'),str):
                    ev['target']=safe_url(ev['target'])
                    ev['start_line']=f"{ev['method']} {ev['target']} HTTP/{ev['http_version']}"
                if isinstance(ev.get('headers_raw'),str):
                    ev['headers_raw']=re.sub(r'(?m)^([^:\r\n]+):([^\r\n]*)',
                        lambda m:m[1]+':'+redact_headers({m[1]:m[2]})[m[1]],ev['headers_raw'])
                if isinstance(ev.get('body'),str) and self.archive:
                    self._save_content(ev,'body',ev['body'],'batch_'+direction)
                self._emit(ev)

        def _handle_network(self,meth,p,sid):
            if not (meth or '').startswith('Network.'):
                return False
            rid=p.get('requestId')
            pair=(sid,rid)
            state=self._resolve_request(sid,rid,p.get('frameId'))
            if meth=='Network.requestWillBeSent':
                if self._closing:
                    return True
                r=p['request']
                if urlparse(r['url']).scheme not in ('http','https'):
                    return True
                if p.get('redirectResponse'):
                    old=state or {'request_key':self._key(sid,rid),'session':sid,'request_id':rid}
                    rr=p['redirectResponse']
                    self._emit({'kind':'api_response','session':sid,'request_id':rid,'request_key':old['request_key'],
                        'status':rr.get('status'),'url':safe_url(rr.get('url','')),'redirect':True,
                        'response_headers':redact_headers(rr.get('headers')) if self.capture_headers else {},**self._stamp(sid,p)})
                    self._emit({'kind':'api_finished','session':sid,'request_id':rid,'request_key':old['request_key'],
                        'body_status':'policy_redirect_body','redirect':True,**self._stamp(sid,p)})
                    hop=self._request_hops.get(pair,0)+1
                else:
                    hop=0
                self._request_hops[pair]=hop
                self._request_hops.move_to_end(pair)
                while len(self._request_hops)>4096:
                    self._request_hops.popitem(last=False)
                state={'session':sid,'request_id':rid,'request_key':f'{sid or ""}:{rid}:{hop}',
                    'redirect_hop':hop,'method':r['method'],'url':safe_url(r['url']),
                    'frame_id':p.get('frameId'),'loader_id':p.get('loaderId'),'type':p.get('type'),
                    'request_mime':next((v for k,v in r.get('headers',{}).items() if k.lower()=='content-type'),'')}
                self._requests[pair]=state
                self.current_target=sid
                u=urlparse(state['url'])
                ev={'kind':'api_request',**state,**self._stamp(sid,p),'host':u.netloc,'path':u.path,'query':u.query,
                    'resource_type':p.get('type'),'initiator':(p.get('initiator') or {}).get('type'),
                    'initiator_detail':_initiator_urls(p.get('initiator') or {}),'tab_url':safe_url((self.tabs.get(sid) or {}).get('url',''))}
                if self.capture_headers: ev['request_headers']=redact_headers(r.get('headers'))
                if r.get('postData') is not None:
                    try:
                        self._save_content(ev,'post_data',r['postData'],'request_body')
                        self._emit_batch(r['postData'],state['request_mime'],state,'request')
                    except Exception as exc:
                        ev['post_data_missing']=True
                        self._emit({'kind':'capture_gap','code':'request_body_archive_failed','request_key':state['request_key'],
                            'session':sid,'reason':f'{type(exc).__name__}: {exc}'})
                self._emit(ev)
                if r.get('hasPostData') and r.get('postData') is None:
                    self._schedule_body(dict(state))
            elif meth=='Network.responseReceived':
                rr=p['response']
                if state is None:
                    state={'session':sid,'request_id':rid,'request_key':self._key(sid,rid),'url':safe_url(rr['url'])}
                    self._requests[pair]=state
                state.update(status=rr.get('status'),mime=rr.get('mimeType',''),type=p.get('type'),
                    response_mime=next((v for k,v in rr.get('headers',{}).items() if k.lower()=='content-type'),rr.get('mimeType','')))
                ev={'kind':'api_response','session':sid,'request_id':rid,'request_key':state['request_key'],
                    'redirect_hop':state.get('redirect_hop',0),'status':rr['status'],'url':safe_url(rr['url']),
                    'mime_type':rr.get('mimeType'),'resource_type':p.get('type'),'from_disk_cache':rr.get('fromDiskCache',False),
                    'from_service_worker':rr.get('fromServiceWorker',False),'protocol':rr.get('protocol'),
                    'encoded_data_length':rr.get('encodedDataLength'),**self._stamp(sid,p)}
                if self.capture_headers: ev['response_headers']=redact_headers(rr.get('headers'))
                self._emit(ev)
            elif meth=='Network.loadingFailed':
                self._emit({'kind':'api_failed','session':state['session'] if state else sid,'event_session':sid,'request_id':rid,'request_key':self._key(sid,rid),
                    'error_text':p.get('errorText'),'canceled':p.get('canceled'),'blocked_reason':p.get('blockedReason'),**self._stamp(sid,p)})
                self._requests.pop((state['session'],rid) if state else pair,None)
            elif meth=='Network.loadingFinished':
                if state is None:
                    return True
                policy=_body_policy(state) if self.capture_bodies else 'policy_disabled'
                state['finished']=True
                state['body_status']=policy
                self._emit({'kind':'api_finished','session':state['session'],'event_session':sid,'request_id':rid,'request_key':state['request_key'],
                    'body_status':policy,'encoded_data_length':p.get('encodedDataLength'),**self._stamp(sid,p)})
                if policy=='pending':
                    self._schedule_body(dict(state),response=True,sid=sid)
                else:
                    self._requests.pop((state['session'],rid),None)
            elif meth in ('Network.webSocketFrameReceived','Network.webSocketFrameSent'):
                frame=p.get('response') or {}
                ev={'kind':'websocket_frame','session':sid,'request_id':rid,'websocket_key':f'{sid}:ws:{rid}',
                    'direction':'received' if meth.endswith('Received') else 'sent','opcode':frame.get('opcode'),
                    'base64_encoded':frame.get('opcode')!=1,**self._stamp(sid,p)}
                self._save_content(ev,'message',frame.get('payloadData',''),'websocket_frame')
                self._emit(ev)
            elif meth=='Network.eventSourceMessageReceived':
                self._emit({'kind':'eventsource_message','session':sid,'request_id':rid,'request_key':self._key(sid,rid),
                    'event_name':p.get('eventName'),'event_id_source':p.get('eventId'),'data':p.get('data'),**self._stamp(sid,p)})
            elif meth in ('Network.webSocketCreated','Network.webSocketClosed','Network.webSocketFrameError'):
                self._emit({'kind':'websocket_lifecycle','session':sid,'request_id':rid,'type':meth,
                    'url':safe_url(p.get('url','')),'error':p.get('errorMessage'),**self._stamp(sid,p)})
            else:
                # Extra-info headers can contain cookies. Main request/response
                # headers already preserve non-secret correlation identifiers.
                return True
            return True

        def _schedule_body(self,state,response=False,sid=None):
            # One shared admission budget includes active AND waiting request/
            # response jobs. Reserve before creating a task, not inside it.
            def unavailable(reason):
                if response:
                    self._body_unavailable(state,reason)
                    self._requests.pop((state['session'],state['request_id']),None)
                else:
                    self._emit({'kind':'capture_gap','code':'request_body_unavailable',
                        'request_key':state['request_key'],'session':state['session'],'reason':str(reason)})
            if self._body_jobs>=self._max_body_jobs:
                unavailable('正文取回队列已满；未重放请求。')
                return None
            self._body_jobs+=1
            started=False
            async def run():
                nonlocal started
                started=True
                if response:
                    await self._get_body(None,sid,state['request_id'],state)
                else:
                    await self._get_post_data(state)
            coroutine=run()
            try:
                task=self._spawn(coroutine)
            except Exception as exc:
                coroutine.close()
                self._body_jobs-=1
                unavailable(f'{type(exc).__name__}: {exc}')
                return None
            def release(t):
                # Task ownership releases exactly once, even if cancelled before
                # run() starts (when a coroutine finally would never execute).
                self._body_jobs-=1
                if t.cancelled() and not started:
                    unavailable('收尾截止前正文任务尚未启动，已取消；不是空正文。')
            task.add_done_callback(release)
            return task

        async def _get_post_data(self,state):
            if self._body_semaphore is None:
                self._body_semaphore=asyncio.Semaphore(2)
            try:
                async with self._body_semaphore:
                    result=await self._send('Network.getRequestPostData',{'requestId':state['request_id']},state['session'])
                text=(result.get('result') or {}).get('postData')
                if text is None: raise RuntimeError('浏览器没有返回请求正文')
                ev={'kind':'api_request_body','session':state['session'],'request_id':state['request_id'],'request_key':state['request_key']}
                self._save_content(ev,'post_data',text,'request_body')
                self._emit(ev)
                self._emit_batch(text,state.get('request_mime',''),state,'request')
            except asyncio.CancelledError:
                self._emit({'kind':'capture_gap','code':'request_body_unavailable','request_key':state['request_key'],
                    'session':state['session'],'reason':'收尾截止前请求正文尚未取回，已取消；不是空正文。'})
                raise
            except Exception as exc:
                self._emit({'kind':'capture_gap','code':'request_body_unavailable','request_key':state['request_key'],
                    'session':state['session'],'reason':f'{type(exc).__name__}: {exc}'})

        def _body_unavailable(self,state,reason):
            self.body_fail+=1
            self._emit({'kind':'api_body_unavailable','session':state['session'],'request_id':state['request_id'],
                'request_key':state['request_key'],'body_status':'unavailable','reason':str(reason)})

        async def _get_body(self,cid,sid,rid,state=None):
            state=state or dict(self._requests.get((sid,rid)) or {'session':sid,'request_id':rid,'request_key':self._key(sid,rid)})
            if self._body_semaphore is None:
                self._body_semaphore=asyncio.Semaphore(2)
            try:
                async with self._body_semaphore:
                    result=await self._send('Network.getResponseBody',{'requestId':rid},sid,timeout=10)
                    res=result.get('result') or {}
                    if 'body' not in res: raise RuntimeError('CDP没有返回正文')
                    text=res['body']
                    binary=bool(res.get('base64Encoded'))
                    size=len(base64.b64decode(text,validate=True)) if binary else len(text.encode('utf-8'))
                    ev={'kind':'api_body','session':state['session'],'body_capture_session':sid,'request_id':rid,'request_key':state['request_key'],
                        'body_bytes':size,'base64_encoded':binary,'truncated':False,'body_status':'saved',
                        'body_received_wall_ms':int(time.time()*1000)}
                    self._save_content(ev,'body',text,'response_body')
                    self._emit(ev)
                    self.body_ok+=1
                    batch_data=base64.b64decode(text,validate=True) if binary else text
                    self._emit_batch(batch_data,state.get('response_mime',state.get('mime','')),state,'response')
            except asyncio.CancelledError:
                self._body_unavailable(state,'收尾截止前正文尚未取回，已取消；不是空正文。')
                raise
            except Exception as exc:
                self._body_unavailable(state,f'{type(exc).__name__}: {exc}')
            finally:
                self._requests.pop((state['session'],rid),None)

        def _finish_network(self):
            for state in list(self._requests.values()):
                policy=_body_policy(state)
                if policy=='stream_observed':
                    self._emit({'kind':'api_scope_end','session':state['session'],'request_id':state['request_id'],
                        'request_key':state['request_key'],'body_status':'stream_observed',
                        'network_complete':False,'reason':'只记录本次录制窗口内的SSE消息，连接可继续存在。'})
                elif state.get('finished'):
                    self._body_unavailable(state,'录制收尾后仍没有正文归宿。')
                else:
                    self._emit({'kind':'capture_gap','code':'request_in_flight_at_stop',
                        'session':state['session'],'request_key':state['request_key'],
                        'reason':'录制结束时请求仍未观察到完成/失败，不把未返回内容当空。'})
            self._requests.clear()

    DeepBrowserWideCapture.__name__='BrowserWideCapture'
    return DeepBrowserWideCapture
