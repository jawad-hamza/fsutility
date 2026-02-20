from django.urls import path
from . import views

urlpatterns = [
    path('', views.index, name='index'),
    path('api/info/', views.video_info, name='video_info'),
    path('api/download/', views.download, name='download'),
    path('api/download/playlist/', views.download_playlist, name='download_playlist'),
    path('api/progress/<str:task_id>/', views.progress_stream, name='progress_stream'),
    path('api/control/<str:task_id>/', views.task_control, name='task_control'),
]
