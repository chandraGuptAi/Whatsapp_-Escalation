"""Shared verification for signed ERP requests and realtime tickets."""
import jwt
from fastapi import HTTPException
from .tenant_bus import TenantEventBus
from .manual_access import manual_grant, validate_grant

def verify_identity(settings, authorization):
    """Tenant/user are signed claims, never X-User-Id, query params or ticket request fields."""
    if not settings.events_public_key or not settings.events_issuer or not settings.events_tenant_id:
        raise HTTPException(503, "Realtime token verification is not configured")
    scheme, _, token = authorization.partition(' ')
    if scheme.lower() != 'bearer' or not token:
        raise HTTPException(401, "A tenant-bearing bearer token is required")
    try:
        claims = jwt.decode(token, settings.events_public_key, algorithms=["RS256"],
                            issuer=settings.events_issuer, audience=settings.events_audience,
                            options={"require": ["iss", "aud", "sub", "tenant_id", "exp", "iat"]})
    except jwt.PyJWTError:
        raise HTTPException(401, "Invalid or expired realtime token") from None
    if (not isinstance(claims['sub'], str) or not claims['sub'].strip()
            or claims['sub'] != claims['sub'].strip() or len(claims['sub']) > 100):
        raise HTTPException(401, "Token has no user")
    # ERP compatibility storage belongs to exactly one deployment tenant. A valid token for a
    # different tenant cannot subscribe to this deployment's data.
    if str(claims['tenant_id']) != settings.events_tenant_id:
        raise HTTPException(403, "Token does not belong to this deployment")
    identity = {"tenant_id": str(claims['tenant_id']), "user_id": claims['sub'], "exp": int(claims['exp'])}
    if claims.get('auth_mode') == 'manual':
        if not settings.events_manual_enabled:
            raise HTTPException(403, 'Temporary access is disabled')
        bus = TenantEventBus(settings.events_redis_url, settings.events_tenant_id)
        try:
            validate_grant(manual_grant(bus.redis(), settings.events_tenant_id, claims['sub']), claims.get('grant_version'))
        finally:
            bus.close()
        identity.update(manual=True, version=claims['grant_version'])
    return identity

