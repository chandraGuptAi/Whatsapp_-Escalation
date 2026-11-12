"""Backend-controlled temporary live-update grants. Run from saas/.

python -m scripts.events_access init --tenant bigship --redis-url redis://127.0.0.1:6379/0
python -m scripts.events_access grant --user-id 1 --name "ANKIT JAIN"
python -m scripts.events_access list
python -m scripts.events_access revoke --user-id 1
"""
import argparse
import json
from pathlib import Path

from app.core.events.manual_access import access_dir, local_config, grant_user, revoke_user, grants_key


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    init = commands.add_parser('init')
    init.add_argument('--tenant', required=True)
    init.add_argument('--redis-url', required=True)
    grant = commands.add_parser('grant')
    grant.add_argument('--user-id', required=True)
    grant.add_argument('--name', required=True)
    grant.add_argument('--token-file', help='Optional private file for a signed 15-minute token (never printed)')
    commands.add_parser('list')
    revoke = commands.add_parser('revoke')
    revoke.add_argument('--user-id', required=True)
    args = parser.parse_args()
    directory = access_dir()
    if args.command == 'init':
        if (directory / 'config.json').exists():
            raise SystemExit('Already initialized. Existing keys/configuration were preserved.')
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from redis import Redis
        client = Redis.from_url(args.redis_url, decode_responses=True)
        client.ping()
        client.close()
        directory.mkdir(parents=True, exist_ok=True)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption())
        public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
        # Exclusive writes avoid accidentally replacing a signer already in use.
        with (directory / 'private.pem').open('xb') as file:
            file.write(private)
        (directory / 'private.pem').chmod(0o600)
        (directory / 'public.pem').write_text(public, encoding='utf-8')
        (directory / 'config.json').write_text(json.dumps({'tenant_id': args.tenant, 'redis_url': args.redis_url,
                                                         'issuer': 'bigship-manual-access', 'public_key': public,
                                                         'manual_enabled': True}, indent=2), encoding='utf-8')
        print('Initialized temporary access. Restart the 8201 service to load this configuration.')
        return
    config = local_config()
    if not config.get('manual_enabled'):
        raise SystemExit('Initialize temporary access first.')
    from redis import Redis
    client = Redis.from_url(config['redis_url'], decode_responses=True)
    try:
        tenant = config['tenant_id']
        if args.command == 'grant':
            code, user = grant_user(client, tenant, args.user_id, args.name)
            print(f"Approved user {user['user_id']}: {user['name']}")
            print('One-use access code (valid 30 minutes): ' + code)
            if args.token_file:
                from app.core.erp.settings import Settings
                from app.core.events.manual_access import sign_token
                target = Path(args.token_file).resolve()
                if not target.is_relative_to(directory.resolve()):
                    raise SystemExit('Token files must stay inside the git-ignored access directory.')
                with target.open('x', encoding='utf-8') as file:
                    file.write(sign_token(Settings(), user)['access_token'])
                target.chmod(0o600)
                print('Signed token written to ' + str(target))
        elif args.command == 'list':
            users = [json.loads(value) for value in client.hgetall(grants_key(tenant)).values()]
            print(json.dumps([{'id': user['user_id'], 'name': user['name'], 'active': user['active'],
                               'session_bound': bool(user.get('credential_hash'))} for user in users], indent=2))
        else:
            revoke_user(client, tenant, args.user_id)
            print('Revoked user ' + args.user_id)
    finally:
        client.close()


if __name__ == '__main__':
    main()
