"""Auditable capture coverage, not a claim of universal/semantic completeness.

Consumes a reiterable event stream. Raw payloads stay in the archive; the index
is streamed to disk. Only unfinished HTTP lifecycles and document identities are
held in memory. No network calls, no inferred business definitions.
"""
from __future__ import annotations
from collections import Counter
import json
from pathlib import Path

SCHEMA = 'deep-v1'
_BODY_DECISIONS = {'saved', 'expected_empty', 'policy_excluded_binary',
                   'policy_disabled', 'policy_redirect_body', 'stream_observed'}
LIMITATIONS = [
    '仅覆盖本次录制浏览器、已加载文档和声明的采集通道，不是目标系统全量数据。',
    '未渲染虚拟行、未加载内容和服务端SQL/内部任务不可凭浏览器推断。',
    'Canvas/原生控件/封闭组件可能只有画面证据；结构不可读应按实际范围标注。',
    '音轨存在不等于讲解清晰；未做整段听审或ASR准确率验收不作相应保证。',
    '时间邻近只是关联候选，不是业务因果或字段定义。',
]


def request_identity(e):
    return e.get('request_key') or json.dumps([
        e.get('session'), e.get('request_id'), e.get('redirect_hop', 0)], ensure_ascii=False)


def iter_references(value):
    """Yield explicit archive descriptors, not arbitrary business path fields."""
    if isinstance(value, dict):
        for k, v in value.items():
            if k.endswith('_ref') and isinstance(v, dict) and 'path' in v:
                yield k, v
            elif isinstance(v, (list, dict)):
                yield from iter_references(v)
    elif isinstance(value, list):
        for v in value:
            yield from iter_references(v)


