from servora.observability import redact_trace, replay, classify_failure


def test_trace_redacts_credentials():
    data = redact_trace({'signature':'sig','email':'a@x.org','address1':'street','zip':'12345','phone':'123456','nested':{'api_key':'secret'},'text':'Bearer abc123 alice@example.com'})
    assert data['address1'] == '[REDACTED]'
    assert data['zip'] == '[REDACTED]'
    assert data['phone'] == '[REDACTED]'
    assert 'alice@example.com' not in str(data)
    assert 'secret' not in str(data)


def test_policy_rejection_does_not_trip_infra_breaker():
    event = {'kind':'tool_result','payload':{'status':'rejected','data':{'error':'order_not_pending'}}}
    assert classify_failure(event) == 'business_rejection'
    event['payload']['status']='error'
    assert classify_failure(event) == 'infrastructure'


def test_replay_never_executes_tools():
    original = [{'run_id':'r','seq':2,'payload':{'name':'execute_operation'}},{'run_id':'r','seq':1,'payload':{}}]
    result = replay(original)
    result[0]['payload']['changed']=True
    assert original[1]['payload'] == {}
    assert [e['seq'] for e in result] == [1,2]
