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
