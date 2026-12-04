from rest_framework import viewsets, status
from rest_framework.decorators import api_view, permission_classes, parser_classes
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from .consumers import runtime_sessions
from rest_framework.response import Response
from django.shortcuts import get_object_or_404
from .models import QuizSet, QuizSession, SessionQuizSet, Participant, Question, Choice
from .serializers import QuizSetSerializer, QuizSessionSerializer, SessionQuizSetSerializer, ParticipantSerializer, QuestionSerializer
import random, string, re
from django.http import JsonResponse
from django.middleware.csrf import get_token
from django.views.decorators.csrf import ensure_csrf_cookie
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.parsers import MultiPartParser, FormParser
from django.contrib.auth import get_user_model
from django.contrib.auth import login as django_login
from rest_framework.authtoken.models import Token
from django.db.models import Q
User = get_user_model()

@ensure_csrf_cookie
def csrf_token(request):
    return JsonResponse({'csrfToken': get_token(request)})


# ----------------- Utility: Parse extracted PDF text into questions -----------------
def _parse_text_to_questions(raw_text: str):
    """
    Enhanced PDF text parser that extracts questions in the format:
    Q1. What is the capital of France?
    A) Paris
    B) London
    C) Berlin
    D) Rome
    Answer: A
    """
    lines = [l.strip() for l in raw_text.splitlines()]
    
    # Enhanced regex patterns for better matching
    question_pattern = re.compile(r"^\s*Q?(\d{1,3})[\.\)]\s+(.*)", re.IGNORECASE)
    option_pattern = re.compile(r"^\s*([A-Da-d])[\.\)]\s+(.*)")
    answer_pattern = re.compile(r"^\s*Answer:\s*([A-Da-d])\s*$", re.IGNORECASE)

    questions = []
    current = None
    correct_answer = None
    
    for line in lines:
        if not line:
            continue
            
        # Check for answer line first
        answer_match = answer_pattern.match(line)
        if answer_match and current is not None:
            correct_answer = answer_match.group(1).upper()
            # Mark the correct choice based on the letter stored in the choice
            for choice in current.get("choices", []):
                if choice.get("letter") == correct_answer:
                    choice["is_correct"] = True
            continue
            
        # Check for question
        qmatch = question_pattern.match(line)
        if qmatch:
            # Save previous question if valid
            if current is not None and current.get("text") and len(current.get("choices", [])) >= 2:
                questions.append(current)
            
            # Start new question
            current = {
                "text": qmatch.group(2).strip(), 
                "timer_seconds": 20, 
                "image": None, 
                "choices": []
            }
            correct_answer = None
            continue
            
        # Check for option
        omatch = option_pattern.match(line)
        if omatch and current is not None:
            opt_text = omatch.group(2).strip()
            choice_letter = omatch.group(1).upper()
            current["choices"].append({
                "text": opt_text, 
                "is_correct": False,
                "letter": choice_letter
            })
            continue
            
        # If it's a continuation of the question text (not an option)
        if current is not None and not option_pattern.match(line) and not answer_pattern.match(line):
            if current.get("text"):
                current["text"] += " " + line
            else:
                current["text"] = line

    # Save the last question if valid
    if current is not None and current.get("text") and len(current.get("choices", [])) >= 2:
        questions.append(current)

    return questions


# ----------------- Utility: Guess a quiz title from extracted text -----------------
def _guess_title_from_text(raw_text: str) -> str:
    """
    Best-effort title guess:
    - Prefer the first non-empty line that does NOT look like a question (Q1., 1.) or an option (A) ...)
    - Fallback to the PDF filename (handled by caller if available) or an empty string
    """
    try:
        lines = [l.strip() for l in raw_text.splitlines()]
        question_pattern = re.compile(r"^\s*(Q?\d{1,3}[\).])\s+", re.IGNORECASE)
        option_pattern = re.compile(r"^\s*[A-Da-d][\).]\s+")
        answer_pattern = re.compile(r"^\s*Answer:\s*[A-Da-d]\s*$", re.IGNORECASE)
        for line in lines:
            if not line:
                continue
            if question_pattern.match(line):
                continue
            if option_pattern.match(line):
                continue
            if answer_pattern.match(line):
                continue
            # Avoid extremely long lines
            return line[:120]
    except Exception:
        pass
    return ""


