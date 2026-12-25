from django.db import migrations, models
import django.db.models.deletion


def normalize_sources(apps, schema_editor):
    Appeal = apps.get_model('khaothi_app', 'DonPhucKhao')
    changes = []
    rows = Appeal.objects.select_related(
        'ma_phach__thi_sinh__lich_thi__lop_hp',
        'ma_phach__tui_phach', 'lich_thi__lop_hp',
    )
    for appeal in rows.iterator():
        code = appeal.ma_phach if appeal.ma_phach_id else None
        paper = code.thi_sinh if code and code.thi_sinh_id else None
        exam = paper.lich_thi if paper else appeal.lich_thi
        exam_course = exam.lop_hp.hoc_phan_id if exam and exam.lop_hp_id else None
        bag_course = code.tui_phach.hoc_phan_id if code else None
        if exam_course and bag_course and exam_course != bag_course:
            raise ValueError(f'{appeal.pk}: học phần lịch thi khác túi phách; cần đối soát trước 0061.')
        source_course = exam_course or bag_course
        if paper:
            if appeal.sinh_vien_id != paper.sinh_vien_id:
                raise ValueError(f'{appeal.pk}: sinh viên khác bài thi; cần đối soát trước 0061.')
            if appeal.lich_thi_id and appeal.lich_thi_id != paper.lich_thi_id:
                raise ValueError(f'{appeal.pk}: lịch thi khác bài thi; cần đối soát trước 0061.')
        elif not appeal.sinh_vien_id:
            raise ValueError(f'{appeal.pk}: đơn không có nguồn sinh viên; cần đối soát trước 0061.')
        if source_course and appeal.hoc_phan_id and appeal.hoc_phan_id != source_course:
            raise ValueError(f'{appeal.pk}: học phần đơn khác nguồn; cần đối soát trước 0061.')
        changes.append((appeal.pk, paper is not None, bool(source_course)))
    for key, has_paper, has_course in changes:
        update = {}
        if has_paper:
            update.update(sinh_vien_id=None, lich_thi_id=None)
        if has_course:
            update['hoc_phan_id'] = None
        if update:
            Appeal.objects.filter(pk=key).update(**update)


def restore_sources(apps, schema_editor):
    Appeal = apps.get_model('khaothi_app', 'DonPhucKhao')
    rows = Appeal.objects.select_related('ma_phach__thi_sinh__lich_thi__lop_hp', 'ma_phach__tui_phach', 'lich_thi__lop_hp')
    for appeal in rows.iterator():
        code = appeal.ma_phach if appeal.ma_phach_id else None
        paper = code.thi_sinh if code and code.thi_sinh_id else None
        exam = paper.lich_thi if paper else appeal.lich_thi
        course = exam.lop_hp.hoc_phan_id if exam and exam.lop_hp_id else None
        if not course and code:
            course = code.tui_phach.hoc_phan_id
        student = paper.sinh_vien_id if paper else appeal.sinh_vien_id
        if not student:
            raise ValueError(f'{appeal.pk}: không thể khôi phục sinh viên khi rollback 0061.')
        Appeal.objects.filter(pk=appeal.pk).update(
            sinh_vien_id=student,
            lich_thi_id=appeal.lich_thi_id or (paper.lich_thi_id if paper else None),
            hoc_phan_id=appeal.hoc_phan_id or course,
        )


class Migration(migrations.Migration):
    dependencies = [('khaothi_app', '0060_normalize_appeal_paper_source')]

    operations = [
        migrations.AlterField(
            model_name='donphuckhao', name='sinh_vien',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE,
                                    related_name='don_phuc_khao', to='khaothi_app.sinhvien'),
        ),
        migrations.RunPython(normalize_sources, restore_sources),
        migrations.AddConstraint(
            model_name='donphuckhao',
            constraint=models.CheckConstraint(
                condition=models.Q(sinh_vien__isnull=False) | models.Q(ma_phach__isnull=False),
                name='appeal_has_identity_source'),
        ),
    ]
