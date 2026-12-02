import json
import logging
import random

from django.utils import timezone
from channels.generic.websocket import AsyncWebsocketConsumer
from channels.db import database_sync_to_async

from .models import CommonPoolGameData
from game.exports import export_common_pool_all

logger = logging.getLogger(__name__)

# ======================================================
# GAME SETTINGS (DEFAULTS)
# ======================================================
TOTAL_ROUNDS = 2
INITIAL_FISH_STOCK = 100
MAX_FISH_STOCK = 100
MAX_EXTRACTION = 10

REWARD_COST = 1.0
REWARD_VALUE = 4.0
PUNISH_COST = 1.0
PUNISH_VALUE = 4.0

class CommonPoolConsumer(AsyncWebsocketConsumer):
    """
    Consolidated Common-pool Resource WebSocket Consumer.
    Cleans up incomplete match data if match aborted.
    """

    async def connect(self):
        self.match_id = self.scope["url_route"]["kwargs"]["match_id"]
        self.room_group_name = f"common_pool_{self.match_id}"
        self.player_fingerprint = None
        self.player_index = None

        logger.info(f"🔌 CPR WS CONNECT | match={self.match_id}")

        await self.channel_layer.group_add(self.room_group_name, self.channel_name)
        await self.accept()

    async def disconnect(self, close_code):
        logger.warning(
            f"❌ CPR WS DISCONNECT | match={self.match_id} | code={close_code} | player={self.player_index}"
        )
        
        if self.player_index:
             if await self.is_online_match() or await self.is_bot_match():
                 if await self.abort_match_if_not_complete():
                      await self.channel_layer.group_send(
                        self.room_group_name,
                        {
                            "type": "broadcast_termination",
                            "reason": f"Connection lost with player {self.player_index}."
                        }
                    )

        await self.channel_layer.group_discard(self.room_group_name, self.channel_name)

    async def receive(self, text_data):
        try:
            data = json.loads(text_data)
            action = data.get("action")

            if action == "join":
                await self.handle_join(data)
            elif action == "contribute": # frontend sends 'contribute' action
                await self.handle_extraction(data)
            elif action == "stage2_action":
                await self.handle_stage2_action(data)
            elif action == "stage2_done":
                await self.handle_stage2_done(data)
            elif action == "terminate":
                await self.handle_terminate(data)
        except Exception as e:
            logger.error(f"Error in CPR receive: {e}")

    # --------------------------------------------------
    # JOIN
    # --------------------------------------------------
    async def handle_join(self, data):
        self.player_fingerprint = data.get("player_fingerprint")
        if not self.player_fingerprint:
            await self.send_json({"type": "error", "message": "Missing fingerprint"})
            return

        unavailable = await self.join_unavailable_reason(self.player_fingerprint)
        if unavailable:
            await self.send_json({"type": "error", "code": "match_unavailable", "message": unavailable})
            await self.close(code=4404)
            return
        self.player_index = await self.assign_player(self.player_fingerprint)
        if not self.player_index:
            await self.send_json({"type": "error", "code": "match_unavailable",
                                  "message": "This match is no longer available. Please return to the portal."})
            await self.close(code=4404)
            return

        match_row = await self.get_round_data(1)
        
        await self.send_json({
            "type": "joined",
            "player_index": self.player_index,
            "all_players": [
                match_row.player_1_fingerprint,
                match_row.player_2_fingerprint,
                match_row.player_3_fingerprint,
                match_row.player_4_fingerprint,
            ],
            "room_type": match_row.room_type,
            "total_rounds": match_row.total_rounds,
            "initial_fish_stock": match_row.initial_fish_stock,
            "max_fish_stock": match_row.max_fish_stock,
            "max_extraction": match_row.max_extraction,
        })

        await self.channel_layer.group_send(
            self.room_group_name,
            {
                "type": "player_joined_broadcast",
                "player_index": self.player_index,
                "fingerprint": self.player_fingerprint
            }
        )

    async def player_joined_broadcast(self, event):
        await self.send_json({
            "type": "player_connected",
            "player_index": event["player_index"],
            "fingerprint": event["fingerprint"]
        })

    # --------------------------------------------------
    # EXTRACTION / HARVEST
    # --------------------------------------------------
    async def handle_extraction(self, data):
        try:
            amount = data.get("amount") # requested amount
            client_round = data.get("round")
            if amount is None: return

            round_row = await self.get_current_round_row()
            if not round_row or round_row.round_completed_at is not None:
                return
            
            # If results already calculated, ignore
            if round_row.new_fish_born is not None:
                return

            if client_round is not None and round_row.round_number != client_round:
                logger.warning(f"⚠️ CPR extraction round mismatch: client={client_round}, server={round_row.round_number}")
                return

            # Keep extraction within limits
            amount = max(0, min(round_row.max_extraction, int(amount)))

            await self.save_round_extraction(round_row.id, self.player_index, amount)

            if round_row.game_mode == "bot":
                await self.fill_bots(round_row.id)

            if await self.check_round_complete(round_row.id):
                logger.info(f"✅ CPR Round {round_row.round_number} complete. Finalizing...")
                results = await self.safe_finalize_round(round_row.id)
                if results:
                    logger.info(f"📣 CPR Broadcasting results for Round {round_row.round_number}")
                    await self.channel_layer.group_send(
                        self.room_group_name,
                        {
                            "type": "broadcast_round_results",
                            "payload": results,
                        }
                    )
        except Exception as e:
            logger.error(f"❌ ERROR in handle_extraction: {str(e)}")

    async def handle_stage2_action(self, data):
        # Placeholders for cumulative/Stage 2 updates
        target_index = data.get("target_index")
        action_type = data.get("action_type") # reward | punish
        client_round = data.get("round")
        if target_index is None or action_type is None: return

        round_row = await self.get_current_round_row()
        if not round_row: return
        
        if client_round is not None and round_row.round_number != client_round:
            return
            
        is_done = await self.check_player_stage2_done(round_row.id, self.player_index)
        if is_done: return

        await self.save_action(target_index, action_type)

    async def handle_stage2_done(self, data):
        client_round = data.get("round")
        round_row = await self.get_current_round_row()
        if not round_row: return

        if client_round is not None and round_row.round_number != client_round:
            return

        await self.mark_stage2_done(round_row.id, self.player_index)
        
        if await self.check_stage2_complete(round_row.id):
            final_results = await self.finalize_stage_2(round_row.id)
            if final_results:
                await self.channel_layer.group_send(
                    self.room_group_name,
                    {
                        "type": "broadcast_stage2_results",
                        "payload": final_results,
                    }
                )

    # --------------------------------------------------
    # DATABASE HELPERS
    # --------------------------------------------------
    @database_sync_to_async
    def get_round_data(self, round_num):
        return CommonPoolGameData.objects.get(match_id=self.match_id, round_number=round_num)

    @database_sync_to_async
    def get_current_round_row(self):
        last_row = CommonPoolGameData.objects.filter(match_id=self.match_id).order_by('round_number').last()
        if not last_row: return None

        if last_row.round_completed_at is not None:
            if last_row.round_number >= last_row.total_rounds:
                return last_row

            next_num = last_row.round_number + 1
            r1 = CommonPoolGameData.objects.get(match_id=self.match_id, round_number=1)
            
            row, created = CommonPoolGameData.objects.get_or_create(
                match_id=self.match_id,
                round_number=next_num,
                defaults={
                    "room_type": r1.room_type,
                    "game_mode": r1.game_mode,
                    "total_rounds": r1.total_rounds,
                    "initial_fish_stock": r1.initial_fish_stock,
                    "max_fish_stock": r1.max_fish_stock,
                    "max_extraction": r1.max_extraction,
                    "final_bonus_multiplier": r1.final_bonus_multiplier,
                    "experiment_id": r1.experiment_id,
                    "condition_id": r1.condition_id,
                    "reward_cost": r1.reward_cost,
                    "reward_value": r1.reward_value,
                    "punishment_cost": r1.punishment_cost,
                    "punishment_value": r1.punishment_value,
                    "fish_stock": last_row.next_fish_stock if last_row.next_fish_stock is not None else r1.initial_fish_stock,
                    "player_1_fingerprint": r1.player_1_fingerprint,
                    "player_2_fingerprint": r1.player_2_fingerprint,
                    "player_3_fingerprint": r1.player_3_fingerprint,
                    "player_4_fingerprint": r1.player_4_fingerprint,
                    "player_1_ip": r1.player_1_ip,
                    "player_2_ip": r1.player_2_ip,
                    "player_3_ip": r1.player_3_ip,
                    "player_4_ip": r1.player_4_ip,
                    "player_1_cumulative_extraction": last_row.player_1_cumulative_extraction,
                    "player_2_cumulative_extraction": last_row.player_2_cumulative_extraction,
                    "player_3_cumulative_extraction": last_row.player_3_cumulative_extraction,
                    "player_4_cumulative_extraction": last_row.player_4_cumulative_extraction,
                    "player_1_cumulative_payoff": last_row.player_1_cumulative_payoff,
                    "player_2_cumulative_payoff": last_row.player_2_cumulative_payoff,
                    "player_3_cumulative_payoff": last_row.player_3_cumulative_payoff,
                    "player_4_cumulative_payoff": last_row.player_4_cumulative_payoff,
                    # Action tracking lists
                    "player_1_reward_list": last_row.player_1_reward_list,
                    "player_1_punish_list": last_row.player_1_punish_list,
                    "player_1_reward_counts": last_row.player_1_reward_counts,
                    "player_1_punish_counts": last_row.player_1_punish_counts,
                    "player_2_reward_list": last_row.player_2_reward_list,
                    "player_2_punish_list": last_row.player_2_punish_list,
                    "player_2_reward_counts": last_row.player_2_reward_counts,
                    "player_2_punish_counts": last_row.player_2_punish_counts,
                    "player_3_reward_list": last_row.player_3_reward_list,
                    "player_3_punish_list": last_row.player_3_punish_list,
                    "player_3_reward_counts": last_row.player_3_reward_counts,
                    "player_3_punish_counts": last_row.player_3_punish_counts,
                    "player_4_reward_list": last_row.player_4_reward_list,
                    "player_4_punish_list": last_row.player_4_punish_list,
                    "player_4_reward_counts": last_row.player_4_reward_counts,
                    "player_4_punish_counts": last_row.player_4_punish_counts,
                }
            )
            if not created:
                for i in range(1, 5):
                    setattr(row, f"player_{i}_extraction", None)
                    setattr(row, f"player_{i}_actual_catch", 0)
                    setattr(row, f"player_{i}_payoff", 0)
                    setattr(row, f"player_{i}_stage1_payoff", None)
                    setattr(row, f"player_{i}_stage2_done", False)
                row.round_completed_at = None
                row.total_extractions = None
                row.new_fish_born = None
                row.next_fish_stock = None
                row.save()
            return row
        return last_row

    @database_sync_to_async
    def save_round_extraction(self, row_id, player_index, amount):
        row = CommonPoolGameData.objects.get(id=row_id)
        setattr(row, f"player_{player_index}_extraction", amount)
        row.save()

    @database_sync_to_async
    def fill_bots(self, row_id):
        row = CommonPoolGameData.objects.get(id=row_id)
        for i in [2, 3, 4]:
            field = f"player_{i}_extraction"
            if getattr(row, field) is None:
                setattr(row, field, random.randint(0, row.max_extraction))
        row.save()

    @database_sync_to_async
    def check_round_complete(self, row_id):
        row = CommonPoolGameData.objects.get(id=row_id)
        return all([
            row.player_1_extraction is not None,
            row.player_2_extraction is not None,
            row.player_3_extraction is not None,
            row.player_4_extraction is not None,
        ])

    @database_sync_to_async
    def check_player_stage2_done(self, row_id, player_index):
        row = CommonPoolGameData.objects.get(id=row_id)
        return getattr(row, f"player_{player_index}_stage2_done", False)

    @database_sync_to_async
    def mark_stage2_done(self, row_id, player_index):
        row = CommonPoolGameData.objects.get(id=row_id)
        setattr(row, f"player_{player_index}_stage2_done", True)
        
        if row.game_mode == "bot":
            # BOTS: Perform random actions before finishing
            room_type = (row.room_type or "basic").lower().strip()
            can_reward = "reward" in room_type or "mixed" in room_type
            can_punish = "punish" in room_type or "mixed" in room_type
            
            # Use local list to avoid multiple saves
            new_actions = list(row.round_actions)

            if can_reward or can_punish:
                for b_idx in [2, 3, 4]:
                    targets = [1, 2, 3, 4]
                    targets.remove(b_idx)
                    target = random.choice(targets)
                    
                    possible_actions = []
                    if can_reward: possible_actions.append("reward")
                    if can_punish: possible_actions.append("punish")
                    
                    if possible_actions:
                        action = random.choice(possible_actions)
                        new_actions.append({
                            "actor": b_idx,
                            "target": target,
                            "type": action
                        })

            row.round_actions = new_actions
            row.player_2_stage2_done = True
            row.player_3_stage2_done = True
            row.player_4_stage2_done = True
        row.save()

    @database_sync_to_async
    def check_stage2_complete(self, row_id):
        row = CommonPoolGameData.objects.get(id=row_id)
        return all([
            row.player_1_stage2_done,
            row.player_2_stage2_done,
            row.player_3_stage2_done,
            row.player_4_stage2_done,
        ])

    @database_sync_to_async
    def save_action(self, target_index, action_type):
        row = CommonPoolGameData.objects.filter(match_id=self.match_id).order_by('round_number').last()
        if not row: return
        new_actions = list(row.round_actions)
        new_actions.append({
            "actor": self.player_index,
            "target": target_index,
            "type": action_type
        })
        row.round_actions = new_actions
        row.save()

    @database_sync_to_async
    def safe_finalize_round(self, row_id):
        from django.db import transaction
        should_export = False
        results = None
        try:
            with transaction.atomic():
                row = CommonPoolGameData.objects.select_for_update().get(id=row_id)
                if row.round_completed_at is not None or row.new_fish_born is not None:
                    return None
                
                stock = row.fish_stock
                reqs = [
                    row.player_1_extraction or 0,
                    row.player_2_extraction or 0,
                    row.player_3_extraction or 0,
                    row.player_4_extraction or 0
                ]
                total_requested = sum(reqs)
                row.total_extractions = total_requested
                
                catches = [0, 0, 0, 0]
                if total_requested <= stock:
                    catches = list(reqs)
                else:
                    raw_catches = [stock * (req / total_requested) if total_requested > 0 else 0 for req in reqs]
                    catches = [round(x) for x in raw_catches]
                    
                    total_allocated = sum(catches)
                    if total_allocated > stock:
                        diff = total_allocated - stock
                        for _ in range(diff):
                            idx_to_reduce = max(range(4), key=lambda idx: (catches[idx] > 0, catches[idx] - raw_catches[idx]))
                            catches[idx_to_reduce] -= 1
                    elif total_allocated < stock and stock < total_requested:
                        diff = stock - total_allocated
                        for _ in range(diff):
                            idx_to_increase = max(range(4), key=lambda idx: (reqs[idx] > catches[idx], raw_catches[idx] - catches[idx]))
                            catches[idx_to_increase] += 1
                
                for i in range(4):
                    setattr(row, f"player_{i+1}_actual_catch", catches[i])
                
                actual_total_catch = sum(catches)
                fish_left = max(0, stock - actual_total_catch)
                
                new_fish_born = round(0.8 * fish_left * (1 - fish_left / row.max_fish_stock))
                row.new_fish_born = new_fish_born
                
                next_stock = min(row.max_fish_stock, fish_left + new_fish_born)
                row.next_fish_stock = next_stock
                
                payoffs = [float(c) for c in catches]
                is_final_round = (row.round_number == row.total_rounds) or (next_stock == 0)
                
                for i in range(4):
                    p_val = payoffs[i]
                    setattr(row, f"player_{i+1}_stage1_payoff", p_val)
                    if row.room_type == "basic":
                        setattr(row, f"player_{i+1}_payoff", p_val)
                
                if row.round_number == 1:
                    r1 = row
                else:
                    r1 = CommonPoolGameData.objects.get(match_id=self.match_id, round_number=1)
                
                for i in range(4):
                    p_num = i + 1
                    curr_cum_ext = getattr(row, f"player_{p_num}_cumulative_extraction")
                    setattr(row, f"player_{p_num}_cumulative_extraction", curr_cum_ext + reqs[i])
                    
                    curr_cum_p = getattr(row, f"player_{p_num}_cumulative_payoff")
                    setattr(row, f"player_{p_num}_cumulative_payoff", curr_cum_p + payoffs[i])
                
                if is_final_round:
                    bonus = row.final_bonus_multiplier * next_stock
                    for i in range(4):
                        p_num = i + 1
                        if row.room_type == "basic":
                            curr_payoff = getattr(row, f"player_{p_num}_payoff")
                            setattr(row, f"player_{p_num}_payoff", curr_payoff + bonus)
                        
                        curr_cum_p = getattr(row, f"player_{p_num}_cumulative_payoff")
                        setattr(row, f"player_{p_num}_cumulative_payoff", curr_cum_p + bonus)
                
                if row.room_type == "basic":
                    row.round_completed_at = timezone.now()
                
                if is_final_round:
                    r1.completed_at = timezone.now()
                
                row.save()
                if is_final_round and r1 != row:
                    r1.save()

                should_export = is_final_round and row.room_type == "basic"
                results = {
                    "round": row.round_number,
                    "room_type": row.room_type,
                    "contributions": {f"player_{i+1}": reqs[i] for i in range(4)},
                    "payoffs": {f"player_{i+1}": getattr(row, f"player_{i+1}_payoff") for i in range(4)},
                    "players": {
                        "player_1": row.player_1_fingerprint,
                        "player_2": row.player_2_fingerprint,
                        "player_3": row.player_3_fingerprint,
                        "player_4": row.player_4_fingerprint,
                    },
                    "total": total_requested,
                    "group_return": 0,
                    "fish_stock": stock,
                    "next_fish_stock": next_stock,
                    "new_fish_born": new_fish_born,
                    "actual_catches": {f"player_{i+1}": catches[i] for i in range(4)},
                    "game_over": is_final_round
                }
        except Exception as e:
            logger.error(f"Finalize CPR error: {e}")
            return None

        if should_export:
            try:
                export_common_pool_all()
            except Exception as e:
                logger.error(f"CPR export failed after final basic round: {e}")

        return results

    @database_sync_to_async
    def finalize_stage_2(self, row_id):
        from django.db import transaction
        should_export = False
        results = None
        try:
            with transaction.atomic():
                row = CommonPoolGameData.objects.select_for_update().get(id=row_id)
                if row.round_completed_at is not None: return None
                
                # Fetch all actions for this round from the row itself
                actions = row.round_actions
                
                # Start from stage1 payoffs
                payoffs = [
                    row.player_1_stage1_payoff or 0.0,
                    row.player_2_stage1_payoff or 0.0,
                    row.player_3_stage1_payoff or 0.0,
                    row.player_4_stage1_payoff or 0.0
                ]
                
                # Master row (Round 1) to track cumulative totals
                if row.round_number == 1:
                    r1 = row
                else:
                    r1 = CommonPoolGameData.objects.get(match_id=self.match_id, round_number=1)

                for act in actions:
                    actor_idx = act['actor']
                    target_idx = act['target']
                    action_type = act['type']
                    
                    # Actor pays cost
                    cost = row.reward_cost if action_type == 'reward' else row.punishment_cost
                    payoffs[actor_idx - 1] -= cost
                    
                    # Target receives impact
                    impact = row.reward_value if action_type == 'reward' else -row.punishment_value
                    payoffs[target_idx - 1] += impact

                    # Update cumulative tracking for actor
                    prefix = f"player_{actor_idx}"
                    reward_list = list(getattr(row, f"{prefix}_reward_list"))
                    punish_list = list(getattr(row, f"{prefix}_punish_list"))
                    reward_counts = dict(getattr(row, f"{prefix}_reward_counts"))
                    punish_counts = dict(getattr(row, f"{prefix}_punish_counts"))

                    if action_type == 'reward':
                        reward_list.append(target_idx)
                        reward_counts[str(target_idx)] = reward_counts.get(str(target_idx), 0) + 1
                    else:
                        punish_list.append(target_idx)
                        punish_counts[str(target_idx)] = punish_counts.get(str(target_idx), 0) + 1

                    # Save back to row
                    setattr(row, f"{prefix}_reward_list", reward_list)
                    setattr(row, f"{prefix}_punish_list", punish_list)
                    setattr(row, f"{prefix}_reward_counts", reward_counts)
                    setattr(row, f"{prefix}_punish_counts", punish_counts)

                # Add final round fish stock bonus if it is final round
                is_final_round = (row.round_number == row.total_rounds) or (row.next_fish_stock == 0)
                bonus = 0.0
                if is_final_round:
                    bonus = row.final_bonus_multiplier * (row.next_fish_stock if row.next_fish_stock is not None else row.max_fish_stock)
                    for i in range(4):
                        payoffs[i] += bonus

                # Update row payoffs
                for i in range(4):
                    p_num = i + 1
                    setattr(row, f"player_{p_num}_payoff", payoffs[i])
                    
                    # Update cumulative totals
                    delta = payoffs[i] - (getattr(row, f"player_{p_num}_stage1_payoff") or 0.0)
                    if is_final_round:
                        delta -= bonus # Subtract bonus since it was already added to cumulative_payoff in safe_finalize_round
                    curr_cum_p = getattr(row, f"player_{p_num}_cumulative_payoff")
                    setattr(row, f"player_{p_num}_cumulative_payoff", curr_cum_p + delta)

                row.round_completed_at = timezone.now()
                if is_final_round:
                    r1.completed_at = timezone.now()

                row.save()
                if is_final_round and r1 != row:
                    r1.save()

                should_export = is_final_round
                results = {
                    "type": "stage2_results",
                    "round": row.round_number,
                    "room_type": row.room_type,
                    "payoffs": {f"player_{i+1}": payoffs[i] for i in range(4)},
                    "players": {
                        "player_1": row.player_1_fingerprint,
                        "player_2": row.player_2_fingerprint,
                        "player_3": row.player_3_fingerprint,
                        "player_4": row.player_4_fingerprint,
                    },
                    "actions": actions,
                    "total": row.total_extractions,
                    "group_return": 0,
                    "contributions": {
                        "player_1": row.player_1_extraction,
                        "player_2": row.player_2_extraction,
                        "player_3": row.player_3_extraction,
                        "player_4": row.player_4_extraction,
                    },
                    "fish_stock": row.fish_stock,
                    "next_fish_stock": row.next_fish_stock,
                    "new_fish_born": row.new_fish_born,
                    "game_over": is_final_round
                }
        except Exception as e:
            import traceback
            logger.error(f"finalize_stage_2 error: {e}")
            traceback.print_exc()
            return None

        if should_export:
            try:
                export_common_pool_all()
            except Exception as e:
                logger.error(f"CPR export failed after final stage 2: {e}")

        return results

    @database_sync_to_async
    def join_unavailable_reason(self, fp):
        row = CommonPoolGameData.objects.filter(match_id=self.match_id, round_number=1).first()
        if not row or row.completed_at is not None:
            return "This match has ended or is no longer available. Please return to the portal."
        if fp not in [getattr(row, f"player_{i}_fingerprint") for i in range(1, 5)]:
            return "You do not have a reservation in this match. Please return to the portal."
        return None

    @database_sync_to_async
    def assign_player(self, fp):
        from django.db import transaction
        with transaction.atomic():
            row = CommonPoolGameData.objects.select_for_update().filter(match_id=self.match_id, round_number=1).first()
            if not row: return None
            for i in range(1, 5):
                field = f"player_{i}_fingerprint"
                val = getattr(row, field)
                if val == fp: return i
        return None

    @database_sync_to_async
    def is_online_match(self):
        row = CommonPoolGameData.objects.filter(match_id=self.match_id, round_number=1).first()
        return row and row.game_mode == "online"

    @database_sync_to_async
    def is_bot_match(self):
        row = CommonPoolGameData.objects.filter(match_id=self.match_id, round_number=1).first()
        return row and row.game_mode == "bot"

    @database_sync_to_async
    def abort_match_if_not_complete(self):
        r1 = CommonPoolGameData.objects.filter(match_id=self.match_id, round_number=1).first()
        if r1 and r1.completed_at is None:
            logger.warning(f"Pruning incomplete CPR match {self.match_id}")
            CommonPoolGameData.objects.filter(match_id=self.match_id).delete()
            return True
        return False

    async def handle_terminate(self, data):
        if await self.abort_match_if_not_complete():
            await self.channel_layer.group_send(self.room_group_name, {"type": "broadcast_termination", "reason": data.get("reason", "Game ended.")})

    async def broadcast_termination(self, event):
        await self.send_json({"type": "terminated", "reason": event["reason"]})

    async def broadcast_round_results(self, event):
        await self.send_json({"type": "round_results", **event["payload"]})

    async def broadcast_stage2_results(self, event):
        await self.send_json({"type": "stage2_results", **event["payload"]})

    async def send_json(self, payload):
        await self.send(text_data=json.dumps(payload))
