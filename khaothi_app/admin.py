from django.contrib import admin
from .models import AuditLog, NgayNghiLe


@admin.register(NgayNghiLe)
class NgayNghiLeAdmin(admin.ModelAdmin):
    list_display = ('ngay', 'ten_ngay_nghi', 'can_cu')
    list_filter = ('ngay',)
    search_fields = ('ten_ngay_nghi', 'ghi_chu')
    ordering = ('ngay',)

    def save_model(self, request, obj, form, change):
        previous = None
        if change:
            previous = NgayNghiLe.objects.filter(pk=obj.pk).values_list('ngay', 'ten_ngay_nghi').first()
        super().save_model(request, obj, form, change)
        action = f'Admin cập nhật ngày nghỉ {previous}->{obj.ngay}/{obj.ten_ngay_nghi}' if previous else f'Admin thêm ngày nghỉ {obj.ngay}/{obj.ten_ngay_nghi}'
        AuditLog.objects.create(actor=request.user, action=action)

    def delete_model(self, request, obj):
        action = f'Admin xóa ngày nghỉ {obj.ngay}/{obj.ten_ngay_nghi}'
        super().delete_model(request, obj)
        AuditLog.objects.create(actor=request.user, action=action)

    def delete_queryset(self, request, queryset):
        entries = list(queryset.values_list('ngay', 'ten_ngay_nghi'))
        super().delete_queryset(request, queryset)
        for date, name in entries:
            AuditLog.objects.create(actor=request.user, action=f'Admin xóa ngày nghỉ {date}/{name}')
