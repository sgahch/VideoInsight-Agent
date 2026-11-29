import json
from test_retrieval import result


def test_document_is_owned_and_metadata_does_not_duplicate_transcript(reading_env):
    env=reading_env;task=env.make_task();headers={'X-Client-Id':'a'}
    assert env.client.get(f'/tasks/{task}/document',headers={'X-Client-Id':'b'}).status_code==404
    assert not (env.config.db_path.parent/'retrieval-index').exists()
    doc=env.client.get(f'/tasks/{task}/document',headers=headers)
    assert doc.status_code==200
    assert doc.json()['blocks'][0]['text']=='调用预算用于避免无限循环。\n失败后可以复用完整逐字稿。'
    full=env.client.get(f'/tasks/{task}',headers=headers).json()
    reading=env.client.get(f'/tasks/{task}?view=reading',headers=headers).json()
    assert full['result']['transcript']
    assert 'view' not in full
    assert 'transcript' not in reading['result']
    assert 'segments' not in reading['result']
    assert reading['document']['version']==doc.json()['document_version']
    stream=env.client.get(f'/tasks/{task}/events?view=reading',headers=headers)
    from app.streaming import iter_events
    events=[(event,json.loads(data)) for event,data in iter_events(stream.iter_lines())]
    assert events[0][0]=='complete'
    assert 'transcript' not in events[0][1]['result']


def test_only_complete_transcripts_can_be_read_before_success(reading_env):
    env=reading_env;data=result('完整稿。');data.diagnostics['transcript_complete']=True
    for status in ('running','failed'):
        task=env.make_task(status=status,result=data)
        assert env.client.get(f'/tasks/{task}/document',headers={'X-Client-Id':'a'}).status_code==200
    data.diagnostics['transcript_complete']=False
    task=env.make_task(status='failed',result=data)
    assert env.client.get(f'/tasks/{task}/document',headers={'X-Client-Id':'a'}).status_code==422
