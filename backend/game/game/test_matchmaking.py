import json
from concurrent.futures import ThreadPoolExecutor
from django.db import close_old_connections
from django.test import TransactionTestCase, RequestFactory
from public_goods.views import create_match_public_goods
from common_pool.views import create_match_common_pool
from public_goods.models import PublicGoodsGameData
from common_pool.models import CommonPoolGameData
from game.matchmaking import expire_waiters
from django.db import transaction
import time


class MatchmakingTests(TransactionTestCase):
    def test_deleted_match_socket_rejected(self):
        from asgiref.sync import async_to_sync
        from channels.testing import WebsocketCommunicator
        from public_goods.consumers import PublicGoodsConsumer
        from common_pool.consumers import CommonPoolConsumer

        async def check(consumer):
            socket = WebsocketCommunicator(consumer.as_asgi(), '/')
            socket.scope['url_route'] = {'kwargs': {'match_id': 'missing'}}
            connected, _ = await socket.connect()
            self.assertTrue(connected)
            await socket.send_json_to({'action': 'join', 'player_fingerprint': 'test'})
            message = await socket.receive_json_from()
            self.assertEqual(message['code'], 'match_unavailable')
            self.assertNotEqual(message['message'], 'Match full')
            self.assertEqual((await socket.receive_output())['code'], 4404)
            await socket.disconnect()

        for consumer in (PublicGoodsConsumer, CommonPoolConsumer):
            async_to_sync(check)(consumer)

    def test_expired_waiter_is_replaced(self):
        for view, model in [(create_match_public_goods, PublicGoodsGameData),
                            (create_match_common_pool, CommonPoolGameData)]:
            result = self.join(view, 'abandoned')
            model.objects.filter(match_id=result['match_id']).update(
                waiting_seen={'abandoned': time.time() - 100})
            replacement = self.join(view, 'replacement')
            self.assertEqual(replacement['match_id'], result['match_id'])
            row = model.objects.get(match_id=result['match_id'])
            self.assertEqual(row.players_count(), 1)
            self.assertEqual(row.player_1_fingerprint, 'replacement')

    def test_cancel_releases_only_callers_slot(self):
        from public_goods.views import cancel_matchmaking
        result = self.join(create_match_public_goods, 'a')
        self.join(create_match_public_goods, 'b')
        response = cancel_matchmaking(RequestFactory().post('/', json.dumps({
            'match_id': result['match_id'], 'player_fingerprint': 'a',
        }), content_type='application/json'))
        self.assertEqual(response.status_code, 200)
        row = PublicGoodsGameData.objects.get(match_id=result['match_id'])
        self.assertIsNone(row.player_1_fingerprint)
        self.assertEqual(row.player_2_fingerprint, 'b')

    def join(self, view, player):
        close_old_connections()
        try:
            request = RequestFactory().post('/', json.dumps({
                'player_fingerprint': player, 'room': 'basic', 'game_mode': 'online',
            }), content_type='application/json')
            response = view(request)
            self.assertEqual(response.status_code, 200)
            return json.loads(response.content)
        finally:
            close_old_connections()

    def test_concurrent_four_players_and_full_room_rejoin(self):
        for view, model in [(create_match_public_goods, PublicGoodsGameData),
                            (create_match_common_pool, CommonPoolGameData)]:
            with self.subTest(game=model.__name__):
                with ThreadPoolExecutor(max_workers=4) as pool:
                    results = list(pool.map(lambda p: self.join(view, p), ['a', 'b', 'c', 'd']))
                self.assertEqual(len({r['match_id'] for r in results}), 1)
                match = model.objects.get(match_id=results[0]['match_id'])
                self.assertEqual(match.players_count(), 4)
                self.assertEqual({getattr(match, f'player_{i}_fingerprint') for i in range(1, 5)},
                                 {'a', 'b', 'c', 'd'})
                for player in ['a', 'b', 'c', 'd']:
                    result = self.join(view, player)
                    self.assertEqual(result['match_id'], match.match_id)
                    self.assertEqual(result['status'], 'already_joined')
