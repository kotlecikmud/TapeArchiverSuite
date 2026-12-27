from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QAbstractItemView, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
                               QDialog, QDialogButtonBox, QFormLayout,
                               QMenu, QMessageBox, QPushButton, QTreeWidget, QTreeWidgetItem,
                               QVBoxLayout, QWidget)

from ..index import (cassettes, complete_old_records, counter_text, surface, tape_summary,
                     folder_span, unplaced,
                     rename, set_removed)
from ..progress import clock
from .widgets import TapeBar, legend

COLUMNS = ["Tape / file", "Counter start", "Counter stop"]
NAME, FROM, TO = range(len(COLUMNS))


class EditDialog(QDialog):
    def __init__(self, parent, fields):
        """fields: [(key, label, text)]"""
        super().__init__(parent)
        self.setWindowTitle("Edit")
        self.resize(420, 0)
        form = QFormLayout(self)
        self.boxes = {}
        for key, label, text in fields:
            self.boxes[key] = QLineEdit(str(text))
            form.addRow(label, self.boxes[key])
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def values(self):
        return {key: box.text().strip() for key, box in self.boxes.items()}


def _number(text):
    return float(text.lstrip("≈").replace(",", "."))


def _facts(*pairs):
    return "  ·  ".join(f"{name} {value}" if name else str(value)
                       for name, value in pairs if value not in (None, ""))


