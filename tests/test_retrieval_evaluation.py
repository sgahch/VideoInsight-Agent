import importlib.util
from pathlib import Path


def test_evaluation_reports_reproducible_quality_and_context_without_fake_tokens(tmp_path):
    path=Path('scripts/evaluate_retrieval.py')
    assert path.is_file(), 'evaluation runner is missing'
    spec=importlib.util.spec_from_file_location('retrieval_evaluation',path)
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    report=module.evaluate(tmp_path,repeats=1)
    assert report['dataset']['kind'].startswith('fixed synthetic')
    assert report['metrics']['questions']>=30
    assert report['metrics']['baseline_input_chars_mean'] > report['metrics']['retrieval_input_chars_mean']
    assert 0<=report['metrics']['evidence_recall']<=1
    assert report['metrics']['actual_token_usage'] is None
    assert report['metrics']['actual_llm_latency_seconds'] is None
    assert len(report['cases'])>=30
    benchmark=module.benchmark_regeneration(tmp_path,repeats=1)
    assert benchmark['kind']=='mock_workflow_call_counts'
    assert benchmark['full_retry']['download_calls']==1
    assert benchmark['full_retry']['asr_calls']==1
    assert benchmark['regeneration']['download_calls']==0
    assert benchmark['regeneration']['asr_calls']==0
