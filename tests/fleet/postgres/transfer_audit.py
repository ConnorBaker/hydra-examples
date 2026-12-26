import json

from settlement import read_evidence

from .fleet import Fleet


# Only a disposable database, after verified settlement. No changes to an
# installation: roll back the hypothetical inconsistent restore in each case.
def check_transfer_audit(fleet: Fleet, lane, rid, mode, *, shared_primary=False):
    lab = fleet.lab
    from hashlib import sha256
    key = sha256(str(rid).encode()).hexdigest()
    ledger = 'ledger_' + lane
    primary = 'a' if shared_primary else lane
    peer = 'journal_' + ('b' if primary == 'a' else 'a')
    query = 'SET LOCAL ROLE hydra_observer; SELECT row_to_json(d) FROM fleet_evidence.delivery d;'

    def view(db, alteration=''):
        return json.loads(lab.read_rows(db, f'BEGIN; {alteration} {query} ROLLBACK'))

    def get_token(db):
        data = view(db)
        assert data['format'] == 7
        [token] = [t for t in data['tokens'] if t[0] == key]
        return token

    originals = read_evidence(lab.read_rows)
    reference = view(ledger)
    assert reference['invalid'] == 0, (ledger, [(t[0] == key, len(t), bool(t[-1])) for t in reference['tokens']])
    _, enrollment, chosen, pages, proof = get_token(ledger)
    trigger, saved_mode, frozen, retirement = proof
    assert mode == saved_mode
    assert get_token('source_' + lane) == [key, enrollment, None, None, trigger]
    assert get_token('managed') == [key, None, chosen, None, None]
    assert retirement in lab.observe('progress', services=str(fleet.restricted))[ledger]
    original = get_token('journal_' + primary)
    assert original[4] == [0, mode == 'journal-quiescent', 2 if mode == 'journal-quiescent' else 1, frozen]
    if mode == 'external-termination':
        assert original[3] == frozen
    winner = get_token(peer)
    assert winner[3] == pages and winner[4][:3] == [1, True, 2]
    assert view(peer)['invalid'] == view('journal_' + primary)['invalid'] == 0
    assert view('managed')['invalid'] > 0, 'no physical build in this probe'
    table = 'hydra_resource_reserved.'
    where = f' WHERE request_id={rid};'
    if lane == 'a' and rid == 2:
        # A normal first-attempt grant has no transfer ticket to catch a
        # changed descriptor. Test just the ledger-local authority check,
        # not the independent child token or the retained progress floor.
        for replacement in ("payload - 'requiresAuthority'", *(
            "jsonb_set(payload,'{requiresAuthority}'," + flag + ")"
            for flag in ("'null'", "'false'", "'1'", "'\"true\"'"))):
            changed = view(ledger, f"""ALTER TABLE {table}recoverable_grants DISABLE TRIGGER USER;
                WITH original AS (SELECT (convert_from(descriptor,'UTF8')::jsonb->>'work')::jsonb AS payload
                    FROM {table}recoverable_grants WHERE request_id=1 AND generation=0 AND assignment=0)
                UPDATE {table}recoverable_grants SET descriptor=convert_to(
                  jsonb_set(convert_from(descriptor,'UTF8')::jsonb, '{{work}}', to_jsonb(({replacement})::text))::text,
                  'UTF8') FROM original WHERE request_id=1 AND generation=0 AND assignment=0;
                ALTER TABLE {table}recoverable_grants ENABLE TRIGGER USER;""")
            assert changed['tokens'] != reference['tokens'] and changed['invalid'] == 1, (
                'ordinary evaluation authority accepted', replacement, changed['invalid'])
        assert view(ledger) == reference
        print('Authority check: rejected missing, null, false, number and string on an ordinary grant', flush=True)
    # Ticket-only successor and a second complete copy both suffice. Add
    # the latter within the transaction, then vary one field at a time.
    # Keep the real delivery, source, journals and retirement intact.
    shared = f"""SET LOCAL search_path=hydra_resource_reserved,pg_catalog;
        INSERT INTO report_cursor (request_id,generation,operation,frontier)
          SELECT request_id,generation,successor,2 FROM report_successors WHERE request_id={rid}
          ON CONFLICT (request_id,generation,operation) DO NOTHING;
        INSERT INTO report_rows (request_id,generation,operation,ordinal,report,name)
          SELECT x.request_id,x.generation,x.successor,0,f.report,f.name
            FROM report_successors x JOIN report_rows f USING (request_id,generation)
           WHERE x.request_id={rid} AND f.operation=x.predecessor AND f.ordinal=0
          ON CONFLICT DO NOTHING;
        INSERT INTO report_rows (request_id,generation,operation,ordinal,report,name)
          SELECT x.request_id,x.generation,x.successor,1,
                 convert_to(convert_from(s.ticket,'UTF8')::jsonb #>> '{{suffix,rows,0,1}}','UTF8'),
                 convert_to('["ci","job"]','UTF8')
            FROM report_successors x JOIN successor_selection s USING (request_id,generation)
           WHERE x.request_id={rid} ON CONFLICT DO NOTHING;
    """
    def counts(value):
        assert sorted(value['tokens']) == sorted(reference['tokens'])
        return value['invalid']

    assert not counts(view(ledger, shared))
    only = f' WHERE request_id={rid} AND operation=(SELECT successor FROM report_successors WHERE request_id={rid})'
    seal = "UPDATE report_cursor SET total=2,outcome=convert_to(to_json('completed'::text)::text,'UTF8')" + only + ';'
    assert not counts(view(ledger, shared + seal))
    contradictions = [
        "UPDATE report_cursor SET pending=convert_to('unsettled','UTF8')" + only,
        seal + ' UPDATE report_cursor SET total=3' + only,
        'DELETE FROM report_rows' + only + ' AND ordinal=1',
        "UPDATE report_rows SET report=report || convert_to(' ','UTF8')" + only + ' AND ordinal=1',
        "UPDATE report_rows SET name=convert_to(json_build_array('other')::text,'UTF8')" + only + ' AND ordinal=0',
    ]
    for alteration in contradictions:
        assert counts(view(ledger, shared + alteration + ';')) == 1, ('unverified successor cursor', alteration)
    print('H8: matching second cursor with or without final seal, rejected five inconsistent copies', flush=True)
    cases = [
        ('predecessor_retirements', 'successor=successor+1'),
        ('predecessor_retirements', "evidence=convert_to('false','UTF8')"),
    ]
    if mode == 'external-termination':
        cases += [('predecessor_retirements',
                   "evidence=convert_to(regexp_replace(convert_from(evidence,'UTF8'), '[^:]+$', '" + bad + "'),'UTF8')")
                  for bad in ('timed-out', 'READINESS-probe', 'unreachable')]
    for path in ['version', 'parent,1', 'policy', 'original,0', 'successor,1', 'retained,rows,0,1',
                 'compared,rows,0,1', 'suffix,start', 'suffix,marker', 'trigger,1,0']:
        cases.append(('successor_selection', "ticket=convert_to(jsonb_set(convert_from(ticket,'UTF8')::jsonb,"
                      f"'{{{path}}}',to_jsonb('other'::text))::text,'UTF8')"))
    # The child lives in another database: there is no valid local FK.
    # Its digest must diverge from the managed token even though the
    # ledger remains locally valid. The same join is exercised
    # by the operator on a real settled build in the VM test.
    altered = view(ledger, f'''ALTER TABLE {table}successor_delivery DISABLE TRIGGER USER;
        UPDATE {table}successor_delivery SET child=child+1 {where}
        ALTER TABLE {table}successor_delivery ENABLE TRIGGER USER;''')
    assert altered['invalid'] == 0
    [different] = [t for t in altered['tokens'] if t[0] == key]
    assert different[:2] == [key, enrollment] and different[3:] == [pages, proof]
    assert different[2] != get_token('managed')[2] == chosen
    for name, edit in cases:
        # Only the disposable superuser connection can alter an immutable
        # test row. Re-enable the constraint before the independent read.
        prefix = f'ALTER TABLE {table}{name} '
        change = (prefix + 'DISABLE TRIGGER USER; ' + f'UPDATE {table}{name} SET {edit}' + where +
                  prefix + 'ENABLE TRIGGER USER;')
        bad = view(ledger, change)
        assert bad['invalid'] == 1, (name, edit, bad['invalid'])
    assert view(ledger) == reference and originals == read_evidence(lab.read_rows)
    print(f'H8: {lane}/{rid} {mode}, observer matched source, transfer, both journals, child and retirement. '
          f'Wrong child digest distinguished, {len(cases)} altered rows refused and rolled back.', flush=True)
