from django.urls import path
from ..views.views_sinh_vien import StudentPortalEventAPI

app_name = 'student_portal'
urlpatterns = [
    path('events/', StudentPortalEventAPI.as_view(), name='events'),
]
