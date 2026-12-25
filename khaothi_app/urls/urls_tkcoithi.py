from django.urls import path
from khaothi_app.views.views_tkcoithi import (tkcoithi_view, HoanTatCaThiAPI, DiemDanhThiSinhAPI,
    SuCoCoiThiAPI, YeuCauThayTheAPI, HoSoVangThiAPI, BoTriThiThayTheAPI, MinhChungVangThiAPI)

app_name = 'tkcoithi'

urlpatterns = [
    path('', tkcoithi_view, name='dashboard'),
    path('api/lich-thi/<str:pk>/hoan-tat/', HoanTatCaThiAPI.as_view(), name='api_hoan_tat_ca_thi'),
    path('api/diem-danh/', DiemDanhThiSinhAPI.as_view(), name='api_diem_danh'),
    path('api/ho-so-vang-thi/', HoSoVangThiAPI.as_view(), name='api_ho_so_vang_thi'),
    path('api/ho-so-vang-thi/xet-duyet/', HoSoVangThiAPI.as_view(), name='api_xet_duyet_vang_thi'),
    path('api/ho-so-vang-thi/<int:pk>/bo-tri-thay-the/', BoTriThiThayTheAPI.as_view(), name='api_bo_tri_thi_thay_the'),
    path('api/ho-so-vang-thi/<int:pk>/minh-chung/', MinhChungVangThiAPI.as_view(), name='api_minh_chung_vang_thi'),
    path('api/su-co/', SuCoCoiThiAPI.as_view(), name='api_su_co_coi_thi'),
    path('api/thay-the/', YeuCauThayTheAPI.as_view(), name='api_thay_the_coi_thi'),
]