class QuizSetViewSet(viewsets.ModelViewSet):
    queryset = QuizSet.objects.all()
    serializer_class = QuizSetSerializer
    permission_classes = [IsAuthenticated]  # require login

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)

    def get_queryset(self):
        # Only return quiz sets created by the authenticated user
        return QuizSet.objects.filter(created_by=self.request.user)




@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def quizsets(request):
    if request.method == 'GET':
        # Only return quiz sets created by the authenticated user
        quizzes = QuizSet.objects.filter(created_by=request.user)
        serializer = QuizSetSerializer(quizzes, many=True)
        return Response(serializer.data)

    if request.method == 'POST':
        serializer = QuizSetSerializer(data=request.data)
        if serializer.is_valid():
            serializer.save(created_by=request.user)
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

@api_view(['GET', 'PUT', 'DELETE'])
@permission_classes([IsAuthenticated])
def quizset_detail(request, quizset_id):
    try:
        # Ensure only owner can access
        quizset = QuizSet.objects.get(id=quizset_id, created_by=request.user)
    except QuizSet.DoesNotExist:
        return Response({"error": "Quiz set not found"}, status=status.HTTP_404_NOT_FOUND)
    
    if request.method == 'GET':
        serializer = QuizSetSerializer(quizset)
        return Response(serializer.data)
    
    elif request.method == 'PUT':
        serializer = QuizSetSerializer(quizset, data=request.data, partial=True)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
    
    elif request.method == 'DELETE':
        quizset.delete()
        return Response({"message": "Quiz set deleted successfully"}, status=status.HTTP_204_NO_CONTENT)

@api_view(['GET', 'PUT', 'DELETE'])
@permission_classes([IsAuthenticated])
def question_detail(request, quizset_id, question_id):
    try:
        # Ensure only owner can access questions under their quiz set
        quizset = QuizSet.objects.get(id=quizset_id, created_by=request.user)
        question = quizset.questions.get(id=question_id)
    except (QuizSet.DoesNotExist, Question.DoesNotExist):
        return Response({"error": "Question not found"}, status=status.HTTP_404_NOT_FOUND)
    
    if request.method == 'GET':
        serializer = QuestionSerializer(question)
        return Response(serializer.data)
    
    elif request.method == 'PUT':
        serializer = QuestionSerializer(question, data=request.data, partial=True)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
    
    elif request.method == 'DELETE':
        question.delete()
        return Response({"message": "Question deleted successfully"}, status=status.HTTP_204_NO_CONTENT)

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def active_session(request):
    """Check if user has an active session"""
    active_session = QuizSession.objects.filter(host=request.user, finished=False).first()
    if active_session:
        serializer = QuizSessionSerializer(active_session)
        return Response(serializer.data)
    return Response({"active": False})

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def create_session(request):
    quiz_set_ids = request.data.get('quiz_set_ids', [])
    
    if not quiz_set_ids:
        return Response({"error": "At least one quiz set is required"}, status=status.HTTP_400_BAD_REQUEST)
    
    # Prevent multiple active sessions per host
    existing = QuizSession.objects.filter(host=request.user, finished=False).first()
    if existing:
        return Response({"error": "Active session already exists", "code": existing.code}, status=status.HTTP_409_CONFLICT)
    
    # Generate unique session code
    while True:
        code = ''.join(random.choices(string.digits, k=6))
        if not QuizSession.objects.filter(code=code).exists():
            break
    
    # Create session
    session = QuizSession.objects.create(code=code, host=request.user, started=False, finished=False)
    
    # Validate ownership of all quiz sets
    owned_quizsets = list(QuizSet.objects.filter(id__in=quiz_set_ids, created_by=request.user))
    if len(owned_quizsets) != len(quiz_set_ids):
        return Response({"error": "You can only start sessions with your own quiz sets."}, status=status.HTTP_403_FORBIDDEN)

    # Add quiz sets to session (preserve order from input)
    quizset_map = {q.id: q for q in owned_quizsets}
    for i, quiz_set_id in enumerate(quiz_set_ids):
        quiz_set = quizset_map.get(quiz_set_id)
        if quiz_set is None:
            continue
        SessionQuizSet.objects.create(
            session=session,
            quiz_set=quiz_set,
            order=i
        )
    
    return Response({"code": session.code, "session_id": session.id})

