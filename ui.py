import threading
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QThreadPool, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QGuiApplication, QIcon
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QFileDialog, QFormLayout, QGroupBox,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMainWindow, QMenu, QMessageBox,
    QPlainTextEdit, QProgressBar, QProgressDialog, QPushButton, QScrollArea, QSpinBox, QSplitter,
    QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget,
)

import updater
from config import Settings
from transcribe import MEDIA_EXT
from utils import extract_urls, open_folder
from version import APP_TITLE, VERSION
from workers import KIND_LABEL, Job, JobRunner, Signals, make_job

COL_ID, COL_KIND, COL_URL, COL_STATUS, COL_PROGRESS, COL_DETAIL = range(6)

STYLE = """
QWidget { font-family: 'Segoe UI', Tahoma; font-size: 10pt; }
QMainWindow, QTabWidget::pane { background: #f6f8fb; }
QPushButton { background: #ffffff; border: 1px solid #cfd8e3; border-radius: 6px; padding: 6px 14px; }
QPushButton:hover { background: #eef4fb; }
QPushButton#primary { background: #1f6fb2; color: white; border: none; font-weight: bold; padding: 8px 22px; }
QPushButton#primary:hover { background: #185a91; }
QPlainTextEdit, QLineEdit, QSpinBox, QComboBox { background: white; border: 1px solid #cfd8e3; border-radius: 6px; padding: 4px; }
QTableWidget { background: white; border: 1px solid #dde3ea; gridline-color: #eef1f5; }
QHeaderView::section { background: #eef2f7; border: none; padding: 6px; font-weight: bold; }
QProgressBar { border: 1px solid #cfd8e3; border-radius: 4px; text-align: center; background: #f1f4f8; height: 16px; }
QProgressBar::chunk { background: #2e9d5b; border-radius: 3px; }
QGroupBox { font-weight: bold; border: 1px solid #dde3ea; border-radius: 8px; margin-top: 12px; padding: 10px; background: white; }
QGroupBox::title { subcontrol-origin: margin; subcontrol-position: top left; padding: 0 10px; }
"""


class _UpdateSignal(QObject):
    found = Signal(dict)


