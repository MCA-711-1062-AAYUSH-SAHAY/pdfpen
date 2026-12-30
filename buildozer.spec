[app]
title = PDF Pen
package.name = pdfpen
package.domain = org.example
source.dir = .
source.include_exts = py
source.exclude_dirs = tests,venv,.venv,bin
version = 1.0

# pypdfium2 is NOT listed: on the phone Android's own PdfRenderer is used.
requirements = python3,kivy,pyjnius,android,pypdf

orientation = portrait
fullscreen = 0

android.api = 36
android.minapi = 29
android.ndk = 28c
# build both so it installs whether the phone's Android is 64-bit or 32-bit
android.archs = arm64-v8a, armeabi-v7a
android.accept_sdk_license = True

p4a.branch = v2026.05.09

[buildozer]
log_level = 2
warn_on_root = 1
