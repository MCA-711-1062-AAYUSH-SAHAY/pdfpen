"""Android system file picker (no storage permission needed)."""
import os
import threading

import jnius
from android import activity, mActivity
from jnius import autoclass
from kivy.clock import Clock

Intent = autoclass("android.content.Intent")
FileUtils = autoclass("android.os.FileUtils")
FileInputStream = autoclass("java.io.FileInputStream")
FileOutputStream = autoclass("java.io.FileOutputStream")

OPEN, SAVE = 4101, 4102
_pending = {}


def pick_pdf(destination, done):
    """done(path, display_name, error) is called on the Kivy thread."""
    _pending[OPEN] = (destination, done)
    intent = Intent(Intent.ACTION_OPEN_DOCUMENT)
    intent.addCategory(Intent.CATEGORY_OPENABLE)
    intent.setType("application/pdf")
    mActivity.startActivityForResult(intent, OPEN)


def save_pdf(source, suggested_name, done):
    """done(error_or_None) is called on the Kivy thread."""
    _pending[SAVE] = (source, done)
    intent = Intent(Intent.ACTION_CREATE_DOCUMENT)
    intent.addCategory(Intent.CATEGORY_OPENABLE)
    intent.setType("application/pdf")
    intent.putExtra(Intent.EXTRA_TITLE, suggested_name)
    mActivity.startActivityForResult(intent, SAVE)


def _display_name(uri):
    cursor = mActivity.getContentResolver().query(uri, None, None, None, None)
    name = "document.pdf"
    if cursor:
        column = cursor.getColumnIndex("_display_name")
        if column >= 0 and cursor.moveToFirst():
            name = cursor.getString(column)
        cursor.close()
    return name


def _copy(in_stream, out_stream):
    try:
        FileUtils.copy(in_stream, out_stream)
    finally:
        in_stream.close()
        out_stream.close()


def _on_result(request, result, data):
    if request not in _pending:
        return
    path, done = _pending.pop(request)
    if result != -1 or data is None:  # user cancelled
        return
    uri = data.getData()

    def work():
        try:
            resolver = mActivity.getContentResolver()
            if request == OPEN:
                name = _display_name(uri)
                _copy(resolver.openInputStream(uri), FileOutputStream(path))
                Clock.schedule_once(lambda dt: done(path, name, None))
            else:
                _copy(FileInputStream(path), resolver.openOutputStream(uri, "wt"))
                os.remove(path)
                Clock.schedule_once(lambda dt: done(None))
        except Exception as exc:
            message = str(exc)
            if request == OPEN:
                Clock.schedule_once(lambda dt: done(None, None, message))
            else:
                Clock.schedule_once(lambda dt: done(message))
        finally:
            jnius.detach()

    threading.Thread(target=work, daemon=True).start()


activity.bind(on_activity_result=_on_result)
