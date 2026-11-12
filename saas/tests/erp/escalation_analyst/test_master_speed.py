"""Performance changes must preserve report evidence, ordering and reuse compatibility."""
from dataclasses import replace
import time

from app.core.ai.erp_provider import request_options
from app.shared.ist import day
from .test_core import client, message
from .test_master_concurrency import FakeAI, group_report, run_master, seed


def test_compact_master_input_retains_counts_table_flags_and_full_child(client):
    r = client.app.state.runtime
    seed(r, 1)
    ai = FakeAI()
    r.provider.generate = ai
    run = run_master(client)
    sent = ai.scopes('master')[0][2]
    assert 'AWB journey' not in sent
    assert 'Qualitative flags' in sent and 'Category/Subcategory' in sent
    assert 'raised' in sent
    child = r.reports.children(run['master_report_id'])[0]
    assert 'AWB journey' in child['report']
    assert run['performance']['outcome'] == 'complete'
    assert run['performance']['duration_seconds'] >= 0
    assert 'master_child_chars_sent' in run['performance']
    assert r.jobs.get(run['id'])['result']['performance'] == run['performance']


def test_fast_profile_is_run_scoped_and_standard_dashboard_is_unchanged(client):
    r = client.app.state.runtime
    seed(r, 1)
    ai, effort = FakeAI(), []
    def generate(system, user, meta):
        effort.append((meta['scope'], request_options.get().get('reasoning')))
        return ai(system, user, meta)
    r.provider.generate = generate
    run = run_master(client, {'hours': 24, 'analysisProfile': 'fast'})
    assert effort == [('group', 'none'), ('master', 'none')]
    assert run['execution']['analysis_profile'] == 'fast'
    assert run['execution']['master_reasoning'] == 'none'
    assert request_options.get() == {}
    r.analysis.group('g0@g.us', {'hours': 24, 'force': True})
    assert effort[-1] == ('group', None)


def test_fast_mode_can_reuse_higher_effort_but_standard_cannot_reuse_fast(client):
    r = client.app.state.runtime
    r.settings = replace(r.settings, master_group_reasoning='low')
    seed(r, 1)
    r.provider.generate = FakeAI()
    options = {'fromDate': day(time.time()), 'toDate': day(time.time())}
    assert run_master(client, {**options, 'analysisProfile': 'fast'})['counts']['analysed'] == 1
    assert run_master(client, options)['counts']['analysed'] == 1
    assert run_master(client, {**options, 'analysisProfile': 'fast'})['counts']['reused'] == 1


def test_heavy_groups_start_first_but_master_input_keeps_original_order(client):
    r = client.app.state.runtime
    r.settings = replace(r.settings, master_concurrency=1)
    now = int(time.time())
    seed(r, 3, timestamp=now)
    for index in range(4):
        r.groups.ingest({**message(), 'wa_id': f'heavy-{index}', 'group_id': 'g2@g.us',
                         'group_name': 'Group g2', 'timestamp': now})
    ai = FakeAI()
    r.provider.generate = ai
    run = run_master(client)
    assert ai.scopes('group')[0][1] == 'g2@g.us'
    sent = ai.scopes('master')[0][2]
    assert sent.index('### GROUP id=g0@g.us') < sent.index('### GROUP id=g2@g.us')
    assert run['counts']['analysed'] == 3


def test_unsupported_provider_rejects_fast_before_starting_work(client):
    r = client.app.state.runtime
    r.settings = replace(r.settings, base_url='https://other.example')
    assert client.post('/master/analyse', json={'hours': 24, 'analysisProfile': 'fast'}).status_code == 400
    assert r.jobs.list('master') == []
