"""Run separately with python manage.py test khaothi_app.phase4_edge --settings=khaothi_project.browser_test_settings"""

import os
import tempfile
from pathlib import Path

from django.conf import settings
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import Client
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.edge.service import Service
from selenium.webdriver.support.ui import Select, WebDriverWait

from khaothi_app import test_exam_integration
from khaothi_app.models import DanhSachThiSinh


class PortalBrowserTests(StaticLiveServerTestCase):
    def test_portals_and_reports(self):
        self._exercise_portals(layout=True)

    def test_portals_and_paper_handover(self):
        self._exercise_portals(layout=False)

    def test_operations(self):
        self._exercise_portals(layout=False, operations=True)

    def test_component_grades(self):
        self._exercise_portals(layout=False, components=True)

    def test_component_import_and_unlock(self):
        self._exercise_portals(layout=False, components=True, excel=True)

    def test_admission_review(self):
        self._exercise_portals(layout=False, components=True, admission=True)

    def _exercise_portals(self, *, layout, components=False, excel=False, admission=False, operations=False):
        case = test_exam_integration.ExamIntegrationTests()
        case.setUp()
        from khaothi_app.models import (
            CatalogConflict,
            DiemThi,
            GiangVien,
            Khoa,
            MaPhach,
            NhanVien,
            PhanCongChamThi,
            PhanCongCoiThi,
            PhieuGiaoNhan,
            TuiPhach,
            User,
        )

        case.tkt.set_password("phase4-test-only")
        case.tkt.save(update_fields=["password"])
        schedule_id = case.schedule(case.shift).data["ma_lich_thi"]
        k = Khoa.objects.create(ma_khoa="K", ten_khoa="K")
        conflict = CatalogConflict.objects.create(
            catalog="khoa", external_id="MIS-K", revision=1, fingerprint="a"*64,
            proposed={"ma_khoa":"K", "ten_khoa":"Khoa MIS"}, issue="Khác tên khoa",
        )
        case.hp.khoa = k
        case.hp.save()
        staff = User.objects.create_user("faculty", role="dvcm")
        NhanVien.objects.create(user=staff, khoa=k, ma_nhan_vien="N", ho_ten="Staff")
        for i in range(3):
            g = User.objects.create_user("grader" + str(i), role="gv")
            gv = GiangVien.objects.create(
                user=g, khoa=k, ma_giang_vien="G" + str(i), ho_ten="GV"
            )
            if i < 2:
                PhanCongCoiThi.objects.create(
                    lich_thi_id=schedule_id, can_bo=gv, vai_tro=f"CBCT {i+1}",
                    is_confirmed=(i == 0), actual_hours="1.25",
                )
            bag = TuiPhach.objects.create(
                ma_tui="T" + str(i),
                hoc_phan=case.hp,
                ky_thi_id=case.exam,
                trang_thai="DangCham",
                so_luong_bai=1,
            )
            PhanCongChamThi.objects.create(
                tui_phach=bag, giang_vien=gv, vai_tro="Cán bộ chấm thi 1"
            )
        if operations:
            from django.utils import timezone
            from datetime import timedelta
            from .models import CauHinhThoiGianDotThi
            CauHinhThoiGianDotThi.objects.create(nam_hoc="2099-2100",hoc_ky="1",dot_thi="1",
                tg_nhap_diem_tp=timezone.now()+timedelta(hours=3))
        if components:
            from khaothi_app.models import CauHinhDiemHocPhan, LichSuDiemThanhPhan
            case.course.giang_vien = gv
            case.course.save()
            case.student.ma_quy_che_dao_tao = "TT56/2026"
            case.student.save()
            col = CauHinhDiemHocPhan.objects.create(
                hoc_phan=case.hp, ten_cot_diem="Giữa kỳ", trong_so=40,
                ma_quy_che_dao_tao="TT56/2026", hinh_thuc_xep_loai="TheoMuc"
            )
            CauHinhDiemHocPhan.objects.create(
                hoc_phan=case.hp, ten_cot_diem="Cuối kỳ", trong_so=60, loai_diem="CuoiKy",
                ma_quy_che_dao_tao="TT56/2026", hinh_thuc_xep_loai="TheoMuc"
            )
            if excel:
                col.trong_so=20
                col.save()
                CauHinhDiemHocPhan.objects.create(
                    hoc_phan=case.hp,ten_cot_diem="Bài tập",trong_so=20,
                    ma_quy_che_dao_tao="TT56/2026",hinh_thuc_xep_loai="TheoMuc"
                )
            from django.utils import timezone
            DanhSachThiSinh.objects.update(diem_cuoi_cung=7, ngay_hoi_phach=timezone.now(), trang_thai_diem_danh="CoMat")
        mp = MaPhach.objects.create(
            ma_phach="P", tui_phach=bag, thi_sinh=DanhSachThiSinh.objects.get()
        )
        DiemThi.objects.create(ma_phach=mp, can_bo=gv, lan_cham=1, diem=0)
        phieu = PhieuGiaoNhan.objects.create(
            ma_phieu="F",
            nguoi_giao=staff,
            nguoi_nhan=g,
            loai_phieu="DVCM_TO_GV",
            trang_thai="DaHoanTat",
        )
        phieu.chi_tiet.create(tui_phach=bag)
        secretary, leader, admin = [
            User.objects.create_user(role, role=role)
            for role in ("tkct", "ldp", "cvht")
        ]
        User.objects.create_user("tkt2", role="tkt")
        if components:
            leader.set_password("test-only")
            leader.save()
        sessions = {}
        for user in (case.tkt, secretary, staff, g, leader, admin):
            client = Client()
            client.force_login(user)
            sessions[user.pk] = client.cookies[settings.SESSION_COOKIE_NAME].value
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            options = webdriver.EdgeOptions()
            for arg in [
                "--headless=new",
                "--disable-background-networking",
                "--no-first-run",
                "--window-size=1440,1000",
                "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost",
                "--user-data-dir=" + folder,
            ]:
                options.add_argument(arg)
            cached = next(
                (Path.home() / ".cache/selenium/msedgedriver").rglob(
                    "msedgedriver.exe"
                ),
                None,
            )
            service = Service(
                executable_path=os.getenv("MSEDGEDRIVER")
                or (str(cached) if cached else None)
            )
            with webdriver.Edge(options=options, service=service) as d:
                downloads = Path(folder) / "reports"
                downloads.mkdir()
                d.execute_cdp_cmd("Browser.setDownloadBehavior", {
                    "behavior": "allow", "downloadPath": str(downloads),
                })
                d.get(self.live_server_url + "/")
                from selenium.common.exceptions import StaleElementReferenceException

                wait = WebDriverWait(
                    d, 6, ignored_exceptions=(StaleElementReferenceException,)
                )

                def find(element_id):
                    return d.find_element(By.ID, element_id)

                try:

                    def login_as(user):
                        d.add_cookie(
                            {
                                "name": settings.SESSION_COOKIE_NAME,
                                "value": sessions[user.pk],
                                "path": "/",
                            }
                        )
                        d.get(self.live_server_url + "/" + user.role + "/")
                        if user.role == "gv":
                            wait.until(lambda _: d.execute_script("return isStateLoaded"))

                    def css(sel):
                        return d.find_element(By.CSS_SELECTOR, sel)

                    def viewport(width):
                        d.execute_cdp_cmd(
                            "Emulation.setDeviceMetricsOverride",
                            {
                                "width": width,
                                "height": 844 if width == 390 else 820,
                                "deviceScaleFactor": 1,
                                "mobile": False,
                            },
                        )
                        d.execute_script("""
                            return document.fonts.ready.then(() => new Promise(resolve =>
                                requestAnimationFrame(() => requestAnimationFrame(() => resolve(true)))));
                        """)

                    def assert_layout(label):
                        for width in (390, 1366):
                            viewport(width)
                            overflow = d.execute_script("""
                                const root = document.documentElement;
                                return root.scrollWidth - root.clientWidth;
                            """)
                            self.assertEqual(overflow, 0, f"{label} at {width}px")

                    if operations:
                        login_as(g)
                        wait.until(lambda _: find("deadline-open").text=="Thông báo (1)")
                        find("deadline-open").click()
                        wait.until(lambda _: "Nhập điểm thành phần" in find("deadline-list").text)
                        css("#deadline-list [data-action=read]").click()
                        wait.until(lambda _: find("deadline-open").text=="Thông báo (0)")
                        find("deadline-close").click()
                        login_as(admin)
                        find("deadline-open").click()
                        wait.until(lambda _: "Nhập điểm thành phần" in find("deadline-list").text)
                        css("#deadline-list input[type=text]").send_keys("Tạm dừng")
                        css("#deadline-list [data-action=pause]").click()
                        css("#vnuk-dialog button[value=ok]").click()
                        wait.until(lambda _: d.find_elements(By.CSS_SELECTOR,"[data-action=resume]"))
                        find("deadline-close").click()
                        d.execute_script("navigate('view-home')")
                        css("#ops-panel summary").click()
                        wait.until(lambda _: "ReminderAPI" in find("ops-rows").text)
                        assert_layout("operations")
                        login_as(g)
                        find("deadline-open").click()
                        wait.until(lambda _: "Chưa có mốc" in find("deadline-list").text)
                        return
                    if admission:
                        from khaothi_app.models import ComponentSheet, DiemThanhPhan, EligibilityReview
                        ComponentSheet.objects.create(course=case.course,sealed_at=timezone.now(),sealed_by=g)
                        DiemThanhPhan.objects.create(lop_hp=case.course,cau_hinh=col,sinh_vien=case.student,diem=4)
                        def open_admission(actor,view):
                            login_as(actor)
                            d.execute_script("navigate(arguments[0])",view)
                            css("#admission-panel > summary").click()
                            wait.until(lambda _:len(Select(find("admission-class")).options)>1)
                            Select(find("admission-class")).select_by_value(case.course.pk)
                            wait.until(lambda _:find("admission-body").is_displayed())
                        def confirm_admission(password=False):
                            wait.until(lambda _:find("vnuk-dialog").is_displayed())
                            if password:
                                css("#vnuk-dialog input").send_keys("test-only")
                            css("#vnuk-dialog button[value=ok]").click()
                        open_admission(admin,"view-cau-hinh")
                        css("#admission-config input").send_keys("5")
                        find("admission-basis").send_keys("Test criteria")
                        find("admission-configure").click()
                        confirm_admission()
                        wait.until(lambda _: "Phiên bản #" in find("admission-info").text)
                        open_admission(case.tkt,"view-ky-thi")
                        self.assertIn("Không đủ điều kiện",find("admission-rows").text)
                        Select(css("#admission-rows select")).select_by_value("true")
                        css("#admission-rows input").send_keys("Documented exception")
                        assert_layout("admission review")
                        find("admission-submit").click()
                        confirm_admission()
                        wait.until(lambda _: "Chờ phê duyệt" in find("admission-info").text)
                        open_admission(leader,"view-bang-diem-hp")
                        self.assertIn("Documented exception",find("admission-rows").text)
                        find("admission-note").send_keys("Approved")
                        find("admission-approve").click()
                        confirm_admission(True)
                        wait.until(lambda _: "Đã chốt" in find("admission-info").text)
                        record=EligibilityReview.objects.get()
                        self.assertTrue(record.roster[0]["result"])
                        self.assertFalse(record.roster[0]["auto"])
                        Select(find("admission-history")).select_by_value(str(record.pk))
                        wait.until(lambda _: "chỉ đọc" in find("admission-warning").text)
                        return
                    if components:
                        login_as(g)
                        find("nav-btn-diem-thanh-phan").click()
                        wait.until(lambda _: len(Select(find("tp-lop-hp")).options) > 1)
                        Select(find("tp-lop-hp")).select_by_value(case.course.pk)
                        wait.until(lambda _: find("tp-cau-hinh").is_enabled())
                        if excel:
                            from openpyxl import load_workbook
                            from khaothi_app.models import DiemThanhPhan
                            find("tp-export").click()
                            path=downloads/"diem-thanh-phan.xlsx"
                            wait.until(lambda _: path.is_file())
                            workbook=load_workbook(path)
                            workbook["Diem"]["C2"]=0
                            workbook["Diem"]["D2"]=8
                            modified=downloads/"modified.xlsx"
                            workbook.save(modified)
                            find("tp-file").send_keys(str(modified))
                            wait.until(lambda _: "2 ô thay đổi" in find("tp-notice").text)
                            self.assertFalse(DiemThanhPhan.objects.exists())
                            find("tp-save").click()
                            wait.until(lambda _: len(d.find_elements(By.CSS_SELECTOR,"#tp-students details"))==2)
                            self.assertEqual(DiemThanhPhan.objects.count(),2)
                            find("tp-seal").click()
                            css("#vnuk-dialog button[value=ok]").click()
                            wait.until(lambda _: find("tp-request").is_displayed())
                            find("tp-request").click()
                            find("tp-reason").send_keys("Correct first mark")
                            css("#tp-unlock button:last-child").click()
                            wait.until(lambda _: "Chờ duyệt" in find("tp-status").text)
                            login_as(leader)
                            d.execute_script("navigate('view-bang-diem-hp')")
                            wait.until(lambda _: "1 chờ duyệt" in find("component-count").text)
                            css("#component-reviews summary").click()
                            css("#component-requests textarea").send_keys("Verified")
                            css("#component-requests button:last-child").click()
                            css("#vnuk-dialog input").send_keys("test-only")
                            css("#vnuk-dialog button[value=ok]").click()
                            wait.until(lambda _: "0 chờ duyệt" in find("component-count").text)
                            login_as(g)
                            find("nav-btn-diem-thanh-phan").click()
                            wait.until(lambda _: len(Select(find("tp-lop-hp")).options)>1)
                            Select(find("tp-lop-hp")).select_by_value(case.course.pk)
                            wait.until(lambda _: find("tp-save").is_enabled())
                            css("[data-tp-score]").clear()
                            css("[data-tp-score]").send_keys("6")
                            find("tp-save").click()
                            wait.until(lambda _: "Lịch sử (2)" in find("tp-students").text)
                            self.assertEqual(DiemThanhPhan.objects.get(cau_hinh=col).diem,6)
                            return
                        Select(find("tp-cau-hinh")).select_by_value(str(col.pk))
                        wait.until(lambda _: find("tp-save").is_enabled())
                        css("[data-tp-score]").send_keys("0")
                        find("tp-draft").click()
                        wait.until(lambda _: find("tp-discard").is_displayed())
                        self.assertFalse(LichSuDiemThanhPhan.objects.exists())
                        self.assertEqual(css("[data-tp-score]").get_property("value"), "0")
                        find("tp-save").click()
                        wait.until(lambda _: "Lịch sử (1)" in find("tp-students").text)
                        self.assertEqual(css("[data-tp-score]").get_property("value"), "0")
                        css("[data-tp-score]").clear()
                        css("[data-tp-score]").send_keys("8")
                        find("tp-save").click()
                        wait.until(lambda _: "Lịch sử (2)" in find("tp-students").text)
                        css("#tp-students summary").click()
                        self.assertIn("0 → 8", find("tp-students").text)
                        self.assertEqual(LichSuDiemThanhPhan.objects.count(), 2)
                        assert_layout("component grades")
                        find("tp-seal").click()
                        wait.until(lambda _: find("vnuk-dialog").is_displayed())
                        css("#vnuk-dialog button[value=ok]").click()
                        wait.until(lambda _: find("tp-submit").is_enabled())
                        self.assertFalse(css("[data-tp-score]").is_enabled())
                        find("tp-submit").click()
                        wait.until(lambda _: "Chờ duyệt" in find("tp-students").text)
                        login_as(leader)
                        d.execute_script("navigate('view-bang-diem-hp')")
                        wait.until(lambda _: "Chờ duyệt 1" in find("grade-progress").text)
                        Select(find("grade-term")).select_by_index(1)
                        self.assertIn("7.40",find("course-grade-approvals").text)
                        wait.until(lambda _: "Còn hồ sơ" in find("semester-state").text)
                        self.assertFalse(find("semester-action").is_enabled())
                        css("[data-issues] summary").click()
                        css("[data-issues] input").send_keys("no-match")
                        self.assertEqual(css("[data-issues] ul").text,"")
                        css("[data-issues] input").clear()
                        css("[data-issues] summary").click()
                        css("#view-bang-diem-hp details:not(#component-reviews):not(#admission-panel):not(#result-panel) summary").click()
                        assert_layout("semester progress")
                        find("course-grade-password").send_keys("test-only")
                        css("#course-grade-approvals button").click()
                        wait.until(lambda _: "Đã duyệt 1/1" in find("grade-progress").text)
                        login_as(g)
                        find("nav-btn-diem-thanh-phan").click()
                        css("#result-panel summary").click()
                        wait.until(lambda _: d.find_elements(By.ID, "result-value"))
                        find("result-value").send_keys("9")
                        find("result-reason").send_keys("Đối chiếu bảng gốc")
                        find("result-request").click()
                        css("#vnuk-dialog button[value=ok]").click()
                        wait.until(lambda _: "7.80" in find("result-body").text)
                        assert_layout("result request")
                        login_as(leader)
                        d.execute_script("navigate('view-bang-diem-hp')")
                        css("#result-panel summary").click()
                        for action in ("approve", "publish"):
                            wait.until(lambda _: d.find_elements(By.ID, "result-" + action))
                            find("result-" + action).click()
                            css("#vnuk-dialog input").send_keys("test-only")
                            css("#vnuk-dialog button[value=ok]").click()
                        wait.until(lambda _: "Đã công bố nội bộ" in find("result-body").text)
                        self.assertIn("Lịch sử phiên bản (3)", find("result-body").text)
                        assert_layout("result publication")
                        Select(find("grade-term")).select_by_index(1)
                        wait.until(lambda _: "Có thể đóng" in find("semester-state").text)
                        self.assertIn("100%", find("semester-data").text)
                        for message in ("Đã đóng", "Có thể đóng"):
                            find("semester-note").send_keys("Đối soát")
                            find("semester-action").click()
                            css("#vnuk-dialog input").send_keys("test-only")
                            css("#vnuk-dialog button[value=ok]").click()
                            wait.until(lambda _: message in find("semester-state").text)
                        self.assertIn("Mở lại", find("semester-data").text)
                        css("[data-archive]").click()
                        wait.until(lambda _: list(downloads.glob("HocKy-*.json")))
                        assert_layout("semester archive")
                        return
                    failures = []
                    total = 0
                    actors = (case.tkt, secretary, staff, g, None, leader, admin)
                    for actor in actors if layout else ():
                        if actor is None:
                            login_as(case.tkt)
                            d.get(self.live_server_url + "/tkcoithi/")
                        else:
                            login_as(actor)
                        views = d.execute_script(
                            "return Array.from(document.querySelectorAll('.view-section'), el=>el.id)"
                        )
                        print(actor.role if actor else "tkcoithi", views, flush=True)
                        self.assertTrue(views)
                        total += len(views)
                        self.assertEqual(
                            d.execute_script("""
      const ids = [...document.querySelectorAll('[id]')].map(el=>el.id).filter(Boolean);
      return ids.filter((id,i)=>ids.indexOf(id)!==i);
      """),
                            [],
                        )
                        for view in views:
                            d.execute_script("return navigate(arguments[0])", view)
                            wait.until(
                                lambda _, view=view: find(view).is_displayed(), view
                            )
                            self.assertEqual(
                                d.execute_script("""
                                const invalid = [];
                                for (const el of document.querySelectorAll('[onclick],[onchange],[oninput],[onsubmit]')) {
                                    for (const name of ['onclick','onchange','oninput','onsubmit']) {
                                        const code = el.getAttribute(name);
                                        if (!code) continue;
                                        const match = code.match(/^([A-Za-z_$][A-Za-z0-9_$]*)[(]/);
                                        if (!el[name] || (match && match[1] !== 'if' && typeof window[match[1]] !== 'function'))
                                            invalid.push(code);
                                    }
                                }
                                return invalid;
                            """),
                                [],
                                view,
                            )
                            assert_layout(
                                f"{actor.role if actor else 'tkcoithi'} {view}"
                            )
                        self.assertTrue(
                            d.execute_script("""
                            return typeof lucide === 'object' && document.querySelector('header svg') !== null &&
                                getComputedStyle(document.body).display === 'flex' &&
                                [...document.fonts].some(font=>font.family==='Inter' && font.status==='loaded');
                        """)
                        )
                        if actor == admin:
                            d.execute_script("return navigate('view-danh-muc')")
                            wait.until(lambda _: find("catalog-select").is_enabled())
                            Select(find("catalog-select")).select_by_value("khoa")
                            css("#catalog-mis > summary").click()
                            wait.until(lambda _: "Khoa MIS" in find("catalog-conflicts").text)
                            assert_layout("MIS conflict")
                            css("#catalog-conflicts input").send_keys("Confirmed locally")
                            css("#catalog-conflicts form button").click()
                            wait.until(lambda _: "Không có hồ sơ" in find("catalog-conflicts").text)
                            conflict.refresh_from_db()
                            self.assertEqual(conflict.handled_by_id, admin.pk)
                            self.assertEqual(conflict.status, "DISMISSED")
                            k.refresh_from_db()
                            self.assertEqual(k.ten_khoa, "K")
                            css("#catalog-mis details summary").click()
                            find("catalog-json").send_keys(
                                '{"records":[{"external_id":"E1","revision":1,'
                                '"data":{"ma_khoa":"NEW5","ten_khoa":"New"}}]}'
                            )
                            find("catalog-check").click()
                            wait.until(lambda _: "0 dòng lỗi" in find("catalog-report").text)
                            assert_layout("MIS preview")
                            Select(find("catalog-select")).select_by_value("bo-mon")
                            self.assertEqual(find("catalog-json").get_property("value"), "")
                        if actor == case.tkt:
                            from openpyxl import load_workbook
                            d.execute_script("navigateGioCoi('tong-hop')")
                            wait.until(lambda _: find("gc-warning-unconfirmed").is_displayed())
                            self.assertFalse(find("btn-export-excel").is_enabled())
                            self.assertFalse(find("btn-export-pdf").is_enabled())
                            find("gc-search-gv").send_keys("G0")
                            wait.until(lambda _: find("btn-export-excel").is_enabled())
                            self.assertEqual(find("gc-stat-total-gio").text, "1.25 giờ")
                            find("btn-export-excel").click()
                            report = downloads / "TongHopGioCoiThi_VNUK.xlsx"
                            wait.until(lambda _: report.is_file())
                            sheet = load_workbook(report).active
                            self.assertEqual(sheet.max_row, 2)
                            self.assertEqual(sheet["B2"].value, "G0")
                            self.assertEqual(sheet["H2"].value, 1.25)
                            viewport(390)
                            css(".portal-menu-toggle").click()
                            find("nav-btn-giao-nhan").click()
                            css("#dropdown-giao-nhan button:first-child").click()
                            wait.until(lambda _: find("view-nhan-bai").is_displayed())
                            self.assertFalse(css("body > nav").is_displayed())
                            viewport(1366)
                        d.execute_script("showProfileModal()")
                        wait.until(lambda _: find("profile-modal").is_displayed())
                        d.execute_script("hideProfileModal()")
                        if actor in (case.tkt, staff, g, leader):
                            d.get(self.live_server_url + "/tkt/de-thi/")
                            self.assertTrue(d.find_elements(By.TAG_NAME, "main"))
                        errors = [
                            x["message"][:205]
                            for x in d.get_log("browser")
                            if x["level"] == "SEVERE"
                            and "ERR_NAME" not in x["message"]
                            and "Tracking Prevention" not in x["message"]
                            and "favicon" not in x["message"]
                        ]
                        if errors:
                            failures.append(
                                (actor.role if actor else "tkcoithi", errors[:6])
                            )
                    if layout:
                        self.assertGreaterEqual(total, 39)
                        self.assertFalse(failures)
                        return
                    viewport(1366)
                    d.delete_all_cookies()
                    d.get(self.live_server_url + "/login/?role=tkt")
                    find("username-display").send_keys(case.tkt.username)
                    find("password").send_keys("phase4-test-only")
                    css("button[type=submit]").click()
                    wait.until(lambda _: find("tkt-proctor-link").is_displayed())
                    css("#tkt-proctor-link").click()
                    find("nav-btn-diem-danh").click()
                    wait.until(
                        lambda _: len(Select(find("attendance-exam")).options) > 1
                    )
                    Select(find("attendance-exam")).select_by_index(1)
                    css('button[onclick="loadAttendance()"]').click()
                    wait.until(lambda _: css("[data-attendance-index]").is_displayed())
                    Select(css("[data-attendance-index]")).select_by_value("CoMat")
                    find("attendance-save").click()
                    wait.until(
                        lambda _: (
                            DanhSachThiSinh.objects.get().trang_thai_diem_danh
                            == "CoMat"
                        )
                    )
                    d.refresh()
                    wait.until(
                        lambda _: len(Select(find("attendance-exam")).options) > 1
                    )
                    Select(find("attendance-exam")).select_by_index(1)
                    css('button[onclick="loadAttendance()"]').click()
                    wait.until(
                        lambda _: (
                            css("[data-attendance-index]").get_attribute("value")
                            == "CoMat"
                        )
                    )
                    find("nav-btn-home").click()
                    css("#phong-tbody button").click()
                    css("#vnuk-dialog [value=cancel]").click()
                    self.assertEqual(
                        DanhSachThiSinh.objects.get().lich_thi.trang_thai_bai_thi,
                        "ChuaNhanBai",
                    )
                    css("#phong-tbody button").click()
                    css("#vnuk-dialog [value=ok]").click()
                    wait.until(
                        lambda _: (
                            DanhSachThiSinh.objects.get().lich_thi.trang_thai_bai_thi
                            == "ChoNhanTKT"
                        )
                    )
                    css('a[href="/tkt/"]').click()
                    # The last visited tab can already be the receipt queue.
                    if find("view-nhan-bai").is_displayed():
                        wait.until(
                            lambda _: css(
                                "#tkt-list-cho-nhan-bai button"
                            ).is_displayed()
                        )
                    find("nav-btn-giao-nhan").click()
                    css("#dropdown-giao-nhan button:first-child").click()
                    wait.until(
                        lambda _: css("#tkt-list-cho-nhan-bai button").is_displayed()
                    )
                    wait.until(
                        lambda _: css("#tkt-list-cho-nhan-bai button").click() is None
                    )
                    css("#vnuk-dialog [value=ok]").click()
                    wait.until(
                        lambda _: (
                            DanhSachThiSinh.objects.get().lich_thi.trang_thai_bai_thi
                            == "DaNhanBai"
                        )
                    )
                    find("nav-btn-giao-nhan").click()
                    css("#dropdown-giao-nhan button:last-child").click()
                    wait.until(lambda _: css("#gn-list-phong-goc input").is_displayed())
                    assert find("select-pbg-user").get_attribute("value") == str(
                        secretary.pk
                    )
                    wait.until(
                        lambda _: css("#gn-list-phong-goc input").click() is None
                    )
                    css('button[onclick="handleExecuteTaoPhieuBanGiaoGoc()"]').click()
                    wait.until(
                        lambda _: (
                            not d.find_elements(
                                By.CSS_SELECTOR, "#gn-list-phong-goc input"
                            )
                        )
                    )
                    self.assertTrue(
                        PhieuGiaoNhan.objects.filter(
                            nguoi_nhan=secretary, loai_phieu="TKT_TO_TKCT"
                        ).exists()
                    )
                    print("attendance to handover OK")
                    Select(find("select-pbg-loai")).select_by_value("2")
                    assert find("select-pbg-user").get_attribute("value") == str(
                        staff.pk
                    )
                    first_receipt = PhieuGiaoNhan.objects.get(nguoi_nhan=secretary)

                    def open_received():
                        login_as(secretary)
                        find("nav-btn-giao-nhan").click()
                        css("#dropdown-giao-nhan button:first-child").click()
                        wait.until(
                            lambda _: css("#gn-list-cho-nhan button").is_displayed()
                        )
                        css("#gn-list-cho-nhan button").click()
                        wait.until(lambda _: find("gn-detail-nhan").is_displayed())

                    login_as(g)
                    find("nav-btn-giao-nhan").click()
                    css("#dropdown-giao-nhan button:first-child").click()
                    wait.until(lambda _: find("gv-gn-list-cho-nhan").text.strip())
                    self.assertNotIn(first_receipt.pk, find("view-nhan-bai").text)
                    open_received()
                    self.assertIn("1 bài", find("gn-detail-nhan-tbody").text)
                    self.assertIn(
                        case.hp.ten_hoc_phan, find("gn-detail-nhan-tbody").text
                    )
                    css("#gn-detail-actions-footer button:first-child").click()
                    reject = css(
                        '#tkct-modal-nhap-ly-do-tu-choi button[onclick="confirmTuChoiLyDoModal()"]'
                    )
                    reject.click()
                    self.assertTrue(find("tkct-tu-choi-ly-do-input").is_displayed())
                    first_receipt.refresh_from_db()
                    self.assertEqual(first_receipt.trang_thai, "ChoXacNhan")
                    reason = "Thiếu biên bản kiểm đếm"
                    find("tkct-tu-choi-ly-do-input").send_keys(reason)
                    reject.click()
                    wait.until(
                        lambda _: PhieuGiaoNhan.objects.filter(
                            pk=first_receipt.pk, trang_thai="DaHuy"
                        ).exists()
                    )
                    login_as(case.tkt)
                    find("nav-btn-giao-nhan").click()
                    css("#dropdown-giao-nhan button:last-child").click()
                    wait.until(
                        lambda _: css("#gn-lich-su-giao-tbody button").is_displayed()
                    )
                    wait.until(
                        lambda _: css("#gn-lich-su-giao-tbody button").click() is None
                    )
                    wait.until(
                        lambda _: find("gn-detail-nhan").is_displayed(),
                        "Sender cannot open history",
                    )
                    self.assertEqual(find("gn-detail-status").text, "Đã hủy")
                    self.assertIn(reason, find("gn-detail-reject-reason").text)
                    self.assertFalse(find("gn-detail-actions-footer").is_displayed())
                    css('#gn-detail-nhan button[onclick="hideGnDetailNhan()"]').click()
                    wait.until(
                        lambda _: css("#gn-list-phong-goc input").click() is None
                    )
                    css('button[onclick="handleExecuteTaoPhieuBanGiaoGoc()"]').click()
                    wait.until(
                        lambda _: PhieuGiaoNhan.objects.filter(
                            nguoi_nhan=secretary, trang_thai="ChoXacNhan"
                        ).exists()
                    )
                    open_received()
                    self.assertIn("1 bài", find("gn-detail-nhan-tbody").text)
                    self.assertFalse(find("gn-detail-reject-reason").is_displayed())
                    css("#gn-detail-actions-footer button:last-child").click()
                    wait.until(
                        lambda _: PhieuGiaoNhan.objects.filter(
                            nguoi_nhan=secretary, trang_thai="DaHoanTat"
                        ).exists()
                    )
                    d.refresh()
                    wait.until(lambda _: find("gn-list-cho-nhan").text.strip())
                    self.assertFalse(
                        d.find_elements(By.CSS_SELECTOR, "#gn-list-cho-nhan button")
                    )
                    self.assertEqual(
                        PhieuGiaoNhan.objects.filter(nguoi_nhan=secretary).count(), 2
                    )
                    print("rejection, resend and confirmation OK")
                    login_as(secretary)
                    d.execute_script("navigate('view-ban-giao-bai')")
                    wait.until(
                        lambda _: len(Select(find("select-pbg-user")).options) == 3
                    )
                    assert not find("select-pbg-user").get_attribute("value")
                    login_as(staff)
                    d.execute_script("navigate('view-ban-giao-bai')")
                    sel = "dvcm-select-pbg-user"
                    wait.until(lambda _: len(Select(find(sel)).options) == 2)
                    box = "#dvcm-gn-list-tui-kha-dung input"
                    css(box).click()
                    first = css(box).get_attribute("value")
                    Select(find(sel)).select_by_index(1)
                    assert {first, css(box).get_attribute("value")} == {"T0", "T1"}
                    assert d.execute_script("return giaoNhanSelectedIds.size") == 0
                    print("faculty filter OK")
                    login_as(g)
                    d.execute_script("navigate('view-ban-giao-bai')")
                    wait.until(
                        lambda _: (
                            find("gv-gn-receiver").get_attribute("value")
                            == str(staff.pk)
                        )
                    )
                    assert (
                        css("#gv-gn-list-tui-kha-dung input").get_attribute("value")
                        == "T2"
                    )
                    print("return with score 0 OK")
                except Exception:
                    print(
                        d.current_url, d.find_element(By.TAG_NAME, "body").text[-640:]
                    )
                    print(
                        [
                            x["message"][:250]
                            for x in d.get_log("browser")
                            if "ERR_NAME" not in x["message"]
                        ][-5:]
                    )
                    raise
