from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import (
    QuizSetViewSet, create_session, admin_login, admin_register, csrf_token, quizsets, 
    quizset_detail, question_detail, session_quiz, validate_pin, join_session, session_participants, 
    start_quiz, end_quiz, end_session, next_quiz_set, next_question, active_session,
    reports_quiz, check_username_availability, leave_session, upload_pdf, auto_create_questions_from_pdf
)

router = DefaultRouter()
router.register(r'quizsets', QuizSetViewSet, basename='quizset')

urlpatterns = [
    path('', include(router.urls)),            # /api/quizsets/
    path('csrf/', csrf_token),
    path('create_session/', create_session),   # /api/create_session/
    path('admin-login/', admin_login),         # /api/admin-login/
    path('admin-register/', admin_register),   # /api/admin-register/ ✅ fix
    path('quizsets/', quizsets),               # redundant if using router, can remove
    path('quizsets/<int:quizset_id>/', quizset_detail),  # GET, PUT, DELETE quiz set
    path('quizsets/<int:quizset_id>/questions/<int:question_id>/', question_detail),  # GET, PUT, DELETE question
    path('session/<str:code>/', session_quiz),
    path('validate-pin/<str:code>/', validate_pin),
    path('join/<str:code>/', join_session),
    path('leave/<str:code>/', leave_session),
    path('session/<str:code>/participants/', session_participants),
    path('session/<str:code>/check-username/<str:username>/', check_username_availability),
    path('session/<str:code>/start/', start_quiz),
    path('session/<str:code>/end/', end_quiz),
    path('session/<str:code>/end-session/', end_session),
    path('session/<str:code>/next/', next_quiz_set),
    path('session/<str:code>/next-question/', next_question),
    path('active_session/', active_session),
    path('reports/<int:quiz_id>/', reports_quiz),
    path('quiz/upload-pdf/', upload_pdf),
    path('quiz/auto-create-questions/', auto_create_questions_from_pdf),
]