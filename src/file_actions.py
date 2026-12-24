"""File actions for a library selection or the detector player's current source."""
from pathlib import Path

from video_editor import C, G, W
from video_edits import VideoEdits


def copy_paths(paths, *, text_only=False):
    mime = C.QMimeData()
    if not text_only:
        mime.setUrls([C.QUrl.fromLocalFile(str(path)) for path in paths])
    mime.setText("\n".join(map(str, paths)))
    W.QApplication.clipboard().setMimeData(mime)


def file_menu(window, paths, *, details, retry, editor, activate, video, open_file=None, label_actions=None,
              languages=None, analyze=None):
    menu = W.QMenu(window)
    paths = [Path(path) for path in paths]
    path = paths[0]
    single = len(paths) == 1
    def action(label, callback, enabled=True):
        item = menu.addAction(label)
        item.setEnabled(enabled)
        item.triggered.connect(lambda checked=False: callback())
        return item

    if single and open_file:
        action("Open", open_file, path.is_file())
    if label_actions:
        title = "Add tag / case / collection"
        if not single:
            title += f" ({len(paths):,} files)"
        label_actions(menu.addMenu(title))
        menu.addSeparator()
    action("Copy file" if single else f"Copy {len(paths)} files", lambda: copy_paths(paths), all(p.is_file() for p in paths))
    action("Copy path" if single else "Copy paths", lambda: copy_paths(paths, text_only=True))
    if len({p.parent for p in paths}) == 1:
        def open_directory():
            if not G.QDesktopServices.openUrl(C.QUrl.fromLocalFile(str(path.parent))):
                window.statusBar().showMessage(f"Could not open folder {path.parent}")
        action("Open containing folder", open_directory, path.parent.is_dir())
    if analyze:
        action("Analyze timeline…" if single else "Analyze selected media…", analyze)
    if not single:
        return menu
    action("File details…", details)
    if languages:
        action("Transcribe / translate…", languages, path.is_file())
    if retry:
        action("Retry transcript…", retry, path.is_file())
    if video and path.is_file():
        menu.addSeparator()
        def edit(callback):
            if activate():
                callback()
        for label, callback in editor.operations.items():
            action(label, lambda fn=callback: edit(fn))
        dirty = editor.has_edits(path)
        action("Reset all edits", lambda: edit(lambda: editor.change(VideoEdits())), dirty)
        menu.addSeparator()
        action("Save edited copy…", lambda: edit(editor.choose_export), dirty and editor.process is None)
    return menu
