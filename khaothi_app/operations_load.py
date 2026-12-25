"""Run explicitly with khaothi_project.browser_test_settings for isolated file-backed SQLite."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import perf_counter

from django.db import connection, connections
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from . import models as m
from . import test_semester_grades


class OperationsLoad(TransactionTestCase):
    def setUp(self):
        if connection.vendor != "sqlite" or connection.creation.is_in_memory_db(
            connection.settings_dict["NAME"]
        ):
            self.skipTest("Requires separate SQLite file for concurrent transactions.")
        case = self.case = test_semester_grades.SemesterGradeTests()
        case.setUp()
        case.attempt.trang_thai_diem_danh = "CoMat"
        case.prepare_result()

    def parallel(self, request):
        barrier = Barrier(4)

        def worker(i):
            client = APIClient()
            client.force_authenticate(self.case.leader)
            try:
                barrier.wait(timeout=15)
                start = perf_counter()
                result = request(client)
                return result.status_code, round((perf_counter() - start) * 1000, 1)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=4) as pool:
            return list(pool.map(worker, range(4)))

    def test_close_race(self):
        case = self.case
        data = {
            "year": "2099-2100",
            "term": "1",
            "action": "close",
            "note": "test",
            "password": "test-only",
            "version": case.dashboard()["version"],
        }
        results = self.parallel(
            lambda client: client.post(case.semester, data, format="json")
        )
        print("Concurrent close (HTTP, ms)", results, flush=True)
        self.assertEqual(sorted(r[0] for r in results), [200, 409, 409, 409])
        self.assertEqual(m.SemesterArchive.objects.count(), 1)

    def test_report(self):
        case = self.case
        students = [
            m.SinhVien(pk=f"S{i}", ho_ten=f"Test {i}", ma_quy_che_dao_tao="TT56/2026")
            for i in range(999)
        ]
        m.SinhVien.objects.bulk_create(students)
        m.LopHocPhanSinhVien.objects.bulk_create(
            [m.LopHocPhanSinhVien(lop_hp_id="L", sinh_vien=s) for s in students]
        )
        m.DanhSachThiSinh.objects.bulk_create(
            [
                m.DanhSachThiSinh(
                    lich_thi_id=case.attempt.lich_thi_id,
                    sinh_vien=s,
                    sbd=s.pk,
                    trang_thai_diem_danh="CoMat",
                    diem_cuoi_cung=7,
                )
                for s in students
            ]
        )
        m.DiemThanhPhan.objects.bulk_create(
            [
                m.DiemThanhPhan(lop_hp_id="L", sinh_vien=s, cau_hinh=case.cfg, diem=8)
                for s in students
            ]
        )
        base = case.version.snapshot
        totals = m.BangDiemHocPhan.objects.bulk_create(
            [
                m.BangDiemHocPhan(
                    lop_hp_id="L",
                    sinh_vien=s,
                    diem_tong_ket=base["score"],
                    xep_loai_diem=base["grade"],
                    ma_quy_che_dao_tao=base["rule"],
                    chi_tiet_tinh_diem=base["detail"],
                    trang_thai="DaDuyet",
                    nguoi_tong_hop=case.teacher,
                    nguoi_duyet=case.leader,
                )
                for s in students
            ]
        )
        m.GradeVersion.objects.bulk_create(
            [
                m.GradeVersion(total=t, snapshot=base, event="test", actor=case.leader)
                for t in totals
            ]
        )
        with CaptureQueriesContext(connection) as queries:
            start = perf_counter()
            report = case.dashboard()
            elapsed = round((perf_counter() - start) * 1000, 1)
        self.assertEqual(report["stats"]["passed"], 1000)
        self.assertEqual(report["blocks"], [])
        self.assertLess(len(queries), 40)
        print("Dashboard 1000, queries, ms", len(queries), elapsed, flush=True)
        results = self.parallel(
            lambda client: client.get(case.semester, {"year": "2099-2100", "term": "1"})
        )
        print("Concurrent dashboard (HTTP, ms)", results, flush=True)
        self.assertEqual([r[0] for r in results], [200] * 4)