class MainWindow(QMainWindow):
    def __init__(self, icon: QIcon | None = None):
        super().__init__()
        self.settings = Settings.load()
        self.jobs: dict[int, Job] = {}
        self.rows: dict[int, int] = {}
        self.next_id = 1
        self.sig = Signals()
        self.sig.progress.connect(self._on_progress)
        self.sig.status.connect(self._on_status)
        self.sig.finished.connect(self._on_finished)
        self.sig.log.connect(self._log)
        self.pool = QThreadPool()
        self.pool.setMaxThreadCount(max(1, self.settings.max_parallel))
        self.ad_pool = QThreadPool()       # one browser at a time
        self.ad_pool.setMaxThreadCount(1)
        self._upd = _UpdateSignal()
        self._upd.found.connect(self._offer_update)
        self._last_clip = ""

        self.setWindowTitle(f"{APP_TITLE}  —  {VERSION}")
        if icon:
            self.setWindowIcon(icon)
        self.resize(1100, 720)
        self.setLayoutDirection(Qt.RightToLeft)
        self.setAcceptDrops(True)
        self.setStyleSheet(STYLE)

        tabs = QTabWidget()
        tabs.addTab(self._build_downloads_tab(), "التحميلات")
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setWidget(self._build_settings_tab())
        tabs.addTab(scroll, "الإعدادات")
        self.tabs = tabs

        self.log_box = QPlainTextEdit(readOnly=True)
        self.log_box.setMaximumBlockCount(2000)
        self.log_box.setPlaceholderText("السجل…")
        split = QSplitter(Qt.Vertical)
        split.addWidget(tabs)
        split.addWidget(self.log_box)
        split.setSizes([560, 140])
        self.setCentralWidget(split)
        self.statusBar().showMessage("جاهز")

        QGuiApplication.clipboard().dataChanged.connect(self._on_clipboard)
        if self.settings.check_updates:
            QTimer.singleShot(3000, lambda: self._check_updates(silent=True))

    # ------------------------------------------------------------ UI build
    def _build_downloads_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)

        self.links = QPlainTextEdit()
        self.links.setPlaceholderText(
            "الصق اللينكات هنا، كلهم مرة واحدة (فيسبوك، إنستجرام، يوتيوب، تيك توك، "
            "مكتبة الإعلانات، أو أي لينك ملف)…"
        )
        self.links.setMaximumHeight(130)
        lay.addWidget(self.links)

        row = QHBoxLayout()
        start = QPushButton("ابدأ التحميل")
        start.setObjectName("primary")
        start.clicked.connect(self.start_from_box)
        paste = QPushButton("لصق من الحافظة")
        paste.clicked.connect(self._paste_clipboard)
        files = QPushButton("فرّغ ملفات من الجهاز…")
        files.clicked.connect(self._pick_files_to_transcribe)
        ai = QPushButton("حلّل بيدج محمّلة…")
        ai.clicked.connect(self._pick_page_to_analyze)
        self.chk_tr = QCheckBox("فرّغ الصوت لنص عربي بعد التحميل")
        self.chk_tr.setChecked(self.settings.auto_transcribe)
        self.chk_tr.toggled.connect(lambda v: self._set("auto_transcribe", v))
        self.chk_ai = QCheckBox("حلّل إعلانات المنافسين بالذكاء الاصطناعي")
        self.chk_ai.setChecked(self.settings.auto_analyze)
        self.chk_ai.setToolTip("بعد تحميل مكتبة الإعلانات: تفريغ الفيديوهات + تحليل كل إعلان + تقرير تنافسي")
        self.chk_ai.toggled.connect(lambda v: self._set("auto_analyze", v))
        self.count_lbl = QLabel("")
        self.links.textChanged.connect(self._update_count)
        for b in (start, paste, files, ai):
            row.addWidget(b)
        row.addWidget(self.chk_tr)
        row.addWidget(self.chk_ai)
        row.addStretch()
        row.addWidget(self.count_lbl)
        lay.addLayout(row)

        t = QTableWidget(0, 6)
        t.setHorizontalHeaderLabels(["#", "النوع", "الرابط / الملف", "الحالة", "التقدم", "التفاصيل"])
        t.verticalHeader().setVisible(False)
        t.setSelectionBehavior(QAbstractItemView.SelectRows)
        t.setEditTriggers(QAbstractItemView.NoEditTriggers)
        h = t.horizontalHeader()
        h.setSectionResizeMode(COL_URL, QHeaderView.Stretch)
        for c, wdt in ((COL_ID, 40), (COL_KIND, 100), (COL_STATUS, 190), (COL_PROGRESS, 140),
                       (COL_DETAIL, 190)):
            t.setColumnWidth(c, wdt)
        t.setContextMenuPolicy(Qt.CustomContextMenu)
        t.customContextMenuRequested.connect(self._table_menu)
        t.doubleClicked.connect(lambda _: self._open_selected())
        self.table = t
        lay.addWidget(t)

        row2 = QHBoxLayout()
        for text, fn in (("فتح الفولدر", self._open_selected),
                         ("إلغاء المحدد", self._cancel_selected),
                         ("إعادة المحاولة", self._retry_selected),
                         ("مسح المكتمل", self._clear_done),
                         ("فولدر التحميلات", lambda: self._open_path(self.settings.download_dir))):
            b = QPushButton(text)
            b.clicked.connect(fn)
            row2.addWidget(b)
        row2.addStretch()
        lay.addLayout(row2)
        return w

    def _build_settings_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        s = self.settings

        g1 = QGroupBox("التحميل")
        f1 = QFormLayout(g1)
        self.dir_edit = QLineEdit(s.download_dir)
        self.dir_edit.editingFinished.connect(lambda: self._set("download_dir", self.dir_edit.text()))
        browse = QPushButton("تغيير…")
        browse.clicked.connect(self._pick_dir)
        d = QHBoxLayout()
        d.addWidget(self.dir_edit)
        d.addWidget(browse)
        f1.addRow("فولدر التحميل:", d)
        par = QSpinBox(minimum=1, maximum=10, value=s.max_parallel)
        par.valueChanged.connect(self._set_parallel)
        f1.addRow("تحميلات في نفس الوقت:", par)
        seg = QSpinBox(minimum=1, maximum=32, value=s.segments)
        seg.valueChanged.connect(lambda v: self._set("segments", v))
        f1.addRow("أجزاء الملف الواحد (تسريع):", seg)
        q = QComboBox()
        q.addItem("أعلى جودة", "best")
        q.addItem("1080p", "1080")
        q.addItem("720p (أصغر)", "720")
        q.addItem("صوت بس MP3", "audio")
        q.setCurrentIndex(max(0, q.findData(s.video_quality)))
        q.currentIndexChanged.connect(lambda _: self._set("video_quality", q.currentData()))
        f1.addRow("جودة الفيديو:", q)
        clip = QCheckBox("التقط اللينكات اللي بتنسخها تلقائياً")
        clip.setChecked(s.watch_clipboard)
        clip.toggled.connect(lambda v: self._set("watch_clipboard", v))
        f1.addRow("", clip)
        lay.addWidget(g1)

        g2 = QGroupBox("مكتبة إعلانات Meta")
        f2 = QFormLayout(g2)
        mx = QSpinBox(minimum=1, maximum=5000, value=s.ad_max_ads)
        mx.valueChanged.connect(lambda v: self._set("ad_max_ads", v))
        f2.addRow("أقصى عدد إعلانات للينك:", mx)
        show = QCheckBox("إظهار المتصفح (لو فيسبوك طلب تسجيل دخول، سجّل مرة واحدة بس)")
        show.setChecked(s.ad_show_browser)
        show.toggled.connect(lambda v: self._set("ad_show_browser", v))
        f2.addRow("", show)
        lay.addWidget(g2)

        g3 = QGroupBox("تفريغ الصوت (Groq)")
        f3 = QFormLayout(g3)
        key = QLineEdit(s.groq_api_key)
        key.setEchoMode(QLineEdit.Password)
        key.setLayoutDirection(Qt.LeftToRight)
        key.setPlaceholderText("gsk_…")
        key.editingFinished.connect(lambda: self._set("groq_api_key", key.text().strip()))
        f3.addRow("مفتاح Groq:", key)
        f3.addRow("", QLabel('<a href="https://console.groq.com/keys">خد مفتاح مجاني من هنا</a>',
                             openExternalLinks=True))
        m = QComboBox()
        m.addItem("whisper-large-v3 (الأدق للعربي)", "whisper-large-v3")
        m.addItem("whisper-large-v3-turbo (أسرع وأرخص)", "whisper-large-v3-turbo")
        m.setCurrentIndex(max(0, m.findData(s.groq_model)))
        m.currentIndexChanged.connect(lambda _: self._set("groq_model", m.currentData()))
        f3.addRow("الموديل:", m)
        lay.addWidget(g3)

        g5 = QGroupBox("التحليل بالذكاء الاصطناعي")
        f5 = QFormLayout(g5)
        mdl = QComboBox()
        mdl.setEditable(True)
        mdl.addItems(["openai/gpt-oss-120b", "openai/gpt-oss-20b"])
        mdl.setCurrentText(s.llm_model)
        mdl.setLayoutDirection(Qt.LeftToRight)
        mdl.currentTextChanged.connect(lambda v: self._set("llm_model", v.strip()))
        f5.addRow("الموديل:", mdl)
        bsz = QSpinBox(minimum=1, maximum=20, value=s.llm_batch)
        bsz.valueChanged.connect(lambda v: self._set("llm_batch", v))
        f5.addRow("إعلانات في كل طلب:", bsz)
        url = QLineEdit(s.llm_base_url)
        url.setLayoutDirection(Qt.LeftToRight)
        url.editingFinished.connect(lambda: self._set("llm_base_url", url.text().strip()))
        f5.addRow("رابط الـ API (متقدم):", url)
        lk = QLineEdit(s.llm_api_key)
        lk.setEchoMode(QLineEdit.Password)
        lk.setLayoutDirection(Qt.LeftToRight)
        lk.setPlaceholderText("فاضي = هيستخدم مفتاح Groq اللي فوق")
        lk.editingFinished.connect(lambda: self._set("llm_api_key", lk.text().strip()))
        f5.addRow("مفتاح مختلف (اختياري):", lk)
        lay.addWidget(g5)

        g6 = QGroupBox("بيانات نشاطك (عشان التقرير يقولك تستفيد إزاي من المنافس)")
        f6 = QFormLayout(g6)
        bn = QLineEdit(s.business_name)
        bn.setPlaceholderText("مثال: سلسبيل لفلاتر المياه")
        bn.editingFinished.connect(lambda: self._set("business_name", bn.text().strip()))
        f6.addRow("اسم النشاط:", bn)
        bs = QPlainTextEdit(s.business_strengths)
        bs.setPlaceholderText("مميزاتك الحقيقية، سطر لكل ميزة. مثال:\nضمان سنتين مكتوب\n"
                              "تركيب مجاني\nتقسيط بمقدم بسيط\nصيانة دورية")
        bs.setMaximumHeight(110)
        bs.textChanged.connect(lambda: self._set("business_strengths", bs.toPlainText().strip()))
        f6.addRow("مميزاتك:", bs)
        bp = QPlainTextEdit(s.business_products)
        bp.setPlaceholderText("منتجاتك وأسعارك الحقيقية، سطر لكل منتج. مثال:\n"
                              "فلتر 7 مراحل — 4,500 كاش أو مقدم 500 وقسط 350\nشمعات غيار — 150")
        bp.setMaximumHeight(110)
        bp.textChanged.connect(lambda: self._set("business_products", bp.toPlainText().strip()))
        f6.addRow("المنتجات والأسعار:", bp)
        seg = QLineEdit(s.business_segment)
        seg.setPlaceholderText("مثال: أسر في أسيوط والمراكز، دخل متوسط، بيفضلوا التقسيط")
        seg.editingFinished.connect(lambda: self._set("business_segment", seg.text().strip()))
        f6.addRow("شريحة العملاء:", seg)
        lay.addWidget(g6)

        g4 = QGroupBox("التحديثات")
        f4 = QHBoxLayout(g4)
        upd = QCheckBox("دوّر على تحديثات أول ما البرنامج يفتح")
        upd.setChecked(s.check_updates)
        upd.toggled.connect(lambda v: self._set("check_updates", v))
        now = QPushButton("دوّر دلوقتي")
        now.clicked.connect(lambda: self._check_updates(silent=False))
        f4.addWidget(upd)
        f4.addStretch()
        f4.addWidget(QLabel(f"النسخة الحالية: {VERSION}"))
        f4.addWidget(now)
        lay.addWidget(g4)
        lay.addStretch()
        return w

    # ------------------------------------------------------------ settings
    def _set(self, key, value):
        setattr(self.settings, key, value)
        self.settings.save()

    def _set_parallel(self, v):
        self._set("max_parallel", v)
        self.pool.setMaxThreadCount(v)

    def _pick_dir(self):
        d = QFileDialog.getExistingDirectory(self, "اختار فولدر التحميل", self.settings.download_dir)
        if d:
            self.dir_edit.setText(d)
            self._set("download_dir", d)

    # ------------------------------------------------------------ adding jobs
    def _update_count(self):
        n = len(extract_urls(self.links.toPlainText()))
        self.count_lbl.setText(f"{n} لينك" if n else "")

    def _paste_clipboard(self):
        text = QGuiApplication.clipboard().text()
        cur = self.links.toPlainText().strip()
        self.links.setPlainText((cur + "\n" + text).strip() if cur else text)

    def _on_clipboard(self):
        if not self.settings.watch_clipboard:
            return
        text = QGuiApplication.clipboard().text()
        if not text or text == self._last_clip:
            return
        self._last_clip = text
        box = self.links.toPlainText()
        new = [u for u in extract_urls(text) if u not in box]
        if new:
            self.links.setPlainText((box.strip() + "\n" + "\n".join(new)).strip())
            self.statusBar().showMessage(f"اتلقط {len(new)} لينك من الحافظة — دوس «ابدأ التحميل»", 6000)

    def start_from_box(self):
        urls = extract_urls(self.links.toPlainText())
        if not urls:
            QMessageBox.information(self, APP_TITLE, "مفيش لينكات صالحة في الخانة.")
            return
        active = {j.url for j in self.jobs.values() if j.state in ("queued", "running")}
        added = 0
        for u in urls:
            if u in active:
                continue
            self._add_job(make_job(self._new_id(), u, self.chk_tr.isChecked(),
                                   self.chk_ai.isChecked()))
            added += 1
        self.links.clear()
        self.statusBar().showMessage(f"اتضاف {added} تحميل", 4000)

    def _pick_files_to_transcribe(self):
        exts = " ".join(f"*{e}" for e in sorted(MEDIA_EXT))
        files, _ = QFileDialog.getOpenFileNames(self, "اختار فيديوهات أو ملفات صوت",
                                                self.settings.download_dir, f"Media ({exts})")
        self._add_transcribe_files(files)

    def _pick_page_to_analyze(self):
        start = Path(self.settings.download_dir) / "Ad Library"
        d = QFileDialog.getExistingDirectory(
            self, "اختار فولدر بيدج (أو فولدر Ad Library كله)",
            str(start if start.exists() else self.settings.download_dir))
        if d:
            self._add_job(Job(self._new_id(), d, "analyze"))

    def _add_transcribe_files(self, files):
        for f in files:
            if Path(f).suffix.lower() in MEDIA_EXT:
                self._add_job(Job(self._new_id(), str(f), "transcribe"))

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls() or e.mimeData().hasText():
            e.acceptProposedAction()

    def dropEvent(self, e):
        md = e.mimeData()
        local = [u.toLocalFile() for u in md.urls() if u.isLocalFile()]
        if local:
            self._add_transcribe_files(local)
        web = [u.toString() for u in md.urls() if not u.isLocalFile()]
        text = "\n".join(web) or (md.text() if not local else "")
        if text:
            self.links.appendPlainText(text)

    def _new_id(self):
        i = self.next_id
        self.next_id += 1
        return i

    def _add_job(self, job: Job):
        self.jobs[job.id] = job
        r = self.table.rowCount()
        self.table.insertRow(r)
        self.rows[job.id] = r
        label = Path(job.url).name if job.kind in ("transcribe", "analyze") else job.url
        for col, val in ((COL_ID, str(job.id)), (COL_KIND, KIND_LABEL[job.kind]),
                         (COL_URL, label), (COL_STATUS, job.status), (COL_DETAIL, "")):
            item = QTableWidgetItem(val)
            if col == COL_URL:
                item.setToolTip(job.url)
                item.setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            self.table.setItem(r, col, item)
        bar = QProgressBar()
        bar.setRange(0, 100)
        bar.setValue(0)
        self.table.setCellWidget(r, COL_PROGRESS, bar)
        self._submit(job)

    def _submit(self, job: Job):
        runner = JobRunner(job, self.settings, self.sig)
        (self.ad_pool if job.kind in ("adlibrary", "analyze") else self.pool).start(runner)

    # ------------------------------------------------------------ job updates
    def _row(self, job_id):
        return self.rows.get(job_id)

    def _on_progress(self, job_id, pct, detail):
        r = self._row(job_id)
        if r is None:
            return
        bar = self.table.cellWidget(r, COL_PROGRESS)
        if pct < 0:
            bar.setRange(0, 0)
        else:
            bar.setRange(0, 100)
            bar.setValue(pct)
        self.table.item(r, COL_DETAIL).setText(detail)

    def _on_status(self, job_id, text):
        job = self.jobs.get(job_id)
        r = self._row(job_id)
        if job is None or r is None:
            return
        job.status = text
        self.table.item(r, COL_STATUS).setText(text)
        self.table.item(r, COL_STATUS).setToolTip(text)
        self.table.item(r, COL_KIND).setText(KIND_LABEL.get(job.kind, job.kind))

    def _on_finished(self, job_id, ok, outputs):
        job = self.jobs.get(job_id)
        r = self._row(job_id)
        if job is None or r is None:
            return
        bar = self.table.cellWidget(r, COL_PROGRESS)
        bar.setRange(0, 100)
        job.state = "done" if ok else ("cancelled" if job.status == "اتلغى" else "failed")
        if ok:
            job.status = "تم ✓"
            job.outputs = [Path(p) for p in outputs]
            bar.setValue(100)
            self.table.item(r, COL_STATUS).setText(job.status)
            names = ", ".join(Path(p).name for p in outputs[:2])
            self.table.item(r, COL_DETAIL).setText(names)
            self._log(f"[{job_id}] خلص: {names}")
            reports = [p for p in job.outputs if p.suffix == ".html"]
            if reports:
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(reports[0])))
        pending = sum(1 for j in self.jobs.values() if j.state in ("queued", "running"))
        self.statusBar().showMessage(f"فاضل {pending}" if pending else "كل التحميلات خلصت", 5000)

    def _log(self, msg):
        self.log_box.appendPlainText(msg)

    # ------------------------------------------------------------ table actions
    def _selected_jobs(self) -> list[Job]:
        ids = {int(self.table.item(i.row(), COL_ID).text()) for i in self.table.selectedIndexes()}
        return [self.jobs[i] for i in sorted(ids) if i in self.jobs]

    def _open_path(self, p):
        Path(p).mkdir(parents=True, exist_ok=True) if not Path(p).exists() else None
        open_folder(p)

    def _open_selected(self):
        for j in self._selected_jobs()[:1]:
            if j.outputs:
                open_folder(j.outputs[0])
            elif j.kind in ("transcribe", "analyze"):
                open_folder(j.url)

    def _cancel_selected(self):
        for j in self._selected_jobs():
            j.cancel.set()

    def _retry_selected(self):
        for j in self._selected_jobs():
            if j.state in ("failed", "cancelled"):
                j.cancel = threading.Event()
                j.state = "queued"
                j.status = "في الانتظار"
                self._on_status(j.id, j.status)
                self._submit(j)

    def _clear_done(self):
        for jid in [i for i, j in self.jobs.items() if j.state == "done"]:
            self.table.removeRow(self.rows[jid])
            del self.jobs[jid]
            del self.rows[jid]
        self.rows = {int(self.table.item(r, COL_ID).text()): r for r in range(self.table.rowCount())}

    def _table_menu(self, pos):
        jobs = self._selected_jobs()
        if not jobs:
            return
        m = QMenu(self)
        m.addAction("فتح الفولدر", self._open_selected)
        m.addAction("نسخ اللينك", lambda: QGuiApplication.clipboard().setText(
            "\n".join(j.url for j in jobs)))
        m.addAction("إعادة المحاولة", self._retry_selected)
        m.addAction("إلغاء", self._cancel_selected)
        reps = [p for j in jobs for p in j.outputs if p.suffix == ".html"]
        if reps:
            m.addAction("افتح تقرير التحليل",
                        lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(reps[0]))))
        vids = [p for j in jobs for p in j.outputs if p.suffix.lower() in MEDIA_EXT]
        if vids:
            m.addAction("فرّغ الصوت لنص", lambda: self._add_transcribe_files([str(v) for v in vids]))
        m.exec(self.table.viewport().mapToGlobal(pos))

    # ------------------------------------------------------------ updates
    def _check_updates(self, silent=True):
        def work():
            try:
                info = updater.check_latest()
            except Exception:
                info = None
            if info:
                self._upd.found.emit(info)
            elif not silent:
                self._upd.found.emit({})
        threading.Thread(target=work, daemon=True).start()

    def _offer_update(self, info: dict):
        if not info:
            msg = ("إنت على آخر نسخة ✓" if VERSION != "dev"
                   else "دي نسخة تجريبية من الكود، التحديث التلقائي بيشتغل في النسخة المبنية بس.")
            QMessageBox.information(self, APP_TITLE, msg)
            return
        busy = any(j.state in ("queued", "running") for j in self.jobs.values())
        text = f"نسخة جديدة متاحة: {info['version']}\n\n{info['notes'][:600]}"
        if busy:
            text += "\n\nفي تحميلات شغالة، التحديث هيقفل البرنامج."
        res = QMessageBox.question(self, "تحديث جديد", text + "\n\nتحدّث دلوقتي؟")
        if res != QMessageBox.Yes:
            return
        dlg = QProgressDialog("بيحمّل التحديث…", None, 0, 100, self)
        dlg.setWindowModality(Qt.WindowModal)
        dlg.show()
        try:
            def prog(d, t):
                dlg.setValue(int(d * 100 / t) if t else 0)
                QGuiApplication.processEvents()
            updater.download_and_install(info, prog)
        except Exception as e:
            dlg.close()
            QMessageBox.warning(self, APP_TITLE, f"التحديث فشل: {e}")
            return
        for j in self.jobs.values():
            j.cancel.set()
        QGuiApplication.quit()

    def closeEvent(self, e):
        busy = [j for j in self.jobs.values() if j.state in ("queued", "running")]
        if busy and QMessageBox.question(
                self, APP_TITLE, f"في {len(busy)} تحميل شغال. تقفل؟ (تقدر تكمّلهم بعدين من نفس اللينك)"
        ) != QMessageBox.Yes:
            e.ignore()
            return
        for j in self.jobs.values():
            j.cancel.set()
        e.accept()
