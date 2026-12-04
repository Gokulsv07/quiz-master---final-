import json
import asyncio
from channels.generic.websocket import AsyncWebsocketConsumer  # type: ignore
from asgiref.sync import sync_to_async
from .models import QuizSession, Participant, Question, Choice, AnswerRecord, SessionQuizSet
import time

# In-memory runtime sessions map (dev only): keyed by session_code
# runtime_sessions[code] = {
#   "current_q": {...},
#   "counts": {choice_id: count},
#   "question_start": ts_ms,
#   "clients": set(),
#   "usernames": set(),
#   "active": True,
#   "current_quiz_set_id": None,
#   "quiz_sets": [...]
# }
runtime_sessions = {}
HOST_ACTIONS = {
    'broadcast_question',
    'start_quiz',
    'end_quiz',
    'end_session',
    'next_quiz_set',
    'next_question',
}

class QuizConsumer(AsyncWebsocketConsumer):
    async def connect(self):
        self.session_code = self.scope['url_route']['kwargs']['session_code']
        self.group_name = f"quiz_{self.session_code}"
        await self.channel_layer.group_add(self.group_name, self.channel_name)
        await self.accept()
        # init runtime entry
        if self.session_code not in runtime_sessions:
            runtime_sessions[self.session_code] = {
                "current_q": None, 
                "counts": {}, 
                "answered": set(),
                "question_start": None, 
                "clients": set(), 
                "usernames": set(), 
                "active": True,
                "current_quiz_set_id": None,
                "quiz_sets": []
            }
        runtime_sessions[self.session_code]["clients"].add(self.channel_name)

    async def disconnect(self, close_code):
        await self.channel_layer.group_discard(self.group_name, self.channel_name)
        if self.session_code in runtime_sessions:
            runtime_sessions[self.session_code]["clients"].discard(self.channel_name)
            # Note: We can't remove username here as we don't have access to it
            # The leave action should be called before disconnect for proper cleanup

    async def receive(self, text_data):
        data = json.loads(text_data)
        action = data.get('action')

        if action in HOST_ACTIONS and not await self._is_session_host():
            await self.send_json({"type": "error", "message": "Only the session host can control the quiz."})
            return

        # Admin broadcasts question: payload: {action:'broadcast_question', question: {...}, expires_in: seconds}
        if action == 'broadcast_question':
            q = data.get('question')
            expires_in = int(data.get('expires_in', q.get('timer_seconds', 20)))
            # set counts to zero for each original choice id
            counts = {c['id']: 0 for c in q['choices']}
            runtime_sessions[self.session_code]['current_q'] = q
            runtime_sessions[self.session_code]['counts'] = counts
            runtime_sessions[self.session_code]['answered'] = set()
            runtime_sessions[self.session_code]['question_start'] = int(time.time()*1000)
            # broadcast question to group
            await self.channel_layer.group_send(self.group_name, {"type": "send_group_message", "payload": {"type": "question", "question": q, "expires_in": expires_in}})
            # schedule end of question
            asyncio.create_task(self._close_question_after(self.session_code, expires_in, q['id']))

        # Participant joins: {action:'join', username: 'Bob', avatar_id: 0}
        elif action == 'join':
            username = data.get('username') or 'Guest'
            avatar_id = data.get('avatar_id', 0)
            
            # Validate that this user is a legitimate participant
            is_valid_participant = await self._validate_participant(username)
            if not is_valid_participant:
                await self.send_json({"type": "join_denied", "message": "Access denied. Please join through the proper flow."})
                await self.close()
                return
            
            # create participant in DB if desired (non-blocking)
            await self._create_participant_db(username, avatar_id)
            rs = runtime_sessions.get(self.session_code)
            if rs:
                rs['usernames'].add(username)
                # broadcast lobby update
                await self.channel_layer.group_send(self.group_name, {"type": "send_group_message", "payload": {"type": "lobby_update", "participants": sorted(list(rs['usernames']))}})
            await self.send_json({"type": "joined", "username": username})

        # Participant answers: {action:'answer', username, question_id, selected_choice_id, response_time_ms}
        elif action == 'answer':
            selected_choice_id = int(data.get('selected_choice_id'))
            username = data.get('username')
            rt = max(0, int(data.get('response_time_ms', 0)))
            # increment count for original choice id
            rs = runtime_sessions.get(self.session_code)
            if (
                rs
                and rs['current_q']
                and selected_choice_id in rs['counts']
                and username
                and username not in rs.setdefault('answered', set())
                and await self._validate_participant(username)
            ):
                rs['answered'].add(username)
                rs['counts'][selected_choice_id] += 1
                await self._persist_answer(username, selected_choice_id, rt, rs['current_q'])
                # broadcast graph update
                await self.channel_layer.group_send(self.group_name, {"type": "send_group_message", "payload": {"type": "graph_update", "choice_id": selected_choice_id, "counts": rs['counts']}})

        # Participant leaves: {action:'leave', username: 'Bob'}
        elif action == 'leave':
            username = data.get('username')
            if username:
                await self._remove_participant_db(username)
                rs = runtime_sessions.get(self.session_code)
                if rs:
                    rs['usernames'].discard(username)
                    # broadcast lobby update with updated participant list
                    await self.channel_layer.group_send(self.group_name, {"type": "send_group_message", "payload": {"type": "lobby_update", "participants": sorted(list(rs['usernames']))}})
                await self.send_json({"type": "left", "username": username})

        # Admin starts quiz: {action:'start_quiz'}
        elif action == 'start_quiz':
            await self._start_quiz()

        # Admin ends quiz: {action:'end_quiz'}
        elif action == 'end_quiz':
            await self._end_quiz()

        # Admin ends session: {action:'end_session'}
        elif action == 'end_session':
            await self._end_session()

        # Admin moves to next quiz set: {action:'next_quiz_set'}
        elif action == 'next_quiz_set':
            await self._next_quiz_set()

        # Admin moves to next question: {action:'next_question'}
        elif action == 'next_question':
            await self._next_question()

        # Participant sends emoji reaction: {action:'emoji_reaction', emoji: 'thumbs_up', username: 'Bob'}
        elif action == 'emoji_reaction':
            emoji = data.get('emoji')
            username = data.get('username')
            if emoji and username:
                # Broadcast emoji reaction to all clients in the session
                await self.channel_layer.group_send(
                    self.group_name, 
                    {
                        "type": "send_group_message",
                        "payload": {
                            "type": "emoji_reaction",
                            "emoji": emoji,
                            "username": username,
                            "timestamp": int(time.time() * 1000)
                        }
                    }
                )

    async def send_json(self, payload):
        await self.send(text_data=json.dumps(payload))

    async def send_group_message(self, event):
        await self.send_json(event['payload'])

    async def _close_question_after(self, session_code, secs, question_id):
        await asyncio.sleep(secs)
        rs = runtime_sessions.get(session_code)
        if not rs or not rs['current_q'] or rs['current_q'].get('id') != question_id:
            return
        # when closing, broadcast final counts and optionally leaderboard
        counts = rs['counts']
        # broadcast close with counts
        await self.channel_layer.group_send(f"quiz_{session_code}", {"type": "send_group_message", "payload": {"type": "question_closed", "counts": counts}})
        # no more current question
        rs['current_q'] = None
        rs['counts'] = {}
        rs['question_start'] = None

    async def _start_quiz(self):
        rs = runtime_sessions.get(self.session_code)
        if rs:
            rs['active'] = True
            await self.channel_layer.group_send(self.group_name, {"type": "send_group_message", "payload": {"type": "quiz_started"}})

    async def _end_quiz(self):
        rs = runtime_sessions.get(self.session_code)
        if rs:
            rs['active'] = False
            # Keep current question and counts for showing correct answer
            counts = rs['counts']
            current_q = rs['current_q']
            # Broadcast question ended with current counts
            await self.channel_layer.group_send(self.group_name, {"type": "send_group_message", "payload": {"type": "question_ended", "counts": counts}})
            # Notify all clients that the quiz has ended with current question and counts for correct answer display
            await self.channel_layer.group_send(self.group_name, {"type": "send_group_message", "payload": {"type": "quiz_ended", "question": current_q, "counts": counts}})
            # Clear after broadcasting
            rs['current_q'] = None
            rs['counts'] = {}
            rs['question_start'] = None

    async def _end_session(self):
        rs = runtime_sessions.get(self.session_code)
        if rs:
            rs['active'] = False
            # Clear all runtime data
            rs['current_q'] = None
            rs['counts'] = {}
            rs['question_start'] = None
            # Broadcast session ended to show final results
            await self.channel_layer.group_send(self.group_name, {"type": "send_group_message", "payload": {"type": "session_ended"}})

    async def _next_quiz_set(self):
        rs = runtime_sessions.get(self.session_code)
        if rs:
            rs['current_q'] = None
            rs['counts'] = {}
            rs['question_start'] = None
            await self.channel_layer.group_send(self.group_name, {"type": "send_group_message", "payload": {"type": "next_quiz_set"}})

    async def _next_question(self):
        rs = runtime_sessions.get(self.session_code)
        if rs:
            rs['current_q'] = None
            rs['counts'] = {}
            rs['question_start'] = None
            await self.channel_layer.group_send(self.group_name, {"type": "send_group_message", "payload": {"type": "next_question"}})

    @sync_to_async
    def _persist_answer(self, username, selected_choice_id, response_time_ms, question):
        try:
            session = QuizSession.objects.get(code=self.session_code)
            participant, _ = Participant.objects.get_or_create(session=session, username=username)
            choice = Choice.objects.get(id=selected_choice_id)
            correct = bool(choice.is_correct)
            AnswerRecord.objects.create(participant=participant, question=Question.objects.get(id=question['id']), choice=choice, correct=correct, response_time_ms=response_time_ms)
            # update scores cumulatively
            if correct:
                # simple scoring: base 1000 points minus response time factor
                delta = max(100, 1000 - int(response_time_ms / 50))
                participant.score = participant.score + delta
            participant.total_response_time = participant.total_response_time + response_time_ms
            participant.save(update_fields=["score", "total_response_time"])
        except Exception:
            pass

    @sync_to_async
    def _validate_participant(self, username):
        """Validate that the user is a legitimate participant in the session"""
        try:
            session = QuizSession.objects.get(code=self.session_code)
            # Check if user exists as a participant in the database
            participant = Participant.objects.filter(session=session, username=username).first()
            return participant is not None
        except QuizSession.DoesNotExist:
            return False

    @sync_to_async
    def _is_session_host(self):
        user = self.scope.get('user')
        return bool(
            user
            and user.is_authenticated
            and QuizSession.objects.filter(
                code=self.session_code,
                host=user,
                finished=False,
            ).exists()
        )

    @sync_to_async
    def _create_participant_db(self, username, avatar_id=0):
        # Create DB participant for session if exists
        try:
            session = QuizSession.objects.get(code=self.session_code)
            participant, created = Participant.objects.get_or_create(
                session=session, 
                username=username,
                defaults={'avatar_id': avatar_id}
            )
            # Update avatar_id if participant already exists
            if not created and participant.avatar_id != avatar_id:
                participant.avatar_id = avatar_id
                participant.save(update_fields=['avatar_id'])
            return participant
        except QuizSession.DoesNotExist:
            return None

    @sync_to_async
    def _remove_participant_db(self, username):
        # Remove participant from database
        try:
            session = QuizSession.objects.get(code=self.session_code)
            Participant.objects.filter(session=session, username=username).delete()
            return True
        except QuizSession.DoesNotExist:
            return False