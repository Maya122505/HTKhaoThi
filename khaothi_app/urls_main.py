from django.urls import path, include
from khaothi_app.views import views_common, views_catalog, views_eligibility, views_results, views_operations

urlpatterns = [
    path('api/nhac-han/', views_operations.ReminderAPI.as_view()),
    path('api/van-hanh/', views_operations.OperationsAPI.as_view()),
    path('api/ket-qua-hoc-phan/', views_results.ResultAPI.as_view()),
    path('api/integrations/results/', views_results.ResultsFeed.as_view()),
    path('api/xet-du-thi/', views_eligibility.EligibilityAPI.as_view(), name='eligibility'),
    # =================================================
    # Common Views (Login, Index)
    # =================================================
    path('', views_common.index_view, name='index'),
    path('login/', views_common.login_view, name='login'),
    path('logout/', views_common.logout_view, name='logout'),
    path('api/log_error/', views_common.ClientErrorAPI.as_view(), name='log_client_error'),
    path('api/giao-nhan/tep/', views_common.handover_file, name='handover_file'),
    path('export-pdf/', views_common.export_pdf_view, name='export_pdf'),

    # =================================================
    # Actor-specific URL Includes
    # =================================================
    # Mỗi actor sẽ có file urls riêng để quản lý các trang và API của mình
    path('tkt/', include('khaothi_app.urls.urls_tkt')),
    path('tkct/', include('khaothi_app.urls.urls_tkct')),
    path('ldp/', include('khaothi_app.urls.urls_ldp')),
    path('dvcm/', include('khaothi_app.urls.urls_dvcm')),
    path('gv/', include('khaothi_app.urls.urls_gv')),
    path('tkcoithi/', include('khaothi_app.urls.urls_tkcoithi')),
    path('cvht/', include('khaothi_app.urls.urls_cvht')),
    path('api/integrations/mis/catalogs/<slug:catalog>/batch/', views_catalog.MISCatalogAPI.as_view(),
         {'batch': True}, name='mis_catalog_batch'),
    path('api/integrations/mis/catalogs/<slug:catalog>/', views_catalog.MISCatalogAPI.as_view(), name='mis_catalog'),
    path('api/integrations/student-portal/', include('khaothi_app.urls.urls_sinh_vien')),

    # =================================================
    # API Endpoints (API chung)
    # =================================================
    path('api/get_state/', views_common.GetStateAPI.as_view(), name='get_state'),
    path('api/save_state/', views_common.SaveStateAPI.as_view(), name='save_state'),
]
