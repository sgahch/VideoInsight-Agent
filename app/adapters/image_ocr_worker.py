"""The OCR runtime and bundled models live in a separate Python environment."""
from __future__ import annotations

import json
from pathlib import Path
import sys


def recognized_text(lines):
    if not lines:
        return ''
    return '\n'.join(str(line[1]).strip() for line in lines
                     if len(line) >= 3 and float(line[2]) >= .5 and str(line[1]).strip())


if __name__ == '__main__':
    from rapidocr_onnxruntime import RapidOCR
    request = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
    paths = request['images']
    if not isinstance(paths, list) or not 1 <= len(paths) <= 10:
        raise ValueError('Invalid OCR batch')
    engine = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)
    texts = []
    for path in paths:
        result, _ = engine(path)
        texts.append(recognized_text(result))
    print(json.dumps({'texts': texts}, ensure_ascii=True))
