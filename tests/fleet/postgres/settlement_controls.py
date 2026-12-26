import json
from hashlib import sha256 as _sha256

from settlement import exact_evaluations


def reject_mutations(snapshot, expected):
    # Negative controls, on the readback only. Keep counts, run ids and
    # JSON semantics intact when testing the byte comparison.
    import copy
    citation_cases = ('selected line', 'assignment', 'authority', 'input', 'evaluator', 'managed policy', 'outputs')
    cases = ('prefix', 'suffix', 'marker', 'child', 'hold', 'ordinary', 'extra',
             'scope', 'submission', 'binding', 'trigger', 'transfer', 'policy', 'grants',
             'ordinary submission', 'citation digest', 'journal binding', 'changed authority') + citation_cases
    for case in cases:
        edited = copy.deepcopy(snapshot)
        lane = edited['lanes']['a']
        ticket, = lane['successors']
        if case in ('scope', 'submission', 'binding'):
            registered, = [row for row in lane['runs'] if row[0] == 2]
            registered[{'scope': 2, 'submission': 3, 'binding': 4}[case]] = '0' * 64
        elif case == 'trigger':
            ticket[14]['trigger'][1][0] = ticket[14]['transfer'][1][1][0][1][0] = b'another'.hex()
        elif case == 'transfer':
            ticket[14]['transfer'][1][1][1][1][0][1] += ' '
        elif case == 'policy':
            ticket[14]['installed'] += '20'
        elif case == 'grants':
            ticket[14]['authorized'].reverse()
        elif case in ('prefix', 'suffix'):
            ticket[11 if case == 'prefix' else 12]['rows'][0][1] += ' '
        elif case == 'marker':
            ticket[11]['marker'] = [2, b'"completed"'.hex()]
            ticket[12]['marker'] = None
        elif case == 'child':
            ticket[5] = edited['children'][0][0]
        elif case == 'hold':
            lane['ledger'][0][6] = True
        elif case == 'ordinary':
            lane['ledger'][0][-1][0][2] += '20'
        elif case == 'extra':
            edited['children'].append(edited['children'][0])
        elif case == 'ordinary submission':
            lane['runs'][0][3] = '0' * 64
        elif case == 'journal binding':
            lane['attempts'][0][6] += '00'
        elif case == 'changed authority':
            lane['attempts'][0][7] += '-other'
        else:
            # An ordinary citation has no successor ticket. Change its
            # contents AND its digest; retain the same selected job.
            item, = [row for row in edited['children'] if row[1] == 1]
            data = json.loads(item[7])
            if case == 'citation digest':
                item[6] = '0' * 64
            else:
                if case == 'selected line':
                    data['firstEvaluation'][1][1] += ' '
                elif case == 'evaluator':
                    data['firstEvaluation'][1][0] += ' '
                elif case == 'managed policy':
                    data['managedEvaluation'][0] += '20'
                elif case == 'input':
                    data['headlessReport']['binding'] += '00'
                elif case == 'outputs':
                    data['headlessReport']['outputs'].append(['out', None])
                elif case == 'authority':
                    data['headlessReport']['authority'] += '-other'
                else:
                    assert case == 'assignment'
                    data['headlessReport']['assignment'] = '1'
                item[7] = json.dumps(data)
                item[6] = _sha256(item[7].encode()).hexdigest()
        try:
            exact_evaluations(edited, expected, 2, prefixes='ab', prefix='prefix')
        except AssertionError:
            continue
        raise AssertionError('undetected settlement mismatch: ' + case)
    print(f'Verified five one-child registrations, ordinary and successor authorization, fresh evaluation and {len(cases)} controls.', flush=True)
