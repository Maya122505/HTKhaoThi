"""Exam-only closeout. Never infer an exam from a shared course alone."""
from hashlib import sha256
import json

from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Q, Sum
from django.utils import timezone

from .. import models as db
from .services_tkt import score_stage, reconciliation_problem, PhucKhaoService


def build_snapshot(exam):
    now = timezone.localtime()
    issues = []

    def flag(code, key, message, warning=False):
        issues.append({'code': code, 'key': str(key), 'message': message, 'warning': warning})

    if exam.trang_thai != 'DaPheDuyet':
        flag('APPROVAL', exam.pk, 'LĐP chưa phê duyệt kỳ thi.')
    if exam.ngay_ket_thuc and now.date() < exam.ngay_ket_thuc:
        flag('PERIOD', exam.pk, 'Chưa tới ngày kết thúc kỳ thi.')
    schedules = list(db.LichThi.objects.filter(ca_thi__ky_thi=exam).select_related(
        'ca_thi', 'lop_hp', 'tui_bai_thi').prefetch_related(
        'danh_sach_thi_sinh__ho_so_vang_thi').order_by('pk'))
    if not schedules:
        flag('EMPTY', exam.pk, 'Kỳ thi chưa có lịch thi.')
    config = db.CauHinhThoiGianDotThi.objects.filter(
        nam_hoc=exam.nam_hoc, hoc_ky=exam.hoc_ky, dot_thi=exam.dot_thi or '').first()
    cutoff = config.tg_khoa_nhan_don_pk if config else None
    if not cutoff:
        flag('NO_CUTOFF', exam.pk, 'Chưa có hạn nhận phúc khảo. Xác minh đã hết hạn trước khi đóng.', True)
    elif cutoff >= now:
        flag('APPEAL_WINDOW', exam.pk, 'Chưa hết hạn nhận phúc khảo.')
    timetable, roster = [], []
    attended = set()
    for schedule in schedules:
        shift = schedule.ca_thi
        if schedule.ngay_thi > now.date() or (schedule.ngay_thi == now.date() and shift.gio_ket_thuc > now.time()):
            flag('SHIFT_TIME', schedule.pk, 'Ca thi chưa kết thúc.')
        if not schedule.lop_hp_id:
            flag('CLASS', schedule.pk, 'Lịch thi thiếu lớp học phần.')
        if shift.ky_thi_id != exam.pk:
            flag('SHIFT_SCOPE', schedule.pk, f'Ca {shift.pk} thuộc kỳ {shift.ky_thi_id}.')
        students = sorted(schedule.danh_sach_thi_sinh.all(), key=lambda x: x.pk)
        if not students or len(students) != schedule.so_luong_sv:
            flag('ROSTER', schedule.pk, 'Danh sách trống hoặc sai số lượng thí sinh.')
        papers = 0
        for row in students:
            case = getattr(row, 'ho_so_vang_thi', None)
            if row.trang_thai_diem_danh == 'Vang':
                if not case or case.trang_thai not in ('TuChoi', 'DaBoTriDotKhac'):
                    flag('ABSENCE', schedule.pk, f'SBD {row.sbd} chưa có kết luận vắng thi hoặc chưa bố trí thi thay thế.')
                elif case.trang_thai == 'DaBoTriDotKhac' and not case.thi_sinh_thay_the_id:
                    flag('REPLACEMENT', schedule.pk, f'SBD {row.sbd} thiếu liên kết thi thay thế.')
            elif row.trang_thai_diem_danh in ('CoMat', 'CoMatMuon', 'ViPham'):
                attended.add(row.pk)
                papers += 1
            else:
                flag('ATTENDANCE', schedule.pk, f'SBD {row.sbd} chưa điểm danh.')
            roster.append(dict(row=row.pk, schedule=schedule.pk, student=row.sinh_vien_id, sbd=row.sbd,
                               attendance=row.trang_thai_diem_danh, score=row.diem_cuoi_cung,
                               restored=row.ngay_hoi_phach, absence=case.trang_thai if case else None,
                               replacement=case.lich_thi_thay_the_id if case else None))
        source = getattr(schedule, 'tui_bai_thi', None)
        if not source or source.so_luong_bai != papers or (
                papers and (schedule.trang_thai_bai_thi != 'DaLamPhach' or source.trang_thai != 'DaLamPhach')
        ) or (not papers and (schedule.trang_thai_bai_thi != 'DaChotCa' or source.trang_thai != 'DaThuHoi')):
            flag('COLLECTION', schedule.pk, 'Kiểm tra chốt ca, số bài thu và làm phách.')
        timetable.append(dict(id=schedule.pk, course=schedule.lop_hp_id, shift=shift.pk,
                              date=schedule.ngay_thi, room=schedule.phong_thi_id, papers=papers,
                              source=source.pk if source else None))
    bags, linked = [], set()
    # Include legacy records through the actual exam roster, never through a course match.
    scoped_bags = db.TuiPhach.objects.filter(
        Q(ky_thi=exam) | Q(danh_sach_phach__thi_sinh__lich_thi__ca_thi__ky_thi=exam)
    ).distinct().prefetch_related('danh_sach_phach__thi_sinh', 'danh_sach_phach__doi_soat').order_by('pk')
    bag_ids = [bag.pk for bag in scoped_bags]
    custody = db.ChiTietGiaoNhan.objects.filter(
        tui_phach_id__in=bag_ids, phieu__trang_thai='DaHoanTat'
    ).values_list('tui_phach_id', 'phieu__loai_phieu')
    completed = set(custody)
    for bag in scoped_bags:
        if bag.ky_thi_id != exam.pk:
            flag('BAG_SCOPE', bag.pk, 'Túi được tìm qua bài thi nhưng thiếu hoặc sai liên kết kỳ. Cần đối chiếu dữ liệu gốc.')
        if (bag.pk, 'TKT_TO_DVCM') in completed and (bag.pk, 'DVCM_TO_TKT') not in completed:
            flag('RETURN', bag.pk, 'ĐVCM đã nhận túi nhưng TKT chưa nhận lại bài.')
        codes = list(bag.danh_sach_phach.all())
        restored = bool(codes) and all(c.thi_sinh_id and c.thi_sinh.ngay_hoi_phach for c in codes)
        problem = reconciliation_problem(bag, codes)
        linked.update(c.thi_sinh_id for c in codes)
        if problem or len(codes) != bag.so_luong_bai:
            flag('RECONCILE', bag.pk, problem or 'Số bài không khớp số mã phách.')
        elif not restored or any(c.thi_sinh_id not in attended or
                                  c.thi_sinh.diem_cuoi_cung != c.doi_soat.diem_cuoi_cung for c in codes):
            flag('RESTORE', bag.pk, 'Điểm hồi phách thiếu, sai kỳ hoặc không khớp đối soát.')
        if score_stage(bag, restored) != 'DaDuyetBangDiem' or not bag.ngay_cong_bo_diem:
            flag('RESULT', bag.pk, 'Chưa duyệt hoặc chưa ghi nhận công bố điểm thi.')
        bags.append(dict(id=bag.pk, count=len(codes), approved=bag.ngay_duyet_diem, published=bag.ngay_cong_bo_diem))
    if attended - linked:
        flag('UNLINKED', exam.pk, f'{len(attended - linked)} bài chưa liên kết túi phách đúng kỳ.')
    appeals = list(db.DonPhucKhao.objects.filter(
        Q(lich_thi__ca_thi__ky_thi=exam) | Q(ma_phach__tui_phach_id__in=bag_ids) |
        Q(ma_phach__thi_sinh__lich_thi__ca_thi__ky_thi=exam)
    ).order_by('pk').values('ma_don', 'trang_thai', 'ngay_cong_bo', 'diem_goc', 'diem_phuc_khao_cuoi'))
    for case in appeals:
        if case['trang_thai'] != 'DaCongBo' or not case['ngay_cong_bo'] or case['diem_phuc_khao_cuoi'] is None:
            flag('APPEAL', case['ma_don'], 'Đơn phúc khảo chưa công bố kết quả.')
    schedule_ids = [s.pk for s in schedules]
    for key in db.SuKienCongSinhVien.objects.filter(
            ma_lich_thi__in=schedule_ids, loai_thao_tac='DangKyPhucKhao',
            don_phuc_khao__isnull=True).order_by('pk').values_list('pk', flat=True):
        flag('INBOX', key, 'Bản tin phúc khảo chưa gắn đơn. Đối chiếu trường hợp trùng hoặc ngoài hạn.', True)
    receipts = list(db.PhieuGiaoNhan.objects.filter(
        Q(chi_tiet__lich_thi__ca_thi__ky_thi=exam) | Q(chi_tiet__tui_phach_id__in=bag_ids) |
        Q(chi_tiet__don_phuc_khao_id__in=[a['ma_don'] for a in appeals])
    ).distinct().order_by('pk').values('ma_phieu', 'loai_phieu', 'trang_thai', 'ngay_xac_nhan'))
    for receipt in receipts:
        if receipt['trang_thai'] not in ('DaHoanTat', 'DaHuy'):
            flag('HANDOVER', receipt['ma_phieu'], 'Phiếu giao nhận chưa hoàn tất.')
    for key in db.YeuCauThayTheCoiThi.objects.filter(phan_cong__lich_thi__ca_thi__ky_thi=exam,
            trang_thai='ChoXuLy').order_by('pk').values_list('pk', flat=True):
        flag('STAFF', key, 'Chưa xử lý yêu cầu thay cán bộ coi thi.')
    incidents = list(db.SuCoCoiThi.objects.filter(lich_thi__ca_thi__ky_thi=exam).order_by('pk')
                     .values('id', 'lich_thi_id', 'loai', 'trang_thai'))
    for incident in incidents:
        if incident['trang_thai'] == 'ChoDuyet':
            flag('INCIDENT', incident['id'], 'Đối chiếu biên bản sự cố và ghi kết luận trong ghi chú đóng kỳ.', True)
    papers = list(exam.de_thi.order_by('pk').values('ma_de_thi', 'hoc_phan_id', 'trang_thai', 'ngay_duyet'))
    for paper in papers:
        if paper['trang_thai'] != 'DaDuyet':
            flag('PAPER', paper['ma_de_thi'], 'Xác minh đề chưa duyệt có còn sử dụng không.', True)
    batches = list(db.DotInSao.objects.filter(de_thi__ky_thi=exam).annotate(
        printed=Sum('nhat_ky__so_ban_in', default=0)).order_by('pk').values(
        'ma_dot_in_sao', 'de_thi_id', 'printed', 'so_luong_ban_in'))
    for batch in batches:
        if batch['printed'] != batch['so_luong_ban_in']:
            flag('PRINT', batch['ma_dot_in_sao'], 'Số bản in lệch kế hoạch. Đối chiếu nhật ký và ghi lý do.', True)
    payload = dict(exam=exam.pk, name=exam.ten_ky_thi, year=exam.nam_hoc, semester=exam.hoc_ky,
                   status=exam.trang_thai, revision=exam.updated_at.isoformat(), cutoff=cutoff, issues=issues, schedules=timetable,
                   roster=roster, bags=bags, appeals=appeals, receipts=receipts, incidents=incidents,
                   papers=papers, batches=batches)
    encoded = json.dumps(payload, cls=DjangoJSONEncoder, sort_keys=True)
    return json.loads(encoded), sha256(encoded.encode()).hexdigest()
