"""圖片轉檔小工具（Windows 10/11）。

一個視窗、兩個分頁：
  - 檔案轉檔（ConverterApp）：輸入 WebP/PNG/JPG/BMP/GIF/TIFF，輸出 JPG/PNG/WEBP，可調品質、可改名。
  - 資料夾批次（folder_app.FolderApp）：資料夾內圖片就地轉 JPG，原圖移到資源回收桶。
啟動：python app.py
需要：Pillow、tkinterdnd2、send2trash（見 requirements.txt）
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from tkinter import (
    BOTH,
    END,
    HORIZONTAL,
    BooleanVar,
    Listbox,
    StringVar,
    Tk,
    filedialog,
    messagebox,
)
from tkinter import ttk

from converter import INPUT_EXTS, OUTPUT_FORMATS, convert_batch, target_extension
from folder_app import FolderApp
from rename_ops import external_conflicts, plan_renames, rename_in_place
from taskbar import TaskbarProgress

# 拖曳功能靠 tkinterdnd2；沒裝的話程式仍可用「加入檔案」按鈕運作。
try:
    from tkinterdnd2 import DND_FILES, TkinterDnD

    _DND_OK = True
except ImportError:  # pragma: no cover - 取決於執行環境是否安裝
    _DND_OK = False

# 次要/提示文字用的柔和灰
_MUTED = "#777777"


def _config_path(name: str = "config.json") -> Path:
    """設定檔位置：跟程式放在同一個資料夾（webp2jpg/config.json）。

    注意 --onefile 打包後 __file__ 會指到暫存解壓區，所以要判斷是否被凍結：
    - 打包後（sys.frozen）用 exe 真正所在的資料夾（sys.executable）
    - 原始碼執行則用 app.py 所在資料夾
    """
    if getattr(sys, "frozen", False):
        base = Path(sys.executable).parent
    else:
        base = Path(__file__).resolve().parent
    return base / name


class ConverterApp:
    """「檔案轉檔」分頁。建在 parent（分頁 frame）裡；視窗與設定檔由 main 管理。"""

    def __init__(self, root: Tk, parent, settings: dict, taskbar, on_busy):
        self.root = root
        self.on_busy = on_busy  # on_busy(True/False)：處理中鎖住/解鎖分頁切換
        self.files: list[Path] = []

        # 讀回上次的設定（由 main 傳入）
        self.output_dir = StringVar(value=settings.get("output_dir", ""))
        self.quality = self._clamp_quality(settings.get("quality", 90))
        self.use_source_dir = BooleanVar(value=bool(settings.get("use_source_dir", False)))
        fmt = str(settings.get("target_format", "JPG")).upper()
        self.target_format = StringVar(value=fmt if fmt in OUTPUT_FORMATS else "JPG")
        self.convert_on = BooleanVar(value=bool(settings.get("convert_on", True)))
        self.rename_on = BooleanVar(value=bool(settings.get("rename_on", False)))
        start = str(settings.get("rename_start", "1"))
        valid_start = start.isascii() and start.isdigit() and 1 <= len(start) <= 4
        self.rename_start = StringVar(value=start if valid_start else "1")

        self.taskbar = taskbar  # 工作列圖示進度（兩個分頁共用一個）
        self._build_ui(parent)

    # ---------- UI 佈局 ----------

    def _setup_style(self):
        # 沿用系統原生主題（可調的元件看起來就明顯可調），只做少量間距與字重調整。
        style = ttk.Style()
        style.configure("TButton", padding=5)
        style.configure("Muted.TLabel", foreground=_MUTED)
        style.configure("Ok.TLabel", foreground="#1a7f37", font=("", 10, "bold"))
        style.configure("Err.TLabel", foreground="#b00020", font=("", 10, "bold"))
        style.configure("TLabelframe.Label", font=("", 10, "bold"))
        style.configure("Go.TButton", padding=8, font=("", 10, "bold"))

    def _build_ui(self, parent):
        self._setup_style()
        outer = ttk.Frame(parent, padding=14)
        outer.pack(fill=BOTH, expand=True)

        self._build_source_section(outer)
        self._build_output_section(outer)
        self._build_naming_section(outer)
        self._build_run_section(outer)

        # 依載入的設定套用初始啟用/停用狀態
        self._on_toggle_convert()  # 內含 _on_toggle_default 與 _on_format_change
        self._on_toggle_rename()

    def _build_source_section(self, parent):
        """區塊 1：來源圖片清單與加入/移除按鈕。"""
        box = ttk.LabelFrame(parent, text=" 來源圖片 ", padding=12)
        box.pack(fill=BOTH, expand=True)

        hint = "把圖片拖進下面的清單，或按「加入檔案」" if _DND_OK \
            else "（未安裝 tkinterdnd2，請按「加入檔案」）"
        ttk.Label(box, text=hint, style="Muted.TLabel").pack(anchor="w", pady=(0, 8))

        list_frame = ttk.Frame(box)
        list_frame.pack(fill=BOTH, expand=True)
        self.listbox = Listbox(
            list_frame, selectmode="extended", height=7,
            activestyle="none", highlightthickness=1, relief="flat",
        )
        self.listbox.pack(side="left", fill=BOTH, expand=True)
        scroll = ttk.Scrollbar(list_frame, command=self.listbox.yview)
        scroll.pack(side="right", fill="y")
        self.listbox.config(yscrollcommand=scroll.set)
        if _DND_OK:
            self.listbox.drop_target_register(DND_FILES)
            self.listbox.dnd_bind("<<Drop>>", self._on_drop)

        btn_row = ttk.Frame(box)
        btn_row.pack(fill="x", pady=(10, 0))
        ttk.Button(btn_row, text="加入檔案", command=self._add_files).pack(side="left")
        ttk.Button(btn_row, text="移除選取", command=self._remove_selected).pack(side="left", padx=6)
        ttk.Button(btn_row, text="移除全部", command=self._clear).pack(side="left")

    def _build_output_section(self, parent):
        """區塊 2：轉檔開關（LabelFrame 標題＝勾選框）；勾了才套用格式/位置/品質。"""
        box = ttk.LabelFrame(parent, padding=12)
        conv_check = ttk.Checkbutton(
            box, text=" 轉檔（轉成指定格式）",
            variable=self.convert_on, command=self._on_toggle_convert,
        )
        box.configure(labelwidget=conv_check)
        box.pack(fill="x", pady=(14, 0))
        box.columnconfigure(1, weight=1)

        ttk.Label(box, text="輸出格式").grid(row=0, column=0, sticky="w", pady=5)
        self.fmt_combo = ttk.Combobox(
            box, textvariable=self.target_format, state="readonly",
            values=list(OUTPUT_FORMATS.keys()), width=10,
        )
        self.fmt_combo.grid(row=0, column=1, columnspan=2, sticky="w", padx=8, pady=5)
        self.fmt_combo.bind("<<ComboboxSelected>>", lambda e: self._on_format_change())

        ttk.Label(box, text="輸出位置").grid(row=1, column=0, sticky="w", pady=5)
        self.out_entry = ttk.Entry(box, textvariable=self.output_dir)
        self.out_entry.grid(row=1, column=1, sticky="ew", padx=8, pady=5)
        self.out_btn = ttk.Button(box, text="選擇…", width=8, command=self._choose_output)
        self.out_btn.grid(row=1, column=2, sticky="e", pady=5)

        self.default_check = ttk.Checkbutton(
            box, text="輸出到與來源檔相同的資料夾",
            variable=self.use_source_dir, command=self._on_toggle_default,
        )
        self.default_check.grid(row=2, column=1, columnspan=2, sticky="w", padx=8)

        ttk.Separator(box, orient=HORIZONTAL).grid(
            row=3, column=0, columnspan=3, sticky="ew", pady=12
        )

        self.q_title = ttk.Label(box, text="品質")
        self.q_title.grid(row=4, column=0, sticky="w", pady=5)
        q_frame = ttk.Frame(box)
        q_frame.grid(row=4, column=1, columnspan=2, sticky="ew", padx=8, pady=5)
        self.q_scale = ttk.Scale(
            q_frame, from_=1, to=100, orient=HORIZONTAL, command=self._on_quality
        )
        self.q_scale.pack(side="left", fill="x", expand=True)
        self.q_label = ttk.Label(q_frame, text=str(self.quality), width=5, anchor="e")
        self.q_label.pack(side="right", padx=(8, 0))
        # q_label 建好後才設定滑桿值：set() 會觸發 _on_quality，需要 q_label 已存在
        self.q_scale.set(self.quality)

    def _build_naming_section(self, parent):
        """區塊 3：重新命名開關（LabelFrame 標題＝勾選框）；勾了才套用流水號。"""
        box = ttk.LabelFrame(parent, padding=12)
        rename_check = ttk.Checkbutton(
            box, text=" 重新命名（流水號）",
            variable=self.rename_on, command=self._on_toggle_rename,
        )
        box.configure(labelwidget=rename_check)
        box.pack(fill="x", pady=(14, 0))

        row = ttk.Frame(box)
        row.pack(fill="x")
        ttk.Label(row, text="起始數字").pack(side="left")
        vcmd = (self.root.register(self._validate_start_digit), "%P")
        self.rename_start_entry = ttk.Entry(
            row, textvariable=self.rename_start, width=5,
            validate="key", validatecommand=vcmd, justify="center",
        )
        self.rename_start_entry.pack(side="left", padx=(8, 0))

        # 預覽放在下一行，避免太長擠壓
        self.rename_preview = ttk.Label(box, style="Muted.TLabel")
        self.rename_preview.pack(anchor="w", pady=(8, 0))
        self.rename_start.trace_add("write", lambda *_: self._update_rename_preview())

    def _build_run_section(self, parent):
        """區塊 3：進度條、狀態列與主要動作按鈕。"""
        box = ttk.Frame(parent)
        box.pack(fill="x", pady=(14, 0))
        self.progress = ttk.Progressbar(box, mode="determinate")
        self.progress.pack(fill="x")
        self.status = StringVar(value="準備就緒")
        self.status_label = ttk.Label(box, textvariable=self.status, style="Muted.TLabel")
        self.status_label.pack(anchor="w", pady=(6, 10))
        self.convert_btn = ttk.Button(
            box, text="開始轉檔", command=self._start_convert, style="Go.TButton"
        )
        self.convert_btn.pack(fill="x")

    def _set_status(self, msg, kind="info"):
        """更新狀態列文字與顏色。kind: info(灰) / ok(綠) / error(紅)。"""
        self.status.set(msg)
        style = {"ok": "Ok.TLabel", "error": "Err.TLabel"}.get(kind, "Muted.TLabel")
        self.status_label.config(style=style)

    def _bring_to_front(self):
        """把視窗帶到所有應用程式最上層（轉檔完成時提醒使用者）。"""
        try:
            self.root.deiconify()  # 若被最小化則還原
            self.root.lift()
            self.root.attributes("-topmost", True)
            # 短暫置頂把視窗拉到前景，隨即取消，避免變成永久最上層
            self.root.after(600, lambda: self.root.attributes("-topmost", False))
            self.root.focus_force()
        except Exception:  # noqa: BLE001 - 帶到前景失敗不影響轉檔結果
            pass

    # ---------- 事件處理 ----------
    def _on_drop(self, event):
        # DnD 回傳的路徑字串可能含大括號（路徑有空白時），用 splitlist 正確拆解
        paths = self.root.tk.splitlist(event.data)
        self._add_paths(paths)

    def _add_files(self):
        pattern = " ".join(f"*{e}" for e in sorted(INPUT_EXTS))
        paths = filedialog.askopenfilenames(
            title="選擇圖片",
            filetypes=[("圖片", pattern), ("所有檔案", "*.*")],
        )
        self._add_paths(paths)

    def _add_paths(self, paths):
        self.progress.config(value=0)  # 加入新檔＝開新一批，重置上一批的完成進度
        added = skipped = 0
        for p in paths:
            path = Path(p)
            if path.suffix.lower() not in INPUT_EXTS:
                skipped += 1  # 不支援的格式略過
                continue
            if path not in self.files:
                self.files.append(path)
                self.listbox.insert(END, str(path))
                added += 1
        if added or skipped:
            msg = f"已加入 {added} 個檔案，共 {len(self.files)} 個"
            if skipped:
                msg += f"（略過 {skipped} 個不支援的格式）"
            self._set_status(msg)

    def _remove_selected(self):
        for idx in reversed(self.listbox.curselection()):
            self.listbox.delete(idx)
            del self.files[idx]
        self.progress.config(value=0)  # 清單一有變動，舊的轉檔進度就失效
        self._set_status(f"清單剩 {len(self.files)} 個檔案")

    def _clear(self):
        self.listbox.delete(0, END)
        self.files.clear()
        self.progress.config(value=0)
        self._set_status("清單已清空")

    def _choose_output(self):
        d = filedialog.askdirectory(title="選擇輸出資料夾")
        if d:
            self.output_dir.set(d)

    def _on_toggle_convert(self):
        # 「轉檔」開關：勾了才啟用整個輸出設定區；沒勾則全部停用。
        on = self.convert_on.get()
        self.fmt_combo.config(state="readonly" if on else "disabled")
        self.default_check.config(state="normal" if on else "disabled")
        self._on_toggle_default()   # 依 convert_on + 預設 更新輸出路徑欄位
        self._on_format_change()    # 依 convert_on + 格式 更新品質滑桿
        self._update_action_button()

    def _update_action_button(self):
        # 按鈕文字依模式：有轉檔→開始轉檔；只改名→開始改名
        if self.convert_on.get():
            text = "開始轉檔"
        elif self.rename_on.get():
            text = "開始改名"
        else:
            text = "開始"
        self.convert_btn.config(text=text)

    def _on_toggle_default(self):
        # 沒勾轉檔就整個停用；有勾轉檔時，勾「預設」才停用輸出路徑欄位。
        if not self.convert_on.get():
            state = "disabled"
        else:
            state = "disabled" if self.use_source_dir.get() else "normal"
        self.out_entry.config(state=state)
        self.out_btn.config(state=state)

    def _on_format_change(self):
        # 沒勾轉檔則品質停用；PNG 無損也停用。
        lossy = OUTPUT_FORMATS[self.target_format.get()]["lossy"]
        q_on = self.convert_on.get() and lossy
        self.q_scale.config(state="normal" if q_on else "disabled")
        if not self.convert_on.get():
            self.q_label.config(text="—")
        else:
            self.q_label.config(text=str(self.quality) if lossy else "無損")
        self._update_rename_preview()  # 輸出副檔名可能改變，預覽要跟著更新

    @staticmethod
    def _validate_start_digit(proposed: str) -> bool:
        # 起始數字只允許空字串，或 1-4 位的阿拉伯數字 0-9
        return proposed == "" or (
            len(proposed) <= 4 and proposed.isascii() and proposed.isdigit()
        )

    def _on_toggle_rename(self):
        state = "normal" if self.rename_on.get() else "disabled"
        self.rename_start_entry.config(state=state)
        self._update_rename_preview()
        self._update_action_button()

    def _update_rename_preview(self):
        if not self.rename_on.get():
            self.rename_preview.config(text="")
            return
        if self.convert_on.get():
            # 有轉檔：檔名會用輸出格式的副檔名
            ext = self._current_ext()
            sample = "、".join(self._rename_number(i) + ext for i in range(3))
            self.rename_preview.config(text=f"→ {sample} …")
        else:
            # 純改名：保留各自原副檔名，預覽只顯示號碼
            nums = "、".join(self._rename_number(i) for i in range(3))
            self.rename_preview.config(text=f"→ {nums} …（保留原副檔名）")

    def _on_quality(self, value):
        self.quality = int(float(value))
        self.q_label.config(text=str(self.quality))

    # ---------- 執行（依開關分派）----------
    def _start_convert(self):
        if not self.files:
            messagebox.showwarning("沒有檔案", "請先加入至少一張圖片")
            return
        if not self.convert_on.get() and not self.rename_on.get():
            messagebox.showwarning("沒有動作", "請至少勾選「轉檔」或「重新命名」")
            return
        if self.convert_on.get():
            self._start_convert_job()  # 轉檔（可含流水號改名）
        else:
            self._start_rename_job()   # 純就地改名（不轉檔）

    def _start_convert_job(self):
        # 勾了「預設」就輸出到各來源檔旁邊（out_dir=None），否則要求選路徑
        if self.use_source_dir.get():
            out_dir = None
        else:
            out = self.output_dir.get().strip()
            if not out:
                messagebox.showwarning("沒有輸出位置", "請先選擇輸出資料夾，或勾選「預設」")
                return
            out_dir = Path(out)

        target = self.target_format.get()

        # 每個檔案的輸出檔名（重新命名模式=流水號，否則沿用原檔名），與 files 等長。
        files = list(self.files)
        stems = self._output_stems(files)
        jobs = list(zip(files, stems))  # [(src, out_stem), ...]

        # 開工前先掃描同名檔，讓使用者決定覆蓋/略過/取消（在主執行緒問，避免
        # 轉檔背景執行緒開對話框造成的同步問題）
        jobs = self._resolve_conflicts(jobs, out_dir)
        if jobs is None:
            self._set_status("已取消")
            return  # 使用者取消
        skipped = len(self.files) - len(jobs)
        if not jobs:
            messagebox.showinfo("沒有要轉的檔案", "同名檔案都被略過了，沒有需要轉檔的項目。")
            self._set_status(f"已取消（略過 {skipped} 個）")
            return

        files_to_convert = [src for src, _ in jobs]
        out_stems = [stem for _, stem in jobs]

        self.convert_btn.config(state="disabled")
        self.on_busy(True)
        self.progress.config(value=0, maximum=len(jobs))
        self._set_status("轉檔中…")

        # 轉檔放到背景執行緒，避免 UI 卡住
        threading.Thread(
            target=self._run_convert,
            args=(files_to_convert, out_stems, out_dir, target, self.quality, skipped),
            daemon=True,
        ).start()

    def _start_rename_job(self):
        """純就地改名（不轉檔）：把清單檔案改成流水號，保留各自副檔名。"""
        files = list(self.files)
        stems = self._output_stems(files)  # rename_on 為 True，回傳流水號
        plan = plan_renames(files, stems)

        # 外部佔用檢查：目標名已被「非本批」的檔佔用 → 改名會覆蓋別的圖檔
        conflicts = external_conflicts(plan)
        skipped = 0
        if conflicts:
            names = "\n".join(
                f"{Path(s).name} → {Path(t).name}" for s, t in conflicts[: self._MAX_SHOW]
            )
            if len(conflicts) > self._MAX_SHOW:
                names += f"\n…（還有 {len(conflicts) - self._MAX_SHOW} 個）"
            go = messagebox.askyesno(
                "目標檔名已被佔用",
                f"有 {len(conflicts)} 個目標檔名已被其他檔案佔用，改名會覆蓋它們。\n\n"
                f"{names}\n\n要略過這些、只改其餘的嗎？（選「否」＝取消）",
            )
            if not go:
                self._set_status("已取消")
                return
            conflict_srcs = {Path(s) for s, _ in conflicts}
            plan = [(s, t) for s, t in plan if Path(s) not in conflict_srcs]
            skipped = len(conflict_srcs)
            if not plan:
                messagebox.showinfo("沒有要改名的檔案", "都被略過了，沒有需要改名的項目。")
                self._set_status(f"已取消（略過 {skipped} 個）")
                return

        # 破壞性確認（會直接改到原檔）
        if not messagebox.askyesno(
            "確認就地改名（會改到原檔）",
            f"即將把 {len(plan)} 個檔案就地改成流水號（保留原副檔名）。\n"
            "此動作會直接改變原始檔名，確定要繼續嗎？",
            icon="warning", default="no",
        ):
            self._set_status("已取消")
            return

        self.convert_btn.config(state="disabled")
        self.on_busy(True)
        self.progress.config(value=0, maximum=len(plan))
        self._set_status("改名中…")
        threading.Thread(
            target=self._run_rename, args=(plan, skipped), daemon=True
        ).start()

    def _run_rename(self, plan, skipped):
        def on_item(i, total, src):
            self.root.after(0, lambda: self._on_rename_progress(i, total, src))

        successes, failures = rename_in_place(plan, on_item=on_item)
        self.root.after(0, lambda: self._finish_rename(successes, failures, skipped))

    def _on_rename_progress(self, i, total, src):
        self.progress.config(value=i)
        self.taskbar.set(i, total)
        self._set_status(f"改名中… ({i}/{total}) {Path(src).name}")

    def _finish_rename(self, successes, failures, skipped):
        self.convert_btn.config(state="normal")
        self.on_busy(False)
        self.taskbar.clear()
        self._drop_from_list([src for src, _ in successes])  # 成功的從清單移除

        msg = f"完成！改名 {len(successes)} 個"
        if skipped:
            msg += f"，略過 {skipped} 個"
        if failures:
            self.progress.config(value=0)
            msg += f"，失敗 {len(failures)} 個（保留在清單）"
            detail = "\n".join(f"{Path(s).name}: {err}" for s, err in failures)
            messagebox.showerror(
                "部分檔案改名失敗",
                f"以下 {len(failures)} 個檔案改名失敗，已保留在清單中：\n\n{detail}",
            )
            self._set_status(msg, kind="error")
        else:
            self.progress.config(value=self.progress.cget("maximum"))
            self._set_status("✓ " + msg, kind="ok")
        self._bring_to_front()

    def _rename_number(self, i: int) -> str:
        """第 i 個流水號字串。補零寬度＝使用者輸入的字串長度：
        使用者自己補幾個 0 就補幾位，沒補就不補（"1"→1,2,3；"001"→001,002）。"""
        text = self.rename_start.get() or "0"
        return f"{int(text) + i:0{len(text)}d}"

    def _output_stems(self, files) -> list[str]:
        """依目前設定算出每個檔案的輸出檔名（不含副檔名）。"""
        if self.rename_on.get():
            return [self._rename_number(i) for i in range(len(files))]
        return [Path(f).stem for f in files]

    # 對話框衝突清單最多顯示幾筆，避免視窗爆長
    _MAX_SHOW = 10

    def _current_ext(self) -> str:
        """目前選定輸出格式的副檔名（例如 '.jpg'）。"""
        return target_extension(self.target_format.get())

    def _target_of(self, src, stem, out_dir) -> Path:
        # 完整輸出路徑（用目前選定的輸出格式副檔名）。
        # out_dir 為 None（預設模式）時輸出到來源檔旁邊。
        parent = Path(src).parent if out_dir is None else Path(out_dir)
        return parent / (stem + self._current_ext())

    def _resolve_conflicts(self, jobs, out_dir):
        """輸入/回傳 [(src, out_stem), ...]；使用者取消則回傳 None。

        以「完整輸出路徑」判斷衝突，兩種情況都會跳警告：
          A. 批次內部多個來源會輸出到同一路徑（彼此覆蓋）
          B. 輸出路徑已存在同名檔
        """
        jobs = self._resolve_duplicate_names(jobs, out_dir)
        if jobs is None:
            return None  # 使用者在 A 取消
        return self._resolve_existing_files(jobs, out_dir)

    def _resolve_duplicate_names(self, jobs, out_dir):
        """A：處理批次內部同名（多個來源 -> 同一輸出路徑）。"""
        groups: dict[str, list] = {}
        for src, stem in jobs:
            groups.setdefault(str(self._target_of(src, stem, out_dir)), []).append(src)
        dups = {key: srcs for key, srcs in groups.items() if len(srcs) > 1}
        if not dups:
            return jobs

        lines = []
        for key, srcs in list(dups.items())[: self._MAX_SHOW]:
            shown = "\n".join(f"    {Path(x)}" for x in srcs)
            lines.append(f"{Path(key).name}：\n{shown}")
        detail = "\n".join(lines)
        if len(dups) > self._MAX_SHOW:
            detail += f"\n…（還有 {len(dups) - self._MAX_SHOW} 組）"

        answer = messagebox.askyesnocancel(
            "檔名重複",
            f"有 {len(dups)} 組來源檔會輸出成相同檔名、彼此覆蓋：\n\n{detail}\n\n"
            "要如何處理？\n\n"
            "［是］每個名稱只轉第一個　　［否］這些全部略過　　［取消］不轉檔",
        )
        if answer is None:
            return None
        if answer is True:
            # 每個輸出路徑只留第一個出現的工作項（保持原順序）
            seen = set()
            kept = []
            for src, stem in jobs:
                key = str(self._target_of(src, stem, out_dir))
                if key not in seen:
                    seen.add(key)
                    kept.append((src, stem))
            return kept
        # 否：把所有牽涉重複的工作項整組拿掉，只留輸出路徑唯一的
        return [
            (src, stem)
            for src, stem in jobs
            if len(groups[str(self._target_of(src, stem, out_dir))]) == 1
        ]

    def _resolve_existing_files(self, jobs, out_dir):
        """B：處理與已存在檔案的同名衝突（用完整輸出路徑判斷）。"""
        conflicts = [
            (src, stem) for src, stem in jobs if self._target_of(src, stem, out_dir).exists()
        ]
        if not conflicts:
            return jobs

        names = "\n".join(
            self._target_of(src, stem, out_dir).name for src, stem in conflicts[: self._MAX_SHOW]
        )
        if len(conflicts) > self._MAX_SHOW:
            names += f"\n…（還有 {len(conflicts) - self._MAX_SHOW} 個）"

        answer = messagebox.askyesnocancel(
            "檔案已存在",
            f"輸出位置已有 {len(conflicts)} 個同名檔案：\n\n{names}\n\n"
            "要覆蓋這些檔案嗎？\n\n"
            "［是］覆蓋　　［否］略過這些檔案　　［取消］不轉檔",
        )
        if answer is None:
            return None  # 取消
        if answer is False:
            conflict_set = set(conflicts)
            return [job for job in jobs if job not in conflict_set]  # 略過
        return jobs  # 覆蓋

    def _run_convert(self, files, out_stems, out_dir, target, quality, skipped=0):
        def progress(i, total, src, result):
            # 從背景執行緒安全更新 UI
            self.root.after(0, lambda: self._update_progress(i, total, src))

        successes, failures = convert_batch(
            files, out_dir, target=target, quality=quality,
            out_stems=out_stems, on_progress=progress,
        )
        # 算出「成功轉檔的來源檔」（失敗的要留在清單上）
        failed_srcs = {src for src, _ in failures}
        succeeded_srcs = [f for f in files if f not in failed_srcs]
        self.root.after(
            0, lambda: self._finish(successes, failures, skipped, succeeded_srcs)
        )

    def _update_progress(self, i, total, src):
        self.progress.config(value=i)
        self.taskbar.set(i, total)  # 同步工作列圖示進度
        self._set_status(f"轉檔中… ({i}/{total}) {Path(src).name}")

    def _finish(self, successes, failures, skipped, succeeded_srcs):
        self.convert_btn.config(state="normal")
        self.on_busy(False)
        # 成功的從清單移除（全部成功時清單即清空）；失敗的留在清單上供檢視/重試
        self._drop_from_list(succeeded_srcs)
        self.taskbar.clear()  # 移除工作列進度條

        msg = f"完成！成功 {len(successes)} 個"
        if skipped:
            msg += f"，略過 {skipped} 個"
        if failures:
            self.progress.config(value=0)  # 有失敗：清空進度條
            msg += f"，失敗 {len(failures)} 個（保留在清單）"
            detail = "\n".join(f"{Path(s).name}: {err}" for s, err in failures)
            messagebox.showerror(
                "部分檔案轉檔失敗",
                f"以下 {len(failures)} 個檔案轉檔失敗，已保留在清單中：\n\n{detail}",
            )
            self._set_status(msg, kind="error")
        else:
            # 全部成功：進度條保持滿格，配綠色訊息更直覺（不跳視窗）
            self.progress.config(value=self.progress.cget("maximum"))
            self._set_status("✓ " + msg, kind="ok")

        self._bring_to_front()  # 轉檔完成，把視窗帶到最上層提醒使用者

    def _drop_from_list(self, sources):
        """把成功轉檔的來源檔從清單移除，其餘（失敗/略過）保留原順序。"""
        drop = set(sources)
        keep = [f for f in self.files if f not in drop]
        if len(keep) == len(self.files):
            return  # 沒有要移除的
        self.files = keep
        self.listbox.delete(0, END)
        for f in keep:
            self.listbox.insert(END, str(f))

    # ---------- 設定的載入/儲存 ----------
    @staticmethod
    def _clamp_quality(value) -> int:
        # 設定檔可能被手動改壞，讀進來一律夾回合法範圍
        try:
            return max(1, min(100, int(value)))
        except (TypeError, ValueError):
            return 90

    def settings(self) -> dict:
        """目前設定，供 main 在關閉時寫回 config.json。"""
        return {
            "output_dir": self.output_dir.get().strip(),
            "quality": self.quality,
            "use_source_dir": self.use_source_dir.get(),
            "target_format": self.target_format.get(),
            "convert_on": self.convert_on.get(),
            "rename_on": self.rename_on.get(),
            "rename_start": self.rename_start.get() or "1",
        }


def _load_settings() -> dict:
    # 設定檔不存在或壞掉都不該讓程式開不起來，靜默退回預設
    try:
        with open(_config_path(), encoding="utf-8") as f:
            data = json.load(f)
        data = data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        data = {}
    if "folder_quality" not in data:
        # 合併前資料夾工具用獨立的 folder_config.json；第一次啟動沿用其品質
        try:
            with open(_config_path("folder_config.json"), encoding="utf-8") as f:
                old = json.load(f)
            if isinstance(old, dict) and "quality" in old:
                data["folder_quality"] = old["quality"]
        except (OSError, json.JSONDecodeError):
            pass
    return data


def _save_settings(data: dict):
    path = _config_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except OSError as exc:
        # 存不起來不影響使用，但要讓使用者知道（Rule 12：失敗要浮出來）
        print(f"[warn] 無法儲存設定到 {path}: {exc}")


def _center_window(root, w: int, h: int):
    # 讓視窗開在螢幕正中央（只設大小時，系統預設常把視窗擺到偏左上）。
    root.update_idletasks()
    x = max(0, (root.winfo_screenwidth() - w) // 2)
    y = max(0, (root.winfo_screenheight() - h) // 2)
    root.geometry(f"{w}x{h}+{x}+{y}")


def main():
    root = TkinterDnD.Tk() if _DND_OK else Tk()
    root.title("圖片轉檔小工具")
    root.minsize(520, 820)
    _center_window(root, 600, 840)

    settings = _load_settings()
    taskbar = TaskbarProgress(root)  # 工作列圖示進度（Windows；其他平台 no-op）

    notebook = ttk.Notebook(root)
    notebook.pack(fill=BOTH, expand=True)

    def set_busy(busy: bool):
        # 處理中鎖住其他分頁：工作列進度條只有一條，兩邊同時跑會互相覆蓋
        current = notebook.index("current")
        for i in range(notebook.index("end")):
            if i != current:
                notebook.tab(i, state="disabled" if busy else "normal")

    file_tab = ttk.Frame(notebook)
    folder_tab = ttk.Frame(notebook)
    notebook.add(file_tab, text=" 檔案轉檔 ")
    notebook.add(folder_tab, text=" 資料夾批次 ")
    converter = ConverterApp(root, file_tab, settings, taskbar, set_busy)
    folder = FolderApp(root, folder_tab, settings, taskbar, set_busy)

    def on_close():
        # 關閉視窗時把兩個分頁的設定一起存回 config.json
        _save_settings({**converter.settings(), **folder.settings()})
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.mainloop()


if __name__ == "__main__":
    main()
