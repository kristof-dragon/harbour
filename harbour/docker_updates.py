"""Reconcile Docker inventory with the registry readings kept in a server snapshot."""
from . import remote_probe


def preserve_update_checks(services, previous):
    """Reconcile local image IDs with the last registry check, including recreations."""
    old = {s['id']: s for s in previous}
    identities = {}
    for service in previous:
        identity = (service.get('project'), service['name'] if service.get('project') else service['container'])
        identities.setdefault(identity, []).append(service)
    for service in services:
        identity = (service.get('project'), service['name'] if service.get('project') else service['container'])
        matches = identities.get(identity, [])
        prior = old.get(service['id']) or (matches[0] if len(matches) == 1 else {})
        if prior.get('image') != service['image'] or prior.get('platform') != service.get('platform'):
            continue
        update = prior.get('update', {})
        fresh = service.get('update', {})
        same_image = (prior.get('image_id') == service['image_id'] and
                      prior.get('image_manifest_digest') == service.get('image_manifest_digest'))
        if same_image and not service.get('image_id_kind') and prior.get('image_id_kind'):
            service['image_id_kind'] = prior['image_id_kind']
        cached = remote_probe.classify_update(service, update)
        if fresh.get('status') in {'unknown', 'unverified'}:
            if same_image and cached.get('status') == 'available':
                service['update'] = {**cached,
                                     'error': fresh.get('error') or fresh.get('reason') or 'Image check incomplete',
                                     'last_attempt': fresh['checked']}
            continue
        if fresh.get('status') != 'unchecked':
            continue
        if same_image and update:
            service['update'] = cached
        elif not update.get('error') and remote_probe.running_image_match(service, update):
            # The checked platform image is now running, on either image store.
            service['update'] = remote_probe.classify_update(service, {**update, 'version': service.get('version')})


def _is_rate_limited(update):
    if update.get('rate_limited'):
        return True
    text = str(update.get('error') or update.get('reason') or '').lower()
    return any(token in text for token in ('toomanyrequests', 'too many requests', 'pull rate limit', 'rate limit'))


def _is_permanent_error(update):
    if update.get('deferred') or _is_rate_limited(update):
        return False
    text = str(update.get('error') or update.get('reason') or '').lower()
    return any(token in text for token in (
        'requested access to the resource is denied',
        'unauthorized: authentication required',
        'manifest unknown',
        'name unknown',
        'no such manifest',
        'not found',
    ))


def _failed_update(service):
    update = service.get('update') or {}
    return bool(update.get('error') or update.get('status') in {'unknown', 'unverified', 'unchecked'})


def merge_inventory(snapshot, services, updates, targets, now, check_hours=6):
    scanned = [s for s in services if s['update']['status'] != 'unchecked']
    examined = set(snapshot.get('update_examined', []))
    incomplete = any(s['update'].get('deferred') for s in scanned)
    succeeded = {s['id'] for s in scanned if not s['update'].get('deferred') and not _failed_update(s)}
    preserve_update_checks(services, snapshot.get('services', []))
    requested = set(targets)
    checked = [s for s in services if not requested or s['id'] in requested or
               (s.get('project') and 'group:' + s['project'] in requested)]
    failed_services = [s for s in checked if updates and _failed_update(s)]
    failures = [f"{s['container']}: {s['update'].get('error') or s['update'].get('reason') or 'Image not checked'}"
                for s in failed_services]
    if targets:
        observed = {s['id'] for s in services} | {'group:'+s['project'] for s in services if s.get('project')}
        failures.extend(f'{target}: Target changed before the check.' for target in targets if target not in observed)
    if updates and not targets:
        if not failures:
            snapshot.pop('update_examined', None)
            snapshot.pop('update_retry_after', None)
        else:
            rate_limited = any(_is_rate_limited(s['update']) for s in failed_services)
            has_retryable = incomplete or rate_limited or any(not _is_permanent_error(s['update']) for s in failed_services)
            if has_retryable:
                # Retain already-succeeded containers so scheduled retries only re-check
                # failed/deferred images instead of re-scanning the entire host.
                examined.update(succeeded)
                if examined:
                    snapshot['update_examined'] = [s['id'] for s in services if s['id'] in examined and s['update']['status'] != 'unchecked']
                else:
                    snapshot.pop('update_examined', None)
                backoff = max(3600, min(check_hours * 3600, 7200)) if rate_limited else 900
                snapshot['update_retry_after'] = now + backoff
            else:
                # Only permanent auth/not-found errors remain; wait for the normal schedule
                # instead of hammering registries every 15 minutes.
                snapshot.pop('update_examined', None)
                snapshot['update_retry_after'] = now + max(3600, check_hours * 3600)
    elif examined:
        snapshot['update_examined'] = [s['id'] for s in services if s['id'] in examined and s['update']['status'] != 'unchecked']
    snapshot['services'] = services
    return failures
