from channels.routing import ProtocolTypeRouter, URLRouter
from channels.auth import AuthMiddlewareStack
import quiz.routing

application = ProtocolTypeRouter({
    "http": None,  # Django's ASGI app will be attached automatically in asgi.py; keep here if using custom
    "websocket": AuthMiddlewareStack(
        URLRouter(
            quiz.routing.websocket_urlpatterns
        )
    ),
})
