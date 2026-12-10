"""Admin user list: only admins, only users who completed the QR pairing, read-only."""
from dataclasses import replace
from pathlib import Path
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.erp.application import create_app
from app.core.erp.settings import Settings
from app.core.erp.users import for_user, linked_device
from .escalation_analyst.test_core import message


@pytest.fixture
def settings(tmp_path):
    return replace(Settings(), database_url='', sqlite_path=str(tmp_path / 'private.sqlite3'),
                   whatsapp_session_path=str(tmp_path / 'session.sqlite3'), whatsapp_autostart=False,
                   scheduler_enabled=False, events_redis_url='', events_tenant_id='test',
                   events_manual_enabled=False, identity_mode='header', legacy_owner_id='legacy',
                   ingest_secret='internal-secret', admin_user_ids=frozenset({'boss'}))


def pair(settings, user_id, jid='919876543210:12@s.whatsapp.net', name='Asha'):
    path = Path(for_user(settings, user_id).whatsapp_session_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE IF NOT EXISTS whatsmeow_device '
                     '(jid TEXT, push_name TEXT, business_name TEXT, platform TEXT)')
        if jid:
            conn.execute('INSERT INTO whatsmeow_device VALUES (?,?,?,?)', (jid, name, '', 'android'))


def test_linked_device_reads_number_and_name(settings):
    assert linked_device(for_user(settings, 'nobody')) is None
    pair(settings, 'A')
    assert linked_device(for_user(settings, 'A')) == dict(
        number='919876543210', name='Asha', businessName=None, platform='android')
    pair(settings, 'B', jid=None)  # pairing started, QR never scanned
    assert linked_device(for_user(settings, 'B')) is None


def test_only_admins_can_list_users(settings):
    with TestClient(create_app(settings)) as api:
        assert api.get('/admin/users').status_code == 401
        assert api.get('/admin/users', headers={'X-User-Id': 'A'}).status_code == 403
        assert api.get('/admin/users', headers={'X-User-Id': 'boss'}).status_code == 200


def test_lists_only_paired_users_with_activity(settings):
    with TestClient(create_app(settings)) as api:
        for owner in ('A', 'B'):  # registers both users and stores one message each
            assert api.post('/internal/whatsapp/messages', json=message(),
                            headers={'X-Ingest-Secret': 'internal-secret', 'X-User-Id': owner}).status_code < 300
        pair(settings, 'A')
        pair(settings, 'B', jid=None)

        body = api.get('/admin/users', headers={'X-User-Id': 'boss'}).json()
        assert body['total'] == 1 and body['linked'] == 1
        [row] = body['users']
        assert row['userId'] == 'A'
        assert row['whatsapp']['number'] == '919876543210'
        assert row['messages'] == 1 and row['lastMessageAt']
        assert row['state'] in ('disconnected', 'initializing', 'ready')

        everyone = api.get('/admin/users?includeUnlinked=true', headers={'X-User-Id': 'boss'}).json()
        assert [r['userId'] for r in everyone['users']][:2] == ['A', 'B']
        assert everyone['users'][1]['whatsapp'] is None
        # Listing must not register the admin as a WhatsApp user.
        assert 'boss' not in [r['userId'] for r in everyone['users']]
