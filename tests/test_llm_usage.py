from app.adapters.llm import OpenAICompatibleAnalyzer
from app.config import Settings


def test_provider_usage_is_retained_without_secret_or_estimates():
    model=OpenAICompatibleAnalyzer(Settings())
    data={'choices':[{'message':{'content':'answer'}}],
          'usage':{'prompt_tokens':100,'completion_tokens':20,'total_tokens':120,'secret':'do-not-save'}}
    assert model._extract_text(data)=='answer'
    assert model.last_usage=={'source':'provider_reported','prompt_tokens':100,'completion_tokens':20,'total_tokens':120}


def test_split_stream_usage_is_merged_and_invalid_values_are_ignored():
    model=OpenAICompatibleAnalyzer(Settings())
    assert hasattr(model,'_capture_usage'), 'provider usage capture is missing'
    model._capture_usage({'message':{'usage':{'input_tokens':50}}})
    model._capture_usage({'usage':{'output_tokens':8,'total_tokens':-1,'secret':'no'}})
    assert model.last_usage=={'source':'provider_reported','input_tokens':50,'output_tokens':8}


def test_stream_reads_usage_after_finished_choice(monkeypatch):
    import httpx
    import json
    def handler(request):
        frames=[{'choices':[{'delta':{'content':'answer'},'finish_reason':'stop'}]},
                {'choices':[],'usage':{'prompt_tokens':40,'completion_tokens':4,'total_tokens':44}}]
        return httpx.Response(200,text=''.join('data: '+json.dumps(frame)+'\n\n' for frame in frames)+'data: [DONE]\n\n',
                              headers={'content-type':'text/event-stream'})
    client=httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(httpx,'stream',client.stream)
    model=OpenAICompatibleAnalyzer(Settings(),api_key='synthetic-key')
    assert ''.join(model.chat_stream('question','text'))=='answer'
    assert model.last_usage and model.last_usage['total_tokens']==44
    client.close()
