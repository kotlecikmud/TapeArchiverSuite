from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QAbstractItemView, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
                               QMessageBox, QPushButton, QTreeWidget, QTreeWidgetItem,
                               QVBoxLayout, QWidget)

from ..index import (cassettes, complete_old_records, counter_text, surface, tape_summary,
                     folder_span, unplaced)
from ..progress import clock
from .widgets import TapeBar

COLUMNS = ["Tape / file", "Counter from", "Counter to", "Bytes", "Tape time", "Mode", "Baud",
           "Written", "Verified", "Notes"]
NAME, FROM, TO, SIZE, TIME, MODE, BAUD, WRITTEN, VERIFIED, NOTES = range(len(COLUMNS))


class ArchiveTab(QWidget):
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
        self.tree.header().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.tree.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tree.itemDoubleClicked.connect(self.begin_edit)
        self.tree.itemChanged.connect(self.edited)
        self.tree.currentItemChanged.connect(lambda item, _: self.show_on_tape(item))
        self.bar, self.bar2, self.detail = TapeBar(), TapeBar(), QLabel()
        self.detail.setWordWrap(True)
        remove = QPushButton("Remove selected file from index")
        remove.clicked.connect(self.remove)
        buttons = QHBoxLayout()
        buttons.addWidget(remove)
        buttons.addWidget(QLabel("Double-click a start counter or note to correct it."))
        buttons.addStretch()
        lay = QVBoxLayout(self)
        for w in (self.search, self.tree, self.bar, self.bar2, self.detail):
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
                texts, row = describe(prefix)
                made[group, prefix] = self._item(parent, {**texts, NAME: part + "/"}, row)
                made[group, prefix].setExpanded(True)
            parent = made[group, prefix]
        return parent, leaf

    def refresh(self):
        complete_old_records(self.library, self.catalog)
        needle = self.search.text().strip().lower()
        verified = {(e.get("sha256"), e.get("name")): e.get("verified")
                    for e in self.catalog.entries if e.get("verified")}
        self.tree.blockSignals(True)
        self.tree.clear()
        self.rows = []
        for label, sides in cassettes(self.library).items():
            total, used, free, mapped = tape_summary(sides)
            whole = self._item(self.tree, {
                NAME: label, TIME: f"{clock(used)} used, {clock(free)} free of {clock(total)}",
                NOTES: mapped}, ("whole", sides))
            found = sum(self._add_side(whole, tape, needle, verified) for tape in sides)
            whole.setExpanded(True)
            if needle and not found:
                whole.setHidden(True)
        loose = [e for e in unplaced(self.library, self.catalog)
                 if needle in str(e.get("name", "")).lower()]
        if loose:
            top = self._item(self.tree, {NAME: "Not confirmed on a mapped tape"}, ("group",))
            folders = {}
            for e in loose:
                parent, leaf = self._folder(folders, top, "", e.get("name", ""),
                                            lambda prefix: ({}, ("group",)))
                where = " / ".join(x for x in (e.get("tape"), e.get("side")) if x)
                self._item(parent, {
                    NAME: leaf + (f"  [{where}]" if where else ""),
                    FROM: e.get("counter", ""), SIZE: e.get("size", ""),
                    TIME: clock(e.get("seconds", 0)), MODE: e.get("mode", ""),
                    BAUD: e.get("baud", ""), WRITTEN: f"generated {e.get('written', '')}",
                    VERIFIED: e.get("verified", ""), NOTES: e.get("notes", "")}, ("loose", e))
            top.setExpanded(True)
        self.tree.blockSignals(False)
        self.show_on_tape(None)

    def _add_side(self, parent, tape, needle, verified):
        """One side with its files, damaged areas and free space; returns files shown."""
        total, used, free = tape.space(0)
        top = self._item(parent, {
            NAME: f"Side {tape.d['side']}", FROM: f"{tape.d['start']:g}",
            TO: f"{tape.d['end']:g}",
            TIME: f"{clock(used)} used, {clock(free)} free of {clock(total)}",
            WRITTEN: f"mapped {tape.d.get('mapped', '')}",
            NOTES: f"{len(tape.d['bad'])} damaged area(s)"}, ("tape", tape))
        shown, folders = 0, {}
        for _, kind, data in surface(tape):
            if kind == "file":
                usage, f = data
                if needle not in f["name"].lower():
                    continue
                def describe(prefix, usage=usage):
                    inside = [r for r in usage["files"] if (r["name"] + "/").startswith(prefix)]
                    span = folder_span(tape, inside)
                    a, b = counter_text(tape, span)
                    return ({FROM: a, TO: b, SIZE: span["size"],
                             TIME: clock(span["end"] - span["start"]),
                             NOTES: f"{span['files']} file(s)"}, ("dir", tape, span))

                parts = f["name"] + ("/" if f.get("folder") else "")
                parent, leaf = self._folder(folders, top, id(usage), parts, describe)
                shown += 1
                if f.get("folder"):
                    continue            # it is already shown as a folder
                start, end = counter_text(tape, f)
                self._item(parent, {
                    NAME: leaf, FROM: start, TO: end, SIZE: f["size"],
                    TIME: clock(f["end"] - f["start"]), MODE: f.get("mode") or "",
                    BAUD: f.get("baud") or "", WRITTEN: usage.get("written", ""),
                    VERIFIED: verified.get((f.get("sha"), f["name"]), ""),
                    NOTES: f.get("notes", "")}, ("file", tape, usage, f))
            elif kind == "recording":
                if needle not in data["name"].lower():
                    continue
                self._item(top, {
                    NAME: data["name"], FROM: f"≈{tape.counter_at(data['start']):.0f}",
                    TO: f"≈{tape.counter_at(data['end']):.0f}",
                    TIME: clock(data["end"] - data["start"]), WRITTEN: data.get("written", ""),
                    NOTES: "file positions unknown"}, ("recording", tape, data))
                shown += 1
            elif not needle:
                a, b = data
                self._item(top, {
                    NAME: "✖ damaged" if kind == "damaged" else "free",
                    FROM: f"≈{tape.counter_at(a):.0f}", TO: f"≈{tape.counter_at(b):.0f}",
                    TIME: clock(b - a)}, (kind, tape, a, b),
                    "#d33" if kind == "damaged" else "#2a9d5c")
        top.setExpanded(True)
        if needle and not shown:
            top.setHidden(True)
        return shown

    def _row(self, item):
        return self.rows[item.data(NAME, Qt.UserRole)] if item else None

    def show_on_tape(self, item):
        row = self._row(item)
        self.bar2.setVisible(False)
        if row and row[0] == "whole":          # one bar per side
            sides = row[1]
            self.bar.show_tape(sides[0])
            if len(sides) > 1:
                self.bar2.show_tape(sides[1])
                self.bar2.setVisible(True)
            return self.detail.setText(" / ".join(f"Side {t.d['side']}" for t in sides)
                                       + " (top to bottom)")
        if not row or row[0] in ("group", "loose"):
            self.bar.show_tape(None)
            return self.detail.setText("Select a mapped tape or file to see where it lies.")
        tape = row[1]
        marker, text = None, f"{tape.key}: blue = recorded, red = damaged, green = free."
        if row[0] == "file":
            f = row[3]
            marker = f["start"]
            if f.get("counter") is not None:
                marker = tape.time_at(f["counter"])
            text = f"{f['name']}: wind to counter {counter_text(tape, f)[0]} (a little before is safest)."
        elif row[0] == "recording":
            marker = row[2]["start"]
        elif row[0] == "dir":
            marker = row[2]["start"]
            text = f"Folder: wind to counter {counter_text(tape, row[2])[0]} (a little before is safest)."
        elif row[0] in ("damaged", "free"):
            marker = row[2]
        self.bar.show_tape(tape, 0, marker)
        self.detail.setText(text)

    def begin_edit(self, item, column):
        kind = self._row(item)[0]
        if (kind == "file" and column in (FROM, NOTES)) or (kind == "loose" and column in (FROM, NOTES)):
            self.tree.editItem(item, column)

    def edited(self, item, column):
        row, text = self._row(item), item.text(column).strip()
        if row[0] == "loose":
            row[1]["counter" if column == FROM else "notes"] = text
            self.catalog.save()
        elif row[0] == "file":
            tape, record = row[1], row[3]
            if column == NOTES:
                record["notes"] = text
            elif column == FROM:
                try:        # empty text goes back to the estimate
                    value = float(text.lstrip("≈").replace(",", ".")) if text else None
                    if value is not None:
                        tape.time_at(value)         # must lie on the mapped side
                        record["counter"] = value
                    else:
                        record.pop("counter", None)
                except ValueError as e:
                    QMessageBox.warning(self, "Counter", str(e))
            self.library.save()
        # rebuilding inside the edit signal would delete the item being edited
        QTimer.singleShot(0, self.refresh)

    def remove(self):
        row = self._row(self.tree.currentItem())
        if not row or row[0] not in ("file", "loose", "recording"):
            return
        note = "" if row[0] == "loose" else \
            "\nIts space stays marked as used while other files of the same recording remain."
        if QMessageBox.question(self, "Archive", "Remove this entry?" + note) != QMessageBox.Yes:
            return
        if row[0] == "loose":
            self.catalog.entries.remove(row[1])
        else:
            tape, usage = row[1], row[2]
            if row[0] == "file":
                usage["files"].remove(row[3])
                self.catalog.entries = [
                    e for e in self.catalog.entries
                    if not (e.get("name") == row[3]["name"] and e.get("sha256") == row[3].get("sha")
                            and f"{e.get('tape')} / {e.get('side')}" == tape.key)]
            if all(f.get("folder") for f in usage.get("files", [])):
                tape.d["usage"].remove(usage)
            self.library.save()
        self.catalog.save()
        self.refresh()
