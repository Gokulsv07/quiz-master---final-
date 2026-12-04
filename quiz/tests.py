from django.test import Client, SimpleTestCase
from django.contrib.auth import get_user_model
from asgiref.sync import async_to_sync
from channels.testing import WebsocketCommunicator
from backend.asgi import application
from django.test import TransactionTestCase
from rest_framework.test import APIClient, APITestCase
from .models import Participant, QuizSession


class HomeRedirectTests(SimpleTestCase):
    def test_home_page_loads(self):
        response = self.client.get('/')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Quiz Master server is running')
        self.assertContains(response, 'http://127.0.0.1:5173/')


class QuizWorkflowApiTests(APITestCase):
    def setUp(self):
        user_model = get_user_model()
        self.host = user_model.objects.create_user(
            username='quizhost',
            email='host@example.com',
            password='test-password',
            is_staff=True,
        )
        self.client.force_authenticate(user=self.host)

    def test_host_creates_quiz_and_player_joins_session(self):
        quiz_response = self.client.post('/api/quizsets/', {
            'title': 'Science basics',
            'questions': [{
                'text': 'Which planet is the Red Planet?',
                'timer_seconds': 20,
                'order': 1,
                'choices': [
                    {'text': 'Mars', 'is_correct': True},
                    {'text': 'Venus', 'is_correct': False},
                ],
            }],
        }, format='json')
        self.assertEqual(quiz_response.status_code, 201, quiz_response.data)

        session_response = self.client.post('/api/create_session/', {
            'quiz_set_ids': [quiz_response.data['id']],
        }, format='json')
        self.assertEqual(session_response.status_code, 200, session_response.data)

        player_client = APIClient()
        join_response = player_client.post(
            f"/api/join/{session_response.data['code']}/",
            {'username': 'Player One'},
            format='json',
        )
        self.assertEqual(join_response.status_code, 200, join_response.data)
        self.assertEqual(join_response.data['username'], 'Player One')

        public_session = player_client.get(f"/api/session/{session_response.data['code']}/")
        self.assertEqual(public_session.status_code, 200)
        public_choice = public_session.data['quiz_sets'][0]['quiz_set']['questions'][0]['choices'][0]
        self.assertNotIn('is_correct', public_choice)

    def test_staff_registration_can_sign_in(self):
        client = APIClient()
        registration = client.post('/api/admin-register/', {
            'username': 'newhost',
            'email': 'newhost@example.com',
            'password': 'valid-test-password-123',
        }, format='json')
        self.assertEqual(registration.status_code, 201, registration.data)

        login = client.post('/api/admin-login/', {
            'email': 'newhost@example.com',
            'password': 'valid-test-password-123',
        }, format='json')
        self.assertEqual(login.status_code, 200, login.data)
        self.assertTrue(client.cookies.get('sessionid'))

    def test_frontend_origin_can_sign_in_with_csrf_token(self):
        client = Client(enforce_csrf_checks=True)
        csrf = client.get('/api/csrf/')
        self.assertEqual(csrf.status_code, 200)

        login = client.post(
            '/api/admin-login/',
            {'email': self.host.email, 'password': 'test-password'},
            content_type='application/json',
            HTTP_ORIGIN='http://127.0.0.1:5173',
            HTTP_X_CSRFTOKEN=csrf.json()['csrfToken'],
        )
        self.assertEqual(login.status_code, 200, login.content)


class QuizWebsocketTests(TransactionTestCase):
    def setUp(self):
        user_model = get_user_model()
        self.host = user_model.objects.create_user(
            username='socket-host',
            email='socket-host@example.com',
            password='test-password',
            is_staff=True,
        )
        self.session = QuizSession.objects.create(code='654321', host=self.host)
        Participant.objects.create(session=self.session, username='Player One')

    def test_join_sends_json_payload_and_lobby_broadcast(self):
        async_to_sync(self._assert_join_messages)()

    def test_only_host_can_start_quiz_over_websocket(self):
        client = APIClient()
        login = client.post('/api/admin-login/', {
            'email': self.host.email,
            'password': 'test-password',
        }, format='json')
        self.assertEqual(login.status_code, 200, login.data)
        cookie = client.cookies['sessionid'].value
        async_to_sync(self._assert_host_authorization)(cookie)

    async def _assert_join_messages(self):
        communicator = WebsocketCommunicator(
            application,
            f'/ws/quiz/{self.session.code}/',
        )
        connected, _ = await communicator.connect()
        self.assertTrue(connected)
        await communicator.send_json_to({'action': 'join', 'username': 'Player One'})

        messages = {
            (await communicator.receive_json_from(timeout=2))['type'],
            (await communicator.receive_json_from(timeout=2))['type'],
        }
        self.assertEqual(messages, {'joined', 'lobby_update'})
        await communicator.disconnect()

    async def _assert_host_authorization(self, cookie):
        anonymous = WebsocketCommunicator(application, f'/ws/quiz/{self.session.code}/')
        connected, _ = await anonymous.connect()
        self.assertTrue(connected)
        await anonymous.send_json_to({'action': 'start_quiz'})
        denial = await anonymous.receive_json_from(timeout=2)
        self.assertEqual(denial['type'], 'error')
        await anonymous.disconnect()

        host = WebsocketCommunicator(
            application,
            f'/ws/quiz/{self.session.code}/',
            headers=[(b'cookie', f'sessionid={cookie}'.encode())],
        )
        connected, _ = await host.connect()
        self.assertTrue(connected)
        await host.send_json_to({'action': 'start_quiz'})
        started = await host.receive_json_from(timeout=2)
        self.assertEqual(started['type'], 'quiz_started')
        await host.disconnect()
