"""Join two real host inspections to an offline EC2 reply in the peer-loss test.

The driver selects the reply using a separate QEMU process observation. This
checks the downstream *preflight*, never issues a credential or authorizes a
replan. The real local command still requires positive QEMU exit evidence.
"""
import json
import sys
from contextlib import closing

from botocore.session import get_session
from botocore.stub import Stubber

from termination import check_binding, observe, unique_object


def main():
    example = json.load(sys.stdin, object_pairs_hook=unique_object)
    binding = example['binding']
    check_binding(binding, example['inspection'])
    state = example['state']
    instance = dict(InstanceId=example['instance'], State=dict(Name=state, Code={'running': 16, 'terminated': 48}[state]))
    response = dict(Reservations=[dict(OwnerId='123456789012', Instances=[instance])],
                    ResponseMetadata=dict(HTTPStatusCode=200, RequestId='qemu-stub'))
    client = get_session().create_client('ec2', region_name='us-east-2', aws_access_key_id='fixture',
                                         aws_secret_access_key='fixture')
    with closing(client), Stubber(client) as stub:
        stub.add_response('describe_instances', response, {'InstanceIds': [example['instance']]})
        try:
            result = observe(client, binding)
        except ValueError as error:
            assert state == 'running' and str(error) == 'EC2 termination not confirmed', error
            print('running: termination refused')
        else:
            assert state == 'terminated' and result['requestId'] == 'qemu-stub'
            print(json.dumps(result))
        stub.assert_no_pending_responses()


if __name__ == '__main__':
    main()
