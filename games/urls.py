from django.urls import path

from games import views


app_name = "games"
urlpatterns = [
    path("", views.index, name="index"),
    path("solo/", views.start_solo, name="start_solo"),
    path("challenge/", views.challenge, name="challenge"),
    path("invitations/<uuid:pk>/", views.invitation, name="invitation"),
    path("your-move/", views.game_list, {"kind": "your_move"}, name="your_move"),
    path("waiting/", views.game_list, {"kind": "waiting"}, name="waiting"),
    path("finished/", views.game_list, {"kind": "finished"}, name="finished"),
    path("<uuid:pk>/", views.game, name="game"),
    path("<uuid:pk>/move/", views.move, name="move"),
    path("<uuid:pk>/resign/", views.resign, name="resign"),
    path("<uuid:pk>/draw/", views.offer_draw, name="offer_draw"),
    path("<uuid:pk>/draw/answer/", views.answer_draw, name="answer_draw"),
    path("<uuid:pk>/draw/end/", views.end_in_draw, name="end_in_draw"),
    path("<uuid:pk>/review/", views.review, name="review"),
]
