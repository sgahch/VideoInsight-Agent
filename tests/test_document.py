import importlib.util
import json
import hashlib
import pytest
from test_retrieval import result, prepare


def document_module():
    assert importlib.util.find_spec('app.document'), 'canonical document module missing'
    from app import document
    return document


def test_document_preserves_unicode_slice_and_real_times():
    module=document_module()
    data=result('甲'*599+'😀'+'乙'*199)
    doc=module.build_document('owned',data)
    assert [b.id for b in doc.blocks]==['S1','S2']
    assert doc.blocks[0].text=='甲'*599+'😀'
    assert doc.blocks[1].text=='乙'*199
    assert [(b.start,b.end) for b in doc.blocks]==[(0,10),(0,10)]
    legacy=['lexical-v1',data.transcript,[[s.start,s.end,s.text]for s in data.segments],True]
    assert doc.document_version==hashlib.sha256(json.dumps(legacy,ensure_ascii=False).encode()).hexdigest()


def test_sources_share_document_ids_and_old_cache_survives(tmp_path):
    module=document_module();data=result('预算与停止条件。','失败恢复。')
    evidence=prepare(tmp_path,data,'预算')
    doc=module.build_document('task-one',data)
    assert evidence['sources'][0]['document_version']==doc.document_version
    assert evidence['sources'][0]['block_ids']==['S1']
    assert evidence['sources'][0]['text']=='预算与停止条件。\n失败恢复。'


def test_untimed_and_invalid_ranges_never_fabricate_playback():
    module=document_module();data=result('没有可靠时间。')
    data.diagnostics['asr_timestamps']=False
    assert module.build_document('a',data).blocks[0].start is None
    data.diagnostics['asr_timestamps']=True;data.segments[0].end=-1
    assert module.build_document('a',data).blocks[0].end is None


def test_anchor_is_versioned_validated_and_bounded():
    module=document_module();doc=module.build_document('a',result('预算。'))
    from app.schemas import DocumentAnchor
    assert module.resolve_anchor(doc,DocumentAnchor(document_version=doc.document_version,block_ids=['S1']),max_blocks=4,max_chars=3000)[0].text=='预算。'
    with pytest.raises(module.DocumentVersionConflict):module.resolve_anchor(doc,DocumentAnchor(document_version='old',block_ids=['S1']),max_blocks=4,max_chars=3000)
    with pytest.raises(ValueError):module.resolve_anchor(doc,DocumentAnchor(document_version=doc.document_version,block_ids=['S2']),max_blocks=4,max_chars=3000)
    with pytest.raises(ValueError):module.resolve_anchor(doc,DocumentAnchor(document_version=doc.document_version,block_ids=['S1']),max_blocks=4,max_chars=1)


def test_valid_json_array_cache_is_rebuilt(tmp_path):
    data=result('预算。');prepare(tmp_path,data,'预算')
    path=next((tmp_path/'index').glob('*.json'));path.write_text('[]',encoding='utf8')
    evidence=prepare(tmp_path,data,'预算')
    assert evidence['diagnostics']['index_cache_hit'] is False
