import importlib.util
from pathlib import Path


def test_evaluation_reports_reproducible_quality_and_context_without_fake_tokens(tmp_path):
    path=Path('scripts/evaluate_retrieval.py')
    assert path.is_file(), 'evaluation runner is missing'
    spec=importlib.util.spec_from_file_location('retrieval_evaluation',path)
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    import app.main as main
    queue=main.task_queue
    queue_was_closed=queue._closed
    report=module.evaluate(tmp_path,repeats=1)
    assert main.task_queue is queue and queue._closed==queue_was_closed, 'evaluation must not shut down the application queue'
    assert report['dataset']['kind'].startswith('fixed synthetic')
    assert report['metrics']['questions']>=30
    assert report['metrics']['baseline_input_chars_mean'] > report['metrics']['retrieval_input_chars_mean']
    assert 0<=report['metrics']['evidence_recall']<=1
    assert report['metrics']['actual_token_usage'] is None
    assert report['metrics']['actual_llm_latency_seconds'] is None
    assert len(report['cases'])>=30
    assert report['groups']['followups']['total']==3
    assert report['groups']['followups']['passed']==3
    assert report['groups']['foreign_video']['passed']==2
    assert report['groups']['ownership']['other_owner_status']==404
    assert report['groups']['ownership']['owner_status']==200
    benchmark=module.benchmark_regeneration(tmp_path,repeats=1)
    assert benchmark['kind']=='mock_workflow_call_counts'
    assert benchmark['full_retry']['download_calls']==1
    assert benchmark['full_retry']['asr_calls']==1
    assert benchmark['regeneration']['download_calls']==0
    assert benchmark['regeneration']['asr_calls']==0