def write_capture_audit(root, events, meta=None):
    root=Path(root)
    root.mkdir(parents=True, exist_ok=True)
    meta=meta or {}
    deep=meta.get('capture_schema') == SCHEMA
    counts, decisions=Counter(), Counter()
    pending, frames, baselines, pages={}, {}, set(), set()
    gaps, seen_refs, gap_keys=[], set(), set()
    channel_limits=[]
    total_gaps=0
    completed=0
    business_failures=0
    ref_verified=0
    index_path=root/'evidence_index.jsonl'

    def gap(code, e, reason):
        nonlocal total_gaps
        key=(code, e.get('request_key'), e.get('session'), e.get('frame_id'),
             e.get('execution_context_id'), e.get('document_id'), e.get('t_ms'))
        if key in gap_keys:
            return
        # Bound only retained diagnostics; original event/index still survives.
        if len(gap_keys)<10000:
            gap_keys.add(key)
        total_gaps+=1
        if len(gaps)<10000:
            gaps.append({k:v for k,v in {'code':code, 'reason':str(reason),
                't_ms':e.get('t_ms'), 'request_key':e.get('request_key'),
                'session':e.get('session'), 'frame_id':e.get('frame_id'),
                'execution_context_id':e.get('execution_context_id'),
                'document_id':e.get('document_id'), 'event_id':e.get('event_id')}.items() if v is not None})

    def close(key, state):
        nonlocal completed, business_failures
        completed+=1
        if state.get('failed') or float(state.get('status') or 0)>=400:
            business_failures+=1
        decisions[state.get('body_status') or 'not_required_failed']+=1
        pending.pop(key,None)

    with index_path.open('w',encoding='utf-8',newline='\n') as index:
        for number,e in enumerate(events,1):
            kind=e.get('kind','unknown')
            counts[kind]+=1
            refs=list(iter_references(e))
            row={k:e.get(k) for k in ('event_id','kind','type','t_ms','t_received_ms',
                'session','target_id','frame_id','execution_context_id','document_id',
                'node_id','seq','snapshot_id','request_key','request_id','redirect_hop',
                'parent_request_key','batch_index','direction','url','method','status',
                'body_status','code','reason') if e.get(k) is not None}
            row.setdefault('event_id',f'e{number:09d}')
            row['line']=number
            row['evidence_refs']={name:ref for name,ref in refs}
            row['app_snapshot_version']=e.get('app_snapshot_version',meta.get('app_snapshot_version'))
            row['ontology_version']=e.get('ontology_version',meta.get('ontology_version'))
            row['mapping_status']=e.get('mapping_status','unmapped')
            index.write(json.dumps(row,ensure_ascii=False,default=str)+'\n')
            for name,ref in refs:
                identity=tuple(json.dumps(ref.get(k),sort_keys=True,ensure_ascii=False) for k in
                    ('path','sha256','byte_length','encoding','compression','status','truncated'))
                if identity in seen_refs:
                    continue
                if len(seen_refs)<10000:
                    seen_refs.add(identity)
                try:
                    from capture_archive import read_archived_bytes
                    read_archived_bytes(root,ref)
                    ref_verified+=1
                except Exception as exc:
                    gap('broken_archive_reference',e,f'{name}: {type(exc).__name__}: {exc}')
            if e.get('truncated') or e.get('post_data_truncated'):
                gap('content_truncated',e,'原始内容发生截断；不可将预览当完整原文。')
            if kind in ('capture_gap','capture_error'):
                gap(e.get('code') or kind,e,e.get('reason') or e.get('error') or e.get('detail') or '采集异常')
            if kind=='capture_scope':
                channel_limits.append({k:v for k,v in e.items() if k in ('channel','status','reason','scope','t_ms')})
            if kind=='tab_attached' and e.get('target_type','page')=='page':
                pages.add(e.get('session') or e.get('target_id'))
            frame_key=(e.get('session'),e.get('frame_id'),e.get('execution_context_id'))
            if kind=='frame_seen':
                frames[frame_key]=e
            if kind in ('dom_snapshot','dom_baseline','dom_snapshot_chunk'):
                if e.get('phase')=='complete' and e.get('reason') in (None,'document_baseline') and not e.get('partial'):
                    baselines.add(frame_key)
            if kind.startswith('api_') and kind not in ('api_batch_item','api_request_body'):
                key=request_identity(e)
                state=pending.setdefault(key,{'event':e})
                if kind=='api_request':
                    state['request']=True
                elif kind=='api_response':
                    state['response']=True
                    state['status']=e.get('status')
                elif kind=='api_failed':
                    state['terminal']=True
                    state['failed']=True
                    state['body_status']='not_required_failed'
                elif kind in ('api_finished','api_scope_end'):
                    state['terminal']=True
                    if e.get('body_status') not in (None,'pending'):
                        state['body_status']=e['body_status']
                elif kind=='api_body':
                    state['body_status']='saved'
                elif kind=='api_body_status':
                    state['body_status']=e.get('body_status')
                elif kind=='api_body_unavailable':
                    state['body_status']='unavailable'
                    gap('body_read_failed',e,e.get('reason') or '浏览器正文未取得')
                if state.get('terminal') and (state.get('failed') or
                        state.get('body_status') in _BODY_DECISIONS|{'unavailable'}):
                    close(key,state)
        for key,state in pending.items():
            e=dict(state['event'],request_key=key)
            if not state.get('terminal'):
                gap('request_without_terminal',e,'未观察到完成、取消或失败；可能在录制结束时仍在途。')
            if state.get('response') and not state.get('body_status'):
                gap('body_unaccounted',e,'有响应但没有正文或明确不采原因；旧body_failed=0不能证明完整。')
            if state.get('body_status'):
                decisions[state['body_status']]+=1
        if deep:
            for key,e in frames.items():
                if key not in baselines:
                    gap('frame_without_baseline',e,'已看到文档执行上下文，但没有完整结构基线证据。')
            if not pages:
                gap('no_page_attached',{},'没有附着页面，无法证明网页采集覆盖。')
            elif not baselines and not frames:
                gap('no_document_baseline',{},'页面已附着，但没有文档基线/上下文覆盖证据。')
        if meta.get('capture_error'):
            gap('capture_error',{},meta['capture_error'])
        if meta.get('av_file'):
            if not (root/str(meta['av_file'])).is_file():
                gap('video_missing',{},'manifest声明视频，但文件不存在。')
            if not meta.get('has_audio'):
                gap('audio_missing',{},'录屏没有音轨，讲解原声未被保留。')

    status=('partial' if total_gaps else 'complete_within_scope') if deep else 'legacy_unverified'
    summary={'status':status,'gap_count':total_gaps,'recorded_gap_details':len(gaps),
        'event_count':sum(counts.values()),'request_count':counts['api_request'],
        'completed_request_count':completed,'business_failed_requests':business_failures,
        'verified_reference_count':ref_verified,'frame_count':len(frames),
        'baseline_context_count':len(baselines),'scope_is_not_entire_database':True}
    audit={'schema':SCHEMA,'summary':summary,'counts':dict(counts),
        'channels':{'api_bodies':dict(decisions),'page_structure':{'frames_seen':len(frames),'baseline_contexts':len(baselines)},
            'audio':{'status':'recorded_not_listened' if meta.get('has_audio') else 'not_recorded_or_not_requested'},
            'video':{'status':'file_present_not_visually_audited' if meta.get('av_file') and (root/str(meta['av_file'])).is_file() else 'not_recorded_or_missing'},
            'asr':{'status':'available_not_accuracy_certified' if meta.get('transcribed_on_recording_machine') or meta.get('transcribed_offline') else 'not_run'}},
        'gaps':gaps,'declared_scope':channel_limits,'limitations':LIMITATIONS,
        'integration':{'app_snapshot_version':meta.get('app_snapshot_version'),
            'ontology_version':meta.get('ontology_version'),'mapping_status':'unmapped',
            'note':'稳定ID和证据索引用于对接，不根据技术字段名编造业务定义；版本未知不自动套用。'}}
    (root/'capture_audit.json').write_text(json.dumps(audit,ensure_ascii=False,indent=2),encoding='utf-8')
    lines=['# 采集完整性与信息缺口','',f'状态：{status}',
        f'事件：{summary["event_count"]}；请求：{summary["request_count"]}；缺口：{total_gaps}；业务失败请求：{business_failures}。',
        '', '“材料ZIP已打包”不等于“采集没有缺口”。403/取消等已记录事实与采集丢失分开统计。',
        '', '## 信息缺口','']
    if gaps:
        lines.extend(f'- {g.get("t_ms","未知")}ms [{g["code"]}] {g["reason"]}；请求/文档：{g.get("request_key") or g.get("document_id") or g.get("frame_id") or "见索引"}' for g in gaps)
    else:
        lines.append('在声明采集范围和本账本检查项内未发现缺口；不代表未加载内容或任意瞬间绝对零丢失。' if deep else '旧版材料未提供深录覆盖证据，不补造完整性认证。')
    if total_gaps>len(gaps):
        lines.append('缺口明细超过内存保护上限，完整原始异常仍应检查events.jsonl/evidence_index.jsonl。')
    lines+=['','## 正文归宿', '',json.dumps(dict(decisions),ensure_ascii=False),'','## 已知范围限制','']
    lines.extend('- '+x for x in LIMITATIONS)
    lines+=['','## 业务本体 / 系统接口对接','',
        '证据索引提供完整session/frame/document/node/request标识、时间与原文引用。未知版本和业务定义保持unmapped，不根据名字相似认定映射。']
    (root/'采集完整性.md').write_text('\n'.join(lines)+'\n',encoding='utf-8')
    return {'summary':summary,'artifacts':{'capture_audit':str(root/'capture_audit.json'),
        'capture_quality_report':str(root/'采集完整性.md'),'evidence_index':str(index_path)}}