@api_view(['GET'])
@permission_classes([AllowAny])
def session_quiz(request, code):
    session = get_object_or_404(QuizSession, code=code)
    # Persist active game pin inside Django session for consistency
    try:
        request.session['active_game_pin'] = code
        request.session.modified = True
    except Exception:
        pass
    data = QuizSessionSerializer(session).data
    for session_quiz_set in data.get('quiz_sets', []):
        _hide_correct_answers(session_quiz_set.get('quiz_set'))
    _hide_correct_answers(data.get('current_quiz_set'))
    return Response(data)


def _hide_correct_answers(quiz_set):
    if not quiz_set:
        return
    for question in quiz_set.get('questions', []):
        for choice in question.get('choices', []):
            choice.pop('is_correct', None)

@api_view(['GET'])
@permission_classes([AllowAny])
def validate_pin(request, code):
    exists = QuizSession.objects.filter(code=code, finished=False).exists()
    if exists:
        return Response({"valid": True})
    # Persist attempted/validated pin for client consistency
    try:
        request.session['active_game_pin'] = code
        request.session.modified = True
    except Exception:
        pass
    return Response({"valid": False}, status=status.HTTP_404_NOT_FOUND)

@api_view(['POST'])
@permission_classes([AllowAny])
def join_session(request, code):
    print(f"Join session called with code: {code}")
    print(f"Request data: {request.data}")
    print(f"Request headers: {request.headers}")
    
    username = request.data.get('username')
    avatar_id = request.data.get('avatar_id', 0)
    if not username:
        return Response({"error": "Username is required"}, status=status.HTTP_400_BAD_REQUEST)
    
    # Clean the code parameter
    code = code.strip().upper()
    print(f"Cleaned code: {code}")
    
    try:
        # First check if session exists
        session = QuizSession.objects.get(code=code, finished=False)
        print(f"Found session: {session}")
        
        # Check if quiz has already started
        if session.started:
            # Check if user is already a participant
            existing_participant = Participant.objects.filter(session=session, username=username).first()
            if existing_participant:
                print(f"Found existing participant: {existing_participant}")
                return Response({
                    "error": "You were already in the game session"
                }, status=status.HTTP_409_CONFLICT)
            else:
                return Response({
                    "error": "The quiz has already started. New participants cannot join."
                }, status=status.HTTP_403_FORBIDDEN)
        
        # Check if username is already taken in this session
        existing_participant = Participant.objects.filter(session=session, username=username).first()
        if existing_participant:
            print(f"Found existing participant: {existing_participant}")
            return Response({
                "error": "Username is already taken, please choose another."
            }, status=status.HTTP_409_CONFLICT)
        
        # Create new participant
        participant = Participant.objects.create(
            session=session,
            username=username,
            avatar_id=avatar_id
        )
        print(f"Created new participant: {participant}")
        # Store session code in Django session for client alignment
        try:
            request.session['active_game_pin'] = session.code
            request.session['player_username'] = username
            request.session.modified = True
        except Exception:
            pass

        # Also update in-memory runtime session and broadcast lobby update to audience
        try:
            if session.code not in runtime_sessions:
                runtime_sessions[session.code] = {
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
            runtime_sessions[session.code]["usernames"].add(username)
            channel_layer = get_channel_layer()
            payload = {"type": "lobby_update", "participants": sorted(list(runtime_sessions[session.code]["usernames"]))}
            async_to_sync(channel_layer.group_send)(f"quiz_{session.code}", {"type": "send_group_message", "payload": payload})
        except Exception:
            # Non-fatal: WS broadcast best-effort
            pass
        serializer = ParticipantSerializer(participant)
        return Response(serializer.data)
        
    except QuizSession.DoesNotExist:
        print(f"Session not found: {code}")
        return Response({"error": "Invalid session code"}, status=status.HTTP_404_NOT_FOUND)
    except Exception as e:
        print(f"Exception occurred: {str(e)}")
        import traceback
        traceback.print_exc()
        return Response({"error": f"Server error: {str(e)}"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

@api_view(['GET'])
@permission_classes([AllowAny])
def check_username_availability(request, code, username):
    """Check if a username is available in a specific session"""
    try:
        session = QuizSession.objects.get(code=code, finished=False)
        existing_participant = Participant.objects.filter(session=session, username=username).first()
        
        return Response({
            "available": existing_participant is None,
            "message": "Username is available" if existing_participant is None else "Username is already taken"
        })
    except QuizSession.DoesNotExist:
        return Response({"error": "Invalid session code"}, status=status.HTTP_404_NOT_FOUND)

@api_view(['GET'])
@permission_classes([AllowAny])
def session_participants(request, code):
    try:
        session = QuizSession.objects.get(code=code)
        participants = session.participants.all()
        serializer = ParticipantSerializer(participants, many=True)
        return Response(serializer.data)
    except QuizSession.DoesNotExist:
        return Response({"error": "Invalid session code"}, status=status.HTTP_404_NOT_FOUND)

@api_view(['POST'])
@permission_classes([AllowAny])
def leave_session(request, code):
    """Remove a participant from the session"""
    try:
        session = QuizSession.objects.get(code=code, finished=False)
        username = request.data.get('username')
        
        if not username:
            return Response({"error": "Username is required"}, status=status.HTTP_400_BAD_REQUEST)
        
        # Remove participant from database
        participant = Participant.objects.filter(session=session, username=username).first()
        if participant:
            participant.delete()
            # Update runtime usernames and broadcast
            try:
                if code in runtime_sessions:
                    runtime_sessions[code]["usernames"].discard(username)
                    channel_layer = get_channel_layer()
                    payload = {"type": "lobby_update", "participants": sorted(list(runtime_sessions[code]["usernames"]))}
                    async_to_sync(channel_layer.group_send)(f"quiz_{code}", {"type": "send_group_message", "payload": payload})
            except Exception:
                pass
            return Response({"message": "Successfully left session"})
        else:
            return Response({"error": "Participant not found"}, status=status.HTTP_404_NOT_FOUND)
            
    except QuizSession.DoesNotExist:
        return Response({"error": "Session not found"}, status=status.HTTP_404_NOT_FOUND)
    except Exception as e:
        return Response({"error": f"Server error: {str(e)}"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def start_quiz(request, code):
    try:
        session = QuizSession.objects.get(code=code, host=request.user, finished=False)
        if not session.quiz_sets.exists():
            return Response({"error": "No quiz sets added to session"}, status=status.HTTP_400_BAD_REQUEST)
        
        # Check if all quiz sets are completed - if so, reset them
        all_completed = session.quiz_sets.filter(completed=False).count() == 0
        if all_completed:
            # Reset all quiz sets to not completed
            session.quiz_sets.update(completed=False)
            session.finished = False  # Reset session finished status
        
        # Set the first quiz set as current
        first_quiz_set = session.quiz_sets.first()
        session.current_quiz_set = first_quiz_set.quiz_set
        session.current_question_index = 0  # Reset to first question
        session.started = True
        session.save()
        
        serializer = QuizSessionSerializer(session)
        return Response(serializer.data)
    except QuizSession.DoesNotExist:
        return Response({"error": "Session not found"}, status=status.HTTP_404_NOT_FOUND)

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def end_quiz(request, code):
    try:
        # Try to find the session regardless of finished status
        session = QuizSession.objects.get(code=code, host=request.user)
        
        # If session is not finished, stop the quiz
        if not session.finished:
            session.started = False  # Stop the quiz but don't mark session as finished
            session.save()
        
        serializer = QuizSessionSerializer(session)
        return Response(serializer.data)
    except QuizSession.DoesNotExist:
        return Response({"error": "Session not found"}, status=status.HTTP_404_NOT_FOUND)

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def end_session(request, code):
    try:
        # Try to find the session regardless of finished status
        session = QuizSession.objects.get(code=code, host=request.user)
        
        # If session is not finished, mark it as finished
        if not session.finished:
            session.finished = True
            session.save()
        
        serializer = QuizSessionSerializer(session)
        return Response(serializer.data)
    except QuizSession.DoesNotExist:
        return Response({"error": "Session not found"}, status=status.HTTP_404_NOT_FOUND)

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def next_quiz_set(request, code):
    try:
        session = QuizSession.objects.get(code=code, host=request.user, finished=False)
        
        # Mark current quiz set as completed
        if session.current_quiz_set:
            current_session_quiz = session.quiz_sets.filter(quiz_set=session.current_quiz_set).first()
            if current_session_quiz:
                current_session_quiz.completed = True
                current_session_quiz.save()
        
        # Find next uncompleted quiz set
        next_session_quiz = session.quiz_sets.filter(completed=False).first()
        
        if next_session_quiz:
            session.current_quiz_set = next_session_quiz.quiz_set
            session.current_question_index = 0  # Reset question index for new quiz set
            session.save()
            serializer = QuizSessionSerializer(session)
            return Response(serializer.data)
        else:
            # All quiz sets completed, end session
            session.finished = True
            session.save()
            serializer = QuizSessionSerializer(session)
            return Response({"message": "All quiz sets completed", "session": serializer.data})
            
    except QuizSession.DoesNotExist:
        return Response({"error": "Session not found"}, status=status.HTTP_404_NOT_FOUND)

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def next_question(request, code):
    try:
        session = QuizSession.objects.get(code=code, host=request.user, finished=False)
        
        if not session.current_quiz_set:
            return Response({"error": "No active quiz set"}, status=status.HTTP_400_BAD_REQUEST)
        
        # Get questions for current quiz set
        questions = session.current_quiz_set.questions.all().order_by('order')
        total_questions = questions.count()
        
        if total_questions == 0:
            return Response({"error": "No questions in current quiz set"}, status=status.HTTP_400_BAD_REQUEST)
        
        # Check if we're at the last question
        if session.current_question_index >= total_questions - 1:
            return Response({"error": "Already at the last question of this quiz set"}, status=status.HTTP_400_BAD_REQUEST)
        
        # Move to next question
        session.current_question_index += 1
        session.save()
        
        # Get the next question
        next_question = questions[session.current_question_index]
        
        serializer = QuizSessionSerializer(session)
        return Response({
            "session": serializer.data,
            "next_question": {
                "id": next_question.id,
                "text": next_question.text,
                "timer_seconds": next_question.timer_seconds,
                "order": next_question.order,
                "choices": [
                    {
                        "id": choice.id,
                        "text": choice.text,
                        "is_correct": choice.is_correct
                    } for choice in next_question.choices.all()
                ]
            },
            "question_index": session.current_question_index,
            "total_questions": total_questions
        })
            
    except QuizSession.DoesNotExist:
        return Response({"error": "Session not found"}, status=status.HTTP_404_NOT_FOUND)

import logging
import traceback
from django.db import DatabaseError

logger = logging.getLogger(__name__)

@api_view(['POST'])
@permission_classes([AllowAny])
def admin_register(request):
    """
    Create a staff (is_staff=True) user and return an auth token.
    Handles validation, database errors, and provides meaningful error messages.
    """
    try:
        # Extract and validate input data
        email = request.data.get('email', '').strip()
        password = request.data.get('password', '')
        username = request.data.get('username', '').strip()
        
        # Validate required fields
        if not email:
            return Response({'error': 'Email is required'}, status=status.HTTP_400_BAD_REQUEST)
        
        if not password:
            return Response({'error': 'Password is required'}, status=status.HTTP_400_BAD_REQUEST)
        
        # Validate email format
        if '@' not in email or '.' not in email.split('@')[-1]:
            return Response({'error': 'Invalid email format'}, status=status.HTTP_400_BAD_REQUEST)
        
        # Generate username if not provided
        if not username:
            username = email.split('@')[0]
        
        # Validate username length and characters
        if len(username) < 3:
            return Response({'error': 'Username must be at least 3 characters long'}, status=status.HTTP_400_BAD_REQUEST)
        
        # Check if user already exists (case-insensitive)
        if User.objects.filter(email__iexact=email).exists():
            return Response({'error': 'User with this email already exists'}, status=status.HTTP_400_BAD_REQUEST)
        
        if User.objects.filter(username__iexact=username).exists():
            return Response({'error': 'Username already taken'}, status=status.HTTP_400_BAD_REQUEST)
        
        # Create the user
        user = User.objects.create_user(
            username=username,
            email=email,
            password=password,
            is_staff=True
        )
        
        # Create or get authentication token
        token, created = Token.objects.get_or_create(user=user)
        
        return Response({
            'token': token.key,
            'email': user.email,
            'username': user.username,
            'is_staff': user.is_staff,
            'is_superuser': user.is_superuser
        }, status=status.HTTP_201_CREATED)

    except DatabaseError as e:
        logger.error(f"Database error during admin_register: {str(e)}\n{traceback.format_exc()}")
        return Response({'error': 'Database connection failed. Please try again.'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    except Exception as e:
        # Handle database integrity errors (unique constraint violations)
        if 'UNIQUE constraint failed' in str(e) or 'duplicate key' in str(e).lower():
            if 'username' in str(e):
                return Response({'error': 'Username already taken'}, status=status.HTTP_400_BAD_REQUEST)
            elif 'email' in str(e):
                return Response({'error': 'User with this email already exists'}, status=status.HTTP_400_BAD_REQUEST)
            else:
                return Response({'error': 'User already exists'}, status=status.HTTP_400_BAD_REQUEST)
        
        logger.error(f"Unexpected error in admin_register: {str(e)}\n{traceback.format_exc()}")
        return Response({'error': 'Registration failed. Please check your input and try again.'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)



# ----------------- Login Staff Admin -----------------
@api_view(['POST'])
@permission_classes([AllowAny])
def admin_login(request):
    # Accept either username or email in the "username" field for convenience
    identifier = request.data.get('username') or request.data.get('email')
    password = request.data.get('password')

    if not identifier or not password:
        return Response({'error': 'username/email and password required'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        # Use icontains (works with Djongo, becomes $regex with "i")
        candidates = User.objects.filter(
            Q(username__icontains=identifier) | Q(email__icontains=identifier),
            is_staff=True
        )

        # Then filter in Python for exact case-insensitive match
        user = next(
            (u for u in candidates if u.username.lower() == identifier.lower() or u.email.lower() == identifier.lower()),
            None
        )

        if not user:
            return Response({'error': 'invalid credentials'}, status=status.HTTP_401_UNAUTHORIZED)

    except Exception:
        return Response({'error': 'invalid credentials'}, status=status.HTTP_401_UNAUTHORIZED)

    # Verify password
    if not user.check_password(password):
        return Response({'error': 'invalid credentials'}, status=status.HTTP_401_UNAUTHORIZED)

    django_login(
        request._request,
        user,
        backend='django.contrib.auth.backends.ModelBackend',
    )

    # Generate token
    token, _ = Token.objects.get_or_create(user=user)
    return Response({
        'token': token.key,
        'email': user.email,
        'username': user.username,
        'is_staff': user.is_staff,
        'is_superuser': user.is_superuser
    })


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def reports_quiz(request, quiz_id: int):
    try:
        # Only owner can view reports for their quiz set
        quizset = QuizSet.objects.get(id=quiz_id, created_by=request.user)
    except QuizSet.DoesNotExist:
        return Response({"detail": "Quiz set not found"}, status=status.HTTP_404_NOT_FOUND)

    sessions_qs = SessionQuizSet.objects.filter(quiz_set=quizset).values_list('session_id', flat=True)
    participants_qs = Participant.objects.filter(session_id__in=sessions_qs)

    # Get all participants who joined (regardless of whether they submitted)
    all_participants = [
        {
            "username": p.username,
            "score": int(p.score or 0),
            "time_seconds": int((p.total_response_time or 0) / 1000),
            "submitted": p.score > 0 or p.total_response_time > 0,  # Track if they actually submitted
        }
        for p in participants_qs
    ]

    # Calculate present (submitted) vs absent (joined but didn't submit)
    total_joined = len(all_participants)
    present_count = len([p for p in all_participants if p["submitted"]])
    absent_count = total_joined - present_count

    data = {
        "total_joined": total_joined,
        "present_count": present_count,
        "absent_count": absent_count,
        "participants": all_participants,
    }
    return Response(data)

# ----------------- Upload PDF to extract questions -----------------
@api_view(['POST'])
@permission_classes([IsAuthenticated])
@parser_classes([MultiPartParser, FormParser])
def upload_pdf(request):
    uploaded = request.FILES.get('file') or request.FILES.get('pdf')
    if not uploaded:
        return Response({"error": "No PDF file uploaded. Use field name 'file'"}, status=status.HTTP_400_BAD_REQUEST)

    content_type = getattr(uploaded, 'content_type', '') or ''
    if 'pdf' not in content_type and not uploaded.name.lower().endswith('.pdf'):
        return Response({"error": "Uploaded file is not a PDF"}, status=status.HTTP_400_BAD_REQUEST)

    # Try to extract text using PyPDF2
    extracted_text = ""
    try:
        try:
            from PyPDF2 import PdfReader  # type: ignore
            reader = PdfReader(uploaded)
            parts = []
            for page in reader.pages:
                try:
                    parts.append(page.extract_text() or "")
                except Exception:
                    continue
            extracted_text = "\n".join(parts)
        except Exception as e:
            return Response({"error": f"Failed to parse PDF: {str(e)}"}, status=status.HTTP_400_BAD_REQUEST)

        if not extracted_text.strip():
            return Response({"error": "No extractable text found in PDF"}, status=status.HTTP_400_BAD_REQUEST)

        questions = _parse_text_to_questions(extracted_text)
        guessed_title = _guess_title_from_text(extracted_text) or (uploaded.name.rsplit('.', 1)[0] if getattr(uploaded, 'name', None) else "")
        return Response({
            "questions": questions,
            "count": len(questions),
            "title": guessed_title
        })
    except Exception as e:
        return Response({"error": f"Server error processing PDF: {str(e)}"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

# ----------------- Auto-create questions from PDF -----------------
@api_view(['POST'])
@permission_classes([IsAuthenticated])
@parser_classes([MultiPartParser, FormParser])
def auto_create_questions_from_pdf(request):
    """
    Automatically creates questions and choices from uploaded PDF.
    Expects: quiz_id in form data and PDF file
    """
    uploaded = request.FILES.get('file') or request.FILES.get('pdf')
    quiz_id = request.data.get('quiz_id')
    
    if not uploaded:
        return Response({"error": "No PDF file uploaded. Use field name 'file'"}, status=status.HTTP_400_BAD_REQUEST)
    
    if not quiz_id:
        return Response({"error": "quiz_id is required"}, status=status.HTTP_400_BAD_REQUEST)

    content_type = getattr(uploaded, 'content_type', '') or ''
    if 'pdf' not in content_type and not uploaded.name.lower().endswith('.pdf'):
        return Response({"error": "Uploaded file is not a PDF"}, status=status.HTTP_400_BAD_REQUEST)

    # Verify quiz ownership
    try:
        quiz = QuizSet.objects.get(id=quiz_id, created_by=request.user)
    except QuizSet.DoesNotExist:
        return Response({"error": "Quiz not found or you don't have permission"}, status=status.HTTP_404_NOT_FOUND)

    # Extract text from PDF
    extracted_text = ""
    try:
        try:
            from PyPDF2 import PdfReader  # type: ignore
            reader = PdfReader(uploaded)
            parts = []
            for page in reader.pages:
                try:
                    parts.append(page.extract_text() or "")
                except Exception:
                    continue
            extracted_text = "\n".join(parts)
        except Exception as e:
            return Response({"error": f"Failed to parse PDF: {str(e)}"}, status=status.HTTP_400_BAD_REQUEST)

        if not extracted_text.strip():
            return Response({"error": "No extractable text found in PDF"}, status=status.HTTP_400_BAD_REQUEST)

        # Parse questions from text
        questions_data = _parse_text_to_questions(extracted_text)
        
        if not questions_data:
            return Response({"error": "No valid questions found in PDF"}, status=status.HTTP_400_BAD_REQUEST)

        # Create questions and choices in database
        created_questions = []
        question_order = 1
        
        for question_data in questions_data:
            # Create question
            question = Question.objects.create(
                quiz=quiz,
                text=question_data['text'],
                timer_seconds=question_data.get('timer_seconds', 20),
                order=question_order
            )
            
            # Create choices
            for choice_data in question_data.get('choices', []):
                Choice.objects.create(
                    question=question,
                    text=choice_data['text'],
                    is_correct=choice_data.get('is_correct', False)
                )
            
            created_questions.append({
                'id': question.id,
                'text': question.text,
                'order': question.order,
                'choices_count': len(question_data.get('choices', []))
            })
            
            question_order += 1

        return Response({
            "message": f"Successfully created {len(created_questions)} questions",
            "questions_created": len(created_questions),
            "quiz_id": quiz.id,
            "questions": created_questions
        })
        
    except Exception as e:
        return Response({"error": f"Server error processing PDF: {str(e)}"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
