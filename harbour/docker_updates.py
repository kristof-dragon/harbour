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


def merge_inventory(snapshot, services, updates, targets, now):
    scanned = [s for s in services if s['update']['status'] != 'unchecked']
    examined = set(snapshot.get('update_examined', []))
    incomplete = any(s['update'].get('deferred') for s in scanned)
    if updates and not targets and incomplete:
        examined.update(s['id'] for s in scanned if not s['update'].get('deferred'))
    preserve_update_checks(services, snapshot.get('services', []))
    # A Docker container ID identifies one immutable image and platform. New
    # containers are scanned even if another replica or architecture was checked.
    if updates and not targets and not incomplete:
        snapshot.pop('update_examined', None)
    elif examined:
        snapshot['update_examined'] = [s['id'] for s in services if s['id'] in examined and s['update']['status'] != 'unchecked']
    requested = set(targets)
    checked = [s for s in services if not requested or s['id'] in requested or
               (s.get('project') and 'group:' + s['project'] in requested)]
    failures = [f"{s['container']}: {s['update'].get('error') or s['update'].get('reason') or 'Image not checked'}"
                for s in checked if updates and (s['update'].get('error') or s['update']['status'] in {'unknown', 'unverified', 'unchecked'})]
    if targets:
        observed = {s['id'] for s in services} | {'group:'+s['project'] for s in services if s.get('project')}
        failures.extend(f'{target}: Target changed before the check.' for target in targets if target not in observed)
    if updates and not targets:
        if failures:
            snapshot['update_retry_after'] = now + 900
        else:
            snapshot.pop('update_retry_after', None)
    snapshot['services'] = services
    return failures
