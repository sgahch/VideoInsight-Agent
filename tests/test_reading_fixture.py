"""固定长稿夹具：块数精确、变体混合、模块导入无副作用、无真实模型。"""
import importlib.util
import sys
from pathlib import Path

import pytest

from app.schemas import AnalysisMode, AnalysisResult


def fixture_module():
    assert importlib.util.find_spec('tests.reading_browser_server') or (Path('tests/reading_browser_server.py').exists()), \
        'reading fixture module is missing'
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from reading_browser_server import make_benchmark_result
    return make_benchmark_result


def test_benchmark_result_has_exactly_requested_canonical_blocks():
    from app.document import canonical_blocks
    make = fixture_module()
    data = make(10000)
    blocks = canonical_blocks(data)
    assert len(blocks) == 10000
    assert any('😀' in block['text'] for block in blocks), '必须包含 emoji 样本'
    assert any('\n' in block['text'] for block in blocks), '必须包含多行样本'
    lengths = sorted({len(block['text']) for block in blocks})
    assert len(lengths) > 1, '必须有长短混合'


def test_benchmark_result_has_valid_time_ranges_and_untimed_variant():
    from app.document import canonical_blocks
    make = fixture_module()
    timed = canonical_blocks(make(50))
    assert all(block['start'] == i * 5 and block['end'] == (i + 1) * 5
               for i, block in enumerate(timed))
    untimed = make(5)
    untimed.diagnostics['asr_timestamps'] = False
    untimed.segments = []
    blocks = canonical_blocks(untimed)
    assert blocks and all(b['start'] is None for b in blocks)


def test_benchmark_result_needs_no_media_or_model():
    make = fixture_module()
    data = make(20)
    assert data.media.audio_path is None
    assert data.output == ''
    assert data.mode == AnalysisMode.summary


def test_fixture_module_import_has_no_side_effects(tmp_path):
    """模块导入不得建库、起服务或写文件。"""
    before = set(Path('.').iterdir())
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import reading_browser_server  # noqa: F401
    assert set(Path('.').iterdir()) == before
