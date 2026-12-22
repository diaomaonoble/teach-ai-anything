# -*- coding: utf-8 -*-
"""Self-contained, bounded DOM/目标网站 evidence capture for a CDP default world.

No runtime dependencies, CDN, network requests, setters or attachShadow patching.
The owner must install Runtime.addBinding('__hermesDeep') in every desired frame
world, inject build_dom_script(), persist binding payloads verbatim and call
__hermesDeepStop before disconnecting. This is evidence, not a replay engine.
"""
from __future__ import annotations


def build_dom_script(include_values: bool = True) -> str:
    """Return complete JS; conservative mode omits control/目标网站 business values."""
    return _SCRIPT.replace('__INCLUDE_VALUES__', 'true' if include_values else 'false')


_SCRIPT = r"""
(() => {
  'use strict';
  if (window.__hermesDeepInstalled && window.__hermesDeepInstalled.active) return 'already';
  if (typeof window.__hermesDeep !== 'function') return 'binding_missing';
  const includeValues = __INCLUDE_VALUES__;
  const limits = Object.freeze({event_bytes:262144, total_bytes:67108864, events:20000,
    string_chars:131072, traversal_nodes:12000, tracked_nodes:12000, controls:1000,
    roots:64, queued_jobs:600, mutation_records:1500, scroll_containers:128,
    slice_ms:6, slice_nodes:80, stop_ms:80, collection_items:1000, ancestor_depth:80});
  const state = {active:true}; window.__hermesDeepInstalled = state;
  const wall = () => Math.round(performance.timeOrigin + performance.now());
  const documentId = (globalThis.crypto && crypto.randomUUID) ? crypto.randomUUID() : wall()+'-'+Math.random();
  const encoder = new TextEncoder(), ids = new WeakMap(), lastKnown = new WeakMap();
  const controls = new Set(), hosts = new Set(), observed = new Map(), gaps = new Map();
  const controlCache = new WeakMap(), scrollPending = new Map();
  const secretTaint = new WeakSet(), sourceState = new WeakMap();
  const abort = new AbortController(), timers = new Set();
  let nextId=0, seq=0, totalBytes=0, eventCount=0, halted=false, stopping=false;
  let jobs=[], current=null, pumpTimer=null, scrollTimer=null, appStateCache='', hostCursor=0, controlCursor=0;
  let baselineStarted=wall();
  const nodeId = n => { if (!n) return null; if (!ids.has(n)) ids.set(n,documentId+':n'+(++nextId)); return ids.get(n); };
  const doc = () => ({url:safeURL(location.href), title:document.title, is_top:window===window.top,
    visibility_state:document.visibilityState, ready_state:document.readyState});
  const safeName = /(?:password|passwd|passcode|secret|(?:^|[^a-z0-9])(?:pwd|pin|otp|token)(?:$|[^a-z0-9])|(?:access|refresh|auth|id)[_-]?token|auth(?:entication|orization)?[_-]?code|authorization|api[_-]?key|credential|csrf|verification[_-]?code|验证码|密码|口令)/i;
  function safeURL(value) {
    try { const u=new URL(value,location.href);u.username='';u.password='';
      for (const key of [...u.searchParams.keys()]) if (safeName.test(key)) u.searchParams.set(key,'[REDACTED]');
      // Hash-router queries: remove only named credentials, not business/GUIDs.
      u.hash=u.hash.replace(/(^#|[?&#;])([^=?&#;]+)=([^&#;]*)/g,(all,sep,key,value)=>{
        let decoded;try{decoded=decodeURIComponent(key.replace(/\+/g,' '));}catch(_){decoded=key;}
        return safeName.test(decoded)?sep+key+'=[REDACTED]':all;
      });return u.href;
    } catch (_) { return '[unparsed_url]'; }
  }
  function rawSend(kind, body) {
    const out={kind,t_wall_ms:wall(),t_mono_ms:performance.now(),document_id:documentId,seq:++seq,...body};
    let raw;try {raw=JSON.stringify(out);}catch(_){return false;}
    try {window.__hermesDeep(raw);return encoder.encode(raw).byteLength;}catch(_){return false;}
  }
  function gap(reason,details={}) {
    if (!state.active) return;
    const previous=gaps.get(reason);
    if (previous) {previous.count++;return;}
    // At most one initial marker + one final summary per reason; never amplify a storm.
    gaps.set(reason,{count:1,details});
    rawSend('capture_gap',{reason,partial:true,...details});
  }
  function emit(kind,body={}) {
    if (!state.active || halted) return false;
    const measure=encoder.encode(JSON.stringify(body)).byteLength;
    if (measure>limits.event_bytes-2048) {gap('event_byte_limit',{event_kind:kind,bytes:measure,limit:limits.event_bytes});return false;}
    if(eventCount>=limits.events || totalBytes+measure+2048>limits.total_bytes){
      halted=true;gap('document_budget_exhausted',{events:eventCount,bytes:totalBytes,limits});return false;
    }
    const size=rawSend(kind,body);if(size){totalBytes+=size;eventCount++;return true;}return false;
  }
  function bounded(value,field) {
    const text=String(value==null?'':value);
    if(text.length<=limits.string_chars)return text;
    gap('string_limit',{field,chars:text.length,limit:limits.string_chars});
    return {omitted:true,partial:true,chars:text.length,reason:'string_limit'};
  }
  function sensitive(el) {
    if (!el || el.nodeType!==1) return false;
    if(secretTaint.has(el))return true;
    const yes=el.matches('input[type=password]') || safeName.test([el.getAttribute('name'),el.id,el.getAttribute('autocomplete')].filter(Boolean).join(' ')) ||
      /(?:one-time-code|current-password|new-password)/i.test(el.getAttribute('autocomplete')||'');
    if(yes)secretTaint.add(el);return yes;
  }
  const privateControls='input,textarea,select,option,[contenteditable]:not([contenteditable="false"]),[role="combobox"],[role="listbox"],[role="option"],[role="textbox"],[role="searchbox"],[role="slider"],[role="spinbutton"],[role="checkbox"],[role="radio"],[role="switch"],[role="progressbar"]';
  const parentElement = n => n.parentElement || (n.getRootNode && n.getRootNode().host);
  function privacyReason(n) {
    if(!n)return 'privacy_source_unknown';
    let known=sourceState.has(n),reason=sourceState.get(n);
    if(known && reason!=='public')return reason;
    let p=n.nodeType===1?n:n.parentElement;
    for(let depth=0;p && depth<limits.ancestor_depth;depth++){
      if(sensitive(p))return 'authentication_secret';
      if(p.matches('script,style,noscript'))return 'executable_text';
      if(!includeValues && p.matches(privateControls))return 'include_values_false';
      if(sourceState.has(p)){
        const prior=sourceState.get(p);if(prior!=='public')return prior;known=true;
      }
      p=parentElement(p);
    }
    if(p){gap('privacy_ancestor_limit',{node_id:nodeId(n),limit:limits.ancestor_depth});return 'privacy_ancestor_limit';}
    if(!n.isConnected && !known){gap('privacy_source_unknown',{node_id:nodeId(n)});return 'privacy_source_unknown';}
    return null;
  }
  function textAllowed(n) {
    const reason=privacyReason(n);
    if(reason!=='privacy_source_unknown')sourceState.set(n,reason||'public');
    return !reason;
  }
  function attrValue(el,name,value) {
    if(value===null)return null; // absent attribute is not an empty-string attribute
    if(name==='srcdoc')return {omitted:true,reason:'nested_html_requires_separate_frame_capture'};
    if(/^on/i.test(name))return {omitted:true,reason:'executable_attribute'};
    if(safeName.test(name) && !['name','id','autocomplete'].includes(name))return {omitted:true,reason:'authentication_secret'};
    if(!includeValues && (/^(?:checked|selected|indeterminate|aria-checked|aria-selected|aria-valuenow|aria-valuetext|aria-activedescendant)$/.test(name) ||
      (el.matches('option,[role="option"]') && ['label','aria-label','title'].includes(name))))return {omitted:true,reason:'include_values_false'};
    if(name==='value' && (!includeValues || privacyReason(el)))return {omitted:true,reason:'values_disabled_or_secret'};
    if(['src','href','action','formaction'].includes(name))return bounded(safeURL(value),name);
    if(sensitive(el) && !['id','name','type','autocomplete','disabled','required','readonly','aria-label'].includes(name))return {omitted:true,reason:'sensitive_control'};
    return bounded(value,'attribute:'+name);
  }
  function visibility(el) {
    const r=el.getBoundingClientRect();let hidden=!el.isConnected || !r.width || !r.height, p=el, partial=false;
    for(let d=0;p && d<limits.ancestor_depth;d++){
      const s=getComputedStyle(p);
      if(s.display==='none'||s.visibility==='hidden'||s.visibility==='collapse'||Number(s.opacity)===0||p.hidden)hidden=true;
      p=parentElement(p);
    }
    if(p)partial=true;
    let visible=!hidden && r.bottom>0 && r.right>0 && r.top<innerHeight && r.left<innerWidth;
    p=parentElement(el);
    for(let d=0;p && visible && d<limits.ancestor_depth;d++,p=parentElement(p)){
      const s=getComputedStyle(p);
      if(/(?:auto|scroll|hidden|clip)/.test(s.overflow+s.overflowX+s.overflowY)){
        const q=p.getBoundingClientRect();if(r.bottom<=q.top||r.top>=q.bottom||r.right<=q.left||r.left>=q.right)visible=false;
      }
    }
    if(p && visible)partial=true;
    if(partial){gap('visibility_ancestor_limit',{node_id:nodeId(el),limit:limits.ancestor_depth});return {visible:null,hidden:null,rendered:null,in_viewport:null,connected:el.isConnected,partial:true,reason:'visibility_ancestor_limit',rect:{x:r.x,y:r.y,width:r.width,height:r.height}};}
    return {visible,hidden,rendered:el.isConnected&&!hidden,in_viewport:visible,connected:el.isConnected,
      note:'DOM/computed geometry; occlusion/native popups not inferred',rect:{x:r.x,y:r.y,width:r.width,height:r.height}};
  }
  function isControl(el) {return el.nodeType===1 && el.matches('input,textarea,select,button,[contenteditable]:not([contenteditable="false"])');}
  function control(el) {
    const privateReason=privacyReason(el),captureValue=includeValues&&!privateReason;
    const out={disabled:!!el.disabled,required:!!el.required,readonly:!!el.readOnly,
      checked:captureValue?!!el.checked:{omitted:true,reason:privateReason||'include_values_false'},
      indeterminate:captureValue?!!el.indeterminate:{omitted:true,reason:privateReason||'include_values_false'},willValidate:!!el.willValidate,
      valid:el.validity ? el.validity.valid : null,validationMessage:captureValue?bounded(el.validationMessage||'','validationMessage'):{omitted:true,reason:'may_embed_control_value'},
      value_captured:captureValue};
    if(privateReason){out.validationMessage='';out.redacted=privateReason;}
    if(out.value_captured){
      if('value' in el)out.value=bounded(el.value,'control_value');
      else if(el.isContentEditable)out.value=textOf(el);
      if(el.tagName==='SELECT'){
        out.selectedIndex=el.selectedIndex;out.multiple=el.multiple;out.options=[];
        let i=0;for(const option of el.options){
          if(i++>=limits.collection_items){out.partial=true;gap('options_limit',{node_id:nodeId(el),total:el.options.length});break;}
          out.options.push({node_id:nodeId(option),value:bounded(option.value,'option_value'),text:bounded(option.text,'option_text'),selected:option.selected,disabled:option.disabled});
        }
      }
    }
    return out;
  }
  function textOf(el) {
    const pieces=[];let chars=0,count=0;const stack=[el];
    while(stack.length){
      const n=stack.pop();if(++count>2000){gap('semantic_text_node_limit',{node_id:nodeId(el)});return {omitted:true,partial:true,reason:'semantic_text_node_limit'};}
      if(n.nodeType===3 && textAllowed(n)){pieces.push(n.data);chars+=n.data.length;}
      else if(n.nodeType===1 && textAllowed(n))for(let c=n.lastChild;c;c=c.previousSibling)stack.push(c);
      if(chars>limits.string_chars){gap('semantic_text_limit',{node_id:nodeId(el),chars_at_least:chars});return {omitted:true,partial:true,reason:'semantic_text_limit'};}
    }
    return pieces.join('');
  }
  function describe(n,remember=true) {
    if(!n)return null;
    // Remember privacy provenance before a later detached mutation loses parents.
    if(n.nodeType===1 || n.nodeType===3)textAllowed(n);
    const out={node_id:nodeId(n),parent_id:nodeId(n.parentNode || n.host),node_type:n.nodeType};
    if(n.nodeType===3){out.text=textAllowed(n)?bounded(n.data,'text_node'):{omitted:true,reason:privacyReason(n)||'private_or_executable_text'};return out;}
    if(n.nodeType===9){out.tag='#document';return out;}
    if(n.nodeType===11){out.tag='#shadow-root';out.host_id=nodeId(n.host);out.mode=n.mode||null;return out;}
    if(n.nodeType!==1){out.tag=n.nodeName;return out;}
    out.tag=n.tagName.toLowerCase();out.attributes={};let i=0;
    for(const a of n.attributes){if(++i>256){out.partial=true;gap('attributes_limit',{node_id:out.node_id,total:n.attributes.length});break;}out.attributes[a.name]=attrValue(n,a.name,a.value);}
    out.visibility=visibility(n);
    if(!n.isConnected && lastKnown.has(n))out.last_known_visibility=lastKnown.get(n);
    if(isControl(n))out.control=control(n);
    if(n.matches('iframe,frame'))out.frame_coverage='contents_require_separate_default_world_injection';
    if(n.matches('canvas'))out.visual_evidence='canvas_pixels_not_captured_no_ocr';
    if(n.shadowRoot)out.open_shadow_root_id=nodeId(n.shadowRoot);
    if(remember && n.isConnected)lastKnown.set(n,out.visibility);
    return out;
  }
  let heldRecords=[],heldTimer=null;
  function learnSecretIdentity(records){
    for(const r of records){
      if(r.type==='attributes' && ((r.attributeName==='type' && /^password$/i.test(r.oldValue||'')) ||
        (['id','name','autocomplete'].includes(r.attributeName) && (safeName.test(r.oldValue||'') || /(?:one-time-code|current-password|new-password)/i.test(r.oldValue||'')))))secretTaint.add(r.target);
    }
  }
  function absorbPendingTaint(){for(const observer of observed.values()){const records=observer.takeRecords();if(records.length)mutations(records);}}
  function collectPendingIdentity(){
    for(const observer of observed.values()){
      const records=observer.takeRecords();learnSecretIdentity(records);
      const room=limits.mutation_records-heldRecords.length;
      heldRecords.push(...records.slice(0,Math.max(0,room)));
      if(records.length>room)gap('predicate_pending_record_limit',{limit:limits.mutation_records});
    }
    // Preserve consumed records for normal asynchronous archival, never serialize
    // control/text content from the synchronous boolean predicate itself.
    if(heldRecords.length && !heldTimer)heldTimer=later(()=>{heldTimer=null;mutations([]);},0);
  }
  // Read-only page predicate: boolean only, no DOM setters or content emission.
  window.__hermesDeepIsSensitive = el => {collectPendingIdentity();return !!privacyReason(el);};
  window.__hermesDeepDescribe = el => {absorbPendingTaint();return {document_id:documentId,...describe(el),...(el&&el.nodeType===1?{text:textOf(el)}:{})};};
  const listen=(target,type,fn)=>target.addEventListener(type,fn,{capture:true,passive:true,signal:abort.signal});
  function later(fn,ms){const t=setTimeout(()=>{timers.delete(t);if(state.active)fn();},ms);timers.add(t);return t;}
  function track(n) {
    if(n.nodeType!==1)return;
    if(n.isConnected && !hosts.has(n)){
      if(hosts.size<limits.tracked_nodes)hosts.add(n);else gap('tracked_nodes_limit',{limit:limits.tracked_nodes});
    }
    if(isControl(n) && n.isConnected && !controls.has(n)){
      if(controls.size<limits.controls){controls.add(n);controlCache.set(n,JSON.stringify(control(n)));}
      else gap('control_poll_limit',{limit:limits.controls});
    }
    if(n.shadowRoot && n.isConnected)observeRoot(n.shadowRoot);
  }
  function enqueue(root,reason,context={}) {
    if(!root || halted)return;
    if(jobs.length>=limits.queued_jobs){gap('job_queue_limit',{limit:limits.queued_jobs});return;}
    jobs.push({stack:[root],reason,context,visited:0,part:0});schedulePump();
  }
  function schedulePump(){if(!pumpTimer && !stopping && state.active)pumpTimer=later(()=>{pumpTimer=null;pump();},0);}
  function pump(deadline=performance.now()+limits.slice_ms,drain=false){
    let nodes=[],context=null;
    const flush=()=>{if(nodes.length){emit('dom_snapshot',{reason:context.reason,...context.context,part:++context.part,nodes,partial:false,observed_at_delivery:true});nodes=[];}};
    while((current || jobs.length) && performance.now()<deadline && !halted){
      if(!current){current=jobs.shift();context=current;}else context=current;
      const job=current;
      if(!job.stack.length){flush();emit('dom_snapshot',{reason:job.reason,...job.context,phase:'complete',parts:job.part,node_count:job.visited,partial:!!job.partial});current=null;continue;}
      if(job.visited>=limits.traversal_nodes){job.partial=true;gap('traversal_node_limit',{reason:job.reason,limit:limits.traversal_nodes});job.stack=[];continue;}
      const n=job.stack.pop();job.visited++;
      const item=describe(n);track(n);
      // Never embed script/style source or private textarea/options text through children.
      let descend=true;if(n.nodeType===1 && (!textAllowed(n) || n.matches('script,style,noscript')))descend=false;
      if(descend){let childCount=0;
        for(let c=n.lastChild;c;c=c.previousSibling){
          if(job.stack.length>=limits.traversal_nodes){job.partial=true;gap('traversal_pending_limit',{reason:job.reason});break;}
          job.stack.push(c);childCount++;
        }
      }
      if(!n.isConnected && n.nodeType===1){hosts.delete(n);controls.delete(n);}
      const size=encoder.encode(JSON.stringify(item)).byteLength;
      if(size>limits.event_bytes-4096){gap('node_byte_limit',{node_id:nodeId(n),bytes:size});}
      else {if(nodes.length && encoder.encode(JSON.stringify(nodes)).byteLength+size>limits.event_bytes-4096)flush();nodes.push(item);}
      if(nodes.length>=limits.slice_nodes)flush();
    }
    flush();
    if((current||jobs.length)&&!drain)schedulePump();
  }
  function mutations(records) {
    if(!state.active || halted)return;
    if(heldRecords.length){records=heldRecords.concat(records);heldRecords=[];}
    // Prepass learns historical identity before serializing ANY record in this batch.
    learnSecretIdentity(records);
    let count=0;
    for(const r of records){
      if(count++>=limits.mutation_records){gap('mutation_record_limit',{total:records.length,limit:limits.mutation_records});break;}
      const base={mutation_type:r.type,target_id:nodeId(r.target),observed_wall_ms:wall()};
      if(r.type==='attributes'){
        emit('dom_mutation',{...base,attribute_name:r.attributeName,
          old_value:attrValue(r.target,r.attributeName,r.oldValue),
          value:r.target.hasAttribute(r.attributeName)?attrValue(r.target,r.attributeName,r.target.getAttribute(r.attributeName)):null,
          target:describe(r.target),old_value_exact:true});track(r.target);
      }else if(r.type==='characterData'){
        emit('dom_mutation',{...base,old_value:textAllowed(r.target)?bounded(r.oldValue,'old_text'):{omitted:true,reason:'private_text'},
          value:textAllowed(r.target)?bounded(r.target.data,'new_text'):{omitted:true,reason:'private_text'},old_value_exact:true});
      }else{
        const added=[],removed=[];let i=0;
        for(const n of r.addedNodes){if(i++>=limits.traversal_nodes){gap('added_roots_limit',{total:r.addedNodes.length});break;}added.push(nodeId(n));enqueue(n,'added_subtree',{mutation_target_id:base.target_id});}
        const inherited=privacyReason(r.target);
        i=0;for(const n of r.removedNodes){if(i++>=limits.traversal_nodes){gap('removed_roots_limit',{total:r.removedNodes.length});break;}
          const prior=sourceState.get(n);sourceState.set(n,(prior && prior!=='public')?prior:(inherited||'public'));
          removed.push(nodeId(n));enqueue(n,'removed_subtree',{mutation_target_id:base.target_id,evidence_state:'detached_at_observer_delivery'});}
        emit('dom_mutation',{...base,added_ids:added,removed_ids:removed,previous_sibling_id:nodeId(r.previousSibling),next_sibling_id:nodeId(r.nextSibling),
          note:'child references preserve surviving/detached subtree at delivery, not an atomic historical DOM'});
      }
    }
  }
  function observeRoot(root) {
    if(observed.has(root))return;
    if(observed.size>=limits.roots){gap('open_shadow_root_limit',{limit:limits.roots});return;}
    const observer=new MutationObserver(mutations);observer.observe(root,{subtree:true,childList:true,characterData:true,attributes:true,attributeOldValue:true,characterDataOldValue:true});
    observed.set(root,observer);enqueue(root,root===document?'document_baseline':'open_shadow_baseline',{root_id:nodeId(root)});
    // Scroll does not cross a shadow boundary, hence one listener per observed root.
    listen(root,'scroll',onScroll);
    if(root.host)for(const type of ['input','change','focusin','focusout','click','invalid','submit'])listen(root,type,onControlEvent);
  }
  function emitControl(el,reason,force=false){
    if(!isControl(el))return;
    track(el);const value=control(el),serialized=JSON.stringify(value);
    if(force || serialized!==controlCache.get(el)){controlCache.set(el,serialized);emit('control_state',{reason,node_id:nodeId(el),control:value,visibility:visibility(el)});}
  }
  function pollControls(all=false){
    const list=[...controls];let checked=0;
    if(all){for(const el of list){if(el.isConnected)emitControl(el,'stop_flush');else controls.delete(el);}return;}
    for(let i=0;i<Math.min(list.length,100);i++){
      const el=list[(controlCursor+i)%list.length];if(el.isConnected)emitControl(el,'property_poll');else controls.delete(el);checked++;
    }controlCursor+=checked;
  }
  function discoverShadows(){
    const list=[...hosts];for(let i=0;i<Math.min(list.length,200);i++){
      const el=list[(hostCursor+i)%list.length];if(!el.isConnected){hosts.delete(el);controls.delete(el);continue;}
      if(el.shadowRoot)observeRoot(el.shadowRoot);
    }hostCursor+=Math.min(list.length,200);
    for(const [root,observer] of observed)if(root.host&&!root.host.isConnected){observer.disconnect();observed.delete(root);}
  }
  function onScroll(event){
    if(!state.active || halted)return;
    const source=event.target===document?document.scrollingElement:event.target;
    if(!source || source.nodeType!==1)return;
    if(!scrollPending.has(source) && scrollPending.size>=limits.scroll_containers){gap('scroll_container_limit',{limit:limits.scroll_containers});return;}
    const existing=scrollPending.get(source);
    scrollPending.set(source,{first_wall_ms:existing?existing.first_wall_ms:wall(),last_wall_ms:wall(),coalesced:(existing?existing.coalesced:0)+1});
    if(!scrollTimer)scrollTimer=later(()=>{scrollTimer=null;flushScroll();},100);
  }
  function flushScroll(){
    for(const [el,times] of scrollPending){
      const rows=[],stack=[el];let visited=0,partial=false;
      while(stack.length){
        if(++visited>2000){partial=true;gap('scroll_rendered_scan_limit',{node_id:nodeId(el),limit:2000});break;}
        const n=stack.pop();if(n.nodeType!==1)continue;
        if(n.matches('tr,[role="row"]')){
          const v=visibility(n);if(v.visible)rows.push({node_id:nodeId(n),text:textOf(n),visibility:v,aria_rowindex:n.getAttribute('aria-rowindex')});
        }
        for(let c=n.lastElementChild;c;c=c.previousElementSibling){if(stack.length>=2000){partial=true;gap('scroll_pending_scan_limit',{node_id:nodeId(el)});break;}stack.push(c);}
      }
      emit('scroll',{node_id:nodeId(el),...times,scrollTop:el.scrollTop,scrollLeft:el.scrollLeft,
        scrollHeight:el.scrollHeight,scrollWidth:el.scrollWidth,clientHeight:el.clientHeight,clientWidth:el.clientWidth,
        rendered_rows:rows,partial,rendered_only:true,unloaded_data_captured:false,rows_observed_wall_ms:wall()});
    }scrollPending.clear();
  }
  const get=(o,name,...args)=>{try{return o&&typeof o[name]==='function'?o[name](...args):null;}catch(_){return {getter_error:name};}};
  function safeAppValue(value,field,depth=0){
    if(depth>8){gap('app_value_depth',{field});return {omitted:true,partial:true};}
    if(value==null || typeof value==='boolean' || typeof value==='number')return value;
    if(value instanceof Date)return value.toISOString();
    if(typeof value==='string')return bounded(value,'app:'+field);
    if(Array.isArray(value)){if(value.length>limits.collection_items){gap('app_value_array_limit',{field,total:value.length});return {omitted:true,partial:true,total:value.length};}return value.map(x=>safeAppValue(x,field,depth+1));}
    if(typeof value==='object'){
      const out={};let count=0;
      for(const key of Object.keys(value)){if(++count>256){gap('app_value_object_limit',{field});out.partial=true;break;}out[key]=safeName.test(key)?{omitted:true,reason:'authentication_secret'}:safeAppValue(value[key],field,depth+1);}
      return out;
    }return {omitted:true,reason:'unsupported_app_value'};
  }
  function collection(c,mapper,field){
    const out=[];if(!c)return out;
    let items=get(c,'get');
    if(!Array.isArray(items))return out;
    for(let i=0;i<items.length;i++){if(i>=limits.collection_items){gap('app_collection_limit',{field,total:items.length});break;}out.push(mapper(items[i]));}return out;
  }
  function appStateSnapshot(reason){
    const out={available:true,reason,title:document.title||'',href:location.pathname+(location.hash||''),readyState:document.readyState,read_only:true};
    const serial=JSON.stringify({...out,reason:undefined});
    if(serial!==appStateCache){appStateCache=serial;emit('app_state',out);}
  }
  const seenControlEvents=new WeakSet();
  function onControlEvent(event){
    if(seenControlEvents.has(event))return;
    seenControlEvents.add(event);
    absorbPendingTaint();
    const type=event.type;
    const target=event.composedPath()[0];
    if(isControl(target))emitControl(target,'event:'+type,true);
    else if(target&&target.nodeType===1)emit('control_state',{reason:'event:'+type,node_id:nodeId(target),target:describe(target)});
    appStateSnapshot('event:'+type);
  }
  for(const type of ['input','change','focusin','focusout','click','invalid','submit'])listen(window,type,onControlEvent);
  function periodic(){
    if(!state.active || halted)return;
    pollControls();discoverShadows();appStateSnapshot('checkpoint');later(periodic,800);
  }
  window.__hermesDeepStop = (reason='recorder_stop') => {
    if(!state.active)return 'stopped';stopping=true;
    for(const observer of observed.values())mutations(observer.takeRecords());
    if(heldRecords.length)mutations([]);
    for(const observer of observed.values())observer.disconnect();
    for(const timer of timers)clearTimeout(timer);timers.clear();pumpTimer=null;scrollTimer=null;
    pollControls(true);flushScroll();appStateSnapshot('stop_flush');
    pump(performance.now()+limits.stop_ms,true);
    if(current||jobs.length)gap('stop_pending_work',{pending_jobs:jobs.length+(current?1:0),reason});
    for(const [why,entry] of gaps)rawSend('capture_gap',{reason:why,partial:true,summary:true,occurrences:entry.count,...entry.details});
    rawSend('dom_snapshot',{phase:'capture_end',reason,partial:gaps.size>0,events:eventCount,bytes:totalBytes,
      boundary:'best_effort_before_context_destroy; abrupt process exit cannot flush'});
    state.active=false;abort.abort();observed.clear();controls.clear();hosts.clear();scrollPending.clear();jobs=[];current=null;
    return 'stopped';
  };
  listen(window,'pagehide',()=>window.__hermesDeepStop('pagehide'));
  listen(document,'visibilitychange',()=>{if(document.hidden){flushScroll();appStateSnapshot('document_hidden');}});
  emit('dom_snapshot',{phase:'capture_start',reason:'install',doc:doc(),include_values:includeValues,limits,
    coverage:{partial:true,frames:'current_document_only_parent_must_inject_default_worlds',cross_origin_frames:'not_claimed_without_separate_attach',
      open_shadow:'existing_and_polled_existing_hosts; no_attachShadow_patch; late_roots_may_appear_before_discovery',
      closed_shadow:'not_accessible',canvas:'visual_only_no_pixels_or_OCR',unloaded_data:'not_captured',
      control_property_poll:'100 controls per 800ms round-robin; transient_between_polls_not_guaranteed',
      baseline:'time_sliced_live_DOM_not_atomic; incrementals start before traversal',
      privacy:'secret taint persists per installation; removed nodes inherit source; unknown/deep sources omitted',
      ancestor_budget:'80 element ancestors; privacy fail_closed and geometry unknown with explicit gaps',
      event_order:'seq is delivery order; oldValue is observer-provided; new values are read at delivery'}});
  observeRoot(document);appStateSnapshot('baseline');later(periodic,800);
  return 'installed';
})()
"""
