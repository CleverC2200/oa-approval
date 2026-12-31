import io
import json
from unittest.mock import MagicMock, Mock

import pytest

from apps.oa.approvals.sources import dealer_closure as source


CONFIG = {'dms_origin': 'http://192.0.2.1:38000/dms',
          'dms_egress': {'interface': 'en0', 'source_network': '192.0.2.0/24'}}


@pytest.fixture
def transport(monkeypatch):
    sock = MagicMock()
    sock.__enter__.return_value = sock
    sock.getsockname.return_value = ('192.0.2.22', 8473)
    sock.makefile.return_value = io.BytesIO(
        b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n'
        b'{"success":true,"result":[{"customerCode":"123"}]}')
    monkeypatch.setattr(source, 'sys', Mock(platform='darwin'))
    monkeypatch.setattr(source, 'socket', Mock(AF_INET=2, SOCK_STREAM=1, IPPROTO_IP=0, IP_BOUND_IF=25,
                                               if_nametoindex=Mock(return_value=7), socket=Mock(return_value=sock)))
    monkeypatch.setattr(source.urllib.request, 'build_opener', Mock(side_effect=AssertionError('fallback')))
    return sock


def test_only_the_dms_share_request_uses_the_private_interface(transport):
    result = source._dms('123', 'queryLatestSignedBillByCustomerCode', CONFIG)
    assert result['response']['result'] == [{'customerCode': '123'}]
    source.socket.if_nametoindex.assert_called_once_with('en0')
    transport.setsockopt.assert_called_once_with(0, 25, 7)
    transport.settimeout.assert_called_once_with(30)
    transport.connect.assert_called_once_with(('192.0.2.1', 38000))
    assert [c[0] for c in transport.method_calls][:4] == ['settimeout', 'setsockopt', 'connect', 'getsockname']
    sent = b''.join(call.args[0] for call in transport.sendall.call_args_list)
    assert sent.startswith(b'POST /dms/api/v1/json/shareApi HTTP/1.1')
    assert json.loads(sent.split(b'\r\n\r\n')[1]) == result['request']
    assert 'dms_egress' not in result['request']


@pytest.mark.parametrize('case,reason', [
    ('platform', 'egress_invalid'), ('network', 'network_mismatch'), ('config', 'egress_invalid'),
    ('interface', 'interface_unavailable'), ('bind', 'interface_unavailable'), ('connect', 'request_timeout'),
    ('https', 'egress_invalid'), ('host', 'request_invalid'),
])
def test_dms_egress_fails_closed_before_sending_data(transport, case, reason):
    config = dict(CONFIG)
    if case == 'platform':
        source.sys.platform = 'linux'
    if case == 'network':
        transport.getsockname.return_value = ('198.51.100.1', 8473)
    if case == 'config':
        config['dms_egress'] = None
    if case == 'interface':
        source.socket.if_nametoindex.side_effect = OSError('private')
    if case == 'bind':
        transport.setsockopt.side_effect = OSError('private')
    if case == 'connect':
        transport.connect.side_effect = TimeoutError('private')
    if case == 'https':
        config['dms_origin'] = 'https://192.0.2.1'
    if case == 'host':
        config['dms_origin'] = 'http://dms.example.test'
    code = 'read_failed' if case in ('host', 'connect') else reason
    with pytest.raises(RuntimeError, match=f'^dealer_closure_dms_{code}$') as caught:
        source._dms('123', 'queryLatestSignedBillByCustomerCode', config)
    diagnostic, = caught.value.diagnostics
    assert diagnostic['reason'] == reason and 'http_status' not in diagnostic
    assert diagnostic['source_path'] == 'queryLatestSignedBillByCustomerCode'
    assert 'private' not in json.dumps(diagnostic)
    transport.sendall.assert_not_called()


@pytest.mark.parametrize('status,body,reason', [
    (302, b'not JSON', 'http_status_unexpected'),
    (200, b'{"success":true,"result":{"customerCode":"456"}}', 'customer_identity_mismatch'),
    (200, b'{"success":false}', 'response_not_successful'),
    (200, b'[]', 'response_shape_invalid'),
])
def test_bound_dms_rejects_redirects_and_invalid_responses(transport, status, body, reason):
    transport.makefile.return_value = io.BytesIO(
        f'HTTP/1.1 {status} response\r\nLocation: http://other.example.test\r\n\r\n'.encode() + body)
    with pytest.raises(RuntimeError, match='dealer_closure_dms_read_failed') as caught:
        source._dms('123', 'queryLatestSignedBillByCustomerCode', CONFIG)
    diagnostic, = caught.value.diagnostics
    assert diagnostic['reason'] == reason and diagnostic['http_status'] == status
    assert transport.connect.call_count == 1
    assert transport.makefile.return_value.closed
    transport.__exit__.assert_called_once()
