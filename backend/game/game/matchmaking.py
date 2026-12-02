"""Serialize lobby allocation across PostgreSQL workers, including empty queues."""
from functools import wraps

from django.db import connection, transaction
from django.http import JsonResponse
import json
import time
import logging

logger = logging.getLogger(__name__)


def expire_waiters(model):
    now = time.time()
    for row in model.objects.select_for_update().filter(
            round_number=1, game_mode='online', completed_at__isnull=True, started_at__isnull=True):
        if row.is_ready:
            continue
        changed = []
        seen = row.waiting_seen
        for i in range(1, 5):
            fp = getattr(row, f'player_{i}_fingerprint')
            if fp and now - seen.get(fp, row.created_at.timestamp()) > 90:
                for suffix in ('fingerprint', 'ip'):
                    field = f'player_{i}_{suffix}'
                    setattr(row, field, None)
                    changed.append(field)
                seen.pop(fp, None)
                logger.info("[Matchmaking] reservation_expired game=%s match=%s slot=%s",
                            model.__name__, row.match_id, i)
        if changed:
            row.save(update_fields=changed + ['waiting_seen'])


def refresh_waiter(row, fp):
    if fp and fp in [getattr(row, f'player_{i}_fingerprint') for i in range(1, 5)]:
        row.waiting_seen[fp] = time.time()
        row.save(update_fields=['waiting_seen'])


def cancel_waiting(request, model):
    if request.method != 'POST':
        return JsonResponse({'message': 'POST required'}, status=405)
    try:
        data = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'message': 'Invalid JSON'}, status=400)
    fp = data.get('player_fingerprint')
    if not fp or not data.get('match_id'):
        return JsonResponse({'message': 'Match and fingerprint required'}, status=400)
    row = model.objects.select_for_update().filter(
        match_id=data['match_id'], round_number=1, completed_at__isnull=True).first()
    # Once all participants have been assigned, gameplay owns the roster.
    released_slots = 0
    if row and row.game_mode == 'online' and not row.is_ready:
        fields = []
        for i in range(1, 5):
            if getattr(row, f'player_{i}_fingerprint') == fp:
                released_slots += 1
                for suffix in ('fingerprint', 'ip'):
                    field = f'player_{i}_{suffix}'
                    setattr(row, field, None)
                    fields.append(field)
        if fields:
            row.save(update_fields=fields)
    logger.info("[Matchmaking] cancellation game=%s match=%s released_slots=%s",
                model.__name__, data['match_id'], released_slots)
    return JsonResponse({'status': 'cancelled', 'released_slots': released_slots})


def serialized_matchmaking(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        with transaction.atomic():
            if connection.vendor == 'postgresql':
                with connection.cursor() as cursor:
                    cursor.execute('SELECT pg_advisory_xact_lock(%s)', [734921])
            model = view.__globals__.get('PublicGoodsGameData') or view.__globals__.get('CommonPoolGameData')
            if model:
                expire_waiters(model)
            response = view(*args, **kwargs)
            logger.info("[Matchmaking] request_complete endpoint=%s status=%s",
                        view.__name__, response.status_code)
            if model and response.status_code == 200 and args[0].method == 'POST':
                payload = json.loads(response.content)
                if payload.get('match_id'):
                    row = model.objects.get(match_id=payload['match_id'], round_number=1)
                    refresh_waiter(row, json.loads(args[0].body).get('player_fingerprint'))
            return response
    return wrapped