class ArchiveTab(QWidget):
    changed = Signal()      # counters were entered: the tape curves moved

    def __init__(self, catalog, library):
        super().__init__()
        self.catalog, self.library = catalog, library
        self.rows = []          # what each tree item stands for
        self.search = QLineEdit()
        self.search.setPlaceholderText("Find a file…")
        self.search.textChanged.connect(lambda _: self.refresh())
        self.tree = QTreeWidget()
        self.tree.setColumnCount(len(COLUMNS))
        self.tree.setHeaderLabels(COLUMNS)
        header = self.tree.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(QHeaderView.ResizeToContents)
        header.setSectionResizeMode(NAME, QHeaderView.Stretch)
        self.tree.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tree.itemDoubleClicked.connect(self.begin_edit)
        self.tree.itemChanged.connect(self.edited)
        self.tree.currentItemChanged.connect(lambda item, _: self.show_on_tape(item))
        self.detail = QLabel()
        self.detail.setWordWrap(True)
        self.detail.setTextFormat(Qt.PlainText)
        self.detail.setMinimumHeight(self.detail.fontMetrics().lineSpacing() * 2)
        self.bars = {}          # side key -> its map in the list
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self.context_menu)
        self.edit_button = QPushButton("Edit…")
        self.edit_button.clicked.connect(self.edit)
        remove = QPushButton("Remove…")
        remove.clicked.connect(self.remove)
        buttons = QHBoxLayout()
        buttons.addWidget(self.edit_button)
        buttons.addWidget(remove)
        buttons.addWidget(QLabel("Double-click a counter to enter the real value, "
                                 "or a map to see it large. Right-click for more."))
        buttons.addStretch()
        lay = QVBoxLayout(self)
        for w in (self.search, self.tree, legend(), self.detail):
            lay.addWidget(w)
        lay.addLayout(buttons)
        self.refresh()

    def _item(self, parent, texts, row, color=None):
        item = QTreeWidgetItem(parent, [str(texts.get(i, "")) for i in range(len(COLUMNS))])
        item.setData(NAME, Qt.UserRole, len(self.rows))
        item.setFlags(item.flags() | Qt.ItemIsEditable)
        self.rows.append(row)
        if color:
            for i in range(len(COLUMNS)):
                item.setForeground(i, QColor(color))
        return item

    def _folder(self, made, top, group, name, describe):
        """The tree item a path belongs under (making folders as needed) and its last part."""
        *folders, leaf = name.split("/")
        parent, prefix = top, ""
        for part in folders:
            prefix += part + "/"
            if (group, prefix) not in made:
                texts, row, *color = describe(prefix)
                made[group, prefix] = self._item(parent, {NAME: part + "/", **texts}, row, *color)
                made[group, prefix].setExpanded(True)
            parent = made[group, prefix]
        return parent, leaf

    def refresh(self):
        complete_old_records(self.library, self.catalog)
        needle = self.search.text().strip().lower()
        verified = {(e.get("sha256"), e.get("name")): e.get("verified")
                    for e in self.catalog.entries if e.get("verified")}
        scroll = self.tree.verticalScrollBar().value()
        self.tree.blockSignals(True)
        self.tree.clear()
        self.rows, self.bars = [], {}
        for label, sides in cassettes(self.library).items():
            whole = self._item(self.tree, {NAME: label}, ("whole", sides))
            found = sum(self._add_side(whole, tape, needle, verified) for tape in sides)
            whole.setExpanded(True)
            if needle and not found:
                whole.setHidden(True)
        loose = [e for e in unplaced(self.library, self.catalog)
                 if needle in str(e.get("name", "")).lower()]
        if loose:
            top = self._item(self.tree, {NAME: "Not confirmed on a mapped tape"},
                             ("group", loose))
            folders = {}
            for e in loose:
                parent, leaf = self._folder(folders, top, "", e.get("name", ""),
                                            lambda prefix: ({}, ("group", [
                                                x for x in loose
                                                if (x.get("name", "") + "/").startswith(prefix)])))
                where = " / ".join(x for x in (e.get("tape"), e.get("side")) if x)
                self._item(parent, {NAME: leaf + (f"  [{where}]" if where else ""),
                                    FROM: e.get("counter", ""),
                                    TO: e.get("counter_end", "")}, ("loose", e))
            top.setExpanded(True)
        self.tree.blockSignals(False)
        self.tree.verticalScrollBar().setValue(scroll)
        self.show_on_tape(None)

    def _add_map(self, parent, tape):
        item = self._item(parent, {}, ("map", tape))
        item.setFlags(Qt.ItemIsEnabled)
        item.setFirstColumnSpanned(True)
        bar = self.bars[tape.key] = TapeBar(wheel=False)
        bar.show_tape(tape)
        item.setSizeHint(NAME, QSize(0, bar.height() + 4))
        self.tree.setItemWidget(item, NAME, bar)

    def _add_side(self, parent, tape, needle, verified):
        """One side with its map and files; returns files shown."""
        top = self._item(parent, {
            NAME: f"Side {tape.d['side']}", FROM: f"{tape.d['start']:g}",
            TO: f"{tape.d['end']:g}"}, ("tape", tape))
        self._add_map(top, tape)
        shown, folders = 0, {}
        for _, kind, data in surface(tape):
            if kind == "file":
                usage, f = data
                if needle not in f["name"].lower():
                    continue

                def describe(prefix, usage=usage):
                    inside = [r for r in usage["files"] if (r["name"] + "/").startswith(prefix)]
                    live = [r for r in inside if not r.get("removed")]
                    span = folder_span(tape, live or inside)
                    a, b = counter_text(tape, span)
                    name = prefix.split("/")[-2] + "/" + ("" if live else "  (removed)")
                    return ({NAME: name, FROM: a, TO: b},
                            ("dir", tape, span, usage, prefix, not live),
                            None if live else "gray")

                parts = f["name"] + ("/" if f.get("folder") else "")
                parent, leaf = self._folder(folders, top, id(usage), parts, describe)
                shown += 1
                if f.get("folder"):
                    continue            # it is already shown as a folder
                start, end = counter_text(tape, f)
                gone = f.get("removed")
                self._item(parent, {NAME: leaf + ("  (removed)" if gone else ""),
                                    FROM: start, TO: end},
                           ("file", tape, usage, f, verified.get((f.get("sha"), f["name"]))),
                           "gray" if gone else None)
            elif kind == "recording":
                if needle not in data["name"].lower():
                    continue
                gone = data.get("removed")
                self._item(top, {
                    NAME: data["name"] + ("  (removed)" if gone else ""),
                    FROM: f"≈{tape.counter_at(data['start']):.0f}",
                    TO: f"≈{tape.counter_at(data['end']):.0f}"}, ("recording", tape, data),
                    "gray" if gone else None)
                shown += 1
        top.setExpanded(True)
        if needle and not shown:
            top.setHidden(True)
        return shown

    def _row(self, item):
        return self.rows[item.data(NAME, Qt.UserRole)] if item else None

    def _side_facts(self, tape):
        total, used, free = tape.space(0)
        areas = len(tape.d["bad"]["L"]), len(tape.d["bad"]["R"])
        return (f"Side {tape.d['side']}: " + _facts(
            ("used", clock(used)), ("free", clock(free)), ("of", clock(total)),
            ("damaged areas", f"{areas[0]} L, {areas[1]} R"), ("mapped", tape.d.get("mapped"))))

    def show_on_tape(self, item):
        """Mark the selection on its side's map and describe it below the list."""
        row = self._row(item)
        kind = row[0] if row else None
        self.edit_button.setEnabled(self._editable(row))
        for bar in self.bars.values():
            bar.set_head(None)
        if kind == "whole":
            return self.detail.setText("\n".join(self._side_facts(t) for t in row[1]))
        if kind == "loose":
            e = row[1]
            return self.detail.setText(_facts(
                ("", e.get("name")), ("bytes", e.get("size")),
                ("tape time", clock(e.get("seconds", 0))), ("mode", e.get("mode")),
                ("baud", e.get("baud")), ("generated", e.get("written")),
                ("verified", e.get("verified")), ("note:", e.get("notes"))))
        if kind in (None, "group"):
            return self.detail.setText("Select a tape or file to see its details.")
        tape = row[1]
        marker, text = None, self._side_facts(tape)
        if kind == "file":
            _, _, usage, f, checked = row
            marker = tape.file_span(f)[0]
            text = (f"{f['name']}: wind to counter {counter_text(tape, f)[0]} "
                    f"(a little before is safest).\n") + _facts(
                ("bytes", f["size"]), ("tape time", clock(f["end"] - f["start"])),
                ("mode", f.get("mode")), ("baud", f.get("baud")),
                ("written", usage.get("written")), ("verified", checked),
                ("note:", f.get("notes") or f.get("split")))
            if f.get("removed"):
                text = (f"{f['name']}: removed. Its space is free; the data stays readable "
                        "until something is recorded over it.")
        elif kind == "recording":
            marker = row[2]["start"]
            text = f"{row[2]['name']}: file positions unknown."
        elif kind == "dir":
            span = row[2]
            marker = span["start"]
            text = (f"Folder: wind to counter {counter_text(tape, span)[0]} "
                    f"(a little before is safest).\n") + _facts(
                ("files", span["files"]), ("bytes", span["size"]),
                ("tape time", clock(span["end"] - span["start"])))
        self.bars[tape.key].set_head(marker)
        self.detail.setText(text)

    def begin_edit(self, item, column):
        row = self._row(item)
        if row[0] in ("file", "loose") and column in (FROM, TO) and self._editable(row):
            self.tree.editItem(item, column)

    def _editable(self, row):
        if not row:
            return False
        kind = row[0]
        return (kind == "loose" or kind == "file" and not row[3].get("removed")
                or kind == "dir" and not row[5] or kind == "recording" and not row[2].get("removed"))

    def _records(self, row):
        """The files (or whole recordings) on tape that a row stands for."""
        kind = row[0]
        if kind == "file":
            return [row[3]]
        if kind == "recording":
            return [row[2]]
        if kind == "dir":
            return [r for r in row[3]["files"] if (r["name"] + "/").startswith(row[4])]
        if kind in ("tape", "whole"):
            return [r for tape in (row[1] if kind == "whole" else [row[1]])
                    for u in tape.d["usage"] for r in u.get("files") or [u]]
        return []

    def context_menu(self, pos):
        item = self.tree.itemAt(pos)
        row = self._row(item)
        if not row or row[0] == "map":
            return
        self.tree.setCurrentItem(item)
        menu = self.menu(row)
        if menu.actions():
            menu.exec(self.tree.viewport().mapToGlobal(pos))

    def menu(self, row):
        menu = QMenu(self)
        records = self._records(row)
        if self._editable(row):
            menu.addAction("Edit…", self.edit)
        if row[0] in ("loose", "group") or any(not r.get("removed") for r in records):
            menu.addAction("Remove all files…" if row[0] in ("tape", "whole") else "Remove…",
                           self.remove)
        if any(r.get("removed") for r in records):
            menu.addAction("Restore", self.restore)
        return menu

    def edit(self):
        row = self._row(self.tree.currentItem())
        if not self._editable(row):
            return
        kind = row[0]
        if kind == "dir":
            fields = [("name", "Folder", row[4].rstrip("/"))]
        elif kind == "recording":
            fields = [("name", "Name", row[2]["name"])]
        else:
            record = row[1] if kind == "loose" else row[3]
            start, end = (record.get("counter", ""), record.get("counter_end", ""))
            if kind == "file":
                start, end = counter_text(row[1], record)
            fields = [("name", "Name", record.get("name", "")),
                      ("counter", "Counter start", start),
                      ("counter_end", "Counter stop", end),
                      ("notes", "Note", record.get("notes", ""))]
        dialog = EditDialog(self, fields)
        before = dialog.values()
        while dialog.exec() == QDialog.Accepted:
            try:        # only what was changed, so estimates do not turn into readings
                self.apply(row, {k: v for k, v in dialog.values().items() if v != before[k]})
                return
            except ValueError as e:
                QMessageBox.warning(self, "Edit", str(e))

    def apply(self, row, changes):
        """Save edited fields; raises ValueError and leaves everything as it was."""
        kind, name = row[0], changes.get("name")
        if name is not None:
            name = name.strip("/")
            if not name:
                raise ValueError("The name cannot be empty")
        if kind == "loose":
            row[1].update(changes)
        elif kind == "recording":
            row[2].update(changes)
        elif kind == "dir":
            if name is None:
                return
            tape, usage, old = row[1], row[3], row[4]
            moved = [(r, (name + "/" + (r["name"] + "/")[len(old):]).rstrip("/"))
                     for r in self._records(row)]
            others = {f["name"] for f in usage["files"]} - {r["name"] for r, _ in moved}
            if others & {new for _, new in moved}:
                raise ValueError(f"'{name}' already holds files with these names")
            for record, new in moved:
                rename(self.catalog, tape, usage, record, new)
        else:
            tape, usage, record = row[1], row[2], row[3]
            saved = dict(record)
            try:
                for field in ("counter", "counter_end"):
                    if field in changes:
                        self._set_counter(tape, usage, record, field, changes[field])
                if "notes" in changes:
                    record["notes"] = changes["notes"]
                if name is not None:
                    rename(self.catalog, tape, usage, record, name)
            except ValueError:
                record.clear()
                record.update(saved)
                raise
        self._save()

    def _set_counter(self, tape, usage, record, field, text):
        if not text:        # empty text goes back to the estimate
            record.pop(field, None)
            return
        value = _number(text)
        tape.check_reading(usage, record, field, value)
        record[field] = value

    def _save(self):
        self.library.save()
        self.catalog.save()
        # not inside a signal of the item that the rebuild deletes
        QTimer.singleShot(0, self.refresh)
        QTimer.singleShot(0, self.changed.emit)

    def edited(self, item, column):
        row, text = self._row(item), item.text(column).strip()
        field = "counter" if column == FROM else "counter_end"
        try:
            self.apply(row, {field: text})
        except ValueError as e:
            QMessageBox.warning(self, "Counter", str(e))
            QTimer.singleShot(0, self.refresh)

    def remove(self):
        row = self._row(self.tree.currentItem())
        if not row or row[0] == "map":
            return
        # unconfirmed entries: nothing on a mapped tape, so they are simply deleted
        loose = [row[1]] if row[0] == "loose" else row[1] if row[0] == "group" else []
        records = [r for r in self._records(row) if not r.get("removed")]
        if loose:
            question = (f"Remove {len(loose)} unconfirmed entr{'y' if len(loose) == 1 else 'ies'} "
                        "from the index?\n\nThis cannot be undone.")
            if self.search.text().strip() and row[0] == "group":
                question += "\nOnly entries matching the search are removed."
        elif records:
            question = (f"Remove {len(records)} item(s) and free the space?\n\nDetails are kept "
                        "and can be restored until something is recorded over them.")
        else:
            return
        if QMessageBox.question(self, "Archive", question) != QMessageBox.Yes:
            return
        if loose:
            doomed = {id(e) for e in loose}     # these very entries, not equal-looking ones
            self.catalog.entries = [e for e in self.catalog.entries if id(e) not in doomed]
        else:
            set_removed(records, True)
        self._save()

    def restore(self):
        row = self._row(self.tree.currentItem())
        if row:
            set_removed(self._records(row), False)
            self._save()
